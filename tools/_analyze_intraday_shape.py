# -*- coding: utf-8 -*-
"""从软门槛文本里解析「距涨停距离 / 当日从最高点回落」，并检验其预测力。

软_当天未涨停_值 的格式：涨幅=7.68% 最高价=10.74 涨停价=10.74
由此可反推：
  昨收      = 当时最新价 / (1 + 涨幅)
  涨停幅度  = 涨停价 / 昨收 - 1
  距涨停%   = 涨停价 / 当时最新价 - 1        （还有多少空间到涨停）
  高点回落% = 当时最新价 / 最高价 - 1        （14:40 时点离当日高点多远）

用法：python tools/_analyze_intraday_shape.py
"""
from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
FEE = 0.00112
PAT = re.compile(r"涨幅=([\d.\-]+)%\s+最高价=([\d.]+)\s+涨停价=([\d.]+)")


def fund_ret(df: pd.DataFrame, px_col: str) -> float:
    cost = df["当时最新价"].astype(float)
    vol = df["实际买入股数"].astype(float)
    amt = cost * vol
    px = df[px_col].astype(float)
    ok = (px > 0) & (cost > 0) & vol.notna()
    if not ok.any():
        return np.nan
    return float(((px[ok] - cost[ok]) * vol[ok]).sum() / amt[ok].sum()) * 100 - FEE * 100


