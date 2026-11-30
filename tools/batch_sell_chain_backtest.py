# -*- coding: utf-8 -*-
"""
批量接续卖出回测（命令行，无 GUI）。

用途：给定一份买入成交明细 CSV，用同一批买入，跑多组卖出策略 × 止损值，
输出每组的卖出成交明细 CSV，供后续横评。

复刻 strategy_generator_app/main.py 的「从买入CSV接续 → 运行下一轮批量回测」核心路径：
- buy_chain_from_csv: 买入 fills → 连续接续段(首次/末笔买入日)
- 接续窗口: 最早买入次日 ～ 最晚买入次日 + hold_n 交易日
- 持仓注入: 窗口前买入并入 initial_positions；窗口内买入按日 scheduled_buy_fills
- engine.run_backtest 跑卖出策略代码

用法：
  python tools/batch_sell_chain_backtest.py \
      --buy-csv "history_data/增强选股回测/11月27日回测/回测成交明细_1008-1125买入.csv" \
      --out-dir "history_data/增强选股回测/11月27日回测/卖出横评" \
      --hold 2 --stop 0 3 5

注意：需要在项目根目录运行；用隔离 venv 或系统 python311（依赖 pandas/PyQt5 无关）。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _parse_ymd(v: Any) -> Optional[date]:
    if v is None or v == "":
        return None
    s = str(v).strip()[:10].replace("/", "-")
    try:
        return date.fromisoformat(s)
    except Exception:
        return None


def _norm_code6(v: Any) -> str:
    d = "".join(c for c in str(v or "") if c.isdigit())
    return d[-6:].zfill(6) if d else ""


def _next_trading_day(d: date) -> date:
    """简化：跳过周末（A股节假日影响窗口边界，但卖出明细由持仓驱动，影响有限）。"""
    x = d + timedelta(days=1)
    while x.weekday() >= 5:
        x += timedelta(days=1)
    return x


def _nth_trading_day(d: date, n: int) -> date:
    x = d
    for _ in range(max(0, n - 1)):
        x = _next_trading_day(x)
    return x


def load_buy_fills(path: str) -> Tuple[List[dict], Dict[str, date], Dict[str, date]]:
    """读买入CSV → fills + 首次/末笔买入日（与 buy_chain_from_csv 一致）。"""
    rows: List[dict] = []
    last_err = None
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030", "cp936"):
        try:
            with open(path, "r", encoding=enc, newline="") as f:
                rows = [dict(r) for r in csv.DictReader(f)]
            break
        except UnicodeDecodeError as e:
            last_err = e
            rows = []
    if not rows and last_err:
        raise last_err

    def g(row, *keys):
        for k in keys:
            if k in row and row[k] not in (None, ""):
                return row[k]
        return None

    fills: List[dict] = []
    first: Dict[str, date] = {}
    last: Dict[str, date] = {}
    for raw in rows:
        side = str(g(raw, "方向", "side", "买卖") or "")
        if "买" not in side and side.lower() != "buy":
            continue
        c6 = _norm_code6(g(raw, "代码", "code", "stock_code"))
        bd = _parse_ymd(g(raw, "日期", "date", "trade_date"))
        try:
            vol = int(float(g(raw, "数量", "volume") or 0))
        except (TypeError, ValueError):
            vol = 0
        try:
            price = float(g(raw, "价格", "price") or 0)
        except (TypeError, ValueError):
            price = 0.0
        try:
            amount = float(g(raw, "金额", "amount") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        if not c6 or bd is None or vol <= 0 or price <= 0:
            continue
        if amount <= 0:
            amount = round(price * vol, 2)
        tm = str(g(raw, "时间", "time") or "").strip()
        if len(tm) == 5:
            tm += ":00"
        fill = {
            "code": c6,
            "date": bd.isoformat(),
            "time": tm,
            "volume": vol,
            "price": price,
            "amount": round(amount, 2),
            "commission": 0.0,
            "side": "buy",
        }
        rn = str(g(raw, "规则名", "rule_name") or "").strip()
        if rn:
            fill["rule_name"] = rn
        lk = str(g(raw, "腿键", "leg_key") or "").strip()
        if lk:
            fill["leg_key"] = lk
        fills.append(fill)
        if c6 not in first or bd < first[c6]:
            first[c6] = bd
        if c6 not in last or bd > last[c6]:
            last[c6] = bd
    fills.sort(key=lambda r: (r["date"], r.get("time") or "", r["code"]))
    return fills, first, last


def build_injection(
    fills: List[dict], first: Dict[str, date], last: Dict[str, date],
    start_d: date,
) -> Tuple[Dict[str, Dict[str, Any]], List[dict], Dict[str, date], str]:
    """复刻 _prepare_chained_injection：窗前买入并持仓，窗内买入按日注入。"""
    pre_vol: Dict[str, int] = {}
    pre_amt: Dict[str, float] = {}
    scheduled: List[dict] = []
    pre_last: Dict[str, date] = {}
    fb_from_fills: Dict[str, date] = {}
    for f in fills:
        c6 = f["code"]
        bd = _parse_ymd(f["date"])
        if not c6 or bd is None:
            continue
        if c6 not in fb_from_fills or bd < fb_from_fills[c6]:
            fb_from_fills[c6] = bd
        vol = int(f.get("volume") or 0)
        amount = float(f.get("amount") or 0)
        if vol <= 0:
            continue
        if bd < start_d:
            pre_vol[c6] = pre_vol.get(c6, 0) + vol
            pre_amt[c6] = pre_amt.get(c6, 0.0) + amount
            if c6 not in pre_last or bd > pre_last[c6]:
                pre_last[c6] = bd
            row = dict(f)
            row["blotter_only"] = True
            scheduled.append(row)
        else:
            scheduled.append(dict(f))
    init_pos: Dict[str, Dict[str, Any]] = {}
    for c6, vol in pre_vol.items():
        amt = pre_amt.get(c6, 0.0)
        row: Dict[str, Any] = {"volume": vol, "cost": round(amt / vol, 4)}
        ed = first.get(c6) or fb_from_fills.get(c6)
        if ed is not None:
            row["entry_date"] = ed.isoformat()
        if c6 in pre_last:
            row["last_buy_date"] = pre_last[c6].isoformat()
        init_pos[c6] = row
    hints = dict(fb_from_fills)
    hints.update(first)
    return init_pos, scheduled, hints, ""


def _aggregate_positions(fills: List[dict]) -> Dict[str, Dict[str, Any]]:
    """把历史买入 fills 聚合成 initial_positions（volume + 加权成本 + 首末买入日）。"""
    vol_by: Dict[str, int] = {}
    amt_by: Dict[str, float] = {}
    first_by: Dict[str, date] = {}
    last_by: Dict[str, date] = {}
    for f in fills:
        c6 = f["code"]
        bd = _parse_ymd(f["date"])
        v = int(f.get("volume") or 0)
        a = float(f.get("amount") or 0)
        if not c6 or bd is None or v <= 0:
            continue
        vol_by[c6] = vol_by.get(c6, 0) + v
        amt_by[c6] = amt_by.get(c6, 0.0) + a
        if c6 not in first_by or bd < first_by[c6]:
            first_by[c6] = bd
        if c6 not in last_by or bd > last_by[c6]:
            last_by[c6] = bd
    out: Dict[str, Dict[str, Any]] = {}
    for c6, v in vol_by.items():
        row: Dict[str, Any] = {"volume": v, "cost": round(amt_by[c6] / v, 4)}
        if c6 in first_by:
            row["entry_date"] = first_by[c6].isoformat()
        if c6 in last_by:
            row["last_buy_date"] = last_by[c6].isoformat()
        out[c6] = row
    return out


def load_strategy(sid: str) -> Tuple[str, dict]:
    p = ROOT / "strategy_generator_app" / "config" / "strategies" / f"{sid}.json"
    d = json.load(open(p, encoding="utf-8"))
    return d["strategy_code"], dict(d.get("strategy_params") or {})


_DAY1_FLAT_MARK = "# __DAY1_FLAT_IF_NO_SLEEVE__"


def apply_day1_flat(code: str) -> str:
    """持有第1日 14:56：开盘弹性与涨停/弹性清仓都未成交才清仓。已走半仓的不提前清。"""
    if _DAY1_FLAT_MARK in code:
        return code
    anchor = "        # 第 N 日无条件清仓："
    block = '''        # __DAY1_FLAT_IF_NO_SLEEVE__
        # 持有第1日（引擎序号 2，买入当日=1）：两条利润腿都没成交则 14:56 涨停外清掉。
        if params.get("day1_flat_if_no_sleeve") and avail >= 100:
            _flat_map = params.get("code_sell_day_index") or {}
            if not isinstance(_flat_map, dict):
                _flat_map = {}
            try:
                _di_flat = int(_flat_map.get(c6) or _flat_map.get(code) or 0)
            except (TypeError, ValueError):
                _di_flat = 0
            if _di_flat == 2:
                _flat_px = 0.0
                if limit_up and limit_up > 0:
                    try:
                        from core.utils.security_type import SecurityTypeUtil
                        _ftick = float(SecurityTypeUtil.min_price_tick(c6))
                        _fprec = int(SecurityTypeUtil.get_price_precision(c6))
                    except Exception:
                        _ftick, _fprec = 0.01, 2
                    if _ftick <= 0:
                        _ftick = 0.01
                    _flat_px = round(float(limit_up) - _ftick, _fprec)
                _flat_item = {
                    "stock_code": c6,
                    "stock_name": name,
                    "rule_type": "scheduled_clear",
                    "name": "马总1卖-第1日未走弹性或涨停清仓",
                    "price": float(_flat_px),
                    "volume": int(avail),
                    "scheduled_clear_time": "14:56:00",
                    "scheduled_clear_force": not (_flat_px > 0),
                    "scheduled_clear_sell_day_index": 2,
                    "cancel_if_sleeve_filled": True,
                }
                result.append(_flat_item)

'''
    if anchor not in code:
        raise ValueError("未找到第 N 日清仓注释，无法插入第1日清弱")
    return code.replace(anchor, block + anchor, 1)


_STOP_APPEND = """                    result.append({
                        "stock_code": c6,
                        "stock_name": name,
                        "rule_type": "breakthrough_sell",
                        "name": NAME_STOP_BUY,
                        "price": float(stop_px),
                        "volume": int(avail),
                    })"""


def apply_stop_arm(code: str, arm_at: str) -> str:
    """改 STOP_LOSS_ARM_AT。已有该常量的策略只改常量；没有的再给止损意图补字段。"""
    arm_at = str(arm_at or "").strip()
    if not arm_at:
        return code
    new, n = re.subn(
        r'^STOP_LOSS_ARM_AT\s*=\s*["\'][^"\']*["\']',
        f'STOP_LOSS_ARM_AT = "{arm_at}"',
        code,
        count=1,
        flags=re.M,
    )
    if n == 1:
        return new
    if code.count(_STOP_APPEND) != 1:
        raise ValueError("买入成本止损的写入位置不是唯一的，未注入起始时间")
    injected = f"""                    _stop_item = {{
                        "stock_code": c6,
                        "stock_name": name,
                        "rule_type": "breakthrough_sell",
                        "name": NAME_STOP_BUY,
                        "price": float(stop_px),
                        "volume": int(avail),
                        "stop_arm_at": "{arm_at}",
                    }}
                    result.append(_stop_item)"""
    return code.replace(_STOP_APPEND, injected, 1)


def apply_stop_loss(code: str, stop_pct: float) -> str:
    """替换策略代码里的 STOP_LOSS_FROM_BUY_PCT 常量（回测以此为准）。"""
    new = re.sub(
        r"^STOP_LOSS_FROM_BUY_PCT\s*=\s*[0-9.]+",
        f"STOP_LOSS_FROM_BUY_PCT = {stop_pct}",
        code,
        flags=re.M,
    )
    if new == code:
        raise ValueError("未找到 STOP_LOSS_FROM_BUY_PCT 常量，无法注入止损值")
    return new


def write_trades_csv(rows: List[dict], out_path: Path) -> None:
    keys = list(_SELL_CSV_FIELDS)
    with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


_SELL_CSV_FIELDS = [
    "日期", "时间", "代码", "股票名称", "选股日", "方向", "价格", "数量", "金额",
    "交易后持仓", "规则名", "腿键", "触发信息", "start_date", "end_date",
]


def _chain_window(first: Dict[str, date], last: Dict[str, date], hold_n: int) -> Tuple[date, date]:
    """与界面「运行下一轮批量回测」相同：最早买入次日 ～ 最晚末笔买入次日起持有 N 日。"""
    from strategy_generator_app.trading_calendar import (
        next_trading_day_after,
        trading_day_window_from_start,
    )

    starts: List[date] = []
    ends: List[date] = []
    for c6, fb in first.items():
        ns = next_trading_day_after(fb)
        if ns is None:
            raise RuntimeError(f"无法计算 {c6} 首次买入日后的下一交易日")
        lb = last.get(c6) or fb
        ns_clear = next_trading_day_after(lb)
        if ns_clear is None:
            raise RuntimeError(f"无法计算 {c6} 末笔买入日后的下一交易日")
        _s, e_hold, wmsg = trading_day_window_from_start(ns_clear, hold_n)
        if e_hold is None:
            raise RuntimeError(wmsg or f"{c6} 自末笔买入次日持有窗口不足")
        starts.append(ns)
        ends.append(e_hold)
    return min(starts), max(ends)


def _prepare_injection(fills: List[dict], first: Dict[str, date], start_d: date):
    """窗前买入并入初始持仓；窗内买入按日注入。与 _prepare_chained_injection 一致。"""
    pre_vol: Dict[str, int] = {}
    pre_amt: Dict[str, float] = {}
    pre_last: Dict[str, date] = {}
    scheduled: List[dict] = []
    for f in fills:
        c6 = f["code"]
        bd = _parse_ymd(f["date"])
        if not c6 or bd is None:
            continue
        vol = int(f.get("volume") or 0)
        amount = float(f.get("amount") or 0)
        if vol <= 0:
            continue
        row = dict(f)
        if bd < start_d:
            pre_vol[c6] = pre_vol.get(c6, 0) + vol
            pre_amt[c6] = pre_amt.get(c6, 0.0) + amount
            if c6 not in pre_last or bd > pre_last[c6]:
                pre_last[c6] = bd
            row["blotter_only"] = True
        scheduled.append(row)
    init_pos: Dict[str, Dict[str, Any]] = {}
    for c6, vol in pre_vol.items():
        amt = pre_amt.get(c6, 0.0)
        row_pos: Dict[str, Any] = {"volume": vol, "cost": round(amt / vol, 4) if vol else 0.0}
        ed = first.get(c6)
        if ed is not None:
            row_pos["entry_date"] = ed.isoformat()
        ld = pre_last.get(c6) or ed
        if ld is not None:
            row_pos["last_buy_date"] = ld.isoformat()
        init_pos[c6] = row_pos
    return init_pos, scheduled


def _sell_export_rows(
    trades: List[dict],
    *,
    names: Dict[str, str],
    sel_by_code: Dict[str, str],
    start_d: date,
    end_d: date,
    codes: List[str],
    final_positions: Dict[str, Any],
    init_pos: Dict[str, Dict[str, Any]],
) -> List[dict]:
    sd_s = start_d.isoformat()
    ed_s = end_d.isoformat()
    sold = set()
    out: List[dict] = []

    def _one(t: dict, placeholder: bool = False) -> dict:
        c6 = _norm_code6(t.get("code"))
        return {
            "日期": str(t.get("date") or ""),
            "时间": str(t.get("time") or ""),
            "代码": c6,
            "股票名称": names.get(c6) or str(t.get("stock_name") or ""),
            "选股日": sel_by_code.get(c6, ""),
            "方向": "卖出",
            "价格": t.get("price", ""),
            "数量": t.get("volume", ""),
            "金额": t.get("amount", ""),
            "交易后持仓": t.get("position_after", ""),
            "规则名": "" if placeholder else str(t.get("rule_name") or ""),
            "腿键": "" if placeholder else str(t.get("leg_key") or ""),
            "触发信息": str(t.get("trigger_info") or ""),
            "start_date": sd_s,
            "end_date": ed_s,
        }

    for t in trades:
        if str(t.get("side") or "") != "sell":
            continue
        c6 = _norm_code6(t.get("code"))
        if c6:
            sold.add(c6)
        out.append(_one(t))
    for c6 in codes:
        if c6 in sold:
            continue
        p = (final_positions or {}).get(c6) or {}
        pos_after = int((p or {}).get("volume") or (init_pos.get(c6) or {}).get("volume") or 0)
        out.append(_one({
            "date": ed_s,
            "time": "15:00:00",
            "code": c6,
            "price": 0,
            "volume": 0,
            "amount": 0,
            "position_after": pos_after,
            "trigger_info": "汇总占位: 本轮无卖出成交，补记0股卖出以记录end_date",
        }, placeholder=True))
    return out


def run_one(
    sid: str, stop_pct: float, fills: List[dict], codes: List[str],
    start_d: date, end_d: date, out_dir: Path, hold_n: int,
    first: Dict[str, date], last: Dict[str, date],
    names: Dict[str, str], sel_by_code: Dict[str, str],
    label: str, day1_flat: bool = False, stop_arm: str = "",
) -> dict:
    from strategy_generator_app.backtest.engine import run_backtest

    code, params = load_strategy(sid)
    code = apply_stop_loss(code, stop_pct)
    if stop_arm:
        code = apply_stop_arm(code, stop_arm)
    if day1_flat:
        code = apply_day1_flat(code)
        params["day1_flat_if_no_sleeve"] = True
    params["stop_loss_from_buy_percent"] = float(stop_pct)
    params["selection_date_by_code"] = dict(sel_by_code)
    engine_n = int(hold_n) + 1
    params["sell_hold_from_next_day"] = int(hold_n)
    params["scheduled_clear_on_sell_day"] = engine_n
    params["sell_hold_trading_days"] = engine_n
    params["scheduled_clear_time"] = "14:56:00"
    init_pos, scheduled = _prepare_injection(fills, first, start_d)
    hints = dict(first)

    def _progress(msg: str, pct: Optional[int]) -> None:
        if pct is None or pct % 10 == 0:
            print(f"      {msg}", flush=True)

    result = run_backtest(
        strategy_code=code,
        strategy_params=params,
        stock_codes_6=codes,
        start_date=start_d,
        end_date=end_d,
        use_engine_form=False,
        use_tick_level=True,
        strategy_generation_time="09:25",
        strategy_run_start_time="09:30",
        strategy_run_end_time="15:00",
        initial_positions=init_pos if init_pos else None,
        scheduled_buy_fills=scheduled,
        first_buy_date_hints=hints or None,
        progress=_progress,
        clear_ticks_on_finish=False,
    )
    trades = result.get("trades") or []
    sell_rows = _sell_export_rows(
        trades,
        names=names,
        sel_by_code=sel_by_code,
        start_d=start_d,
        end_d=end_d,
        codes=codes,
        final_positions=result.get("final_positions") or {},
        init_pos=init_pos,
    )
    real_sells = [r for r in sell_rows if int(float(r.get("数量") or 0)) > 0]
    suffix = "第1日清弱" if day1_flat else ""
    if stop_arm:
        suffix += "止损" + stop_arm.replace(":", "")
    out_path = out_dir / f"回测成交明细_1008-1125买入_{label}止损{stop_pct:g}{suffix}卖出.csv"
    write_trades_csv(sell_rows, out_path)
    by_rule: Dict[str, int] = {}
    for r in real_sells:
        by_rule[str(r.get("规则名") or "")] = by_rule.get(str(r.get("规则名") or ""), 0) + 1
    return {
        "strategy": sid,
        "label": label,
        "stop": stop_pct,
        "sells": len(real_sells),
        "placeholders": len(sell_rows) - len(real_sells),
        "by_rule": by_rule,
        "csv": str(out_path),
        "failure_reasons": (result.get("failure_reasons") or [])[:8],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--buy-csv", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--hold", type=int, default=2)
    ap.add_argument("--stop", type=float, nargs="+", default=[0, 3, 5])
    ap.add_argument("--strategy", nargs="+", default=["strategy_5a1fa73f", "strategy_fd561fb3"])
    ap.add_argument("--day1-flat", action="store_true", help="第1日两条利润腿都未成交则 14:56 清仓")
    ap.add_argument("--stop-arm", default="", help="止损起始时间 HH:MM:SS；空=开盘即可止损")
    ap.add_argument("--start", default="", help="回测起始日 YYYY-MM-DD；默认=最早买入次日")
    ap.add_argument("--end", default="", help="回测结束日 YYYY-MM-DD；默认=最晚买入+hold交易日")
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    from strategy_generator_app.backtest.buy_chain_from_csv import (
        load_buy_fills_from_trades_csv,
    )

    fills, parse_note = load_buy_fills_from_trades_csv(args.buy_csv)
    first: Dict[str, date] = {}
    last: Dict[str, date] = {}
    names: Dict[str, str] = {}
    sel_by_code: Dict[str, str] = {}
    for f in fills:
        c6 = _norm_code6(f.get("code"))
        bd = _parse_ymd(f.get("date"))
        f["code"] = c6
        if not c6 or bd is None:
            continue
        if c6 not in first or bd < first[c6]:
            first[c6] = bd
        if c6 not in last or bd > last[c6]:
            last[c6] = bd
        nm = str(f.get("name") or "").strip()
        if nm and c6 not in names:
            names[c6] = nm
        sel = str(f.get("selection_date") or "")[:10]
        if sel and (c6 not in sel_by_code or sel < sel_by_code[c6]):
            sel_by_code[c6] = sel
    codes = sorted(first.keys())
    if not codes:
        print("买入CSV无有效买入")
        return 1

    start_d = _parse_ymd(args.start) or _chain_window(first, last, args.hold)[0]
    end_d = _parse_ymd(args.end) or _chain_window(first, last, args.hold)[1]
    labels = {
        "strategy_5a1fa73f": "无T点",
        "strategy_fd561fb3": "有T点",
        "strategy_e7c2a91b": "有T起始",
    }
    print(parse_note)
    print(f"买入 {len(fills)} 笔 / {len(codes)} 只；回测窗 {start_d} ~ {end_d}，持有 {args.hold} 日（买入次日=第1日）")

    stats = []
    for sid in args.strategy:
        label = labels.get(sid, sid)
        for stop in args.stop:
            print(f"  跑 {label} {sid} stop={stop:g} ...", flush=True)
            try:
                st = run_one(
                    sid, stop, fills, codes, start_d, end_d, out_dir, args.hold,
                    first, last, names, sel_by_code, label,
                    day1_flat=bool(args.day1_flat),
                    stop_arm=str(args.stop_arm or "").strip(),
                )
                stats.append(st)
                print(f"    卖出 {st['sells']} 笔，无卖出占位 {st['placeholders']} 只", flush=True)
                print(f"    规则: {st['by_rule']}", flush=True)
            except Exception as e:
                import traceback
                traceback.print_exc()
                print(f"    失败: {e}", flush=True)
                stats.append({"strategy": sid, "label": label, "stop": stop, "error": str(e)})
    (out_dir / "run_stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print("完成，结果在", out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
