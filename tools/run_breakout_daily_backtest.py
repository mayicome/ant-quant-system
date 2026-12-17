#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""涨停后缩量回踩 → 次日突破买入：日线粗回测（多选股日）。

用法示例
--------
    python tools/run_breakout_daily_backtest.py \\
        --file "history_data/选股结果_涨停后缩量回踩-W6_2026-03-03_2026-11-27.xls" \\
        --start 2026-03-04 --end 2026-11-27 --hold 1,2,3

口径（与实盘对齐）
------------------
- 池：选股文件里「满足条件=True」的行，按「选股日」分组；交易日 T 只用
  T 的前一交易日 S 的池（不加载历史池），对应实盘「每日盘后生成当日池、次日开盘加载」。
- 选股日：由滚动建池写入 selection_date_by_code；策略内部再用
  trade_d == next_trading_day_after(S) 二次卡口，只有 T+1 当天会挂腿。
- 触发价：S 日 High（基准1）/ max(Open, Close)（基准2），由策略代码自己算，
  并钳到 T 日涨跌停带内（与实盘一致）。--modes 控制开哪几条腿。
- 撮合：同日日线 OHLC（fill_mode=same_day_ohlc + allow_daily_fill=True，不读 tick）。
  high > 触发价 才成交；成交价 max(开盘, 触发价) 再加 0.1% 滑点；
  全天一字且开盘已在触发价之上 → 视为买不到（涨停排队）。
- 卖出/持有：不依赖卖出策略，成交后第 N 个交易日收盘价拟合（--hold），
  同时输出毛收益与扣费净收益（双边佣金 0.03% + 卖出印花税 0.05%）。

注意
----
日线库 data/daily_cache 的覆盖范围决定可回测上限；缺日线当日不会成交，
会在汇总里体现为「信号数 > 成交数」。
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

DEFAULT_STRATEGY = os.path.join(
    REPO_ROOT, "strategy_generator_app", "config", "strategies", "strategy_6c921e14.json"
)

# 双边费率：买入佣金 0.03% + 卖出佣金 0.03% + 卖出印花税 0.05%
_ROUND_TRIP_FEE = 0.0003 + 0.0003 + 0.0005

_MEET_TRUE = ("true", "1", "1.0", "是", "y", "yes", "t", "真", "满足")


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def _norm_code6(value: Any) -> str:
    s = str(value or "").strip().upper()
    if "." in s:
        s = s.split(".", 1)[0]
    digits = "".join(ch for ch in s if ch.isdigit())
    if not digits:
        return ""
    return digits.zfill(6)[-6:]


