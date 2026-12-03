# -*- coding: utf-8 -*-
"""按卖出日对比：A 次日了结 / B 冲高卖出1日 / 固定时点无条件清仓。

为什么不按选股日：同票跨日加仓时买入被拆成多行、卖出只归一天，按选股日聚合
会出现每天 +20% 的假象。按卖出日聚合时三套方案每笔都落在同一 T+1，口径严格可比。

注意：这里只统计「有 T+1 时点采样」的 284 笔（324 笔中 40 笔在回测里 T+1 未被
处理，取不到采样）。因此 A/B 的数值是「284 笔子集」口径，与全量 324 笔的
-0.332% / -0.812% 不同，只用于三方案横向比较。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from _analyze_tsample_gate import attach_t1, load_buy, load_tsample  # noqa: E402

FEE = 0.00112
SELL_DIR = ROOT / "history_data" / "马总盘中策略" / "12月1日"
CLOCKS = ("09:50", "10:00", "10:30", "14:56")


def sell_by_day(name: str, keys: pd.DataFrame) -> pd.Series:
    d = pd.read_csv(SELL_DIR / name)
    d = d[d["方向"] == "卖出"].copy()
    d["代码"] = d["代码"].astype(str).str.zfill(6)
    d["日期"] = pd.to_datetime(d["日期"]).dt.strftime("%Y-%m-%d")
    d = d.merge(keys, on=["代码", "日期"], how="inner")
    return d.groupby("日期")["金额"].sum()


def main() -> int:
    buy = load_buy(SELL_DIR / "回测成交明细_全.csv")
    samp = load_tsample(ROOT / "data" / "tsample" / "tsample_20261202.csv")
    df = attach_t1(buy, samp)
    df = df[df["_has_t1"]].copy()
    cost = df["成本"].astype(float)
    vol = df["数量"].astype(float)
    df["买"] = cost * vol
    df["日期"] = pd.to_datetime(df["日期"]).dt.strftime("%Y-%m-%d")
    for hm in CLOCKS:
        df["卖_" + hm] = df["价_" + hm].astype(float) * vol

    g = df.groupby("日期")[["买"] + ["卖_" + h for h in CLOCKS]].sum()
    keys = df[["代码", "日期"]].drop_duplicates()
    sa = sell_by_day("回测成交明细_全_次日了结.csv", keys).reindex(g.index)
    sb = sell_by_day("回测成交明细_全_冲高卖出1日.csv", keys).reindex(g.index)

    r = pd.DataFrame(index=g.index)
    r["买入万"] = (g["买"] / 1e4).round(0)
    r["A"] = (sa - g["买"]) / g["买"] * 100
    r["B"] = (sb - g["买"]) / g["买"] * 100
    for hm in CLOCKS:
        r[hm] = (g["卖_" + hm] - g["买"]) / g["买"] * 100 - FEE * 100
    print(r.round(2).to_string())

    n = len(r)
    print("\n卖出日 %d 个（284 笔子集）" % n)
    for hm in CLOCKS:
        print("  %s 全卖 优于A %2d/%d 天，优于B %2d/%d 天" % (
            hm, int((r[hm] > r["A"]).sum()), n, int((r[hm] > r["B"]).sum()), n))

    print("\n全期资金回报 / 剔除最好一天后：")
    print("  %-6s %+8s %+10s" % ("", "全期", "剔最好日"))
    for c in ("A", "B") + CLOCKS:
        pnl = (r[c] / 100 * g["买"]) if c in ("A", "B") else (g["卖_" + c] - g["买"] - FEE * g["买"])
        i = pnl.idxmax()
        tot = pnl.sum() / g["买"].sum() * 100
        rest = pnl.drop(i).sum() / g["买"].drop(i).sum() * 100
        print("  %-6s %+7.3f%% %+9.3f%%   (最大日 %s %+.0f 元)" % (c, tot, rest, i, float(pnl.loc[i])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
