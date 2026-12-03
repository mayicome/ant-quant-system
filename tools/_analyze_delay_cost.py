# -*- coding: utf-8 -*-
"""量化「14:40 选完到实际买入」这段延迟的成本。

对候选池每只票，用当天 3 秒级 tick 取不同时点的可实现买入价（卖一），
再看：
  1) 价格漂移（晚买是变贵还是变便宜）
  2) 是否在延迟期间封涨停（直接买不到）
  3) 对「距当日最高回落%」这个核心信号的破坏程度
  4) 若次日 10:30 卖出，最终收益差多少
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils.stock_code import to_full_code  # noqa: E402

TICK_DIR = ROOT / "data" / "ticks"
CLOCKS = ["14:40", "14:45", "14:50", "14:55", "15:00"]


def _hms(clock: str) -> int:
    h, m = clock.split(":")
    return int(h) * 3600 + int(m) * 60


def _load_tick(day: str, code6: str):
    p = TICK_DIR / day.replace("-", "") / ("%s.parquet" % code6)
    if not p.exists():
        return None
    try:
        d = pd.read_parquet(p, columns=["time_ts", "lastPrice", "high", "ask1", "bid1", "lastClose"])
    except Exception:
        return None
    if d is None or d.empty:
        return None
    ts = pd.to_datetime(d["time_ts"], unit="ms", utc=True).dt.tz_convert("Asia/Shanghai")
    d = d.copy()
    d["hhmmss"] = ts.dt.hour * 3600 + ts.dt.minute * 60 + ts.dt.second
    d["date"] = ts.dt.strftime("%Y-%m-%d")
    return d


def _price_at(d: pd.DataFrame, clock: str):
    """返回 (lastPrice, ask1, high_sofar)。取该时点及之前最后一笔。"""
    sec = _hms(clock)
    sub = d[d["hhmmss"] <= sec]
    if sub.empty:
        return None
    last = sub.iloc[-1]
    hi = sub["high"].max()
    ask1 = float(last.get("ask1") or 0) or float(last["lastPrice"])
    return float(last["lastPrice"]), ask1, float(hi)


def main() -> None:
    pool = pd.read_csv(ROOT / "data" / "candidate_pool" / "pool.csv", encoding="utf-8-sig")
    pool["选股日"] = pool["选股日"].astype(str)
    pool["code6"] = pool["股票代码"].astype(str).str.zfill(6)

    # 交易日序列（用于取次日）
    days = sorted(pool["选股日"].unique())
    next_day = {d: days[i + 1] for i, d in enumerate(days[:-1])}

    rows = []
    miss_tick = 0
    for _, r in pool.iterrows():
        day = r["选股日"]
        code = r["code6"]
        d = _load_tick(day, code)
        if d is None:
            miss_tick += 1
            continue
        rec = {"选股日": day, "code": code, "name": r["股票名称"]}
        ok = True
        for c in CLOCKS:
            got = _price_at(d, c)
            if got is None:
                ok = False
                break
            rec["px_%s" % c] = got[0]
            rec["ask_%s" % c] = got[1]
            rec["hi_%s" % c] = got[2]
        if not ok:
            continue
        # 涨停判定：用池里记录的涨停幅度
        try:
            lim_pct = float(r.get("涨停幅度%") or 10.0)
        except Exception:
            lim_pct = 10.0
        base = float(d.iloc[0]["lastClose"] or 0)
        if base > 0:
            rec["涨停价"] = round(base * (1 + lim_pct / 100.0), 2)
        # 次日 10:30 卖出价
        nd = next_day.get(day)
        sell_ok = False
        if nd:
            d2 = _load_tick(nd, code)
            if d2 is not None:
                got2 = _price_at(d2, "10:30")
                if got2:
                    rec["sell_1030"] = got2[0]
                    sell_ok = True
        rec["_sell_ok"] = sell_ok
        rows.append(rec)

    df = pd.DataFrame(rows)
    print("=" * 72)
    print("候选总数 %d，缺 tick %d，可用 %d" % (len(pool), miss_tick, len(df)))
    print("其中有次日10:30价的 %d" % int(df["_sell_ok"].sum()))
    print("=" * 72)

    # ---------- 1. 价格漂移 ----------
    print("\n【1】以 14:40 为基准，晚买的价格变化（用卖一价，即实际能买到的价）")
    base = df["ask_14:40"]
    hdr = "%-8s %8s %8s %8s %8s %10s" % ("时点", "均涨%", "中位%", "变贵占比", "变便宜占比", "样本")
    print(hdr)
    print("-" * 60)
    for c in CLOCKS[1:]:
        diff = (df["ask_%s" % c] / base - 1) * 100
        print(
            "%-8s %+8.3f %+8.3f %7.1f%% %8.1f%% %10d"
            % (
                c,
                diff.mean(),
                diff.median(),
                (diff > 0).mean() * 100,
                (diff < 0).mean() * 100,
                diff.notna().sum(),
            )
        )

    # ---------- 2. 延迟期间封涨停 ----------
    print("\n【2】延迟期间封涨停（14:40 未封 → 后一时点已封），这类票实际买不到或在涨停价成交")
    for c in CLOCKS[1:]:
        if "涨停价" not in df.columns:
            break
        a0 = df["px_14:40"] >= df["涨停价"] - 0.001
        a1 = df["px_%s" % c] >= df["涨停价"] - 0.001
        newly = ((~a0) & a1).sum()
        print(
            "  14:40 → %s：新增封板 %3d 只 / %d（%.1f%%，14:40 已封 %d 只）"
            % (c, newly, len(df), newly / max(1, len(df)) * 100, a0.sum())
        )

    # ---------- 3. 对「距最高回落」信号的破坏 ----------
    print("\n【3】「距当时最高回落%」随延迟的变化（指标越小越贴高点）")
    print("%-8s %10s %10s %12s" % ("时点", "均值%", "≤1%占比", "≤1%只数"))
    print("-" * 44)
    for c in CLOCKS:
        drop = (df["hi_%s" % c] - df["px_%s" % c]) / df["hi_%s" % c] * 100
        print(
            "%-8s %10.3f %9.1f%% %12d"
            % (c, drop.mean(), (drop <= 1).mean() * 100, (drop <= 1).sum())
        )

    # ---------- 4. 最终收益差（次日10:30卖） ----------
    sd = df[df["_sell_ok"]].copy()
    print("\n【4】若次日 10:30 卖出，不同买入时点的收益（扣双边费用 0.112%%），样本 %d" % len(sd))
    print("%-8s %10s %10s %10s" % ("买入时点", "均收益%", "中位%", "胜率"))
    print("-" * 42)
    for c in CLOCKS:
        if c == "15:00":
            continue
        cost = sd["ask_%s" % c]
        ret = (sd["sell_1030"] / cost - 1) * 100 - 0.112
        print(
            "%-8s %+10.3f %+10.3f %9.1f%%"
            % (c, ret.mean(), ret.median(), (ret > 0).mean() * 100)
        )

    # ---------- 5. 与 14:40 的配对差 ----------
    print("\n【5】与 14:40 买入的配对收益差（同一只票，正=晚买更赚）")
    r0 = (sd["sell_1030"] / sd["ask_14:40"] - 1) * 100 - 0.112
    for c in CLOCKS[1:-1]:
        rc = (sd["sell_1030"] / sd["ask_%s" % c] - 1) * 100 - 0.112
        d = rc - r0
        print(
            "  %s vs 14:40：均差 %+.3f pct，中位 %+.3f，晚买更差占比 %.1f%%"
            % (c, d.mean(), d.median(), (d < 0).mean() * 100)
        )

    out = ROOT / "data" / "_delay_cost_rows.csv"
    df.to_csv(out, index=False, encoding="utf-8-sig")
    print("\n明细已存 %s" % out)


if __name__ == "__main__":
    main()
