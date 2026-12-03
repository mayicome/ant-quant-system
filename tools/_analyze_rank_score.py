# -*- coding: utf-8 -*-
"""用「两个板块名次里更好的那个」做单参数扫描，避免 49 格网格过拟合。

score = min(行业名次, 概念名次)，越小＝所属板块越强。
同时给出行业/概念单维对照，以及剔除混杂（20%板）后的表现。
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _analyze_board_rank_sweep import FEE, load, stat  # noqa: E402


def line(d: pd.DataFrame, label: str, mask: pd.Series) -> dict:
    s = stat(d[mask])
    return dict(规则=label, **s)


def main() -> None:
    d = load(Path("data/candidate_pool/buy_shape_rows.csv"))
    d["score"] = np.minimum(d["ind"], d["con"])
    d["板20"] = d["涨停幅度%"].astype(float) >= 0.19 if "涨停幅度%" in d else False
    days = sorted(d["日期"].unique())
    half = days[len(days) // 2]
    print("样本 %d 笔 / %d 天；前半 < %s ≤ 后半" % (len(d), len(days), str(half)[:10]))

    KS = [5, 8, 10, 15, 20, 25, 30, 40, 50, 60, 80, 100, 150, 250, 10 ** 6]
    rows = []
    for k in KS:
        m = d["score"] <= k
        s = stat(d[m])
        h1 = stat(d[m & (d["日期"] < half)])
        h2 = stat(d[m & (d["日期"] >= half)])
        rows.append(dict(
            门槛=("不限" if k >= 99999 else "≤%d" % k), n=s["n"], 天=s["天"],
            收益=s["收益"], 剔除最好日=s["剔除最好日"], 正收益天=s["正收益天"],
            前半=h1["收益"], 后半=h2["收益"],
        ))
    t = pd.DataFrame(rows)
    for c in ("收益", "剔除最好日", "前半", "后半"):
        t[c] = t[c].round(2)
    print("\n【扫描1】min(行业名次, 概念名次) ≤ K")
    print(t.to_string(index=False))

    rows = []
    for k in KS:
        rows.append(line(d, "仅行业≤%s" % ("不限" if k >= 99999 else k), d["ind"] <= k))
    for k in KS:
        rows.append(line(d, "仅概念≤%s" % ("不限" if k >= 99999 else k), d["con"] <= k))
    t2 = pd.DataFrame(rows)
    for c in ("收益", "剔除最好日", "等权", "中位"):
        t2[c] = t2[c].round(2)
    print("\n【扫描2】行业单维 / 概念单维")
    print(t2[["规则", "n", "天", "收益", "剔除最好日", "正收益天"]].to_string(index=False))

    print("\n【对照】现有门槛 行业≤32 或 概念≤8，与几个候选")
    cands = [
        ("现有 行业≤32 或 概念≤8", (d["ind"] <= 32) | (d["con"] <= 8)),
        ("min≤10", d["score"] <= 10),
        ("min≤15", d["score"] <= 15),
        ("min≤20", d["score"] <= 20),
        ("min≤30", d["score"] <= 30),
        ("min≤50", d["score"] <= 50),
        ("min≤10 + 贴高点", (d["score"] <= 10) & d["贴高点"]),
        ("min≤20 + 贴高点", (d["score"] <= 20) & d["贴高点"]),
        ("min≤30 + 贴高点", (d["score"] <= 30) & d["贴高点"]),
        ("现有门槛 + 贴高点", ((d["ind"] <= 32) | (d["con"] <= 8)) & d["贴高点"]),
    ]
    rows = [line(d, nm, m) for nm, m in cands]
    t3 = pd.DataFrame(rows)
    for c in ("收益", "剔除最好日", "等权", "中位"):
        t3[c] = t3[c].round(2)
    print(t3[["规则", "n", "天", "收益", "剔除最好日", "正收益天", "中位"]].to_string(index=False))

    print("\n【混杂检查】min≤20 在 20%%板/主板 内部是否仍有效")
    rows = []
    for board, bm in (("20%板", d["板20"]), ("主板", ~d["板20"])):
        for nm, m in (("min≤20", d["score"] <= 20), ("min>20", d["score"] > 20)):
            s = stat(d[bm & m])
            rows.append(dict(分组=board, 子集=nm, n=s["n"], 天=s["天"],
                             收益=round(s["收益"], 2), 剔除最好日=round(s["剔除最好日"], 2)))
    print(pd.DataFrame(rows).to_string(index=False))


if __name__ == "__main__":
    main()
