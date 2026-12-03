# -*- coding: utf-8 -*-
"""三种 10 万资金配置口径对比（合格线 60 分，次日 10:30 卖，按整手取整）。

A 动态分配：每天 10 万，够 2 只就各 5 万，只有 1 只就 all in 10 万
B 固定单只：只买第 1 名，每只 10 万
C 固定两只半仓：最多买 2 只，每只 5 万（只有 1 只时也只投 5 万，余下闲置）

用法：python tools/_score_capital_plans.py
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
FEE = 0.00112          # 双边合计
BUDGET = 100000.0      # 每日预算 10 万
MIN_SCORE = 60.0


def load() -> pd.DataFrame:
    d = pd.read_csv(ROOT / "data/candidate_pool/scored_rows.csv", encoding="utf-8-sig")
    d["当时最新价"] = pd.to_numeric(d["当时最新价"], errors="coerce")
    d["px_10:30"] = pd.to_numeric(d["px_10:30"], errors="coerce")
    d["总分"] = pd.to_numeric(d["总分"], errors="coerce")
    return d


def pick_today(g: pd.DataFrame, max_n: int) -> pd.DataFrame:
    return (g[g["总分"] >= MIN_SCORE].sort_values("总分", ascending=False).head(max_n))


def legs_for_plan(name: str, n_avail: int):
    """返回每只分配金额列表；None 表示该方案当天不买。"""
    if n_avail <= 0:
        return []
    if name == "A":
        k = min(n_avail, 2)
        return [BUDGET / k] * k
    if name == "B":
        return [BUDGET]          # 只买第 1 名
    if name == "C":
        k = min(n_avail, 2)
        return [BUDGET / 2] * k  # 最多 2 只，每只 5 万
    raise ValueError(name)


def simulate(d: pd.DataFrame, name: str):
    day_rows = []
    skipped_vol = 0
    for day, g in d.groupby("选股日"):
        cand = pick_today(g, 2)
        allocs = legs_for_plan(name, len(cand))
        if not allocs:
            day_rows.append({"选股日": day, "卖出日": None, "n": 0, "invested": 0.0,
                             "pnl": 0.0, "ret_on_budget": 0.0, "ret_on_invested": 0.0,
                             "detail": "空仓"})
            continue
        invested = pnl = 0.0
        parts = []
        for (_, r), amt in zip(cand.iterrows(), allocs):
            px_in, px_out = float(r["当时最新价"]), float(r["px_10:30"])
            if px_in <= 0 or px_out <= 0:
                continue
            vol = int(amt / px_in / 100) * 100
            if vol <= 0:
                skipped_vol += 1
                parts.append(f"{int(r['股票代码'])} 买不了1手")
                continue
            cost = vol * px_in
            gross = (px_out - px_in) * vol
            fee = (cost + vol * px_out) * FEE / 2
            invested += cost
            pnl += gross - fee
            parts.append("%s %.0f分 投%.0f 盈亏%+.0f" % (
                int(r["股票代码"]), r["总分"], cost, gross - fee))
        day_rows.append({
            "选股日": day, "卖出日": cand.iloc[0]["卖出日"] if not cand.empty else None,
            "n": len(allocs), "invested": invested, "pnl": pnl,
            "ret_on_budget": pnl / BUDGET * 100,
            "ret_on_invested": (pnl / invested * 100) if invested > 0 else 0.0,
            "detail": " | ".join(parts),
        })
    return pd.DataFrame(day_rows), skipped_vol


def summarize(name: str, df: pd.DataFrame, skipped: int) -> dict:
    trade = df[df["n"] > 0]
    pnl = df["pnl"].sum()
    rets = df["ret_on_budget"]
    invested_avg = trade["invested"].mean() if len(trade) else 0.0
    return {
        "方案": name,
        "有仓天": len(trade),
        "笔数": int(df["n"].sum()),
        "累计盈亏": pnl,
        "总收益(对10万)": pnl / BUDGET * 100,
        "日均收益": rets[rets != 0].mean() if len(trade) else 0.0,
        "正收益天": int((trade["pnl"] > 0).sum()),
        "最差单日": trade["ret_on_budget"].min() if len(trade) else 0.0,
        "单日波动": trade["ret_on_budget"].std() if len(trade) else 0.0,
        "平均占用资金": invested_avg,
        "资金利用率": invested_avg / BUDGET * 100 if BUDGET else 0.0,
        "买不了1手": skipped,
    }


PLAN_DESC = {
    "A": "动态分配：10万，2只各5万，1只全下",
    "B": "固定单只：只买第1名，10万",
    "C": "固定两只半仓：最多2只各5万（1只时余5万闲置）",
}


def main() -> None:
    d = load()
    out = {}
    print("=" * 118)
    print("逐日明细（每日预算 10 万，按整手取整后实际投入）")
    print("=" * 118)
    for name in ("A", "B", "C"):
        df, sk = simulate(d, name)
        out[name] = (df, sk)
        print(f"\n【{name}】{PLAN_DESC[name]}")
        for _, r in df.iterrows():
            if r["n"] == 0:
                continue
            print(f"  {r['选股日']}  {r['n']}只 投入{r['invested']:>8,.0f}  "
                  f"盈亏{r['pnl']:>+8,.0f}  对预算{r['ret_on_budget']:>+6.2f}%  "
                  f"对投入{r['ret_on_invested']:>+6.2f}%   {r['detail']}")

    print("\n" + "=" * 118)
    print("汇总对比")
    print("=" * 118)
    sums = [summarize(n, *out[n]) for n in ("A", "B", "C")]
    sdf = pd.DataFrame(sums)
    show = sdf[["方案", "有仓天", "笔数", "累计盈亏", "总收益(对10万)", "日均收益",
                "正收益天", "最差单日", "单日波动", "平均占用资金", "资金利用率", "买不了1手"]]
    print(show.to_string(index=False,
                         formatters={"累计盈亏": "{:+,.0f}".format,
                                     "总收益(对10万)": "{:+.3f}%".format,
                                     "日均收益": "{:+.3f}%".format,
                                     "最差单日": "{:+.3f}%".format,
                                     "单日波动": "{:.3f}%".format,
                                     "平均占用资金": "{:,.0f}".format,
                                     "资金利用率": "{:.1f}%".format}))

    print("\n" + "=" * 118)
    print("A vs B：同样是每天 10 万，分散 2 只 VS 集中 1 只（逐日差额，正=A 更好）")
    print("=" * 118)
    a, b = out["A"][0], out["B"][0]
    m = a.merge(b, on="选股日", suffixes=("_A", "_B"))
    m = m[m["n_A"] > 0]
    for _, r in m.iterrows():
        diff = r["pnl_A"] - r["pnl_B"]
        flag = "A赢" if diff > 0 else ("B赢" if diff < 0 else "平")
        print(f"  {r['选股日']}  A{r['pnl_A']:>+8,.0f}  B{r['pnl_B']:>+8,.0f}  "
              f"差{diff:>+8,.0f}  {flag}")
    print(f"  {'合计':<11} A{a['pnl'].sum():>+8,.0f}  B{b['pnl'].sum():>+8,.0f}  "
          f"差{(a['pnl'].sum()-b['pnl'].sum()):>+8,.0f}")

    print("\n" + "=" * 118)
    print("A vs C：A 在只有 1 只时 all in 10 万，C 只投 5 万（逐日差额，正=A 更好）")
    print("=" * 118)
    c = out["C"][0]
    m2 = a.merge(c, on="选股日", suffixes=("_A", "_C"))
    m2 = m2[m2["n_A"] > 0]
    for _, r in m2.iterrows():
        diff = r["pnl_A"] - r["pnl_C"]
        extra = ""
        if r["n_A"] == 1:
            extra = "  ← 单只日，A 全下 / C 半仓"
        print(f"  {r['选股日']}  A{r['pnl_A']:>+8,.0f}  C{r['pnl_C']:>+8,.0f}  "
              f"差{diff:>+8,.0f}{extra}")
    print(f"  {'合计':<11} A{a['pnl'].sum():>+8,.0f}  C{c['pnl'].sum():>+8,.0f}  "
          f"差{(a['pnl'].sum()-c['pnl'].sum()):>+8,.0f}")


if __name__ == "__main__":
    main()
