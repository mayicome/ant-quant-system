# -*- coding: utf-8 -*-
"""打分机制设计第二步：构造 100 分模型，检验分数段单调性与 Top-N 表现。

用法：python tools/_score_design_model.py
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


def load() -> pd.DataFrame:
    d = pd.read_csv(ROOT / "data/candidate_pool/buy_shape_rows.csv", encoding="utf-8-sig")
    num = ("高点回落%", "涨停幅度%", "流通市值_亿", "所属行业最高排名名次",
           "所属概念最高排名名次", "硬_当时涨跌幅%", "前十个交易日最高涨幅")
    for c in num:
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d["未涨停"] = d["软_当天未涨停_满足"].fillna("").astype(str).str.strip() == "是"
    d["板20"] = d["涨停幅度%"] > 15
    return d


def score_position(x: float) -> float:
    """位置分 40：14:40 距当日最高。 """
    if np.isnan(x):
        return 0.0
    if x <= 0.5:
        return 40.0
    if x <= 1.0:
        return 34.0
    if x <= 2.0:
        return 14.0
    if x <= 3.0:
        return 12.0
    if x <= 5.0:
        return 20.0
    return 6.0


def score_sector(ind: float, con: float) -> float:
    """板块分 30：行业名次为主，概念只做小幅加分与极差剔除。"""
    if np.isnan(ind):
        base = 0.0
    elif ind <= 5:
        base = 30.0
    elif ind <= 10:
        base = 24.0
    elif ind <= 15:
        base = 19.0
    elif ind <= 20:
        base = 15.0
    elif ind <= 32:
        base = 8.0
    elif ind <= 50:
        base = 3.0
    else:
        base = 0.0
    bonus = 0.0
    if not np.isnan(con):
        if con <= 30:
            bonus = 5.0
        elif con <= 50:
            bonus = 2.0
    return min(base + bonus, 30.0)


def score_shape(row) -> float:
    """形态分 15：未涨停 8，20% 板 7。"""
    s = 0.0
    if row["未涨停"]:
        s += 8.0
    s += 7.0 if row["板20"] else 2.0
    return s


def score_cap(x: float) -> float:
    """市值分 15：30~50 亿是明确坑。"""
    if np.isnan(x):
        return 6.0
    if x < 30:
        return 8.0
    if x < 50:
        return 0.0
    if x < 100:
        return 6.0
    if x < 200:
        return 9.0
    if x < 500:
        return 15.0
    return 11.0


def build(d: pd.DataFrame) -> pd.DataFrame:
    d = d.copy()
    d["S位置"] = d["高点回落%"].map(score_position)
    d["S板块"] = [score_sector(i, c) for i, c in zip(d["所属行业最高排名名次"], d["所属概念最高排名名次"])]
    d["S形态"] = d.apply(score_shape, axis=1)
    d["S市值"] = d["流通市值_亿"].map(score_cap)
    d["总分"] = d[["S位置", "S板块", "S形态", "S市值"]].sum(axis=1)
    return d


def main() -> None:
    d = build(load())
    print(f"样本 {len(d)} 笔 / {d['选股日'].nunique()} 天 | 基准 = {fund_ret(d):+.3f}%")
    print(f"总分分布: min={d['总分'].min():.0f} max={d['总分'].max():.0f} "
          f"median={d['总分'].median():.0f} mean={d['总分'].mean():.1f}")
    for cut in (50, 55, 60, 65, 70):
        n = (d["总分"] >= cut).sum()
        print(f"  >= {cut} 分: {n:>3} 笔 ({n/len(d)*100:>4.1f}%)  收益={fund_ret(d[d['总分']>=cut]):+.3f}%")

    print("\n" + "=" * 88)
    print("A) 分数段收益（按 10 分一档）")
    print("=" * 88)
    edges = [0, 30, 40, 50, 55, 60, 65, 70, 80, 101]
    for lo, hi in zip(edges[:-1], edges[1:]):
        sub = d[(d["总分"] >= lo) & (d["总分"] < hi)]
        if sub.empty:
            continue
        print(f"  [{lo:>3},{hi:>3})  n={len(sub):>3} 天={sub['卖出日'].nunique():>2}  "
              f"ret={fund_ret(sub):+7.3f}%")

    print("\n" + "=" * 88)
    print("B) 每天取分数最高的 N 只（只买 >=60 分的）")
    print("=" * 88)
    for n_per_day in (1, 2, 3, 5, 10):
        picks = (d[d["总分"] >= 60]
                 .sort_values("总分", ascending=False)
                 .groupby("选股日", sort=False).head(n_per_day))
        empty_days = d["选股日"].nunique() - picks["选股日"].nunique()
        byd = picks.groupby("卖出日").apply(lambda x: fund_ret(x), include_groups=False)
        print(f"  Top{n_per_day:>2}: 买入 {len(picks):>3} 笔 / {picks['选股日'].nunique()} 天 "
              f"(空仓 {empty_days} 天)  ret={fund_ret(picks):+7.3f}%  "
              f"正收益天数={int((byd>0).sum())}/{len(byd)}")

    print("\n" + "=" * 88)
    print("C) 分项得分的独立贡献（各自单独看）")
    print("=" * 88)
    for col, hi in (("S位置", 40), ("S板块", 30), ("S形态", 15), ("S市值", 15)):
        top = d[d[col] >= hi * 0.8]
        bot = d[d[col] <= hi * 0.4]
        print(f"  {col}: 高分档(>={hi*0.8:.0f}) n={len(top):>3} ret={fund_ret(top):+7.3f}% | "
              f"低分档(<={hi*0.4:.0f}) n={len(bot):>3} ret={fund_ret(bot):+7.3f}%")
    d.to_csv(ROOT / "data/candidate_pool/scored_rows.csv", index=False, encoding="utf-8-sig")
    print("\n已写出 data/candidate_pool/scored_rows.csv")


if __name__ == "__main__":
    main()