def _as_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value or "").strip().replace("/", "-")
    if not s:
        return None
    s = s[:10]
    try:
        return date.fromisoformat(s)
    except ValueError:
        pass
    for fmt in ("%Y%m%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _truthy(value: Any) -> bool:
    if value is True:
        return True
    if value is False or value is None:
        return False
    try:
        import pandas as pd  # noqa: F401

        if isinstance(value, float) and pd.isna(value):
            return False
    except Exception:
        pass
    if isinstance(value, (int, float)):
        try:
            return float(value) != 0.0
        except (TypeError, ValueError):
            return False
    s = str(value).strip().lower()
    if not s or s in ("nan", "none", "null", "-", "--"):
        return False
    return s in _MEET_TRUE


def _trading_days(start: date, end: date) -> List[date]:
    from strategy_generator_app.trading_calendar import get_trading_dates_in_range_sorted

    return list(get_trading_dates_in_range_sorted(start, end) or [])


def _next_trading_day(d: date) -> Optional[date]:
    from strategy_generator_app.trading_calendar import next_trading_day_after

    return next_trading_day_after(d)


# --------------------------------------------------------------------------- #
# 选股文件读取
# --------------------------------------------------------------------------- #
def _find_col(columns: Sequence[str], candidates: Sequence[str]) -> Optional[str]:
    exact = {str(c).strip(): c for c in columns}
    for cand in candidates:
        if cand in exact:
            return exact[cand]
    for c in columns:
        norm = str(c).strip()
        for cand in candidates:
            if cand and cand in norm:
                return c
    return None


def load_selection_file(path: str, only_meet: bool = True) -> Tuple[
    Dict[date, List[str]], Dict[str, str]
]:
    """返回 ({选股日: [代码6...]}, {代码6: 名称})。"""
    import pandas as pd

    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise SystemExit(f"选股文件不存在：{path}")
    ext = os.path.splitext(path)[1].lower()
    if ext in (".xls", ".xlsx"):
        try:
            df = pd.read_excel(path)
        except Exception as exc:  # .xls 需要 xlrd
            raise SystemExit(f"读取 {path} 失败：{type(exc).__name__}: {exc}")
    elif ext == ".csv":
        df = pd.read_csv(path, encoding="utf-8-sig")
    else:
        raise SystemExit(f"不支持的选股文件类型：{ext}（需要 .xls/.xlsx/.csv）")

    if df is None or getattr(df, "empty", True):
        raise SystemExit("选股文件为空")

    cols = [str(c) for c in df.columns]
    col_date = _find_col(cols, ("选股日", "选股日期", "基准日", "交易日期", "date"))
    col_code = _find_col(cols, ("股票代码", "证券代码", "代码", "code"))
    col_name = _find_col(cols, ("股票名称", "证券名称", "名称", "name"))
    col_meet = _find_col(cols, ("满足条件",))
    if col_date is None:
        raise SystemExit(f"选股文件缺「选股日」列，实际列：{cols[:8]}")
    if col_code is None:
        raise SystemExit(f"选股文件缺「股票代码」列，实际列：{cols[:8]}")
    if only_meet and col_meet is None:
        raise SystemExit("要求只取满足条件=True，但文件里没有「满足条件」列（可加 --all-rows）")

    by_day: Dict[date, List[str]] = {}
    names: Dict[str, str] = {}
    seen: set = set()
    skipped_meet = 0
    skipped_bad = 0
    for row in df.itertuples(index=False):
        rec = row._asdict()
        if only_meet and not _truthy(rec.get(col_meet)):
            skipped_meet += 1
            continue
        d = _as_date(rec.get(col_date))
        code = _norm_code6(rec.get(col_code))
        if d is None or not code:
            skipped_bad += 1
            continue
        if col_name:
            nm = str(rec.get(col_name) or "").strip()
            if nm and nm.lower() != "nan" and code not in names:
                names[code] = nm
        key = (d, code)
        if key in seen:
            continue
        seen.add(key)
        by_day.setdefault(d, []).append(code)

    for d in by_day:
        by_day[d].sort()
    print(
        f"[选股文件] {os.path.basename(path)}：选股日 {len(by_day)} 个，"
        f"股票-日 记录 {sum(len(v) for v in by_day.values())} 条"
        f"（满足条件过滤 {skipped_meet} 行，无效行 {skipped_bad} 行）"
    )
    return by_day, names


# --------------------------------------------------------------------------- #
# 日线收盘价（持有期拟合用）
# --------------------------------------------------------------------------- #
class DailyCloses:
    """按代码缓存 daily_cache 的 {date: close}，纯读到内存后复用。"""

    def __init__(self) -> None:
        self._cache: Dict[str, Dict[date, float]] = {}

    def _load(self, code6: str) -> Dict[date, float]:
        if code6 in self._cache:
            return self._cache[code6]
        out: Dict[date, float] = {}
        try:
            from utils.daily_cache_reader import load_daily_from_cache

            df = load_daily_from_cache(code6)
        except Exception:
            df = None
        if df is not None and len(df) > 0:
            try:
                dates = list(df["date"])
                closes = list(df["close"])
                for i in range(min(len(dates), len(closes))):
                    d = _as_date(dates[i])
                    try:
                        c = float(closes[i])
                    except (TypeError, ValueError):
                        continue
                    if d is not None and c > 0:
                        out[d] = c
            except Exception:
                out = {}
        self._cache[code6] = out
        return out

    def close(self, code6: str, d: date) -> Optional[float]:
        return self._load(code6).get(d)

    def bar(self, code6: str, d: date) -> Optional[Dict[str, float]]:
        try:
            from utils.daily_cache_reader import load_daily_from_cache

            df = load_daily_from_cache(code6, through_date=d)
        except Exception:
            return None
        if df is None or len(df) == 0:
            return None
        try:
            row = df[df["date"] == d]
            if row is None or len(row) == 0:
                return None
            r = row.iloc[-1]
            return {k: float(r[k]) for k in ("open", "high", "low", "close")}
        except Exception:
            return None


# --------------------------------------------------------------------------- #
# 回测
# --------------------------------------------------------------------------- #
def _load_strategy(path: str) -> Dict[str, Any]:
    import json
    import re

    with open(path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    code = str(cfg.get("strategy_code") or "")
    if not code.strip():
        raise SystemExit(f"策略文件没有 strategy_code：{path}")
    # 顶层常量写错（如 Fasle / Flase / None）时，exec 抛 NameError 会被生成器沙箱吞掉，
    # 表现为「信号 0 条、成交 0 笔」却没有任何提示。这里提前校验并明确报错。
    for const in ("USE_HIGH_AS_TRIGGER", "USE_BODY_HIGH_AS_TRIGGER"):
        m = re.search(r"^\s*" + const + r"\s*=\s*([A-Za-z_]\w*)", code, re.M)
        if m and m.group(1) not in ("True", "False"):
            raise SystemExit(
                f"策略代码里的 {const} 值非法：{m.group(1)!r}（应为 True / False）。"
                "写错会让策略代码执行时报 NameError、意图静默变 0 条。"
            )
    try:
        compile(code, "strategy_code", "exec")
    except SyntaxError as e:
        raise SystemExit(f"策略代码语法错误（{os.path.basename(path)}）第 {e.lineno} 行：{e.msg}")
    try:
        exec(compile(code, "strategy_code", "exec"), {"__name__": "_daily_backtest_probe"})
    except Exception as e:
        raise SystemExit(
            f"策略代码顶层执行失败（{os.path.basename(path)}）：{type(e).__name__}: {e}；"
            "策略会静默返回 0 条意图，请先修正代码。"
        )
    return cfg


def _effective_legs(cfg: Dict[str, Any]) -> Tuple[bool, bool, str]:
    """实际生效的触发腿开关：策略参数区同名键优先，否则用 strategy_code 里的大写常量。

    返回 (high, body, 来源说明)，供日志核对——避免出现「改了代码常量却按参数区跑」的歧义。
    """
    import re

    def _truthy(v: Any) -> bool:
        if isinstance(v, bool):
            return v
        return str(v or "").strip().lower() in ("1", "true", "yes", "y", "on")

    code = str(cfg.get("strategy_code") or "")

    def _const(name: str) -> bool:
        m = re.search(r"^\s*" + re.escape(name) + r"\s*=\s*(True|False)\b", code, re.M)
        return bool(m and m.group(1) == "True")

    sp = cfg.get("strategy_params") or {}
    has_param = ("use_high_as_trigger" in sp) or ("use_body_high_as_trigger" in sp)
    high = _truthy(sp["use_high_as_trigger"]) if "use_high_as_trigger" in sp else _const("USE_HIGH_AS_TRIGGER")
    body = (
        _truthy(sp["use_body_high_as_trigger"])
        if "use_body_high_as_trigger" in sp
        else _const("USE_BODY_HIGH_AS_TRIGGER")
    )
    return high, body, ("策略参数区" if has_param else "策略代码常量")


def _mode_flags(mode: str) -> Tuple[bool, bool]:
    m = (mode or "both").strip().lower()
    if m in ("high", "h", "1"):
        return True, False
    if m in ("body", "b", "2"):
        return False, True
    return True, True


def run_one(
    strategy_cfg: Dict[str, Any],
    by_day: Dict[date, List[str]],
    names: Dict[str, str],
    start: date,
    end: date,
    mode: str,
    hold_days: Sequence[int],
    amount: Optional[float],
    min_order: Optional[float],
    cash: float,
    verbose: bool = False,
    fill: str = "daily",
) -> Dict[str, Any]:
    import contextlib
    import io as _io

    from strategy_generator_app.backtest import run_backtest_segmented

    # mode 为空 = 不覆盖：直接按策略配置/参数区里的两个开关回测
    high_on, body_on = _mode_flags(mode) if mode else (None, None)
    params = dict(strategy_cfg.get("strategy_params") or {})
    params.pop("selection_date_by_code", None)
    params.pop("_filled_legs", None)
    if high_on is not None:
        params["use_high_as_trigger"] = bool(high_on)
    if body_on is not None:
        params["use_body_high_as_trigger"] = bool(body_on)
    params["entry_window_trading_days"] = 1
    if amount is not None:
        params["buy_amount_per_stock"] = float(amount)
    if min_order is not None:
        params["min_order_amount"] = float(min_order)
    if not params.get("buy_amount_per_stock"):
        raise SystemExit("策略参数缺 buy_amount_per_stock，请用 --amount 指定单股买入金额")

    # 交易日序列（用于找前一交易日）
    cal_lo = start - timedelta(days=15)
    cal_hi = end + timedelta(days=15)
    cal = _trading_days(cal_lo, cal_hi)
    cal_idx = {d: i for i, d in enumerate(cal)}

    pool_log: List[str] = []

    def pool_provider(as_of: date) -> Dict[str, Any]:
        i = cal_idx.get(as_of)
        prev_td = cal[i - 1] if (i is not None and i > 0) else None
        codes = list(by_day.get(prev_td, [])) if prev_td else []
        if codes:
            pool_log.append(f"{as_of}: 池{len(codes)}（选股日 {prev_td}）")
        sel_map = {c: prev_td.isoformat() for c in codes} if prev_td else {}
        # 每个选股日独立评估：清掉跨日累积的「已买腿」与历史选股日，
        # 否则同一代码在后续选股日会被当成「已成交」而永远不再买入。
        sp = dict(seg.get("strategy_params") or {})
        sp["_filled_legs"] = []
        sp["selection_date_by_code"] = dict(sel_map)
        seg["strategy_params"] = sp
        return {"codes": codes, "selection_date_by_code": sel_map}

    seg = {
        "strategy_code": strategy_cfg["strategy_code"],
        "strategy_params": params,
        "strategy_generation_time": "09:25",
        "strategy_run_start_time": "09:30",
        "strategy_run_end_time": "15:00",
        "name": strategy_cfg.get("name") or "突破买入",
    }

    union: List[str] = []
    seen = set()
    for codes in by_day.values():
        for c in codes:
            if c not in seen:
                seen.add(c)
                union.append(c)

    progress_msgs: List[str] = []

    def _progress(msg: str, pct: float = 0.0) -> None:
        if pct in (0.0, 100.0):
            progress_msgs.append(f"  · {msg}")

    # 策略代码里的 print 会按信号逐条刷屏，默认收进缓冲区；--verbose 才输出
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = run_backtest_segmented(
            [seg],
            union,
            start,
            end,
            initial_cash=cash,
            get_stock_name=lambda c: names.get(_norm_code6(c), ""),
            use_engine_form=False,
            use_tick_level=(fill == "tick"),
            fill_mode=("tick" if fill == "tick" else "same_day_ohlc"),
            allow_daily_fill=(fill != "tick"),
            progress=_progress,
            clear_ticks_on_finish=False,
            daily_pool_provider=pool_provider,
        )
    for m in progress_msgs:
        print(m)
    if verbose:
        captured = buf.getvalue().strip()
        if captured:
            print("  --- 策略/引擎原始输出 ---")
            print("\n".join("    " + ln for ln in captured.splitlines()))

    # 组装买入成交明细（--no-returns 时不做持有期收益拟合）
    dc = DailyCloses() if hold_days else None
    signals = 0
    for day in result.get("generated_intents") or []:
        signals += len(day.get("intents") or [])

    rows: List[Dict[str, Any]] = []
    hold_td_cache: Dict[date, List[date]] = {}
    for t in result.get("trades") or []:
        if str(t.get("side") or "").lower() != "buy":
            continue
        code6 = _norm_code6(t.get("code"))
        entry_day = _as_date(t.get("date"))
        entry_px = float(t.get("price") or 0)
        if not code6 or entry_day is None or entry_px <= 0:
            continue
        after: List[date] = []
        if hold_days and dc is not None:
            if entry_day not in hold_td_cache:
                hold_td_cache[entry_day] = _trading_days(
                    entry_day + timedelta(days=1), entry_day + timedelta(days=90)
                )
            after = hold_td_cache[entry_day]
        leg_key = str(t.get("leg_key") or "")
        leg = leg_key.split(":")[-1] if ":" in leg_key else ""
        sel_day = _next_trading_day_back(entry_day, cal, cal_idx)
        row: Dict[str, Any] = {
            "选股日": sel_day.isoformat() if sel_day else "",
            "买入日": entry_day.isoformat(),
            "代码": code6,
            "名称": t.get("stock_name") or names.get(code6, ""),
            "腿": leg,
            "规则名": t.get("rule_name") or "",
            "成交价": round(entry_px, 3),
            "数量": int(t.get("volume") or 0),
            "成交额": round(float(t.get("amount") or 0), 2),
            "入场方式": "开盘越线" if str(t.get("time") or "").startswith("09:30") else "盘中越线",
            "撮合说明": t.get("trigger_info") or "",
        }
        for h in hold_days:
            ex_day = after[h - 1] if len(after) >= h else None
            px = dc.close(code6, ex_day) if (dc is not None and ex_day) else None
            if px and px > 0:
                gross = px / entry_px - 1.0
                row[f"持有{h}日收盘"] = round(px, 2)
                row[f"持有{h}日毛收益%"] = round(gross * 100, 2)
                row[f"持有{h}日净收益%"] = round((gross - _ROUND_TRIP_FEE) * 100, 2)
            else:
                row[f"持有{h}日收盘"] = ""
                row[f"持有{h}日毛收益%"] = ""
                row[f"持有{h}日净收益%"] = ""
        rows.append(row)

    return {
        "mode": mode or "策略默认",
        "result": result,
        "rows": rows,
        "signals": signals,
        "pool_log": pool_log,
        "hold_days": list(hold_days),
    }


def _next_trading_day_back(
    entry_day: date, cal: List[date], cal_idx: Dict[date, int]
) -> Optional[date]:
    i = cal_idx.get(entry_day)
    if i is None or i == 0:
        return None
    return cal[i - 1]


# --------------------------------------------------------------------------- #
# 统计与输出
# --------------------------------------------------------------------------- #
def _stats(values: List[float]) -> Dict[str, Any]:
    vals = [v for v in values if v is not None]
    n = len(vals)
    if n == 0:
        return {"n": 0}
    s = sorted(vals)
    mean = sum(vals) / n
    mid = s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2
    var = sum((v - mean) ** 2 for v in vals) / n
    return {
        "n": n,
        "mean": mean,
        "median": mid,
        "win": sum(1 for v in vals if v > 0) / n,
        "best": max(vals),
        "worst": min(vals),
        "std": var ** 0.5,
    }


def summarize(run: Dict[str, Any], leg: Optional[str]) -> List[Dict[str, Any]]:
    rows = run["rows"]
    if leg:
        rows = [r for r in rows if r.get("腿") == leg]
    out: List[Dict[str, Any]] = []
    for h in run["hold_days"]:
        key = f"持有{h}日净收益%"
        vals = [float(r[key]) for r in rows if r.get(key) not in ("", None)]
        st = _stats(vals)
        st.update({"模式": run["mode"], "腿": leg or "合计", "持有": f"{h}日"})
        out.append(st)
    return out


def summarize_buy(run: Dict[str, Any], leg: Optional[str]) -> Optional[Dict[str, Any]]:
    """只做买入时的简版汇总（无持有期收益）。"""
    rows = [r for r in run["rows"] if leg is None or r.get("腿") == leg]
    if leg is not None and not rows:
        return None
    sig = int(run["signals"] or 0)
    return {
        "模式": run["mode"],
        "腿": leg or "合计",
        "信号": sig if leg is None else "",
        "成交笔数": len(rows),
        "触发率%": round(len(rows) / sig * 100, 1) if sig else "",
        "成交额": round(sum(float(r.get("成交额") or 0) for r in rows), 2),
        "涉及代码数": len({str(r.get("代码") or "") for r in rows}),
    }


def by_selection_day(run: Dict[str, Any], leg: Optional[str]) -> List[Dict[str, Any]]:
    rows = run["rows"]
    if leg:
        rows = [r for r in rows if r.get("腿") == leg]
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        buckets.setdefault(str(r.get("选股日") or ""), []).append(r)
    out: List[Dict[str, Any]] = []
    for d in sorted(buckets):
        items = buckets[d]
        rec: Dict[str, Any] = {"选股日": d, "腿": leg or "合计", "成交笔数": len(items)}
        if not run["hold_days"]:
            rec["成交额"] = round(sum(float(r.get("成交额") or 0) for r in items), 2)
            rec["涉及代码数"] = len({str(r.get("代码") or "") for r in items})
        else:
            for h in run["hold_days"]:
                key = f"持有{h}日净收益%"
                vals = [float(r[key]) for r in items if r.get(key) not in ("", None)]
                rec[f"{h}日均值%"] = round(sum(vals) / len(vals), 2) if vals else ""
                rec[f"{h}日胜率%"] = (
                    round(sum(1 for v in vals if v > 0) / len(vals) * 100, 1) if vals else ""
                )
        out.append(rec)
    return out


def _write_csv(path: str, rows: List[Dict[str, Any]], columns: List[str]) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def _print_summary(runs: List[Dict[str, Any]]) -> None:
    if runs and not runs[0]["hold_days"]:
        print("\n" + "=" * 72)
        print("汇总（仅买入成交；卖出请用卖出回测）")
        print("=" * 72)
        print(f"{'模式':<12}{'腿':<8}{'信号':>6}{'成交':>6}{'触发率%':>10}{'成交额':>14}{'代码数':>8}")
        print("-" * 72)
        for run in runs:
            for leg in (None, "HIGH", "BODY"):
                st = summarize_buy(run, leg)
                if not st:
                    continue
                print(
                    f"{str(st['模式']):<12}{str(st['腿']):<8}{str(st['信号']):>6}"
                    f"{st['成交笔数']:>6}{str(st['触发率%']):>10}{st['成交额']:>14.2f}"
                    f"{st['涉及代码数']:>8}"
                )
        return
    print("\n" + "=" * 96)
    print("汇总（持有期按成交后第 N 个交易日收盘价拟合；净收益已扣双边费用 0.11%）")
    print("=" * 96)
    print(
        f"{'模式':<8}{'腿':<8}{'信号':>6}{'成交':>6}{'触发率':>8}"
        f"{'持有':>6}{'样本':>6}{'均值%':>9}{'中位%':>9}{'胜率%':>8}{'最好%':>9}{'最差%':>9}"
    )
    print("-" * 96)
    for run in runs:
        sig = run["signals"]
        first = True
        for leg in (None, "HIGH", "BODY"):
            rows = [r for r in run["rows"] if leg is None or r.get("腿") == leg]
            stats = summarize(run, leg)
            ref = [st for st in stats if st.get("n", 0) > 0]
            if not ref:
                continue
            leg_label = leg or "合计"
            rate = (len(rows) / sig * 100) if sig else 0.0
            for st in ref:
                head = (
                    f"{run['mode']:<8}{leg_label:<8}{sig if first else '':>6}"
                    f"{len(rows) if first else '':>6}{f'{rate:.1f}%' if first else '':>8}"
                )
                first = False
                print(
                    f"{head}{st['持有']:>6}{st['n']:>6}{st['mean']:>9.2f}{st['median']:>9.2f}"
                    f"{st['win'] * 100:>8.1f}{st['best']:>9.2f}{st['worst']:>9.2f}"
                )


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def run_job(argv: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """执行一轮日线粗回测；print 输出可由调用方 redirect_stdout 收集。

    供命令行 main() 与策略生成系统界面的「日线粗回测」按钮共用同一套逻辑。
    返回 {"out_dir": ..., "hold_days": ..., "modes": ..., "runs": ...}。
    """
    ap = argparse.ArgumentParser(
        description="选股池 → 次日突破买入：日线粗回测（多选股日）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("--file", required=True, help="选股结果文件（.xls/.xlsx/.csv，可含多选股日）")
    ap.add_argument("--strategy", default=DEFAULT_STRATEGY, help="策略配置 JSON")
    ap.add_argument("--start", default="", help="回测起始交易日 YYYY-MM-DD（默认=最早选股日的次日）")
    ap.add_argument("--end", default="", help="回测结束交易日 YYYY-MM-DD（默认=最晚选股日的次日）")
    ap.add_argument("--hold", default="1,2,3", help="持有交易日列表，逗号分隔（--no-returns 时忽略）")
    ap.add_argument("--no-returns", action="store_true", help="只回测买入成交，不算持有期收益（界面用）")
    ap.add_argument("--no-write", action="store_true", help="不落盘 CSV，成交明细只放在返回值里（界面用）")
    ap.add_argument(
        "--modes", default="",
        help="both / high / body 显式覆盖策略开关；留空=按策略参数区 use_high_as_trigger / use_body_high_as_trigger",
    )
    ap.add_argument("--amount", type=float, default=None, help="单股买入金额（默认取策略参数）")
    ap.add_argument("--min-order", type=float, default=None, help="每笔最小金额（默认取策略参数）")
    ap.add_argument("--cash", type=float, default=1_000_000_000.0, help="初始资金（够用即可，不影响单笔收益率）")
    ap.add_argument("--limit", type=int, default=0, help="只跑最近 N 个选股日（冒烟用，0=不限）")
    ap.add_argument("--all-rows", action="store_true", help="不按「满足条件」过滤，全部行入池")
    ap.add_argument("--verbose", action="store_true", help="打印策略逐条信号日志")
    ap.add_argument(
        "--fill",
        default="daily",
        choices=("daily", "tick"),
        help="撮合方式：daily=同日日线 OHLC（默认）；tick=本地 tick（仅用于交叉验证，范围受 tick 覆盖限制）",
    )
    ap.add_argument("--out", default="", help="输出目录（默认 out/breakout_daily_<时间戳>）")
    args = ap.parse_args(argv)

    by_day, names = load_selection_file(args.file, only_meet=not args.all_rows)
    if not by_day:
        raise SystemExit("选股文件里没有可用行")

    sel_days = sorted(by_day)
    if args.limit and args.limit > 0:
        keep = set(sel_days[-args.limit:])
        by_day = {d: c for d, c in by_day.items() if d in keep}
        sel_days = sorted(by_day)
        print(f"[冒烟] 只跑最近 {len(sel_days)} 个选股日：{sel_days[0]} ~ {sel_days[-1]}")

    start = _as_date(args.start) if args.start else _next_trading_day(sel_days[0])
    end_default = _next_trading_day(sel_days[-1])
    end = _as_date(args.end) if args.end else end_default
    if start is None or end is None:
        raise SystemExit("无法确定回测起止交易日（交易日历不可用？请显式传 --start/--end）")
    if end < start:
        raise SystemExit(f"结束日 {end} 早于起始日 {start}")

    hold_days: List[int] = []
    if not args.no_returns:
        hold_days = [int(x) for x in str(args.hold).split(",") if str(x).strip().isdigit()]
        if not hold_days:
            raise SystemExit("--hold 需要至少一个正整数，例如 1,2,3")
        hold_days = sorted(set(hold_days))
    end_run = end

    # 留空 = 不覆盖，按策略配置/参数区里的两个开关
    modes = [m.strip() for m in str(args.modes).split(",") if m.strip()] or [""]

    strategy_cfg = _load_strategy(args.strategy)
    _sp = strategy_cfg.get("strategy_params") or {}
    print(f"[策略] {os.path.basename(args.strategy)} | {strategy_cfg.get('name')}")
    _eh, _eb, _esrc = _effective_legs(strategy_cfg)
    _leg_txt = (
        f"触发腿 按{_esrc}（HIGH={_eh}, BODY={_eb}）"
        if not args.modes else f"模式 {modes}"
    )
    print(
        f"[区间] 回测交易日 {start} ~ {end_run}；"
        f"{('持有 ' + str(hold_days) + ' 个交易日') if hold_days else '仅买入成交'}；{_leg_txt}"
    )

    runs: List[Dict[str, Any]] = []
    for mode in modes:
        print(f"\n[运行] 模式 {mode or '策略默认'} …", flush=True)
        run = run_one(
            strategy_cfg,
            by_day,
            names,
            start,
            end_run,
            mode,
            hold_days,
            args.amount,
            args.min_order,
            args.cash,
            verbose=args.verbose,
            fill=args.fill,
        )
        res = run["result"]
        n_pool_days = len(run["pool_log"])
        print(
            f"  交易日 {res.get('days_with_data')} 个有数据；有池日 {n_pool_days}；"
            f"信号 {run['signals']} 条；成交 {len(run['rows'])} 笔"
        )
        fail = [x for x in (res.get("failure_reasons") or []) if "滚动建池失败" in x]
        if fail:
            print(f"  ! 建池异常 {len(fail)} 天，示例：{fail[0]}")
        runs.append(run)

    _print_summary(runs)

    all_rows: List[Dict[str, Any]] = []
    sum_rows: List[Dict[str, Any]] = []
    day_rows: List[Dict[str, Any]] = []
    for run in runs:
        for r in run["rows"]:
            all_rows.append({**r, "模式": run["mode"]})
        for leg in (None, "HIGH", "BODY"):
            if hold_days:
                for st in summarize(run, leg):
                    if st.get("n", 0) == 0:
                        continue
                    sum_rows.append(
                        {
                            "模式": st["模式"], "腿": st["腿"], "持有": st["持有"],
                            "样本": st["n"], "均值%": round(st["mean"], 2),
                            "中位%": round(st["median"], 2), "胜率%": round(st["win"] * 100, 1),
                            "最好%": round(st["best"], 2), "最差%": round(st["worst"], 2),
                            "标准差%": round(st["std"], 2),
                        }
                    )
            else:
                st = summarize_buy(run, leg)
                if st and st["成交笔数"]:
                    sum_rows.append(st)
            for rec in by_selection_day(run, leg):
                day_rows.append({**rec, "模式": run["mode"]})

    if args.no_write:
        out_dir = ""
        print("\n[完成] 买入成交明细已生成（未落盘）；界面可直接导出成交明细 CSV。")
    else:
        out_dir = args.out or os.path.join(
            REPO_ROOT, "out", "breakout_daily_" + datetime.now().strftime("%Y%m%d_%H%M%S")
        )
        os.makedirs(out_dir, exist_ok=True)
        cols = [
            "模式", "选股日", "买入日", "代码", "名称", "腿", "规则名",
            "成交价", "数量", "成交额", "入场方式", "撮合说明",
        ]
        if hold_days:
            for h in hold_days:
                cols += [f"持有{h}日收盘", f"持有{h}日毛收益%", f"持有{h}日净收益%"]
            sum_cols = ["模式", "腿", "持有", "样本", "均值%", "中位%", "胜率%", "最好%", "最差%", "标准差%"]
            day_cols = ["模式", "腿", "选股日", "成交笔数"]
            for h in hold_days:
                day_cols += [f"{h}日均值%", f"{h}日胜率%"]
        else:
            sum_cols = ["模式", "腿", "信号", "成交笔数", "触发率%", "成交额", "涉及代码数"]
            day_cols = ["模式", "腿", "选股日", "成交笔数", "成交额", "涉及代码数"]
        _write_csv(os.path.join(out_dir, "trades_daily.csv"), all_rows, cols)
        _write_csv(os.path.join(out_dir, "summary.csv"), sum_rows, sum_cols)
        _write_csv(os.path.join(out_dir, "by_selection_day.csv"), day_rows, day_cols)
        print(f"\n[输出] {out_dir}")
        print("  - trades_daily.csv      买入成交明细" + ("（含每笔持有期收益）" if hold_days else ""))
        print("  - summary.csv           " + ("按模式/腿/持有期汇总" if hold_days else "按模式/腿汇总（信号/成交/成交额）"))
        print("  - by_selection_day.csv  按选股日分档")

    return {
        "out_dir": out_dir,
        "hold_days": hold_days,
        "modes": modes,
        "runs": runs,
        "rows": all_rows,
        "start": start,
        "end": end_run,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    """命令行入口；界面调用 run_job。"""
    run_job(argv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
