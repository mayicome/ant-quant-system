# -*- coding: utf-8 -*-
"""把行业名次与概念名次换算成百分位后统一比较（行业约86个、概念约400个，直接比名次不公平）。

p = min(行业名次/行业总数, 概念名次/概念总数)
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _analyze_board_rank_sweep import load, stat  # noqa: E402


def main() -> None:
    d = load(Path("data/candidate_pool/buy_shape_rows.csv"))
    n_ind = max(d.loc[d["ind"] < 99999, "ind"].max(), 1)
    n_con = max(d.loc[d["con"] < 99999, "con"].max(), 1)
    print("行业榜条目 %d、概念榜条目 %d" % (n_ind, n_con))

    d["p_ind"] = d["ind"] / n_ind
    d["p_con"] = d["con"] / n_con
    d["p"] = np.minimum(d["p_ind"], d["p_con"])
    d["板20"] = pd.to_numeric(d["涨停幅度%"], errors="coerce") >= 19
    print("20%%板 %d 笔 / 主板 %d 笔" % (d["板20"].sum(), (~d["板20"]).sum()))

    days = sorted(d["日期"].unique())
    half = days[len(days) // 2]

    print("\n【百分位扫描】min(行业%, 概念%) ≤ P")
    rows = []
    for p in (0.01, 0.02, 0.03, 0.05, 0.08, 0.10, 0.15, 0.20, 0.30, 0.40, 0.50, 1.01):
        m = d["p"] <= p
        s = stat(d[m])
        h1 = stat(d[m & (d["日期"] < half)])["收益"]
        h2 = stat(d[m & (d["日期"] >= half)])["收益"]
        rows.append(dict(门槛="前%.0f%%" % (p * 100) if p <= 1 else "不限",
                         n=s["n"], 天=s["天"], 收益=s["收益"], 是剔除最好日=s["剔除最好日"],
                         正收益天=s["正收益天"], 等权=s["等权"], 中位=s["中位"],
                         前半=h1, 后半=h2))
    t = pd.DataFrame(rows)
    for c in ("收益", "是剔除最好日", "等权", "中位", "前半", "后半"):
        t[c] = t[c].round(2)
    print(t.rename(columns={"是剔除最好日": "剔除最好日"}).to_string(index=False))

    print("\n【现有门槛换算】行业≤32 = 前%.0f%%，概念≤8 = 前%.0f%%" % (32 / n_ind * 100, 8 / n_con * 100))

    print("\n【行业≤5 详情】")
    g = d[d["ind"] <= 5]
    for day, x in g.groupby("日期"):
        c = x["买入额"].sum()
        p_ = x["盈亏"].sum()
        print("  %s  %2d只  投入%6.1f万  盈亏%+8.0f  %+6.2f%%  %s" % (
            str(day)[:10], len(x), c / 1e4, p_, p_ / c * 100,
            ",".join(x["股票名称"].astype(str).head(3))))

    print("\n【行业≤5 前后半段】")
    for seg, x in (("前半", g[g["日期"] < half]), ("后半", g[g["日期"] >= half])):
        s = stat(x)
        print("  %s %2d笔 %2d天  %+.2f%%  剔除最好日 %+.2f%%" % (seg, s["n"], s["天"], s["收益"], s["剔除最好日"]))

    print("\n【混杂检查】按 20%%板 分组，看名次百分位是否仍有效")
    rows = []
    for board, bm in (("20%板", d["板20"]), ("主板", ~d["板20"])):
        for nm, m in (("p≤10%", d["p"] <= 0.10), ("p≤20%", d["p"] <= 0.20), ("p>20%", d["p"] > 0.20)):
            s = stat(d[bm & m])
            rows.append(dict(分组=board, 子集=nm, n=s["n"], 天=s["天"],
                             收益=round(s["收益"], 2), 剔除最好日=round(s["剔除最好日"], 2)))
    print(pd.DataFrame(rows).to_string(index=False))


if __name__ == "__main__":
    main()
