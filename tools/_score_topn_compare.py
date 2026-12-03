# -*- coding: utf-8 -*-
"""打分 Top1 / Top2 / Top3 / Top4 全面对比（合格线 60，次日 10:30 卖）。

用法：python tools/_score_topn_compare.py
口径：每只固定 10 万，资金加权收益，扣双边费用 0.112%。
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
FEE = 0.00112
PER_STOCK = 100000.0


def fund_ret(df: pd.DataFrame) -> float:
    cost = df["当时最新价"].astype(float)
    vol = df["实际买入股数"].astype(float)
    px = df["px_10:30"].astype(float)
    ok = (px > 0) & (cost > 0) & vol.notna()
    if not ok.any():
        return np.nan
    return float(((px[ok] - cost[ok]) * vol[ok]).sum() / (cost[ok] * vol[ok]).sum()) * 100 - FEE * 100


def day_pnl(df: pd.DataFrame) -> float:
    """当日按每只 10 万的盈亏金额（元）。"""
    cost = df["当时最新价"].astype(float)
    px = df["px_10:30"].astype(float)
    ok = (px > 0) & (cost > 0)
    if not ok.any():
        return 0.0
    return float((((px[ok] / cost[ok]) - 1) * PER_STOCK).sum()) - PER_STOCK * len(df) * FEE


def pick(d: pd.DataFrame, n: int) -> pd.DataFrame:
    return (d[d["总分"] >= 60].sort_values("总分", ascending=False)
            .groupby("选股日", sort=False).head(n))


def main() -> None:
    d = pd.read_csv(ROOT / "data/candidate_pool/scored_rows.csv", encoding="utf-8-sig")
    all_days = sorted(d["选股日"].unique())
    plans = {n: pick(d, n) for n in (1, 2, 3, 4)}

    print("=" * 104)
    print("A) 汇总对比（合格线 60 分，每只 10 万）")
    print("=" * 104)
    hdr = f"{'方案':<8}{'笔数':>5}{'有仓天':>6}{'全期':>9}{'剔最好日':>10}{'剔最差日':>10}{'正收益天':>8}{'最差单日':>10}{'日波动':>8}{'累计盈亏':>10}"
    print(hdr)
    for n, g in plans.items():
        byd = g.groupby("卖出日").apply(lambda x: fund_ret(x), include_groups=False)
        pnl_day = g.groupby("卖出日").apply(lambda x: day_pnl(x), include_groups=False)
        r_all = fund_ret(g)
        r_drop_best = float(byd.drop(byd.idxmax()).mean()) if len(byd) > 1 else np.nan
        r_drop_worst = float(byd.drop(byd.idxmin()).mean()) if len(byd) > 1 else np.nan
        print(f"Top{n:<4}{len(g):>5}{len(byd):>6}{r_all:>+8.3f}%{r_drop_best:>+9.3f}%"
              f"{r_drop_worst:>+9.3f}%{int((byd>0).sum()):>5}/{len(byd):<3}"
              f"{byd.min():>+9.3f}%{byd.std():>+7.3f}%{pnl_day.sum():>+10,.0f}")

    print("\n" + "=" * 104)
    print("B) 每个交易日的当日收益（空仓记 0）")
    print("=" * 104)
    print(f"{'选股日':<12}" + "".join(f"{'Top'+str(n):>13}" for n in (1, 2, 3, 4)))
    for day in all_days:
        cells = []
        for n in (1, 2, 3, 4):
            g = plans[n]
            sub = g[g["选股日"] == day]
            cells.append(f"{fund_ret(sub):>+12.3f}%" if not sub.empty else f"{'空仓':>13}")
        print(f"{day:<12}" + "".join(cells))

    print("\n" + "=" * 104)
    print("C) 每个方案「实际买到几只」分布")
    print("=" * 104)
    for n, g in plans.items():
        cnt = g.groupby("选股日").size()
        dist = cnt.value_counts().sort_index()
        s = "  ".join(f"{k}只×{v}天" for k, v in dist.items())
        print(f"  Top{n}: {s}    合计 {len(g)} 笔 / {len(cnt)} 天")

    print("\n" + "=" * 104)
    print("D) 边际分析：第 n 只票的独立贡献（同一天内只买第 n 名的票）")
    print("=" * 104)
    for n in (1, 2, 3, 4):
        rank_n = (d[d["总分"] >= 60].sort_values("总分", ascending=False)
                  .groupby("选股日", sort=False).nth(n - 1))
        if rank_n is None or len(rank_n) == 0:
            continue
        r = fund_ret(rank_n)
        byd = rank_n.groupby("卖出日").apply(lambda x: fund_ret(x), include_groups=False)
        print(f"  仅第{n}名: {len(rank_n):>2} 笔 / {len(byd):>2} 天  收益 {r:+7.3f}%  "
              f"剔最好日 {(float(byd.drop(byd.idxmax()).mean()) if len(byd)>1 else np.nan):+7.3f}%  "
              f"正收益天 {int((byd>0).sum())}/{len(byd)}  最差 {byd.min():+.2f}%")

    print("\n" + "=" * 104)
    print("E) 入选票的分数区间（看 Top3/Top4 是否在往下捡票）")
    print("=" * 104)
    for n, g in plans.items():
        print(f"  Top{n}: 分数 min={g['总分'].min():.0f} 中位={g['总分'].median():.0f} "
              f"max={g['总分'].max():.0f}  <70分占比={(g['总分']<70).mean()*100:.0f}%")


if __name__ == "__main__":
    main()
