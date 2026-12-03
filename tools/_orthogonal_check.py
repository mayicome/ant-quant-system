# -*- coding: utf-8 -*-
"""正交检验：「收在高点」是不是被「大市值 / 好板块」冒充的。

做法：分别控制市值档、板块档，在每一层内部比较「收在高点」与「不是」，
若每层都占优，说明该信号独立成立；若只在某层有效，说明是别的因子的代理。

用法：python tools/_orthogonal_check.py
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
FEE = 0.00112


def fund_ret(df: pd.DataFrame, col: str = "px_10:30") -> float:
    if df.empty:
        return np.nan
    cost = df["当时最新价"].astype(float)
    vol = df["实际买入股数"].astype(float)
    px = df[col].astype(float)
    ok = (px > 0) & (cost > 0) & vol.notna()
    if not ok.any():
        return np.nan
    return float(((px[ok] - cost[ok]) * vol[ok]).sum() / (cost[ok] * vol[ok]).sum()) * 100 - FEE * 100


def load() -> pd.DataFrame:
    d = pd.read_csv(ROOT / "data/candidate_pool/buy_shape_rows.csv", encoding="utf-8-sig")
    for c in ("流通市值_亿", "高点回落%", "硬_当时涨跌幅%", "主力净流入" if False else "硬_主力净流入_万元"):
        if c in d.columns:
            d[c] = pd.to_numeric(d[c], errors="coerce")
    d["未涨停"] = d["软_当天未涨停_满足"].fillna("").astype(str).str.strip() == "是"
    d["板块满足"] = d["软_板块排名_满足"].fillna("").astype(str).str.strip() == "是"
    d["收在高点"] = d["高点回落%"] <= 1.0
    return d


def main() -> None:
    d = load()
    print("样本 %d 笔\n" % len(d))

    print("=" * 92)
    print("A) 控制市值：每档内部 收在高点 vs 其余（卖10:30）")
    print("=" * 92)
    bins = [(0, 50), (50, 100), (100, 300), (300, 1000), (1000, 1e9)]
    names = ["<50亿", "50~100亿", "100~300亿", "300~1000亿", ">1000亿"]
    rows = []
    for (lo, hi), nm in zip(bins, names):
        m0 = d[(d["流通市值_亿"] >= lo) & (d["流通市值_亿"] < hi)]
        a = m0[m0["收在高点"]]
        b = m0[~m0["收在高点"]]
        rows.append({"市值档": nm,
                     "收在高点n": len(a), "收在高点%": round(fund_ret(a), 2),
                     "其余n": len(b), "其余%": round(fund_ret(b), 2),
                     "差": round(fund_ret(a) - fund_ret(b), 2) if len(a) and len(b) else np.nan})
    print(pd.DataFrame(rows).to_string(index=False))

    print("\n" + "=" * 92)
    print("B) 控制板块：板块满足 / 不满足 内部比较（卖10:30）")
    print("=" * 92)
    rows = []
    for nm, m0 in (("板块满足", d[d["板块满足"]]), ("板块不满足", d[~d["板块满足"]])):
        a = m0[m0["收在高点"]]
        b = m0[~m0["收在高点"]]
        rows.append({"板块": nm,
                     "收在高点n": len(a), "收在高点%": round(fund_ret(a), 2),
                     "其余n": len(b), "其余%": round(fund_ret(b), 2),
                     "差": round(fund_ret(a) - fund_ret(b), 2)})
    print(pd.DataFrame(rows).to_string(index=False))

    print("\n" + "=" * 92)
    print("C) 控制「未涨停」：内部比较（卖10:30）")
    print("=" * 92)
    rows = []
    for nm, m0 in (("未涨停", d[d["未涨停"]]), ("已触及涨停", d[~d["未涨停"]])):
        a = m0[m0["收在高点"]]
        b = m0[~m0["收在高点"]]
        rows.append({"涨停状态": nm,
                     "收在高点n": len(a), "收在高点%": round(fund_ret(a), 2),
                     "其余n": len(b), "其余%": round(fund_ret(b), 2),
                     "差": round(fund_ret(a) - fund_ret(b), 2)})
    print(pd.DataFrame(rows).to_string(index=False))

    print("\n" + "=" * 92)
    print("D) 控制买入日涨幅：每档内部比较（卖10:30，主板 10% / 20%板分开）")
    print("=" * 92)
    d["涨停幅度"] = np.where(d["代码"].astype(str).str.startswith(("300", "301", "688")), 20, 10)
    for board, m0 in (("主板10%", d[d["涨停幅度"] == 10]), ("创业科创20%", d[d["涨停幅度"] == 20])):
        rows = []
        qs = m0["硬_当时涨跌幅%"].quantile([0, .33, .66, 1]).tolist()
        for i in range(3):
            lo, hi = qs[i], qs[i + 1] + (0.01 if i == 2 else 0)
            mm = m0[(m0["硬_当时涨跌幅%"] >= lo) & (m0["硬_当时涨跌幅%"] < hi)]
            a = mm[mm["收在高点"]]
            b = mm[~mm["收在高点"]]
            rows.append({"涨幅档": "%.1f~%.1f%%" % (lo, hi),
                         "收在高点n": len(a), "收在高点%": round(fund_ret(a), 2),
                         "其余n": len(b), "其余%": round(fund_ret(b), 2),
                         "差": round(fund_ret(a) - fund_ret(b), 2) if len(a) and len(b) else np.nan})
        print("\n-- %s（%d 笔）" % (board, len(m0)))
        print(pd.DataFrame(rows).to_string(index=False))

    print("\n" + "=" * 92)
    print("E) 结论性检验：同时控制市值>=100亿 与 板块满足，再看「收在高点」")
    print("=" * 92)
    base = d[(d["流通市值_亿"] >= 100) & d["板块满足"]]
    a = base[base["收在高点"]]
    b = base[~base["收在高点"]]
    print("  子样本 %d 笔（市值>=100亿 且 板块满足）" % len(base))
    print("    收在高点  n=%3d  卖10:30 %+.2f%%  卖09:50 %+.2f%%" % (
        len(a), fund_ret(a), fund_ret(a, "px_09:50")))
    print("    其余      n=%3d  卖10:30 %+.2f%%  卖09:50 %+.2f%%" % (
        len(b), fund_ret(b), fund_ret(b, "px_09:50")))
    inter = a
    byd = inter.groupby("卖出日").apply(lambda x: pd.Series({
        "r": fund_ret(x), "amt": x["实际买入金额"].astype(float).sum()}), include_groups=False)
    print("    收在高点逐日：%d 天，正收益 %d 天，剔除最好日 %+.2f%%" % (
        len(byd), (byd["r"] > 0).sum(),
        (lambda g: (g["r"] * g["amt"]).sum() / g["amt"].sum())(
            byd.drop((byd["r"] * byd["amt"]).idxmax()))))


if __name__ == "__main__":
    main()
