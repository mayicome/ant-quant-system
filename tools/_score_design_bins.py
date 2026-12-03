# -*- coding: utf-8 -*-
"""打分机制设计第一步：逐因子分箱，看单调性与可给分空间。

用法：python tools/_score_design_bins.py
口径：资金加权收益，扣双边费用 0.112%，卖出价用次日 10:30。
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
    num = ("高点回落%", "距涨停%", "涨停幅度%", "流通市值_亿", "所属行业最高排名名次",
           "所属概念最高排名名次", "硬_当时涨跌幅%", "前十个交易日最高涨幅", "硬_主力净流入_万元")
    for c in num:
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d["未涨停"] = d["软_当天未涨停_满足"].fillna("").astype(str).str.strip() == "是"
    d["板20"] = d["涨停幅度%"] > 15
    return d


def bin_report(d: pd.DataFrame, col: str, edges: list, label: str, right: bool = False) -> None:
    s = d[col]
    if s.dtype == bool:
        groups = [(f"{col}=True", d[d[col]]), (f"{col}=False", d[~d[col]])]
    else:
        cut = pd.cut(s, bins=edges, right=right)
        groups = []
        for iv in cut.cat.categories:
            sub = d[(cut == iv) | (cut.isna() & False)]
            if col in ("所属概念最高排名名次", "所属行业最高排名名次"):
                base = d[col].isna() if False else None
            if sub.empty:
                continue
            groups.append((f"{iv.left:.2f}~{iv.right:.2f}", sub))
        # 缺失单独一组
        miss = d[s.isna()]
        if not miss.empty:
            groups.append(("缺失", miss))
    print(f"\n--- {label} ({col}) ---")
    base = fund_ret(d)
    for name, sub in groups:
        r = fund_ret(sub)
        nd = sub["卖出日"].nunique()
        delta = r - base
        print(f"  {name:>20}  n={len(sub):>3} 天={nd:>2}  ret={r:+7.3f}%  vs基准={delta:+7.3f}pct")


def main() -> None:
    d = load()
    print(f"样本 {len(d)} 笔 / {d['选股日'].nunique()} 选股日 | 基准(全部买,次日10:30卖) = {fund_ret(d):+.3f}%")

    bin_report(d, "高点回落%", [-0.01, 0.3, 0.5, 1, 1.5, 2, 3, 5, 100], "距当日最高回落幅度")
    bin_report(d, "所属行业最高排名名次", [0, 5, 10, 15, 20, 32, 50, 100, 9999], "所属行业最高名次")
    bin_report(d, "所属概念最高排名名次", [0, 8, 15, 30, 50, 100, 9999], "所属概念最高名次")
    bin_report(d, "未涨停", [], "当天未涨停")
    bin_report(d, "板20", [], "20%涨跌幅板")
    bin_report(d, "流通市值_亿", [0, 30, 50, 100, 200, 500, 99999], "流通市值")
    bin_report(d, "距涨停%", [0, 1, 2, 3, 5, 8, 100], "距涨停空间")
    bin_report(d, "硬_当时涨跌幅%", [0, 3, 5, 7, 9, 11, 15, 25], "14:40 当时涨幅")
    bin_report(d, "前十个交易日最高涨幅", [-99, 5, 10, 15, 25, 50], "前10日最高涨幅")
    bin_report(d, "硬_主力净流入_万元", [-1e9, 3500, 8000, 15000, 30000, 50000, 1e9], "主力净流入(万)")


if __name__ == "__main__":
    main()
