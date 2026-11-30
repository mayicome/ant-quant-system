# -*- coding: utf-8 -*-
"""
批量生成 QMT 卖出细回测脚本（直接调用 GUI 背后的 mz1_qmt_sell_fine 函数）。

用途：同一份买入成交明细 CSV，生成 多组卖出策略 × 止损值 的 QMT 探针脚本。
生成的每组脚本写到独立文件；你在 QMT 里按顺序加载运行；跑完用 --collect 回灌日志成对比表。

与 GUI 「从买入CSV接续 → 生成卖出QMT细回测」走完全相同的函数，口径一致：
  - buy_chain_from_csv.load_buy_fills_from_trades_csv / build_continuous_chain_segment_from_buy_fills
  - mz1_qmt_sell_fine.build_qmt_strategy_source / write_qmt_strategy_file
  - 止损值：替换 strategy_code 里的 STOP_LOSS_FROM_BUY_PCT 常量（GUI 也是从代码解析注入 CFG）

用法：
  # 1) 生成 6 个脚本
  python tools/batch_sell_qmt_gen.py gen \
      --buy-csv "history_data/增强选股回测/11月27日回测/回测成交明细_1008-1125买入.csv" \
      --out-dir "history_data/增强选股回测/11月27日回测/卖出横评" \
      --hold 2 --stop 0 3 5

  # 2) QMT 里依次运行每组脚本（把对应 .py 内容设为 current.py 或模型策略）

  # 3) 回灌日志 → 每组卖出明细 CSV
  python tools/batch_sell_qmt_gen.py collect \
      --out-dir "history_data/增强选股回测/11月27日回测/卖出横评" \
      --log "D:/国金证券QMT交易端2/userdata/log/XtClient_FormulaOutput_YYYYMMDD.log"
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

STRATEGIES = {
    "not": ("strategy_5a1fa73f", "无T点"),
    "t": ("strategy_fd561fb3", "有T点"),
}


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


def load_strategy(sid: str) -> Tuple[str, dict]:
    p = ROOT / "strategy_generator_app" / "config" / "strategies" / f"{sid}.json"
    d = json.load(open(p, encoding="utf-8"))
    return d["strategy_code"], dict(d.get("strategy_params") or {})


def apply_stop_loss(code: str, stop: float) -> str:
    new = re.sub(
        r"^STOP_LOSS_FROM_BUY_PCT\s*=\s*[0-9.]+",
        f"STOP_LOSS_FROM_BUY_PCT = {stop}",
        code,
        flags=re.M,
    )
    if new == code:
        raise ValueError("未找到 STOP_LOSS_FROM_BUY_PCT")
    return new


def cmd_gen(args) -> int:
    from strategy_generator_app.backtest import mz1_qmt_sell_fine as sf
    from strategy_generator_app.backtest.buy_chain_from_csv import (
        load_buy_fills_from_trades_csv,
        build_continuous_chain_segment_from_buy_fills,
    )

    fills, note = load_buy_fills_from_trades_csv(args.buy_csv)
    seg = build_continuous_chain_segment_from_buy_fills(
        fills, source_path=args.buy_csv, source_label=Path(args.buy_csv).name
    )
    first: Dict[str, date] = {}
    last: Dict[str, date] = {}
    for f in fills:
        c6 = f["code"]
        bd = _parse_ymd(f["date"])
        if not c6 or bd is None:
            continue
        if c6 not in first or bd < first[c6]:
            first[c6] = bd
        if c6 not in last or bd > last[c6]:
            last[c6] = bd
    codes = sorted(first)
    start_d = _parse_ymd(args.start) or min(first.values())
    end_d = _parse_ymd(args.end) or _nth_td(_next_td(max(last.values())), args.hold)

    # 复刻 GUI _prepare_chained_injection：窗口起点=最早买入日 → 全部买入并入 initial_positions
    init_pos: Dict[str, Dict[str, Any]] = {}
    cost_amt: Dict[str, float] = {}
    cost_vol: Dict[str, int] = {}
    for f in fills:
        c6 = f["code"]
        v = int(f.get("volume") or 0)
        a = float(f.get("amount") or 0)
        if not c6 or v <= 0:
            continue
        cost_vol[c6] = cost_vol.get(c6, 0) + v
        cost_amt[c6] = cost_amt.get(c6, 0.0) + a
    for c6, v in cost_vol.items():
        row: Dict[str, Any] = {"volume": v, "cost": round(cost_amt[c6] / v, 4)}
        if c6 in first:
            row["entry_date"] = first[c6].isoformat()
        if c6 in last:
            row["last_buy_date"] = last[c6].isoformat()
        init_pos[c6] = row

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"{note}；{len(codes)} 只；窗 {start_d} ~ {end_d}；持有 {args.hold} 日")

    manifest = []
    for key, (sid, label) in STRATEGIES.items():
        for stop in args.stop:
            code, params = load_strategy(sid)
            code = apply_stop_loss(code, stop)
            params["stop_loss_from_buy_percent"] = float(stop)
            params["positions_cost"] = {c6: row["cost"] for c6, row in init_pos.items()}
            params["selection_date_by_code"] = {c6: d.isoformat() for c6, d in first.items()}
            run_tag = f"sellqmt_{key}_stop{stop:g}_{date.today().strftime('%Y%m%d%H%M')}"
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
                run_tag=run_tag,
            )
            path = out_dir / f"QMT脚本_{label}_止损{stop:g}.py"
            sf.atomic_write_text(path, src, encoding="utf-8")
            manifest.append({
                "key": key, "sid": sid, "stop": stop, "run_tag": run_tag,
                "script": str(path), "label": label,
            })
            print(f"  生成 {path.name}  ({len(src)} 字节)")
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"完成：{len(manifest)} 个脚本；manifest 在 {out_dir / 'manifest.json'}")
    return 0


def cmd_collect(args) -> int:
    from strategy_generator_app.backtest import mz1_qmt_sell_fine as sf

    out_dir = Path(args.out_dir)
    manifest = json.load(open(out_dir / "manifest.json", encoding="utf-8"))
    parsed = sf.parse_formula_output_file(Path(args.log))
    trades = parsed.get("trades") or []
    print(f"日志解析出 {len(trades)} 笔成交；按 run_tag 分组回灌")
    by_tag: Dict[str, List[dict]] = {}
    for t in trades:
        tag = str(t.get("run_tag") or "")
        by_tag.setdefault(tag, []).append(t)
    for item in manifest:
        tag = item["run_tag"]
        rows = by_tag.get(tag, [])
        name = f"卖出明细_{item['label']}_止损{item['stop']:g}.csv"
        path = out_dir / name
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            if rows:
                w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                w.writeheader()
                for r in rows:
                    w.writerow(r)
        print(f"  {name}: {len(rows)} 笔" + ("  ⚠日志中未找到该 run_tag" if not rows else ""))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gen")
    g.add_argument("--buy-csv", required=True)
    g.add_argument("--out-dir", required=True)
    g.add_argument("--hold", type=int, default=2)
    g.add_argument("--stop", type=float, nargs="+", default=[0, 3, 5])
    g.add_argument("--start", default="")
    g.add_argument("--end", default="")
    g.add_argument("--clear-time", default="14:56:00")
    g.set_defaults(func=cmd_gen)
    c = sub.add_parser("collect")
    c.add_argument("--out-dir", required=True)
    c.add_argument("--log", required=True)
    c.set_defaults(func=cmd_collect)
    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
