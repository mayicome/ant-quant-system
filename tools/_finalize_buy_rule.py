# -*- coding: utf-8 -*-
"""买入端筛子的最终评估：阈值敏感性、混杂因子、可落地方案对比。

用法：python tools/_finalize_buy_rule.py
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
    for c in ("硬_当时涨跌幅%", "硬_主力净流入_万元", "流通市值_亿",
              "前十个交易日最高涨幅", "距涨停%", "高点回落%", "涨停幅度%",
              "所属行业最高排名名次", "所属概念最高排名名次"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d["未涨停"] = d["软_当天未涨停_满足"].fillna("").astype(str).str.strip() == "是"
    d["板20"] = d["涨停幅度%"] > 15
    d["板块满足"] = d["软_板块排名_满足"].fillna("").astype(str).str.strip() == "是"
    return d


def rob(d: pd.DataFrame, mask: pd.Series) -> tuple:
    """全期收益、剔除最好日收益、天数、正收益天数。"""
    g = d[mask]
    if g.empty:
        return (np.nan,) * 4
    byd = g.groupby("卖出日").apply(
        lambda x: pd.Series({"r": fund_ret(x), "amt": x["实际买入金额"].astype(float).sum()}),
        include_groups=False)
    contrib = byd["r"] * byd["amt"]
    rest = byd.drop(contrib.idxmax())
    w = (byd["r"] * byd["amt"]).sum() / byd["amt"].sum()
    w2 = (rest["r"] * rest["amt"]).sum() / rest["amt"].sum() if not rest.empty else np.nan
    return w, w2, len(byd), (byd["r"] > 0).sum()


def main() -> None:
    d = load()
    print("样本 %d 笔 / %d 天 | 基准全批 卖10:30 = %+.3f%%\n" % (len(d), len(d), fund_ret(d)))

    print("=" * 90)
    print("A) 阈值敏感性：「14:40 现价距当日最高价」门槛")
    print("=" * 90)
    rows = []
    for thr in (0.3, 0.5, 0.8, 1.0, 1.5, 2.0, 3.0):
        m = d["高点回落%"] <= thr
        w, w2, nd, pos = rob(d, m)
        rows.append({"门槛<=": "%.1f%%" % thr, "笔数": int(m.sum()),
                     "占比%": round(m.sum() / len(d) * 100, 1),
                     "卖09:50": round(fund_ret(d[m], "px_09:50"), 2),
                     "卖10:30": round(w, 2), "卖14:56": round(fund_ret(d[m], "px_14:56"), 2),
                     "剔除最好日": round(w2, 2), "天数": nd, "正收益天": pos})
    print(pd.DataFrame(rows).to_string(index=False))

    print("\n" + "=" * 90)
    print("B) 混杂检查：收在高点(<=1%) 的票，其它特征是否也更好")
    print("=" * 90)
    hi = d["高点回落%"] <= 1.0
    cols = ["硬_当时涨跌幅%", "硬_主力净流入_万元", "流通市值_亿", "前十个交易日最高涨幅",
            "距涨停%", "所属行业最高排名名次", "所属概念最高排名名次"]
    rows = []
    for c in cols:
        rows.append({"特征": c,
                     "收在高点(58笔)中位": round(d.loc[hi, c].median(), 2),
                     "其余(226笔)中位": round(d.loc[~hi, c].median(), 2),
                     "差异倍数": round(d.loc[hi, c].median() / d.loc[~hi, c].median(), 2)
                     if d.loc[~hi, c].median() not in (0, np.nan) else np.nan})
    print(pd.DataFrame(rows).to_string(index=False))
    print("\n  未涨停占比：收在高点 %.0f%%  其余 %.0f%%" % (
        d.loc[hi, "未涨停"].mean() * 100, d.loc[~hi, "未涨停"].mean() * 100))
    print("  20%%板占比：收在高点 %.0f%%  其余 %.0f%%" % (
        d.loc[hi, "板20"].mean() * 100, d.loc[~hi, "板20"].mean() * 100))
    print("  板块满足占比：收在高点 %.0f%%  其余 %.0f%%" % (
        d.loc[hi, "板块满足"].mean() * 100, d.loc[~hi, "板块满足"].mean() * 100))

    print("\n" + "=" * 90)
    print("C) 在「收在高点」内部再叠条件，看是否还有增量（卖10:30）")
    print("=" * 90)
    base = hi
    subs = [
        ("收在高点", base),
        ("+未涨停", base & d["未涨停"]),
        ("+板块满足", base & d["板块满足"]),
        ("+市值>=50亿", base & (d["流通市值_亿"] >= 50)),
        ("+20%板", base & d["板20"]),
        ("+距涨停>=3%", base & (d["距涨停%"] >= 3)),
        ("+流入>=1亿", base & (d["硬_主力净流入_万元"] >= 10000)),
        ("+前10日涨幅>=8%", base & (d["前十个交易日最高涨幅"] >= 8)),
    ]
    rows = []
    for nm, m in subs:
        w, w2, nd, pos = rob(d, m)
        rows.append({"条件": nm, "笔数": int(m.sum()), "卖10:30": round(w, 2),
                     "剔除最好日": round(w2, 2), "天数": nd, "正收益天": pos})
    print(pd.DataFrame(rows).to_string(index=False))

    print("\n" + "=" * 90)
    print("D) 两个可落地方案（卖出 10:30 无条件清仓）")
    print("=" * 90)
    plans = [
        ("原方案：全买", pd.Series(True, index=d.index)),
        ("方案甲：只买收在高点", d["高点回落%"] <= 1.0),
        ("方案乙：排除「冲高回落+已涨停」", ~((d["高点回落%"] > 1.0) & (~d["未涨停"]))),
        ("方案丙：只买收在高点且未涨停", (d["高点回落%"] <= 1.0) & d["未涨停"]),
    ]
    rows = []
    for nm, m in plans:
        g = d[m]
        w, w2, nd, pos = rob(d, m)
        rows.append({
            "方案": nm, "笔数": len(g), "占原%": round(len(g) / len(d) * 100, 0),
            "日均笔数": round(len(g) / 17, 1),
            "卖10:30%": round(w, 2), "剔除最好日": round(w2, 2),
            "胜率%": round((((g["px_10:30"].astype(float) / g["当时最新价"].astype(float)) - 1
                            - FEE) > 0).mean() * 100, 1),
            "总盈亏万": round(((g["px_10:30"].astype(float) - g["当时最新价"].astype(float))
                           * g["实际买入股数"].astype(float)).sum() / 1e4, 1),
        })
    print(pd.DataFrame(rows).to_string(index=False))

    print("\n" + "=" * 90)
    print("E) 方案乙 的逐日表现（与全批对比，卖10:30）")
    print("=" * 90)
    planb = ~((d["高点回落%"] > 1.0) & (~d["未涨停"]))
    b = d.groupby("卖出日").apply(lambda x: pd.Series({
        "全批n": len(x), "全批%": fund_ret(x)}), include_groups=False)
    q = d[planb].groupby("卖出日").apply(lambda x: pd.Series({
        "方案乙n": len(x), "方案乙%": fund_ret(x)}), include_groups=False)
    out = b.join(q, how="left")
    out.index = [str(x)[5:10] for x in out.index]
    out["差"] = (out["方案乙%"] - out["全批%"]).round(2)
    print(out.round(2).to_string())


if __name__ == "__main__":
    main()
