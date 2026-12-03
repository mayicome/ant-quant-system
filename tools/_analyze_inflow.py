# -*- coding: utf-8 -*-
"""检验「实时主力净流入」及「净流入/流通市值占比」对次日 10:30 收益的影响。

口径：卖 px_10:30、扣往返费 0.112%、资金加权（与 _analyze_board_rank_sweep 一致）。
输出：
  A. 净流入绝对额分档
  B. 净流入占流通市值比分档
  C. 秩相关 + 控制市值后的分组
  D. 叠加到「行业≤20 且 概念≤50」「+贴高点」上看增量
  E. 前后半段稳定性
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _analyze_board_rank_sweep import load, stat  # noqa: E402

SRC = "data/candidate_pool/buy_shape_rows.csv"


def prep() -> pd.DataFrame:
    d = load(SRC)
    d["流入万"] = pd.to_numeric(d["硬_主力净流入_万元"], errors="coerce")
    d["市值亿"] = pd.to_numeric(d["流通市值_亿"], errors="coerce")
    d = d[d["流入万"].notna() & (d["市值亿"] > 0)].copy()
    # 占比% = 流入万元 / (市值亿元 * 10000 万元) * 100
    d["占比%"] = d["流入万"] / (d["市值亿"] * 100.0)
    d["净额亿"] = d["流入万"] / 1e4
    return d


def row(nm: str, d: pd.DataFrame, m: pd.Series) -> dict:
    s = stat(d[m])
    return dict(分组=nm, n=s["n"], 天=s["天"], 收益=s["收益"],
                剔除最好日=s["剔除最好日"], 正收益天=s["正收益天"], 等权=s["等权"])


def show(rows: list[dict]) -> None:
    t = pd.DataFrame(rows)
    for c in ("收益", "剔除最好日", "等权"):
        if c in t.columns:
            t[c] = pd.to_numeric(t[c], errors="coerce").round(2)
    print(t.to_string(index=False))


def main() -> None:
    d = prep()
    print("样本 %d 笔 / %d 天 | 卖 px_10:30 扣费 0.112%% 资金加权" % (len(d), d["日期"].nunique()))
    base = stat(d)
    print("基准(全批): %+.3f%%  剔除最好日 %+.3f%%  正收益 %d/%d 天" %
          (base["收益"], base["剔除最好日"], base["正收益天"], base["天"]))
    print()
    print("流入额: 中位 %.0f 万 | 占比: 中位 %.2f%%" % (d["流入万"].median(), d["占比%"].median()))

    # ---- A 绝对额 ----
    print("\nA. 主力净流入绝对额（亿元）")
    edges = [0, 0.5, 0.8, 1.2, 2.0, 5.0, 1e9]
    labs = ["<0.5亿", "0.5-0.8亿", "0.8-1.2亿", "1.2-2亿", "2-5亿", "≥5亿"]
    d["额档"] = pd.cut(d["净额亿"], edges, labels=labs, right=False)
    show([row(str(k), d, d["额档"] == k) for k in labs])

    # ---- B 占比 ----
    print("\nB. 净流入 / 流通市值（%）")
    edges2 = [0, 0.3, 0.6, 1.0, 1.5, 2.5, 1e9]
    labs2 = ["<0.3%", "0.3-0.6%", "0.6-1.0%", "1.0-1.5%", "1.5-2.5%", "≥2.5%"]
    d["占档"] = pd.cut(d["占比%"], edges2, labels=labs2, right=False)
    show([row(str(k), d, d["占档"] == k) for k in labs2])

    # ---- C 秩相关 ----
    print("\nC. 秩相关（与次日 10:30 单票收益）")
    d["单票%"] = (d["卖出价"] / d["当时最新价"] - 1 - 0.00112) * 100
    for c in ("流入万", "净额亿", "占比%", "市值亿"):
        print("  %-8s spearman=%+.3f" % (c, d[c].corr(d["单票%"], method="spearman")))

    # 控制市值：市值分档内再做占比两分
    print("\n  控制市值后，占比高/低（按各档中位切）的收益差：")
    d["市值档"] = pd.cut(d["市值亿"], [0, 50, 100, 200, 500, 1e9],
                         labels=["<50亿", "50-100亿", "100-200亿", "200-500亿", "≥500亿"], right=False)
    rows = []
    for k in ["<50亿", "50-100亿", "100-200亿", "200-500亿", "≥500亿"]:
        g = d[d["市值档"] == k]
        if len(g) < 12:
            rows.append(dict(分组=k, n=len(g), 高占比=len(g), 低占比=len(g), 差=np.nan))
            continue
        med = g["占比%"].median()
        hi, lo = stat(g[g["占比%"] >= med]), stat(g[g["占比%"] < med])
        rows.append(dict(分组=k, n=len(g), 高占比=hi["收益"], 低占比=lo["收益"],
                         差=hi["收益"] - lo["收益"]))
    t = pd.DataFrame(rows)
    for c in ("高占比", "低占比", "差"):
        t[c] = pd.to_numeric(t[c], errors="coerce").round(2)
    print(t.to_string(index=False))
    print("  （高占比/低占比列是各市值档内 10:30 收益率%，按中位二分）")

    # ---- D 增量 ----
    print("\nD. 叠加到已有组合（重点看剔除最好日是否提升）")
    days = sorted(d["日期"].unique())
    half = days[len(days) // 2]
    base_rule = (d["ind"] <= 20) & (d["con"] <= 50)
    combos = [
        ("现行 行业≤32 或 概念≤8", (d["ind"] <= 32) | (d["con"] <= 8)),
        ("行业≤20 且 概念≤50", base_rule),
        ("行业≤20 且 概念≤50 + 贴高点", base_rule & d["贴高点"]),
    ]
    out = []
    for nm, m in combos:
        s = stat(d[m])
        out.append(dict(组合=nm, n=s["n"], 天=s["天"], 收益=s["收益"],
                        剔除最好日=s["剔除最好日"], 正收益天=s["正收益天"]))
    show(out)
    print()
    out2 = []
    for nm, m in combos:
        for thr in (0.6, 1.0, 1.5):
            mm = m & (d["占比%"] >= thr)
            s = stat(d[mm])
            out2.append(dict(组合="%s + 占比≥%.1f%%" % (nm, thr), n=s["n"], 天=s["天"],
                             收益=s["收益"], 剔除最好日=s["剔除最好日"], 正收益天=s["正收益天"]))
        for thr in (1.0, 2.0):
            mm = m & (d["净额亿"] >= thr)
            s = stat(d[mm])
            out2.append(dict(组合="%s + 流入≥%.0f亿" % (nm, thr), n=s["n"], 天=s["天"],
                             收益=s["收益"], 剔除最好日=s["剔除最好日"], 正收益天=s["正收益天"]))
        out2.append(dict(组合="—", n=0, 天=0, 收益=np.nan, 剔除最好日=np.nan, 正收益天=0))
    show(out2)

    # ---- E 前后半段 ----
    print("\nE. 前后半段（以 %s 为界）" % str(half)[:10])
    rows = []
    for nm, m in [("全批", pd.Series(True, index=d.index)),
                  ("流入≥2亿", d["净额亿"] >= 2),
                  ("占比≥1.0%", d["占比%"] >= 1.0),
                  ("占比≥1.5%", d["占比%"] >= 1.5)]:
        s1, s2 = stat(d[m & (d["日期"] < half)]), stat(d[m & (d["日期"] >= half)])
        rows.append(dict(规则=nm, n=len(d[m]), 前半=s1["收益"], 后半=s2["收益"]))
    t = pd.DataFrame(rows)
    for c in ("前半", "后半"):
        t[c] = pd.to_numeric(t[c], errors="coerce").round(2)
    print(t.to_string(index=False))


if __name__ == "__main__":
    main()
