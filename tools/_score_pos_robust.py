# -*- coding: utf-8 -*-
"""位置档位稳健性对比：A(现行非单调) vs B(单调降) vs C(折中)。

对四类分项权重做 2000 次 ±30% 随机扰动，看 Top2(>=60) 的分布：
正收益概率、5% 分位、最差日。用法：python tools/_score_pos_robust.py
"""
from __future__ import annotations

import random
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
FEE = 0.00112
MIN_SCORE = 60.0
TOP_N = 2
N_ITER = 2000

TABLES = {
    "A 现行 40/34/14/12/20/6": [(0.5, 40), (1.0, 34), (2.0, 14), (3.0, 12), (5.0, 20), (None, 6)],
    "B 单调 40/34/20/16/12/6": [(0.5, 40), (1.0, 34), (2.0, 20), (3.0, 16), (5.0, 12), (None, 6)],
    "C 折中 40/34/18/12/22/10": [(0.5, 40), (1.0, 34), (2.0, 18), (3.0, 12), (5.0, 22), (None, 10)],
}


def fund_ret(df: pd.DataFrame) -> float:
    if df.empty:
        return np.nan
    cost = df["当时最新价"].astype(float)
    vol = df["实际买入股数"].astype(float)
    px = df["px_10:30"].astype(float)
    ok = (px > 0) & (cost > 0) & vol.notna()
    if not ok.any():
        return np.nan
    return float(((px[ok] - cost[ok]) * vol[ok]).sum() / (cost[ok] * vol[ok]).sum()) * 100 - FEE * 100


def load() -> pd.DataFrame:
    d = pd.read_csv(ROOT / "data/candidate_pool/buy_shape_rows.csv", encoding="utf-8-sig")
    for c in ("高点回落%", "涨停幅度%", "流通市值_亿", "所属行业最高排名名次",
              "所属概念最高排名名次", "当时最新价", "实际买入股数", "px_10:30"):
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


def sector_score(ind: float, con: float) -> float:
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


def cap_score(x: float) -> float:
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


def prepare(d: pd.DataFrame, table) -> pd.DataFrame:
    d = d.copy()
    d["S位置"] = d["高点回落%"].map(lambda x: pos_score(x, table))
    d["S板块"] = [sector_score(i, c) for i, c in zip(d["所属行业最高排名名次"], d["所属概念最高排名名次"])]
    d["S形态"] = (8.0 * d["未涨停"]) + np.where(d["板20"], 7.0, 2.0)
    d["S市值"] = d["流通市值_亿"].map(cap_score)
    return d


def top2_ret(d: pd.DataFrame, w) -> tuple[float, float, int]:
    total = (
        w[0] * d["S位置"] + w[1] * d["S板块"] + w[2] * d["S形态"] + w[3] * d["S市值"]
    )
    sub = d.assign(_t=total)
    sub = sub[sub["_t"] >= MIN_SCORE]
    if sub.empty:
        return np.nan, np.nan, 0
    pick = (
        sub.sort_values(["_t", "股票代码"], ascending=[False, True])
        .groupby("选股日", sort=False)
        .head(TOP_N)
    )
    byd = pick.groupby("卖出日").apply(fund_ret, include_groups=False)
    return fund_ret(pick), float(byd.min()), int(pick["选股日"].nunique())


def main() -> None:
    base = load()
    rng = random.Random(20261203)
    print("样本 %d 笔 / %d 天 | 扰动 %d 次 ±30%% | Top%d >= %.0f 分"
          % (len(base), base["选股日"].nunique(), N_ITER, TOP_N, MIN_SCORE))
    for name, table in TABLES.items():
        d = prepare(base, table)
        base_ret, base_worst, base_days = top2_ret(d, (1, 1, 1, 1))
        rets, worsts, days = [], [], []
        for _ in range(N_ITER):
            w = tuple(rng.uniform(0.7, 1.3) for _ in range(4))
            r, wd, nd = top2_ret(d, w)
            if r == r:
                rets.append(r)
                worsts.append(wd)
                days.append(nd)
        arr = np.array(rets)
        print(
            "%-26s 基准=%+.3f%% 最差日=%+.2f%% 天数=%d | 扰动均值=%+.3f%% 正收益=%.1f%% P5=%+.3f%% 最差日中位=%+.2f%%"
            % (
                name,
                base_ret,
                base_worst,
                base_days,
                arr.mean(),
                (arr > 0).mean() * 100,
                np.percentile(arr, 5),
                np.median(worsts),
            )
        )


if __name__ == "__main__":
    main()
