# -*- coding: utf-8 -*-
"""候选池特征 × 次日收益 归因分析。

输入端：
  data/candidate_pool/pool.csv                       汇总后的 14:40 候选池（含是否被买入）
  data/tsample/tsample_YYYYMMDD.csv                  次日各时点价格采样（QMT 回测日志提取）

输出：按单一特征分组的次日收益对比（资金加权、扣往返费），用于判断
「买入端哪个条件真正能筛掉次日必跌的票」。

用法：
  python tools/_analyze_buy_features.py
  python tools/_analyze_buy_features.py --tsample data/tsample/tsample_20261202.csv
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
FEE = 0.00112  # 往返 0.112%
SELL_CLOCKS = ["09:50", "10:00", "10:30", "14:56"]


def load_pool() -> pd.DataFrame:
    p = pd.read_csv(ROOT / "data/candidate_pool/pool.csv", encoding="utf-8-sig")
    p = p[p["被买入"] == True].copy()
    p["代码"] = p["股票代码"].astype(str).str.zfill(6)
    p["选股日"] = pd.to_datetime(p["选股日"]).dt.normalize()
    for c in ("硬_当时涨跌幅%", "硬_主力净流入_万元", "流通市值_亿", "前十个交易日最高涨幅",
              "所属行业最高排名名次", "所属概念最高排名名次", "MA5", "MA20", "当时最新价"):
        p[c] = pd.to_numeric(p[c], errors="coerce")
    return p


def load_tsample(path: Path) -> pd.DataFrame:
    s = pd.read_csv(path)
    s["代码"] = s["代码"].astype(str).str.zfill(6)
    s["日期"] = pd.to_datetime(s["日期"].astype(str), format="%Y%m%d")
    return s


def attach_next_tick(pool: pd.DataFrame, samp: pd.DataFrame) -> pd.DataFrame:
    """给每笔买入挂上「买入日之后最近一个有采样数据的交易日」的价格。"""
    by_code = {c: g.sort_values("日期") for c, g in samp.groupby("代码")}
    rows = []
    for _, r in pool.iterrows():
        g = by_code.get(r["代码"])
        if g is None:
            continue
        nxt = g[g["日期"] > r["选股日"]]
        if nxt.empty:
            continue
        s = nxt.iloc[0]
        d = r.to_dict()
        d["卖出日"] = s["日期"]
        d["持有日历日"] = (s["日期"] - r["选股日"]).days
        for col in samp.columns:
            if col.startswith("价_"):
                d["px_" + col[2:]] = float(s[col]) if pd.notna(s[col]) else np.nan
        d["mx"] = float(s.get("当日最高", np.nan)) if pd.notna(s.get("当日最高")) else np.nan
        d["lo"] = float(s.get("当日最低", np.nan)) if pd.notna(s.get("当日最低")) else np.nan
        d["pre"] = float(s.get("昨收", np.nan)) if pd.notna(s.get("昨收")) else np.nan
        rows.append(d)
    return pd.DataFrame(rows)


def fund_ret(df: pd.DataFrame, px_col: str) -> float:
    """资金加权收益率（扣往返费）。"""
    cost = df["当时最新价"].astype(float)
    vol = df["数量"].astype(float) if "数量" in df.columns else (df["实际买入金额"] / cost)
    amt = (cost * vol)
    px = df[px_col].astype(float)
    ok = (px > 0) & (cost > 0) & vol.notna()
    if not ok.any():
        return np.nan
    return float(((px[ok] - cost[ok]) * vol[ok]).sum() / amt[ok].sum()) * 100 - FEE * 100


def group_table(df: pd.DataFrame, label: str, bins, names) -> pd.DataFrame:
    """按某列分档，输出各档在 4 个卖点的收益。"""
    out = []
    for i, nm in enumerate(names):
        lo, hi = bins[i]
        m = df[(df[label] >= lo) & (df[label] < hi)]
        if len(m) == 0:
            continue
        row = {"分组": nm, "笔数": len(m)}
        for k in SELL_CLOCKS:
            row["卖" + k] = round(fund_ret(m, "px_" + k), 3)
        row["次日均涨幅%"] = round(((m["px_10:30"].astype(float) / m["pre"].astype(float)) - 1).mean() * 100, 2)
        out.append(row)
    return pd.DataFrame(out)


def flag_table(df: pd.DataFrame, col: str, yes: str = "是") -> pd.DataFrame:
    out = []
    v = df[col].fillna("空").astype(str).str.strip()
    for tag, mask in (("满足", v == yes), ("不满足", v != yes)):
        m = df[mask]
        if len(m) == 0:
            continue
        row = {"分组": tag, "笔数": len(m)}
        for k in SELL_CLOCKS:
            row["卖" + k] = round(fund_ret(m, "px_" + k), 3)
        out.append(row)
    return pd.DataFrame(out)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tsample", default="data/tsample/tsample_20261202.csv")
    ap.add_argument("--min-n", type=int, default=15, help="分组最少笔数，低于此不出表")
    args = ap.parse_args()

    pool = load_pool()
    samp = load_tsample(ROOT / args.tsample)
    df = attach_next_tick(pool, samp)
    df = df[df["持有日历日"] <= 6].copy()  # 只留真正的次日，剔除跨周末过远的异常
    print("候选池买入 %d 笔，能挂上次日采样 %d 笔（%.0f%%）" % (len(pool), len(df), len(df) / len(pool) * 100))
    print("卖出日 %d 个：%s ~ %s\n" % (
        df["卖出日"].nunique(), str(df["卖出日"].min())[:10], str(df["卖出日"].max())[:10]))

    base = {k: round(fund_ret(df, "px_" + k), 3) for k in SELL_CLOCKS}
    print("【基准】全批 %d 笔：%s" % (len(df), "  ".join("%s %+.3f%%" % (k, v) for k, v in base.items())))
    print()

    print("=" * 78)
    print("1) 买入时当日涨幅（14:40）")
    print("=" * 78)
    print(group_table(df, "硬_当时涨跌幅%",
                      [(0, 6.5), (6.5, 8), (8, 10), (10, 13), (13, 20), (20, 99)],
                      ["<6.5%", "6.5~8%", "8~10%", "10~13%", "13~20%", ">20%"]).to_string(index=False))

    print("\n" + "=" * 78)
    print("2) 主力净流入（万元）")
    print("=" * 78)
    print(group_table(df, "硬_主力净流入_万元",
                      [(0, 6000), (6000, 10000), (10000, 20000), (20000, 50000), (50000, 1e9)],
                      ["<6000万", "0.6~1亿", "1~2亿", "2~5亿", ">5亿"]).to_string(index=False))

    print("\n" + "=" * 78)
    print("3) 流通市值（亿）")
    print("=" * 78)
    print(group_table(df, "流通市值_亿",
                      [(0, 50), (50, 100), (100, 300), (300, 1000), (1000, 1e9)],
                      ["<50亿", "50~100亿", "100~300亿", "300~1000亿", ">1000亿"]).to_string(index=False))

    print("\n" + "=" * 78)
    print("4) 前十个交易日最高涨幅（买入时已涨多少）")
    print("=" * 78)
    print(group_table(df, "前十个交易日最高涨幅",
                      [(0, 5), (5, 8), (8, 10), (10, 15), (15, 99)],
                      ["<5%", "5~8%", "8~10%", "10~15%", ">15%"]).to_string(index=False))

    print("\n" + "=" * 78)
    print("5) 所属行业排名名次 / 概念排名名次")
    print("=" * 78)
    print(group_table(df, "所属行业最高排名名次",
                      [(0, 10), (10, 32), (32, 80), (80, 200), (200, 999)],
                      ["行业前10", "10~32", "32~80", "80~200", ">200"]).to_string(index=False))
    print()
    print(group_table(df, "所属概念最高排名名次",
                      [(0, 8), (8, 20), (20, 50), (50, 150), (150, 999)],
                      ["概念前8", "8~20", "20~50", "50~150", ">150"]).to_string(index=False))

    print("\n" + "=" * 78)
    print("6) 各软门槛 满足 / 不满足")
    print("=" * 78)
    for c in ("满足全部软门槛", "软_板块排名_满足", "软_前10日无大涨_满足",
              "软_价>MA5且MA20_满足", "软_当天未涨停_满足"):
        t = flag_table(df, c)
        if len(t) < 2:
            continue
        print("\n-- %s" % c)
        print(t.to_string(index=False))

    print("\n" + "=" * 78)
    print("7) 组合：软门槛全满足 / 涨幅低且主力大幅流入 / 前10日未大涨且未涨停")
    print("=" * 78)
    v_soft = df["满足全部软门槛"].fillna("").astype(str).str.strip() == "是"
    v_lowgainbig = (df["硬_当时涨跌幅%"] < 10) & (df["硬_主力净流入_万元"] >= 10000)
    v_calm = (df["前十个交易日最高涨幅"] < 8) & (df["软_当天未涨停_满足"].fillna("").astype(str).str.strip() == "是")
    combos = [("全批", pd.Series(True, index=df.index)),
              ("软门槛全满足", v_soft), ("涨幅<10%且流入>=1亿", v_lowgainbig),
              ("前10日<8%且未涨停", v_calm)]
    rows = []
    for nm, m in combos:
        g = df[m]
        if len(g) == 0:
            continue
        row = {"方案": nm, "笔数": len(g), "占比%": round(len(g) / len(df) * 100, 1)}
        for k in SELL_CLOCKS:
            row["卖" + k] = round(fund_ret(g, "px_" + k), 3)
        rows.append(row)
    print(pd.DataFrame(rows).to_string(index=False))

    out = ROOT / "data/candidate_pool/buy_feature_rows.csv"
    df.to_csv(out, index=False, encoding="utf-8-sig")
    print("\n明细已写出", out)


if __name__ == "__main__":
    main()
