# -*- coding: utf-8 -*-
"""打分机制设计第三步：逐日明细 + 稳健性检验（剔除最好日、纯 TopN 对照）。

用法：python tools/_score_design_robust.py
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
FEE = 0.00112


def fund_ret(df: pd.DataFrame, px_col: str = "px_10:30") -> float:
    cost = df["当时最新价"].astype(float)
    vol = df["实际买入股数"].astype(float)
    px = df[px_col].astype(float)
    ok = (px > 0) & (cost > 0) & vol.notna()
    if not ok.any():
        return np.nan
    return float(((px[ok] - cost[ok]) * vol[ok]).sum() / (cost[ok] * vol[ok]).sum()) * 100 - FEE * 100


def by_day_ret(df: pd.DataFrame) -> pd.Series:
    return df.groupby("卖出日").apply(lambda x: fund_ret(x), include_groups=False)


def drop_best(df: pd.DataFrame) -> float:
    if df.empty:
        return np.nan
    r = by_day_ret(df)
    if len(r) <= 1:
        return np.nan
    return float(r.drop(r.idxmax()).mean())


def main() -> None:
    d = pd.read_csv(ROOT / "data/candidate_pool/scored_rows.csv", encoding="utf-8-sig")
    print(f"样本 {len(d)} 笔 / {d['选股日'].nunique()} 天 | 基准 {fund_ret(d):+.3f}%\n")

    print("=" * 100)
    print("A) 逐日：候选只数 / >=60 分只数 / 最高分 / Top2 实际收益")
    print("=" * 100)
    print(f"{'选股日':<12}{'候选':>5}{'>=60':>6}{'最高分':>7}  {'Top2明细（代码 分 收益）':<52}{'日收益':>9}")
    for day, g in d.groupby("选股日"):
        g2 = g.sort_values("总分", ascending=False)
        q = g2[g2["总分"] >= 60].head(2)
        detail = " | ".join(
            f"{r['股票代码']} {r['总分']:.0f}分 {fund_ret(pd.DataFrame([r])):+.2f}%"
            for _, r in q.iterrows()) or "—"
        print(f"{day:<12}{len(g):>5}{(g['总分']>=60).sum():>6}{g['总分'].max():>7.0f}  "
              f"{detail:<52}{(fund_ret(q) if not q.empty else 0.0):>+8.2f}%")

    print("\n" + "=" * 100)
    print("B) 稳健性：>=60 分 + TopN")
    print("=" * 100)
    for n in (1, 2, 3, 5):
        picks = (d[d["总分"] >= 60].sort_values("总分", ascending=False)
                 .groupby("选股日", sort=False).head(n))
        r = by_day_ret(picks)
        print(f"  Top{n}: n={len(picks):>3} 天={len(r):>2} 全期={fund_ret(picks):+7.3f}%  "
              f"剔除最好日={drop_best(picks):+7.3f}%  正收益天={int((r>0).sum())}/{len(r)}  "
              f"日均={r.mean():+6.3f}%")

    print("\n" + "=" * 100)
    print("C) 对照：不设 60 分线，只按分数取 TopN（每天满仓）")
    print("=" * 100)
    for n in (1, 2, 3, 5):
        picks = d.sort_values("总分", ascending=False).groupby("选股日", sort=False).head(n)
        r = by_day_ret(picks)
        print(f"  Top{n}: n={len(picks):>3} 天={len(r):>2} 全期={fund_ret(picks):+7.3f}%  "
              f"剔除最好日={drop_best(picks):+7.3f}%  正收益天={int((r>0).sum())}/{len(r)}")

    print("\n" + "=" * 100)
    print("D) 对照：现行规则（行业<=20 且 概念<=50）")
    print("=" * 100)
    cur = d[(d["所属行业最高排名名次"] <= 20) & (d["所属概念最高排名名次"] <= 50)]
    r = by_day_ret(cur)
    print(f"  n={len(cur)} 天={len(r)} 全期={fund_ret(cur):+.3f}% 剔除最好日={drop_best(cur):+.3f}% "
          f" 正收益天={int((r>0).sum())}/{len(r)}")
    print(f"  若再按分数取 Top2: ", end="")
    p2 = cur.sort_values("总分", ascending=False).groupby("选股日", sort=False).head(2)
    print(f"n={len(p2)} 天={p2['卖出日'].nunique()} 全期={fund_ret(p2):+.3f}% 剔除最好日={drop_best(p2):+.3f}%")

    print("\n" + "=" * 100)
    print("E) 阈值敏感性：合格线在 55~70 之间移动（Top2）")
    print("=" * 100)
    for cut in (55, 58, 60, 62, 65, 70):
        p = (d[d["总分"] >= cut].sort_values("总分", ascending=False)
             .groupby("选股日", sort=False).head(2))
        print(f"  线={cut}: n={len(p):>2} 天={p['卖出日'].nunique():>2} "
              f"全期={fund_ret(p):+7.3f}% 剔最好日={drop_best(p):+7.3f}%")


if __name__ == "__main__":
    main()
