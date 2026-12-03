# -*- coding: utf-8 -*-
"""生成「时点采样」QMT 卖出细回测脚本（一次跑完全批，日志带出各时点价格）。

生成逻辑与 GUI「从买入CSV接续 → 生成卖出QMT细回测」一致：
  load_buy_fills_from_trades_csv → build_continuous_chain_segment_from_buy_fills
  → mz1_qmt_sell_fine.build_qmt_strategy_source

区别只有两点：
  1) params["tsample_times"] 显式给定（加密到 20 个时点），模板会在每个持仓日
     一次遍历 tick，输出一行 ANT_MZ1_SELL_BT|TSAMPLE|{...}；
  2) 默认只写备份文件（also_watch=False），加 --push 才投递到
     userdata/mz1_qmt_fine_watch/current.py 触发探针热加载。

用法：
  python tools/_gen_tsample_probe.py \
      --buy-csv "history_data/马总盘中策略/12月1日/回测成交明细_全.csv" \
      --end 2026-11-27 --hold 1
  # 确认无误后再触发：
  python tools/_gen_tsample_probe.py ... --push
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 卖出变体 → 策略 ID
SID_NEXT_DAY = "strategy_c28a378b"   # 卖：盘中买入次日了结
SID_SURGE = "strategy_33aa1c88"      # 卖：盘中买入冲高卖出

TSAMPLE_TIMES = [
    "09:30", "09:35", "09:40", "09:45", "09:50", "09:55",
    "10:00", "10:15", "10:30", "10:45",
    "11:00", "11:30",
    "13:00", "13:30",
    "14:00", "14:30", "14:45", "14:50", "14:56", "15:00",
]


def _parse_ymd(v: Any) -> date | None:
    if v is None or v == "":
        return None
    s = str(v).strip()[:10].replace("/", "-")
    try:
        return date.fromisoformat(s)
    except Exception:
        return None


def _next_td(d: date) -> date:
    x = d + timedelta(days=1)
    while x.weekday() >= 5:
        x += timedelta(days=1)
    return x


def _nth_td(d: date, n: int) -> date:
    x = d
    for _ in range(max(0, n - 1)):
        x = _next_td(x)
    return x


def load_strategy(sid: str):
    p = ROOT / "strategy_generator_app" / "config" / "strategies" / f"{sid}.json"
    d = json.load(open(p, encoding="utf-8"))
    return d["strategy_code"], dict(d.get("strategy_params") or {})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--buy-csv", required=True)
    ap.add_argument("--start", default="")
    ap.add_argument("--end", default="")
    ap.add_argument("--hold", type=int, default=1)
    ap.add_argument("--clear-time", default="14:56:00")
    ap.add_argument("--variant", choices=["next_day", "surge"], default="next_day")
    ap.add_argument("--stop", type=float, default=0.0)
    ap.add_argument("--push", action="store_true", help="投递到探针 watch 目录触发运行")
    args = ap.parse_args()

    from strategy_generator_app.backtest import mz1_qmt_sell_fine as sf
    from strategy_generator_app.backtest.buy_chain_from_csv import (
        load_buy_fills_from_trades_csv,
    )

    fills, note = load_buy_fills_from_trades_csv(args.buy_csv)
    first: Dict[str, date] = {}
    last: Dict[str, date] = {}
    cost_amt: Dict[str, float] = {}
    cost_vol: Dict[str, int] = {}
    for f in fills:
        c6 = str(f.get("code") or "")
        bd = _parse_ymd(f.get("date"))
        v = int(f.get("volume") or 0)
        a = float(f.get("amount") or 0)
        if not c6 or v <= 0:
            continue
        cost_vol[c6] = cost_vol.get(c6, 0) + v
        cost_amt[c6] = cost_amt.get(c6, 0.0) + a
        if bd is None:
            continue
        if c6 not in first or bd < first[c6]:
            first[c6] = bd
        if c6 not in last or bd > last[c6]:
            last[c6] = bd

    codes = sorted(cost_vol)
    start_d = _parse_ymd(args.start) or min(first.values())
    end_d = _parse_ymd(args.end) or _nth_td(_next_td(max(last.values())), args.hold)

    init_pos: Dict[str, Dict[str, Any]] = {}
    for c6, v in cost_vol.items():
        row: Dict[str, Any] = {"volume": v, "cost": round(cost_amt[c6] / v, 4)}
        if c6 in first:
            row["entry_date"] = first[c6].isoformat()
        if c6 in last:
            row["last_buy_date"] = last[c6].isoformat()
        init_pos[c6] = row

    sid = SID_SURGE if args.variant == "surge" else SID_NEXT_DAY
    code, params = load_strategy(sid)
    if args.stop > 0:
        import re
        code = re.sub(
            r"^STOP_LOSS_FROM_BUY_PCT\s*=\s*[0-9.]+",
            f"STOP_LOSS_FROM_BUY_PCT = {args.stop}",
            code, flags=re.M,
        )
    params["stop_loss_from_buy_percent"] = float(args.stop)
    params["positions_cost"] = {c6: r["cost"] for c6, r in init_pos.items()}
    params["selection_date_by_code"] = {c6: d.isoformat() for c6, d in first.items()}
    params["tsample_times"] = list(TSAMPLE_TIMES)

    print(f"{note}；{len(codes)} 只；窗 {start_d} ~ {end_d}；持有 {args.hold} 日；"
          f"时点 {len(TSAMPLE_TIMES)} 个")

    src = sf.build_qmt_strategy_source(
        codes=codes,
        start=start_d,
        end=end_d,
        initial_positions=init_pos,
        scheduled_buy_fills=None,
        params=params,
        from_t1=True,
        sell_hold_from_next_day=args.hold,
        scheduled_clear_time=args.clear_time,
        strategy_generation_time="09:25",
        strategy_run_start_time="09:30",
        strategy_run_end_time="15:00",
        first_buy_dates={c6: d.isoformat() for c6, d in first.items()},
        last_buy_dates={c6: d.isoformat() for c6, d in last.items()},
        sell_variant=sf.sell_variant_for(sid, ""),
        strategy_id=sid,
        strategy_name="",
        strategy_code=code,
        run_tag="tsample_%s_%s" % (date.today().strftime("%Y%m%d"), args.variant),
    )
    out = sf.write_qmt_strategy_file(
        src, also_watch=bool(args.push), sell_variant=sf.sell_variant_for(sid, "")
    )
    print(f"备份：{out}  ({len(src)} 字节)")
    # 自检：源码里 tsample_times 是否真的写进去了
    if '"tsample_times"' in src and "10:30" in src:
        print("自检 OK：tsample_times 已写入 CFG")
    else:
        print("自检 失败：tsample_times 未出现在源码里")
        return 2
    if args.push:
        print(f"已投递探针：{sf.last_watch_path() or '(未知)'}  err={sf.last_watch_write_error()}")
    else:
        print("未投递（加 --push 才触发探针）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
