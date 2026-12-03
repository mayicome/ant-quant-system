# -*- coding: utf-8 -*-
"""汇总 ma_zong_intraday_candidates 下各日 *_1440.csv（14:40 落盘候选池），
并与实际买入成交明细对照，输出候选池全量快照与命中标记。

用法：
    python tools/collect_candidate_pool.py                # 汇总并打印统计
    python tools/collect_candidate_pool.py --out data/candidate_pool/pool.csv
"""
from __future__ import annotations

import argparse
import glob
import os
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
POOL_DIR = ROOT / "data" / "ma_zong_intraday_candidates"
BUY_CSV = ROOT / "history_data" / "马总盘中策略" / "12月1日" / "回测成交明细_全.csv"

NUM_COLS = [
    "硬_当时涨跌幅%", "硬_涨幅门槛%", "硬_主力净流入_万元",
    "软_板块排名_值", "软_主力净流入_值", "软_前10日无大涨_值",
    "流通市值_亿", "当时最新价", "MA5", "MA20",
    "前十个交易日最高涨幅", "所属行业最高排名名次", "所属概念最高排名名次",
]


def read_any(path: str) -> pd.DataFrame:
    """自动探测编码读 CSV。部分历史文件是 GBK。"""
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return pd.read_csv(path, encoding=enc, dtype=str)
        except UnicodeDecodeError:
            continue
    raise RuntimeError("无法解码: %s" % path)


def load_pool() -> pd.DataFrame:
    files = sorted(glob.glob(str(POOL_DIR / "*_1440.csv")))
    if not files:
        raise SystemExit("未找到 *_1440.csv")
    frames = []
    for f in files:
        d = read_any(f)
        d["_src"] = os.path.basename(f)
        frames.append(d)
    df = pd.concat(frames, ignore_index=True)
    df["股票代码"] = df["股票代码"].astype(str).str.strip().str.zfill(6)
    df["选股日"] = pd.to_datetime(
        df["选股日"].astype(str).str.strip().str.replace("/", "-", regex=False),
        errors="coerce",
    ).dt.normalize()
    for c in NUM_COLS:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def load_buys() -> pd.DataFrame:
    d = pd.read_csv(BUY_CSV)
    d = d[d["方向"] == "买入"].copy()
    d["股票代码"] = d["代码"].astype(str).str.zfill(6)
    d["日期"] = pd.to_datetime(d["日期"]).dt.normalize()
    if "选股日" in d.columns:
        d["选股日"] = pd.to_datetime(
            d["选股日"].astype(str).str.strip().str.replace("/", "-", regex=False),
            errors="coerce",
        ).dt.normalize()
    else:
        d["选股日"] = d["日期"]
    return d


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    pool = load_pool()
    buys = load_buys()

    buy_flag = buys.groupby(["股票代码", "日期"]).agg(
        实际买入股数=("数量", "sum"), 实际买入金额=("金额", "sum")
    ).reset_index()
    pool = pool.merge(buy_flag, left_on=["股票代码", "选股日"],
                      right_on=["股票代码", "日期"], how="left")
    pool["被买入"] = pool["实际买入股数"].notna()
    pool = pool.drop(columns=["日期"])

    days = sorted(pool["选股日"].unique())
    print("候选池：%d 行 / %d 只票 / %d 个选股日" % (len(pool), pool["股票代码"].nunique(), len(days)))
    print("日期覆盖：%s ~ %s" % (str(days[0])[:10], str(days[-1])[:10]))

    print("\n按日：候选数 / 被买入数 / 买入率")
    g = pool.groupby("选股日").agg(候选数=("股票代码", "nunique"), 被买入数=("被买入", "sum"))
    g["买入率%"] = (g["被买入数"] / g["候选数"] * 100).round(1)
    print(g.to_string())

    buy_days = set(buys["日期"].unique())
    pool_days = set(days)
    print("\n有买入但无 1440 候选的日期：" , sorted(str(x)[:10] for x in (buy_days - pool_days)))
    print("有 1440 候选但无买入的日期：", sorted(str(x)[:10] for x in (pool_days - buy_days)))

    in_pool_buys = buys.merge(pool[["股票代码", "选股日"]].drop_duplicates(),
                              on=["股票代码", "选股日"], how="inner")
    n_buy = buys.groupby(["股票代码", "选股日"]).ngroups
    n_hit = in_pool_buys.groupby(["股票代码", "选股日"]).ngroups
    print("\n实际买入 %d 笔（代码×日），其中能对上候选池 %d 笔（%.1f%%）" % (n_buy, n_hit, n_hit / n_buy * 100))

    print("\n候选池内「满足全部软门槛」分布：")
    soft = pool["满足全部软门槛"].fillna("空").astype(str).str.strip()
    print(soft.value_counts().to_string())
    print("\n软门槛逐项通过数（是 / 总）：")
    for c in ("软_板块排名_满足", "软_主力净流入_满足", "软_前10日无大涨_满足",
              "软_价>MA5且MA20_满足", "软_当天未涨停_满足"):
        if c in pool.columns:
            v = pool[c].fillna("空").astype(str).str.strip()
            print("  %-22s 是=%3d  否=%3d  空=%3d" % (c, (v == "是").sum(), (v == "否").sum(), (v == "空").sum()))

    if args.out:
        out = ROOT / args.out
        out.parent.mkdir(parents=True, exist_ok=True)
        pool.to_csv(out, index=False, encoding="utf-8-sig")
        print("\n已写出", out, out.stat().st_size, "bytes")


if __name__ == "__main__":
    main()
