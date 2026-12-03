# -*- coding: utf-8 -*-
"""用候选票自身的 14:40 实时价 vs 当日收盘价，量化「拖到 14:50/收盘才买」的成本。

逻辑：14:40 落盘时记录的是当时最新价；若延迟到 14:50 或收盘价成交，
成本就是 收盘价/14:40价 的差。再叠加次日 10:30 卖出收益，看最终影响。
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils.daily_cache_reader import load_daily_dataframe  # noqa: E402


def main() -> None:
    pool = pd.read_csv(ROOT / "data" / "candidate_pool" / "pool.csv", encoding="utf-8-sig")
    pool["选股日"] = pool["选股日"].astype(str)
    pool["code6"] = pool["股票代码"].astype(str).str.zfill(6)

    # 逐票取当日 close/high
    cache: dict = {}
    recs = []
    for _, r in pool.iterrows():
        code = r["code6"]
        day = r["选股日"]
        if code not in cache:
            try:
                cache[code] = load_daily_dataframe(code)
            except Exception:
                cache[code] = None
        dl = cache[code]
        if dl is None or dl.empty:
            continue
        row = dl[dl["date"].astype(str) == day]
        if row.empty:
            continue
        rr = row.iloc[-1]
        try:
            px1440 = float(r["当时最新价"])
        except Exception:
            continue
        if px1440 <= 0:
            continue
        recs.append(
            {
                "选股日": day,
                "code": code,
                "name": r["股票名称"],
                "px_1440": px1440,
                "close": float(rr["close"]),
                "high": float(rr["high"]),
                "涨跌幅%": r.get("硬_当时涨跌幅%"),
                "评分": r.get("买入评分"),
            }
        )

    df = pd.DataFrame(recs)
    print("=" * 74)
    print("可用样本 %d / %d（有 14:40 价且有当日日线）" % (len(df), len(pool)))
    print("=" * 74)

    # 1. 14:40 → 收盘 漂移
    drift = (df["close"] / df["px_1440"] - 1) * 100
    print("\n【1】14:40 实时价 → 当日收盘价 的漂移（正=尾盘继续涨，晚买更贵）")
    print("  均值 %+.3f%%   中位 %+.3f%%" % (drift.mean(), drift.median()))
    print("  继续上涨(晚买吃亏) %d 只 %.1f%%" % ((drift > 0).sum(), (drift > 0).mean() * 100))
    print("  尾盘回落(晚买占便宜) %d 只 %.1f%%" % ((drift < 0).sum(), (drift < 0).mean() * 100))
    print("  分位：p10 %+.2f%%  p25 %+.2f%%  p75 %+.2f%%  p90 %+.2f%%"
          % (drift.quantile(.1), drift.quantile(.25), drift.quantile(.75), drift.quantile(.9)))

    # 2. 尾盘拉升的极端情况
    print("\n【2】尾盘急拉（延迟买入会显著变贵）")
    for th in (1, 2, 3, 5):
        n = (drift >= th).sum()
        print("  收盘比 14:40 高 ≥%d%%：%3d 只 %.1f%%" % (th, n, n / len(df) * 100))

    # 3. 14:40 → 收盘 期间是否封涨停
    print("\n【3】14:40 到收盘之间封涨停（延迟买会买不到）")
    lim = df["high"] / df["px_1440"] - 1
    n_hi = (drift >= 8.5).sum()
    print("  收盘价较 14:40 涨 ≥8.5%%（基本等于封在涨停）：%d 只 %.1f%%" % (n_hi, n_hi / len(df) * 100))

    # 4. 按 14:40 时的「距最高回落」分组看漂移
    df["drop1440"] = (df["high"] - df["px_1440"]) / df["high"] * 100
    # 注意：high 是全天最高，可能含 14:40 之后的新高，故此处仅参考
    print("\n【4】按 14:40 当时涨跌幅分组，看尾盘漂移")
    df["涨跌幅%"] = pd.to_numeric(df["涨跌幅%"], errors="coerce")
    bins = [-100, 3, 6, 8, 10, 15, 100]
    labels = ["<3%", "3-6%", "6-8%", "8-10%", "10-15%", ">15%"]
    df["档"] = pd.cut(df["涨跌幅%"], bins=bins, labels=labels)
    g = df.groupby("档", observed=True).apply(
        lambda x: pd.Series(
            {
                "只数": len(x),
                "漂移均值%": ((x["close"] / x["px_1440"] - 1) * 100).mean(),
                "继续涨占比%": ((x["close"] > x["px_1440"]).mean() * 100),
            }
        ),
        include_groups=False,
    )
    print(g.round(2).to_string())

    # 5. 高分票的漂移（新规则实际会买的那些）
    df["评分"] = pd.to_numeric(df["评分"], errors="coerce")
    hi = df[df["评分"] >= 60]
    if len(hi):
        d2 = (hi["close"] / hi["px_1440"] - 1) * 100
        print("\n【5】60 分以上的票（新规则实际会买的）%d 只" % len(hi))
        print("  尾盘漂移 均值 %+.3f%%  中位 %+.3f%%" % (d2.mean(), d2.median()))
        print("  继续上涨 %d 只 %.1f%%，回落 %d 只 %.1f%%"
              % ((d2 > 0).sum(), (d2 > 0).mean() * 100, (d2 < 0).sum(), (d2 < 0).mean() * 100))

    out = ROOT / "data" / "_delay_drift_rows.csv"
    df.to_csv(out, index=False, encoding="utf-8-sig")
    print("\n明细已存 %s" % out)


if __name__ == "__main__":
    main()
