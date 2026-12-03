# -*- coding: utf-8 -*-
"""位置分档位敏感性：同一份样本，换几套「高点回落」分值表，看 Top2(>=60) 变化。

用法：python tools/_score_position_sweep.py
口径：资金加权收益、扣双边 0.112%、次日 10:30 卖。
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
FEE = 0.00112
MIN_SCORE = 60
TOP_N = 2

# (上限, 分数)；None 为兜底
TABLES = {
    "A 现行(2~3→12, 3~5→20)": [(0.5, 40), (1.0, 34), (2.0, 14), (3.0, 12), (5.0, 20), (None, 6)],
    "B 单调降(20/16/12)": [(0.5, 40), (1.0, 34), (2.0, 20), (3.0, 16), (5.0, 12), (None, 6)],
    "C 按实测排序(>5提到12前)": [(0.5, 40), (1.0, 34), (2.0, 18), (3.0, 12), (5.0, 22), (None, 10)],
    "D 3~5与邻档同分(12)": [(0.5, 40), (1.0, 34), (2.0, 14), (3.0, 12), (5.0, 12), (None, 6)],
    "E 只看0.5/1两档，其余同分": [(0.5, 40), (1.0, 34), (None, 10)],
}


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


def pos_score(x: float, table) -> float:
    if np.isnan(x):
        return 0.0
    for upper, sc in table:
        if upper is None or x <= upper:
            return float(sc)
    return 0.0


def score_sector(ind: float, con: float) -> float:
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
    s = 8.0 if row["未涨停"] else 0.0
    return s + (7.0 if row["板20"] else 2.0)


def score_cap(x: float) -> float:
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


def build(d: pd.DataFrame, table) -> pd.DataFrame:
    d = d.copy()
    d["S位置"] = d["高点回落%"].map(lambda x: pos_score(x, table))
    d["S板块"] = [score_sector(i, c) for i, c in zip(d["所属行业最高排名名次"], d["所属概念最高排名名次"])]
    d["S形态"] = d.apply(score_shape, axis=1)
    d["S市值"] = d["流通市值_亿"].map(score_cap)
    d["总分"] = d[["S位置", "S板块", "S形态", "S市值"]].sum(axis=1)
    return d


def pick(d: pd.DataFrame) -> pd.DataFrame:
    return (
        d[d["总分"] >= MIN_SCORE]
        .sort_values(["总分", "股票代码"], ascending=[False, True])
        .groupby("选股日", sort=False)
        .head(TOP_N)
    )


def main() -> None:
    base = load()
    print("样本 %d 笔 / %d 天" % (len(base), base["选股日"].nunique()))
    ref = None
    for name, table in TABLES.items():
        d = build(base, table)
        p = pick(d)
        byd = p.groupby("卖出日").apply(lambda x: fund_ret(x), include_groups=False)
        worst = byd.min()
        best_day = byd.idxmax()
        p2 = p[p["卖出日"] != best_day]
        key = set(zip(p["选股日"], p["股票代码"]))
        if ref is None:
            ref = key
            diff = 0
        else:
            diff = len(key ^ ref) // 2
        print(
            "%-24s Top%d: %3d笔/%2d天 空仓%2d天 ret=%+6.3f%% 剔最好日=%+6.3f%% 最差日=%+6.2f%% 与A不同=%d只"
            % (
                name,
                TOP_N,
                len(p),
                p["选股日"].nunique(),
                base["选股日"].nunique() - p["选股日"].nunique(),
                fund_ret(p),
                fund_ret(p2),
                worst,
                diff,
            )
        )
        # 看 3~5% 档被选中多少
        seg = p[(p["高点回落%"] > 3.0) & (p["高点回落%"] <= 5.0)]
        if len(seg):
            print("      其中 3~5%% 回落入选 %d 笔 ret=%+.3f%%" % (len(seg), fund_ret(seg)))


if __name__ == "__main__":
    main()
