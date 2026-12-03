# -*- coding: utf-8 -*-
"""「尾盘收在高点」信号的稳健性检验与组合筛子。

核心假设：14:40 落盘时，当前价接近当日最高价（即尾盘仍在往上冲）的票，
次日惯性更强；而已经冲高回落（当前价远低于当日最高）的票，次日更差。

检验内容：
  1) 该信号与「未涨停 / 20% 板」是否重叠，谁是本质变量
  2) 逐卖出日分布，看是否少数几天撑起来
  3) 剔除贡献最大一天后的表现
  4) 卖出时点是否仍以 10:00~10:30 最优

用法：python tools/_analyze_late_strength.py
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
FEE = 0.00112
CLOCKS = ("px_09:50", "px_10:00", "px_10:30", "px_11:00", "px_14:56")


def fund_ret(df: pd.DataFrame, px_col: str) -> float:
    cost = df["当时最新价"].astype(float)
    vol = df["实际买入股数"].astype(float)
    px = df[px_col].astype(float)
    ok = (px > 0) & (cost > 0) & vol.notna()
    if not ok.any():
        return np.nan
    return float(((px[ok] - cost[ok]) * vol[ok]).sum() / (cost[ok] * vol[ok]).sum()) * 100 - FEE * 100


def load() -> pd.DataFrame:
    d = pd.read_csv(ROOT / "data/candidate_pool/buy_shape_rows.csv", encoding="utf-8-sig")
    d["代码"] = d["代码"].astype(str).str.zfill(6)
    for c in ("硬_当时涨跌幅%", "硬_主力净流入_万元", "流通市值_亿",
              "前十个交易日最高涨幅", "距涨停%", "高点回落%", "涨停幅度%"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d["未涨停"] = d["软_当天未涨停_满足"].fillna("").astype(str).str.strip() == "是"
    d["板20"] = d["涨停幅度%"] > 15
    d["收在高点"] = d["高点回落%"] < 1.0
    d["板块满足"] = d["软_板块排名_满足"].fillna("").astype(str).str.strip() == "是"
    return d


def table(df: pd.DataFrame, masks: list, title: str) -> None:
    print("\n" + "=" * 80)
    print(title)
    print("=" * 80)
    rows = []
    for nm, m in masks:
        g = df[m]
        if len(g) == 0:
            continue
        r = {"方案": nm, "笔数": len(g), "占比%": round(len(g) / len(df) * 100, 1)}
        for c in CLOCKS:
            r[c[3:]] = round(fund_ret(g, c), 3)
        rows.append(r)
    print(pd.DataFrame(rows).to_string(index=False))


def main() -> None:
    d = load()
    print("样本 %d 笔 / %d 天" % (len(d), d["卖出日"].nunique()))

    table(d, [
        ("全批", pd.Series(True, index=d.index)),
        ("收在高点(回落<1%)", d["收在高点"]),
        ("未涨停", d["未涨停"]),
        ("20%板", d["板20"]),
        ("收在高点 & 未涨停", d["收在高点"] & d["未涨停"]),
        ("收在高点 & 20%板", d["收在高点"] & d["板20"]),
        ("收在高点 & 未涨停 & 20%板", d["收在高点"] & d["未涨停"] & d["板20"]),
        ("收在高点 & 市值>=50亿", d["收在高点"] & (d["流通市值_亿"] >= 50)),
    ], "1) 信号重叠检查（各卖点资金加权 %）")

    print("\n" + "=" * 80)
    print("2) 2×2 交叉：收在高点 × 未涨停（卖10:30）")
    print("=" * 80)
    rows = []
    for a_lab, a_m in (("收在高点", d["收在高点"]), ("非收在高点", ~d["收在高点"])):
        for b_lab, b_m in (("未涨停", d["未涨停"]), ("已涨停", ~d["未涨停"])):
            g = d[a_m & b_m]
            if len(g) == 0:
                continue
            rows.append({"组": a_lab, "涨停状态": b_lab, "笔数": len(g),
                         "卖10:30": round(fund_ret(g, "px_10:30"), 3),
                         "卖14:56": round(fund_ret(g, "px_14:56"), 3)})
    print(pd.DataFrame(rows).to_string(index=False))

    print("\n" + "=" * 80)
    print("3) 逐卖出日：全批 vs 收在高点 vs 收在高点&未涨停（卖10:30 %）")
    print("=" * 80)
    def by_day(mask, col="px_10:30"):
        g = d[mask].groupby("卖出日").apply(
            lambda x: pd.Series({"n": len(x),
                                 "r": fund_ret(x, col),
                                 "amt": x["实际买入金额"].astype(float).sum()}),
            include_groups=False)
        return g
    b = by_day(pd.Series(True, index=d.index))
    a = by_day(d["收在高点"])
    c = by_day(d["收在高点"] & d["未涨停"])
    out = pd.DataFrame({
        "全批n": b["n"], "全批%": b["r"].round(2),
        "高点n": a["n"], "高点%": a["r"].round(2),
        "高点+未涨停n": c["n"], "高点+未涨停%": c["r"].round(2),
        "当日买入万": (b["amt"] / 1e4).round(0),
    })
    out.index = [str(x)[5:10] for x in out.index]
    print(out.to_string())

    print("\n" + "=" * 80)
    print("4) 汇总与剔除最好一天")
    print("=" * 80)
    for nm, m in (("全批", pd.Series(True, index=d.index)),
                  ("收在高点", d["收在高点"]),
                  ("收在高点 & 未涨停", d["收在高点"] & d["未涨停"]),
                  ("收在高点 & 未涨停 & 20%板", d["收在高点"] & d["未涨停"] & d["板20"])):
        g = d[m]
        if g.empty:
            continue
        byd = g.groupby("卖出日").apply(
            lambda x: pd.Series({"r": fund_ret(x, "px_10:30"),
                                 "amt": x["实际买入金额"].astype(float).sum()}),
            include_groups=False)
        contrib = byd["r"] * byd["amt"]
        drop = contrib.idxmax()
        rest = byd.drop(drop)
        w = (byd["r"] * byd["amt"]).sum() / byd["amt"].sum()
        w2 = (rest["r"] * rest["amt"]).sum() / rest["amt"].sum()
        print("  %-26s 笔数%3d 天数%2d  全期 %+.3f%%  剔除最好日(%s) %+.3f%%  正收益天数 %d/%d"
              % (nm, len(g), len(byd), w, str(drop)[5:10], w2, (byd["r"] > 0).sum(), len(byd)))

    print("\n" + "=" * 80)
    print("5) 收在高点的票，按卖出时点的收益曲线")
    print("=" * 80)
    g = d[d["收在高点"]]
    for c in ("px_09:35", "px_09:50", "px_10:00", "px_10:30", "px_11:00", "px_13:30",
              "px_14:00", "px_14:30", "px_14:56"):
        if c in g.columns:
            print("  卖 %-6s %+.3f%%" % (c[3:], fund_ret(g, c)))


if __name__ == "__main__":
    main()
