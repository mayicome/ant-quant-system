# -*- coding: utf-8 -*-
"""打分机制设计第四步：权重扰动稳健性 + 最差日归因。

用法：python tools/_score_design_stress.py
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
FEE = 0.00112
RNG = np.random.default_rng(20261203)

sys_path = __import__("sys")
sys_path.path.insert(0, str(ROOT))
from tools._score_design_model import build, load  # noqa: E402


def fund_ret(df: pd.DataFrame, px_col: str = "px_10:30") -> float:
    cost = df["当时最新价"].astype(float)
    vol = df["实际买入股数"].astype(float)
    px = df[px_col].astype(float)
    ok = (px > 0) & (cost > 0) & vol.notna()
    if not ok.any():
        return np.nan
    return float(((px[ok] - cost[ok]) * vol[ok]).sum() / (cost[ok] * vol[ok]).sum()) * 100 - FEE * 100


def pick_top(d: pd.DataFrame, score_col: str, n: int, cut: float) -> pd.DataFrame:
    return (d[d[score_col] >= cut].sort_values(score_col, ascending=False)
            .groupby("选股日", sort=False).head(n))


def main() -> None:
    base = build(load())

    print("=" * 96)
    print("A) 最差日 2026-10-28 归因：12 只 >=60 分的票全部表现")
    print("=" * 96)
    g = base[base["选股日"] == "2026-10-28"].sort_values("总分", ascending=False)
    for _, r in g.iterrows():
        print(f"  {int(r['股票代码']):>6} {str(r['股票名称'])[:6]:<7} {r['总分']:>4.0f}分 "
              f"位置={r['S位置']:>3.0f} 板块={r['S板块']:>3.0f} 形态={r['S形态']:>3.0f} 市值={r['S市值']:>3.0f} "
              f"行业={r['所属行业最高排名名次']:>4.0f} 概念={r['所属概念最高排名名次']:>4.0f} "
              f"回落={r['高点回落%']:>4.2f}% 20%板={r['板20']} 收益={fund_ret(pd.DataFrame([r])):+6.2f}%")
    hi = g[g["总分"] >= 60]
    print(f"  >=60 分 {len(hi)} 只，加权收益 {fund_ret(hi):+.3f}%")

    print("\n" + "=" * 96)
    print("B) 权重扰动 ±30%（四个分项独立随机缩放），Top2 + 60 线，2000 次")
    print("=" * 96)
    cols = ["S位置", "S板块", "S形态", "S市值"]
    res = []
    for _ in range(2000):
        w = RNG.uniform(0.7, 1.3, 4)
        d = base.copy()
        d["总分_扰动"] = sum(d[c] * wi for c, wi in zip(cols, w))
        p = pick_top(d, "总分_扰动", 2, 60)
        if len(p) < 5:
            continue
        res.append(fund_ret(p))
    res = np.array(res)
    print(f"  有效样本 {len(res)} 次")
    print(f"  中位数 {np.median(res):+.3f}%  均值 {res.mean():+.3f}%  "
          f"5%分位 {np.percentile(res,5):+.3f}%  95%分位 {np.percentile(res,95):+.3f}%")
    print(f"  正收益占比 {np.mean(res>0)*100:.1f}%  跑赢现行规则(+1.708%)的占比 {np.mean(res>1.708)*100:.1f}%")

    print("\n" + "=" * 96)
    print("C) 各分项权重单独归零（看哪个维度是必需的）")
    print("=" * 96)
    for drop in cols:
        d = base.copy()
        d["总分_x"] = d[[c for c in cols if c != drop]].sum(axis=1) * (100 / (100 - {"S位置": 40, "S板块": 30, "S形态": 15, "S市值": 15}[drop]))
        p = pick_top(d, "总分_x", 2, 60)
        print(f"  去掉 {drop}: n={len(p):>2} 天={p['卖出日'].nunique():>2} ret={fund_ret(p):+7.3f}%")

    print("\n" + "=" * 96)
    print("D) 只买 1 只时的稳定性（单票风险最大）")
    print("=" * 96)
    p1 = pick_top(base, "总分", 1, 60)
    r = p1.groupby("卖出日").apply(lambda x: fund_ret(x), include_groups=False)
    print(f"  Top1: {len(p1)} 笔 最差 {r.min():+.2f}% 最好 {r.max():+.2f}% "
          f"胜率 {int((r>0).sum())}/{len(r)}")
    print("  明细: " + "  ".join(f"{k[5:]}:{v:+.1f}%" for k, v in r.items()))


if __name__ == "__main__":
    main()
