# -*- coding: utf-8 -*-
"""基于时点采样（tsample CSV）在外部复算「次日了结 + 时间闸门 + 冲高分批」。

输入
----
1) data/tsample/tsample_YYYYMMDD.csv  （tools/extract_tsample_from_log.py 产出）
   每行 = 某票某交易日的时点价格快照：昨收 / 成本 / 当日高低 / 涨停价 / 各时点价 / 各时点前累计最高
2) 买入成交明细 CSV（回测成交明细_全.csv），提供 买入日 / 成本 / 数量

口径
----
每笔买入取「买入日之后的第一个采样日」= T+1，按不同卖法算单笔净收益率：
  普通卖法：到达某时点仍未触发条件 → 该时点价成交
  冲高分批：累计最高触及 prev*(1+g) → 三分之一在该触发价成交
费用：默认往返 0.112%（与既有复盘口径一致），可用 --fee 覆盖。

用法
----
  python tools/_analyze_tsample_gate.py --tsample data/tsample/tsample_20261202.csv \
      --buy "history_data/马总盘中策略/12月1日/回测成交明细_全.csv"
  python tools/_analyze_tsample_gate.py ... --grid    # 扫多组闸门/阈值
"""
from __future__ import annotations

import argparse
import itertools
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
GATES = ["09:50", "10:00", "10:30", "11:00"]
LATE = "14:56"
SURGE_LEVELS = (0.04, 0.06, 0.08)


def load_buy(path: Path) -> pd.DataFrame:
    d = pd.read_csv(path)
    d = d[d["方向"] == "买入"].copy()
    d["代码"] = d["代码"].astype(str).str.zfill(6)
    agg = (
        d.groupby(["代码", "选股日"], as_index=False)
        .agg(买入日=("日期", "min"), 数量=("数量", "sum"), 金额=("金额", "sum"))
    )
    agg["成本"] = agg["金额"] / agg["数量"]
    agg["买入日"] = pd.to_datetime(agg["买入日"])
    return agg


def load_tsample(path: Path) -> pd.DataFrame:
    d = pd.read_csv(path)
    d["代码"] = d["代码"].astype(str).str.zfill(6)
    # 采样日志里的日期是 20261028 这种 int，直接 to_datetime 会被当纳秒
    d["日期"] = pd.to_datetime(d["日期"].astype(str), format="%Y%m%d", errors="coerce")
    return d


def attach_t1(buy: pd.DataFrame, samp: pd.DataFrame) -> pd.DataFrame:
    """每笔买入 → 买入日之后最近的采样行（即 T+1）。"""
    out = []
    for _, r in buy.iterrows():
        cand = samp[(samp["代码"] == r["代码"]) & (samp["日期"] > r["买入日"])]
        if cand.empty:
            out.append({**r.to_dict(), "_has_t1": False})
            continue
        row = cand.sort_values("日期").iloc[0].to_dict()
        row.update({k: r[k] for k in ("代码", "买入日", "数量", "金额", "成本", "选股日")})
        row["_buy_code"] = r["代码"]
        row["_has_t1"] = True
        out.append(row)
    return pd.DataFrame(out)


def _px(row: pd.Series, hm: str) -> float:
    v = row.get("价_" + hm)
    try:
        v = float(v)
    except Exception:
        return 0.0
    return v if v > 0 else 0.0


def sim_plain(row: pd.Series, gate: Optional[str], thr: float, late: str = LATE) -> float:
    """闸门版：gate 时刻涨幅 < thr 就 gate 价全卖，否则 late 价卖。gate=None 即纯 late。"""
    pre = float(row["昨收"] or 0)
    late_px = _px(row, late)
    if pre <= 0 or late_px <= 0:
        return float("nan")
    if gate:
        g = _px(row, gate)
        if g <= 0:
            g = late_px
        if g / pre - 1.0 < thr:
            return g
    return late_px


