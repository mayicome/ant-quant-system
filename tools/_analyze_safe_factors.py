# -*- coding: utf-8 -*-
"""只用「14:40 时点确知」的安全字段重做买入端分析。

被排除的字段（经核实含收盘后信息，属未来函数）：
  - 今日最高价 / 距当日最高 / 高点回落   ← quote.high 存的是全天最高（实测 96.8% 等于日线 high）
  - 当天未涨停 / 已触及涨停              ← 判断依据是全天最高价
  - 所属行业/概念排名、达标板块、软_板块排名 ← 板块榜 CSV 收盘后（15:32~17:17）才生成

保留的安全字段：
  - 当时最新价、硬_当时涨跌幅%（14:40 快照）
  - 硬_主力净流入_万元（东财 push2 实时累计）
  - 流通市值_亿
  - MA5 / MA20（用当时价替换当日收盘计算，见 _closes_list）
  - 前十个交易日最高涨幅（T-10~T-1）
  - 涨停价 / 距涨停%（昨收算出，静态）

用法：python tools/_analyze_safe_factors.py
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
FEE = 0.00112
CLOCKS = ("px_09:50", "px_10:00", "px_10:30", "px_14:56")


def fund_ret(df: pd.DataFrame, px_col: str = "px_10:30") -> float:
    if df.empty:
        return np.nan
    cost = df["当时最新价"].astype(float)
    vol = df["实际买入股数"].astype(float)
    px = df[px_col].astype(float)
    ok = (px > 0) & (cost > 0) & vol.notna()
    if not ok.any():
        return np.nan
    return float(((px[ok] - cost[ok]) * vol[ok]).sum() / (cost[ok] * vol[ok]).sum()) * 100 - FEE * 100


def rob(d: pd.DataFrame, mask: pd.Series, px="px_10:30") -> dict:
    g = d[mask]
    if g.empty:
        return {}
    byd = g.groupby("卖出日").apply(
        lambda x: pd.Series({"r": fund_ret(x, px), "amt": x["实际买入金额"].astype(float).sum()}),
        include_groups=False)
    contrib = byd["r"] * byd["amt"]
    rest = byd.drop(contrib.idxmax())
    w = (byd["r"] * byd["amt"]).sum() / byd["amt"].sum()
    w2 = (rest["r"] * rest["amt"]).sum() / rest["amt"].sum() if not rest.empty else np.nan
    return {"笔数": len(g), "收益率%": round(w, 3), "剔除最好日%": round(w2, 3),
            "天数": len(byd), "正收益天": int((byd["r"] > 0).sum())}


def load() -> pd.DataFrame:
    d = pd.read_csv(ROOT / "data/candidate_pool/buy_shape_rows.csv", encoding="utf-8-sig")
    d["代码"] = d["代码"].astype(str).str.zfill(6)
    for c in ("硬_当时涨跌幅%", "硬_主力净流入_万元", "流通市值_亿",
              "前十个交易日最高涨幅", "距涨停%", "涨停幅度%", "MA5", "MA20"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d["板20"] = d["代码"].astype(str).str.startswith(("300", "301", "688"))
    d["站上均线"] = d["软_价>MA5且MA20_满足"].fillna("").astype(str).str.strip() == "是"
    return d


def main() -> None:
    d = load()
    print("样本 %d 笔 / %d 天（卖出日计）| 全批 10:30 = %+.3f%%\n" % (len(d), d["卖出日"].nunique(), fund_ret(d)))

    print("=" * 96)
    print("A) 安全字段单因子（卖10:30，资金加权 %）")
    print("=" * 96)
    specs = [
        ("20%板", d["板20"], ~d["板20"]),
        ("市值>=100亿", d["流通市值_亿"] >= 100, d["流通市值_亿"] < 100),
        ("市值<50亿", d["流通市值_亿"] < 50, d["流通市值_亿"] >= 50),
        ("流入>=2亿", d["硬_主力净流入_万元"] >= 20000, d["硬_主力净流入_万元"] < 20000),
        ("涨幅>=10%", d["硬_当时涨跌幅%"] >= 10, d["硬_当时涨跌幅%"] < 10),
        ("前10日涨幅>=8%", d["前十个交易日最高涨幅"] >= 8, d["前十个交易日最高涨幅"] < 8),
        ("距涨停>=3%", d["距涨停%"] >= 3, d["距涨停%"] < 3),
        ("站上MA5&MA20", d["站上均线"], ~d["站上均线"]),
    ]
    rows = []
    for nm, mA, mB in specs:
        ra, rb = rob(d, mA), rob(d, mB)
        rows.append({"条件": nm, "满足n": ra.get("笔数"), "满足%": ra.get("收益率%"),
                     "不满足n": rb.get("笔数"), "不满足%": rb.get("收益率%"),
                     "差": round(ra.get("收益率%", np.nan) - rb.get("收益率%", np.nan), 2)})
    print(pd.DataFrame(rows).to_string(index=False))

    print("\n" + "=" * 96)
    print("B) 安全条件组合")
    print("=" * 96)
    combos = [
        ("全批", pd.Series(True, index=d.index)),
        ("20%板", d["板20"]),
        ("20%板 + 市值>=100亿", d["板20"] & (d["流通市值_亿"] >= 100)),
        ("20%板 + 流入>=1亿", d["板20"] & (d["硬_主力净流入_万元"] >= 10000)),
        ("20%板 + 流入>=2亿", d["板20"] & (d["硬_主力净流入_万元"] >= 20000)),
        ("20%板 + 市值>=100亿 + 流入>=1亿",
         d["板20"] & (d["流通市值_亿"] >= 100) & (d["硬_主力净流入_万元"] >= 10000)),
        ("市值>=100亿 + 流入>=2亿",
         (d["流通市值_亿"] >= 100) & (d["硬_主力净流入_万元"] >= 20000)),
        ("20%板 + 前10日>=8%", d["板20"] & (d["前十个交易日最高涨幅"] >= 8)),
    ]
    rows = []
    for nm, m in combos:
        r = rob(d, m)
        if not r:
            continue
        r["方案"] = nm
        rows.append(r)
    t = pd.DataFrame(rows)[["方案", "笔数", "收益率%", "剔除最好日%", "天数", "正收益天"]]
    print(t.to_string(index=False))

    print("\n" + "=" * 96)
    print("C) 最优安全组合的逐日表现")
    print("=" * 96)
    best = d["板20"] & (d["流通市值_亿"] >= 100) & (d["硬_主力净流入_万元"] >= 10000)
    g = d[best]
    rows = []
    for day, x in g.groupby("卖出日"):
        cost = x["当时最新价"].astype(float) * x["实际买入股数"].astype(float)
        pnl = ((x["px_10:30"].astype(float) - x["当时最新价"].astype(float))
               * x["实际买入股数"].astype(float)) - cost * FEE
        rows.append({"卖出日": str(day)[5:10], "笔数": len(x), "投入万": round(cost.sum() / 1e4, 1),
                     "盈亏元": round(pnl.sum()), "收益%": round(pnl.sum() / cost.sum() * 100, 2)})
    tt = pd.DataFrame(rows)
    print(tt.to_string(index=False))
    print("  合计 投入 %.0f 万  盈亏 %+.0f 元" % (tt["投入万"].sum(), tt["盈亏元"].sum()))

    print("\n" + "=" * 96)
    print("D) 各卖出时点（最优组合）")
    print("=" * 96)
    for c in ("px_09:35", "px_09:50", "px_10:00", "px_10:30", "px_11:00", "px_13:30", "px_14:56"):
        if c in d.columns:
            print("  卖 %-6s %+.3f%%" % (c[3:], fund_ret(g, c)))


if __name__ == "__main__":
    main()