def load() -> pd.DataFrame:
    d = pd.read_csv(ROOT / "data/candidate_pool/buy_feature_rows.csv", encoding="utf-8-sig")
    d["代码"] = d["代码"].astype(str).str.zfill(6)
    for c in ("硬_当时涨跌幅%", "硬_主力净流入_万元", "流通市值_亿", "前十个交易日最高涨幅"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    parsed = d["软_当天未涨停_值"].astype(str).str.extract(PAT)
    d["_chg"] = pd.to_numeric(parsed[0], errors="coerce")
    d["_high"] = pd.to_numeric(parsed[1], errors="coerce")
    d["_limit"] = pd.to_numeric(parsed[2], errors="coerce")
    price = d["当时最新价"].astype(float)
    d["昨收"] = price / (1 + d["_chg"] / 100)
    d["涨停幅度%"] = (d["_limit"] / d["昨收"] - 1) * 100
    d["距涨停%"] = (d["_limit"] / price - 1) * 100
    d["高点回落%"] = (d["_high"] / price - 1) * 100   # >=0 表示高点高于现价
    d["未涨停"] = d["软_当天未涨停_满足"].fillna("").astype(str).str.strip() == "是"
    print("解析成功 %d/%d 笔 | 涨停幅度分布 %s" % (
        d["_high"].notna().sum(), len(d),
        d["涨停幅度%"].round(0).value_counts().to_dict()))
    return d


def show(df: pd.DataFrame, col: str, bins, names, title: str, px="px_10:30") -> None:
    print("\n" + "=" * 80)
    print(title)
    print("=" * 80)
    rows = []
    for (lo, hi), nm in zip(bins, names):
        m = df[(df[col] >= lo) & (df[col] < hi)]
        if len(m) == 0:
            continue
        cost = m["当时最新价"].astype(float); vol = m["实际买入股数"].astype(float)
        rows.append({
            "分组": nm, "笔数": len(m),
            "卖09:50": round(fund_ret(m, "px_09:50"), 3),
            "卖10:00": round(fund_ret(m, "px_10:00"), 3),
            "卖10:30": round(fund_ret(m, "px_10:30"), 3),
            "卖14:56": round(fund_ret(m, "px_14:56"), 3),
            "次日均涨幅%": round(((m["px_10:30"].astype(float) / m["pre"].astype(float)) - 1).mean() * 100, 2),
        })
    print(pd.DataFrame(rows).to_string(index=False))


def main() -> None:
    d = load()
    print("样本 %d 笔 / %d 个卖出日" % (len(d), d["卖出日"].nunique()))
    print("基准 卖10:30 = %+.3f%%" % fund_ret(d, "px_10:30"))

    show(d, "距涨停%", [(0, 1), (1, 3), (3, 6), (6, 10), (10, 99)],
         ["距涨停<1%", "1~3%", "3~6%", "6~10%", ">10%"],
         "A) 14:40 时距涨停还有多远（越小=越接近涨停）")

    show(d, "高点回落%", [(0, 0.001), (0.001, 1), (1, 3), (3, 6), (6, 99)],
         ["收在最高点", "回落<1%", "1~3%", "3~6%", ">6%"],
         "B) 14:40 时距当日高点回落多少（0=收在高点）")

    show(d, "涨停幅度%", [(0, 10.5), (10.5, 20.5), (20.5, 35)],
         ["主板10%", "创业科创20%", "北交所30%"],
         "C) 所属板（按涨停幅度识别）")

    print("\n" + "=" * 80)
    print("D) 交叉：未涨停 × 距涨停距离（卖10:30）")
    print("=" * 80)
    rows = []
    for lab, m0 in (("未涨停", d[d["未涨停"]]), ("已触及涨停", d[~d["未涨停"]])):
        for nm, (lo, hi) in zip(["距涨停<3%", "3~6%", ">=6%"], [(0, 3), (3, 6), (6, 99)]):
            m = m0[(m0["距涨停%"] >= lo) & (m0["距涨停%"] < hi)]
            if len(m) == 0:
                continue
            rows.append({"组": lab, "距涨停": nm, "笔数": len(m),
                         "卖10:30": round(fund_ret(m, "px_10:30"), 3),
                         "卖14:56": round(fund_ret(m, "px_14:56"), 3)})
    print(pd.DataFrame(rows).to_string(index=False))

    print("\n" + "=" * 80)
    print("E) 当日候选池规模（拥挤度）")
    print("=" * 80)
    cnt = d.groupby("选股日")["代码"].nunique().rename("当日候选数")
    dd = d.merge(cnt, left_on="选股日", right_index=True, how="left")
    rows = []
    for nm, (lo, hi) in zip(["<=7只", "8~15只", "16~30只", ">30只"],
                            [(0, 8), (8, 16), (16, 31), (31, 999)]):
        m = dd[(dd["当日候选数"] >= lo) & (dd["当日候选数"] < hi)]
        if len(m) == 0:
            continue
        rows.append({"候选数": nm, "笔数": len(m), "天数": m["选股日"].nunique(),
                     "卖10:30": round(fund_ret(m, "px_10:30"), 3),
                     "卖14:56": round(fund_ret(m, "px_14:56"), 3)})
    print(pd.DataFrame(rows).to_string(index=False))

    print("\n" + "=" * 80)
    print("F) 最终组合候选（卖10:30，资金加权）")
    print("=" * 80)
    cost = d["当时最新价"].astype(float)
    combos = [
        ("全批", pd.Series(True, index=d.index)),
        ("未涨停", d["未涨停"]),
        ("未涨停 & 距涨停>=3%", d["未涨停"] & (d["距涨停%"] >= 3)),
        ("未涨停 & 高点回落<3%", d["未涨停"] & (d["高点回落%"] < 3)),
        ("未涨停 & 距涨停>=3% & 市值>=50亿", d["未涨停"] & (d["距涨停%"] >= 3) & (d["流通市值_亿"] >= 50)),
        ("未涨停 & 距涨停>=3% & 概念排名<=50", d["未涨停"] & (d["距涨停%"] >= 3)
         & (pd.to_numeric(d["所属概念最高排名名次"], errors="coerce") <= 50)),
    ]
    rows = []
    for nm, m in combos:
        g = d[m]
        if len(g) == 0:
            continue
        rows.append({"方案": nm, "笔数": len(g), "占比%": round(len(g) / len(d) * 100, 1),
                     "卖09:50": round(fund_ret(g, "px_09:50"), 3),
                     "卖10:00": round(fund_ret(g, "px_10:00"), 3),
                     "卖10:30": round(fund_ret(g, "px_10:30"), 3)})
    print(pd.DataFrame(rows).to_string(index=False))

    d.to_csv(ROOT / "data/candidate_pool/buy_shape_rows.csv", index=False, encoding="utf-8-sig")
    print("\n明细已写出 data/candidate_pool/buy_shape_rows.csv")


if __name__ == "__main__":
    main()
