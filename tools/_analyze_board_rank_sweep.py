# -*- coding: utf-8 -*-
"""扫描行业/概念名次门槛，寻找比「行业前32 或 概念前8」更优的区间。

输出：
  A. 行业名次单独分档
  B. 概念名次单独分档
  C. 或(OR) / 且(AND) 双维门槛网格
  D. 叠加「14:40 贴当日高点」后的表现
  E. 时间前后半段稳定性
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

FEE = 0.00112
SELL_CLOCK = "px_10:30"


def load(path: Path) -> pd.DataFrame:
    d = pd.read_csv(path, encoding="utf-8-sig")
    d["代码"] = d["代码"].astype(str).str.zfill(6)
    for c in ("当时最新价", "实际买入股数", "高点回落%", "所属行业最高排名名次", "所属概念最高排名名次"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d["买入额"] = d["当时最新价"] * d["实际买入股数"]
    d["卖出价"] = pd.to_numeric(d[SELL_CLOCK], errors="coerce")
    d = d[d["卖出价"].notna() & (d["卖出价"] > 0) & (d["买入额"] > 0)].copy()
    d["盈亏"] = (d["卖出价"] - d["当时最新价"]) * d["实际买入股数"] - d["买入额"] * FEE
    # 名次缺失按极大值处理（视为不满足任何门槛）
    d["ind"] = d["所属行业最高排名名次"].fillna(99999)
    d["con"] = d["所属概念最高排名名次"].fillna(99999)
    d["日期"] = pd.to_datetime(d["卖出日"])
    d["贴高点"] = d["高点回落%"] <= 1.0
    d["未涨停"] = d["未涨停"].fillna("").astype(str).str.strip().isin(("是", True, "True", "1"))
    return d


def stat(d: pd.DataFrame) -> dict:
    if d.empty:
        return dict(n=0, 天=0, 收益=np.nan, 剔除最好日=np.nan, 正收益天=0, 等权=np.nan, 中位=np.nan)
    cost = d["买入额"].sum()
    pnl = d["盈亏"].sum()
    per = d.groupby("日期").agg(c=("买入额", "sum"), p=("盈亏", "sum"))
    if len(per) > 1:
        i = per["p"].idxmax()
        rob = (per["p"].sum() - per["p"].max()) / (per["c"].sum() - per.loc[i, "c"]) * 100
    else:
        rob = np.nan
    ret = pnl / cost * 100
    eq = (d["卖出价"] / d["当时最新价"] - 1 - FEE).mean() * 100
    return dict(
        n=len(d), 天=d["日期"].nunique(), 收益=ret, 剔除最好日=rob,
        正收益天=int((per["p"] > 0).sum()), 等权=eq,
        中位=float((d["卖出价"] / d["当时最新价"] - 1 - FEE).median() * 100),
    )


def show(rows: list[dict], title: str, cols=("n", "天", "收益", "剔除最好日", "正收益天", "等权", "中位")) -> None:
    print("\n" + title)
    t = pd.DataFrame(rows)
    for c in cols:
        if c in t.columns and t[c].dtype.kind == "f":
            t[c] = t[c].round(2)
    print(t.to_string(index=False))


def bucket(x: pd.Series, edges: list[float], labels: list[str]) -> pd.Series:
    return pd.cut(x, bins=edges, labels=labels, right=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default="data/candidate_pool/buy_shape_rows.csv")
    args = ap.parse_args()
    d = load(Path(args.csv))
    print("样本 %d 笔 / %d 天，基准 %+.3f%%" % (len(d), d["日期"].nunique(), stat(d)["收益"]))

    # ---------- A / B 单维分档 ----------
    rows = []
    edges = [0, 5, 10, 20, 32, 50, 80, 120, 200, 10 ** 6]
    labels = ["1-5", "6-10", "11-20", "21-32", "33-50", "51-80", "81-120", "121-200", "200+"]
    d["ind档"] = bucket(d["ind"], edges, labels)
    for g, x in d.groupby("ind档", observed=True):
        s = stat(x)
        rows.append(dict(行业名次=g, **s))
    show(rows, "A. 行业名次分档（10:30 卖，资金加权，扣费0.112%）")

    rows = []
    edges = [0, 3, 5, 8, 12, 20, 32, 60, 120, 10 ** 6]
    labels = ["1-3", "4-5", "6-8", "9-12", "13-20", "21-32", "33-60", "61-120", "120+"]
    d["con档"] = bucket(d["con"], edges, labels)
    for g, x in d.groupby("con档", observed=True):
        s = stat(x)
        rows.append(dict(概念名次=g, **s))
    show(rows, "B. 概念名次分档")

    # ---------- C 双维网格 ----------
    inds = [10, 20, 32, 50, 80, 120, 10 ** 6]
    cons = [3, 5, 8, 12, 20, 32, 10 ** 6]
    for op, name in ((np.minimum, "OR 或：行业≤N 或 概念≤M"), (np.maximum, "AND 且：行业≤N 且 概念≤M")):
        rows = []
        for n in inds:
            for m in cons:
                mask = d["ind"].le(n) if op is np.minimum else d["ind"].le(n)
                if op is np.minimum:
                    m2 = mask | d["con"].le(m)
                else:
                    m2 = mask & d["con"].le(m)
                s = stat(d[m2])
                rows.append(dict(行业=f"≤{n if n < 99999 else '不限'}", 概念=f"≤{m if m < 99999 else '不限'}", **s))
        show(rows, "C. " + name)
        if op is np.minimum:
            print("  （当前实盘门槛：行业≤32 或 概念≤8，即上表 行业≤32/概念≤8 那一行）")

    # ---------- D 叠加贴高点 ----------
    rows = []
    for n in (20, 32, 50, 80, 10 ** 6):
        for m in (5, 8, 12, 20, 10 ** 6):
            base = d["ind"].le(n) | d["con"].le(m)
            for tag, extra in (("仅板块", base), ("板块+贴高点", base & d["贴高点"]),
                               ("板块+贴高点+未涨停", base & d["贴高点"] & d["未涨停"])):
                s = stat(d[extra])
                rows.append(dict(板块范围=f"行业≤{n if n<99999 else '不限'}/概念≤{m if m<99999 else '不限'}",
                                 叠加=tag, **s))
    show(rows, "D. 叠加「14:40 距当日最高≤1%」后的网格")

    # ---------- E 前后半段 ----------
    days = sorted(d["日期"].unique())
    half = days[len(days) // 2]
    rows = []
    for n, m in ((32, 8), (50, 12), (80, 15), (50, 20), (10 ** 6, 20), (10 ** 6, 32)):
        base = d["ind"].le(n) | d["con"].le(m)
        for seg, x in (("前半", d[d["日期"] < half]), ("后半", d[d["日期"] >= half])):
            s = stat(x[base])
            rows.append(dict(范围=f"行业≤{n if n<99999 else '不限'}/概念≤{m if m<99999 else '不限'}",
                             段=seg, **{k: s[k] for k in ("n", "天", "收益", "剔除最好日")}))
    show(rows, "E. 时间前后半段（分界 %s）" % str(half)[:10])


if __name__ == "__main__":
    main()