def sim_surge(row: pd.Series, gate: Optional[str], thr: float, late: str = LATE) -> float:
    """闸门 + 冲高 4/6/8 各三分之一。用「该时点前累计最高」判断是否触及。

    触及顺序按时点推进；触及价 = prev*(1+g)，不足量按剩余仓位折算。
    """
    pre = float(row["昨收"] or 0)
    if pre <= 0:
        return float("nan")
    if gate:
        g = _px(row, gate)
        if g > 0 and g / pre - 1.0 < thr:
            return g
    remaining = 1.0
    acc = 0.0
    used = set()
    for hm in GATES + ["10:45", "11:00", "11:30", "13:00", "13:30", "14:00", "14:30", "14:45", "14:50"]:
        hi = row.get("高_" + hm)
        try:
            hi = float(hi)
        except Exception:
            continue
        for lv in SURGE_LEVELS:
            if lv in used:
                continue
            if hi >= pre * (1 + lv) - 1e-9:
                part = 1.0 / 3.0 if remaining > 1.0 / 3.0 else remaining
                acc += part * pre * (1 + lv)
                remaining -= part
                used.add(lv)
        if remaining <= 1e-9:
            break
    late_px = _px(row, late)
    if late_px <= 0:
        return float("nan")
    acc += remaining * late_px
    return acc


def summarize(name: str, rets: List[float], fee: float,
              amount: Optional[pd.Series] = None,
              pnl: Optional[pd.Series] = None) -> Dict[str, Any]:
    s = pd.Series(rets).dropna()
    if s.empty:
        return {"方案": name, "笔数": 0}
    net = s - fee
    fund = float("nan")
    if amount is not None and pnl is not None:
        amt = float(pd.Series(amount).fillna(0).sum())
        if amt > 0:
            fund = float(pd.Series(pnl).fillna(0).sum()) / amt * 100.0 - fee * 100.0
    return {
        "方案": name,
        "笔数": int(len(s)),
        "资金回报%": round(fund, 4) if fund == fund else None,
        "等权净%": round(float(net.mean()) * 100, 4),
        "胜率%": round(float((net > 0).mean()) * 100, 2),
        "中位%": round(float(net.median()) * 100, 4),
        "最差%": round(float(net.min()) * 100, 2),
        "最好%": round(float(net.max()) * 100, 2),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tsample", required=True)
    ap.add_argument("--buy", required=True)
    ap.add_argument("--fee", type=float, default=0.00112, help="往返费用，默认 0.112%%")
    ap.add_argument("--grid", action="store_true")
    args = ap.parse_args()

    buy = load_buy(Path(args.buy))
    samp = load_tsample(Path(args.tsample))
    df = attach_t1(buy, samp)
    n_all, n_ok = len(df), int(df["_has_t1"].sum())
    print("买入 %d 笔；有 T+1 采样 %d 笔（缺 %d）" % (n_all, n_ok, n_all - n_ok))
    df = df[df["_has_t1"]].copy()
    # 成本以采样行里的 cost 为准（回测真实建仓成本），缺失才用 CSV 均价
    cost = df["成本"].astype(float)
    cost = cost.where(cost > 0, df["成本"].astype(float))

    rows = []
    for gate in [None] + GATES:
        for thr in ([0.0, 0.02, 0.03] if not args.grid else [0.0, 0.01, 0.02, 0.03, 0.05]):
            for kind, fn in (("纯尾盘", sim_plain), ("冲高分批", sim_surge)):
                if gate is None and thr != 0.0:
                    continue
                px = df.apply(lambda r: fn(r, gate, thr), axis=1)
                rets = (px / cost - 1.0).tolist()
                vol = df["数量"].astype(float)
                amt = cost * vol
                pnl = (px - cost) * vol
                label = "%s%s" % (
                    "无闸门" if gate is None else "闸门%s<%.0f%%" % (gate, thr * 100),
                    "" if kind == "纯尾盘" else "+分批",
                )
                rows.append(summarize(label, rets, args.fee, amount=amt, pnl=pnl))
    res = pd.DataFrame(rows)
    print(res.to_string(index=False))
    out = ROOT / "data" / "tsample" / "gate_sim.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    res.to_csv(out, index=False, encoding="utf-8-sig")
    print("\n写出 %s" % out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
