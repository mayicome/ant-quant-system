# -*- coding: utf-8 -*-
"""验证「延迟买入的逆向选择」：

买入价固定为「14:40 最新价 + 0.01」的限价单。若报单晚了几分钟、股价已涨过该价，
就买不到——而被买不到的恰恰是继续走强的票，买得到的反而是回落的票。

检验：按「14:40 → 当期收盘」的价格漂移分组，看各组次日 10:30 的收益。
若漂移越高、次日收益越好，则延迟造成逆向选择。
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

FEE = 0.112  # 双边费用 %


def main() -> None:
    d = pd.read_csv(ROOT / "data" / "candidate_pool" / "buy_shape_rows.csv", encoding="utf-8-sig")
    d["选股日"] = d["选股日"].astype(str)
    d["code6"] = d["股票代码"].astype(str).str.zfill(6)
    d = d[d["px_10:30"].notna()].copy()
    print("样本 %d 笔，%d 天" % (len(d), d["选股日"].nunique()))

    # 补选股日收盘价
    cache: dict = {}
    closes, highs = [], []
    for _, r in d.iterrows():
        code, day = r["code6"], r["选股日"]
        if code not in cache:
            try:
                cache[code] = load_daily_dataframe(code)
            except Exception:
                cache[code] = None
        dl = cache[code]
        c = h = np.nan
        if dl is not None and not dl.empty:
            row = dl[dl["date"].astype(str) == day]
            if not row.empty:
                c = float(row.iloc[-1]["close"])
                h = float(row.iloc[-1]["high"])
        closes.append(c)
        highs.append(h)
    d["close_T"] = closes
    d["high_T"] = highs
    d = d[d["close_T"].notna()].copy()

    # 14:40 → 收盘 漂移
    d["漂移%"] = (d["close_T"] / d["当时最新价"] - 1) * 100
    # 次日 10:30 收益（以 14:40 价为买价基准，扣费）
    d["收益%"] = (d["px_10:30"] / d["当时最新价"] - 1) * 100 - FEE
    # 限价单能否成交：买价 = 14:40价 + 0.01，若期间最低价跌破买价才能成交
    # 近似：若收盘价已明显高于买价，则盘中可能一直没回到买价 → 视为买不到
    d["限价"] = d["当时最新价"] + 0.01
    d["收盘高于限价%"] = (d["close_T"] / d["限价"] - 1) * 100

    print("\n" + "=" * 70)
    print("【核心检验】按「14:40→当日收盘」的漂移分组，看次日 10:30 收益")
    print("=" * 70)
    bins = [-100, -1, -0.3, 0.3, 1, 100]
    labels = ["跌超1%", "跌0.3~1%", "基本持平", "涨0.3~1%", "涨超1%"]
    d["漂移档"] = pd.cut(d["漂移%"], bins=bins, labels=labels)
    g = d.groupby("漂移档", observed=True).apply(
        lambda x: pd.Series(
            {
                "笔数": len(x),
                "次日10:30收益%": x["收益%"].mean(),
                "中位%": x["收益%"].median(),
                "胜率%": (x["收益%"] > 0).mean() * 100,
            }
        ),
        include_groups=False,
    )
    print(g.round(2).to_string())

    # 相关性
    from scipy.stats import spearmanr

    rho, p = spearmanr(d["漂移%"], d["收益%"])
    print("\n漂移 vs 次日收益 的 spearman=%.3f (p=%.4f)" % (rho, p))

    # 分组汇总：上涨 vs 下跌
    up = d[d["漂移%"] > 0]
    dn = d[d["漂移%"] <= 0]
    print("\n【对照】")
    print("  尾盘继续涨的 %3d 笔：次日收益 %+.3f%%（胜率 %.1f%%）"
          % (len(up), up["收益%"].mean(), (up["收益%"] > 0).mean() * 100))
    print("  尾盘回落的   %3d 笔：次日收益 %+.3f%%（胜率 %.1f%%）"
          % (len(dn), dn["收益%"].mean(), (dn["收益%"] > 0).mean() * 100))
    print("  差 %.3f pct" % (up["收益%"].mean() - dn["收益%"].mean()))

    # 限价买不到的比例
    print("\n【限价单成交概率】买价 = 14:40价 + 0.01")
    for th in (0.3, 0.5, 1.0):
        n = (d["收盘高于限价%"] > th).sum()
        print("  收盘价高于限价 %.1f%% 以上（盘中大概率没回踩到买价）：%3d 笔 %.1f%%"
              % (th, n, n / len(d) * 100))

    # 只看新规则会买的 60 分以上
    d["评分"] = pd.to_numeric(d.get("买入评分"), errors="coerce")
    hi = d[d["评分"] >= 60]
    print("\n【60 分以上样本】%d 笔" % len(hi))
    if len(hi):
        print("  尾盘继续涨 %d 笔 次日 %+.3f%%；尾盘回落 %d 笔 次日 %+.3f%%"
              % ((hi["漂移%"] > 0).sum(),
                 hi.loc[hi["漂移%"] > 0, "收益%"].mean(),
                 (hi["漂移%"] <= 0).sum(),
                 hi.loc[hi["漂移%"] <= 0, "收益%"].mean()))

    out = ROOT / "data" / "_delay_adverse_rows.csv"
    d.to_csv(out, index=False, encoding="utf-8-sig")
    print("\n明细已存 %s" % out)


if __name__ == "__main__":
    main()
