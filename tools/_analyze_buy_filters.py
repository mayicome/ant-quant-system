# -*- coding: utf-8 -*-
"""买入端条件筛选的稳健性检验。

在 _analyze_buy_features 的单变量结果上，做三件事：
  1) 加「涨幅占涨停幅度比例」归一化（主板 10% / 创业科创 20% / 北交所 30%）
  2) 多条件组合，看叠加后还剩多少笔、收益改善多少
  3) 分卖出日逐日对比 + 剔除最好一天，判断是否单日撑起来的

用法：python tools/_analyze_buy_filters.py
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
FEE = 0.00112


def limit_ratio(code: str) -> float:
    c = str(code).zfill(6)
    if c.startswith(("920", "8", "4")):
        return 0.30
    if c.startswith(("300", "301", "688", "689")):
        return 0.20
    return 0.10


def fund_ret(df: pd.DataFrame, px_col: str) -> float:
    cost = df["当时最新价"].astype(float)
    if "实际买入股数" in df.columns and df["实际买入股数"].notna().any():
        vol = df["实际买入股数"].astype(float)
    elif "数量" in df.columns:
        vol = df["数量"].astype(float)
    else:
        vol = df["实际买入金额"].astype(float) / cost
    amt = cost * vol
    px = df[px_col].astype(float)
    ok = (px > 0) & (cost > 0) & vol.notna()
    if not ok.any():
        return np.nan
    return float(((px[ok] - cost[ok]) * vol[ok]).sum() / amt[ok].sum()) * 100 - FEE * 100


def load() -> pd.DataFrame:
    p = pd.read_csv(ROOT / "data/candidate_pool/buy_feature_rows.csv", encoding="utf-8-sig")
    p["代码"] = p["代码"].astype(str).str.zfill(6)
    p["涨跌停幅度"] = p["代码"].map(limit_ratio)
    p["涨停占比"] = p["硬_当时涨跌幅%"] / (p["涨跌停幅度"] * 100)
    for c in ("硬_当时涨跌幅%", "硬_主力净流入_万元", "流通市值_亿", "前十个交易日最高涨幅"):
        p[c] = pd.to_numeric(p[c], errors="coerce")
    p["未涨停"] = p["软_当天未涨停_满足"].fillna("").astype(str).str.strip() == "是"
    p["板块满足"] = p["软_板块排名_满足"].fillna("").astype(str).str.strip() == "是"
    p["均线满足"] = p["软_价>MA5且MA20_满足"].fillna("").astype(str).str.strip() == "是"
    p["前10日满足"] = p["软_前10日无大涨_满足"].fillna("").astype(str).str.strip() == "是"
    p["流入满足"] = p["软_主力净流入_满足"].fillna("").astype(str).str.strip() == "是"
    return p


def summary(df: pd.DataFrame, name: str, clocks=("09:50", "10:00", "10:30", "14:56")) -> dict:
    row = {"方案": name, "笔数": len(df), "占比%": np.nan}
    for k in clocks:
        row["卖" + k] = round(fund_ret(df, "px_" + k), 3)
    return row


def by_day(df: pd.DataFrame, px: str) -> pd.DataFrame:
    g = df.groupby("卖出日").apply(
        lambda x: pd.Series({
            "笔数": len(x),
            "买入金额": x["实际买入金额"].astype(float).sum(),
            "收益%": fund_ret(x, px),
        }), include_groups=False)
    return g


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--px", default="px_10:30")
    args = ap.parse_args()
    px = args.px

    df = load()
    print("样本 %d 笔 / %d 个卖出日 | 默认卖点 %s\n" % (len(df), df["卖出日"].nunique(), px))

    print("=" * 84)
    print("A) 涨幅占涨停幅度（归一化追高程度）")
    print("=" * 84)
    bins = [(0, .6), (.6, .7), (.7, .8), (.8, .9), (.9, .95), (.95, 1.001), (1.001, 9)]
    names = ["<60%", "60~70%", "70~80%", "80~90%", "90~95%", "95~100%", "=涨停"]
    rows = []
    for (lo, hi), nm in zip(bins, names):
        m = df[(df["涨停占比"] >= lo) & (df["涨停占比"] < hi)]
        if len(m) == 0:
            continue
        r = summary(m, nm)
        r["次日均涨幅%"] = round(((m["px_10:30"].astype(float) / m["pre"].astype(float)) - 1).mean() * 100, 2)
        rows.append(r)
    print(pd.DataFrame(rows).to_string(index=False))

    print("\n" + "=" * 84)
    print("B) 单条件筛选（卖点 %s）" % px)
    print("=" * 84)
    cands = [
        ("全批", pd.Series(True, index=df.index)),
        ("未涨停", df["未涨停"]),
        ("板块满足", df["板块满足"]),
        ("市值>=50亿", df["流通市值_亿"] >= 50),
        ("市值>=100亿", df["流通市值_亿"] >= 100),
        ("未涨停+板块满足", df["未涨停"] & df["板块满足"]),
        ("未涨停+市值>=50亿", df["未涨停"] & (df["流通市值_亿"] >= 50)),
        ("未涨停+板块+市值50", df["未涨停"] & df["板块满足"] & (df["流通市值_亿"] >= 50)),
        ("未涨停+板块+市值100", df["未涨停"] & df["板块满足"] & (df["流通市值_亿"] >= 100)),
        ("去掉均线条件", pd.Series(True, index=df.index)),
    ]
    rows = []
    for nm, m in cands:
        if len(df[m]) == 0:
            continue
        r = summary(df[m], nm)
        r["占比%"] = round(len(df[m]) / len(df) * 100, 1)
        rows.append(r)
    print(pd.DataFrame(rows).to_string(index=False))

    print("\n" + "=" * 84)
    print("C) 逐卖出日：全批 vs 未涨停 vs 未涨停+板块（卖 %s，资金加权 %%）" % px)
    print("=" * 84)
    base = by_day(df, px)
    f1 = by_day(df[df["未涨停"]], px)
    f2 = by_day(df[df["未涨停"] & df["板块满足"]], px)
    f3 = by_day(df[df["未涨停"] & df["板块满足"] & (df["流通市值_亿"] >= 50)], px)
    out = pd.DataFrame({
        "全批笔数": base["笔数"], "全批%": base["收益%"].round(2),
        "未涨停笔数": f1["笔数"], "未涨停%": f1["收益%"].round(2),
        "未涨+板块%": f2["收益%"].round(2),
        "未涨+板块+市值%": f3["收益%"].round(2),
    })
    out.index = [str(x)[5:10] for x in out.index]
    print(out.to_string())

    tot = {
        "全批": (base, len(df)),
        "未涨停": (f1, df["未涨停"].sum()),
        "未涨停+板块": (f2, (df["未涨停"] & df["板块满足"]).sum()),
        "未涨停+板块+市值50": (f3, (df["未涨停"] & df["板块满足"] & (df["流通市值_亿"] >= 50)).sum()),
    }
    print("\n汇总与稳健性：")
    for nm, (g, n) in tot.items():
        amt = g["买入金额"]
        w = (g["收益%"] * amt).sum() / amt.sum()
        # 剔除收益贡献最高的一天
        contrib = g["收益%"] * amt
        drop = contrib.idxmax()
        rest = g.drop(drop)
        w2 = (rest["收益%"] * rest["买入金额"]).sum() / rest["买入金额"].sum()
        print("  %-20s 笔数%3d  全期 %+.3f%%  剔除最好日(%s) %+.3f%%  正收益天数 %d/%d"
              % (nm, n, w, str(drop)[5:10], w2, (g["收益%"] > 0).sum(), len(g)))

    print("\n初步方案 vs 原方案（卖 %s）：" % px)
    print("  原方案：买入全部 284 笔 + 次日 %s 清仓 = %+.3f%%" % (px[-5:], fund_ret(df, px)))
    m2 = df["未涨停"] & df["板块满足"] & (df["流通市值_亿"] >= 50)
    print("  新方案：只买未涨停+板块达标+市值>=50亿 的 %d 笔 = %+.3f%%" % (m2.sum(), fund_ret(df[m2], px)))


if __name__ == "__main__":
    main()
