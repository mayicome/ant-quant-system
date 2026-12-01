# -*- coding: utf-8 -*-
"""马总逻辑1买入：开盘前就能确定的四个判断。

实盘 run() 和股票池「检查」都调用这里，避免两套条件以后各改各的。
不看盘中现价是否已经跌破，也不下单。

1. 入场窗口：选股日当天不买，下一交易日起连续 entry_window 个交易日
2. 疑似除权：弹性版看日线开盘缺口；单点版走 should_block_buy_ex_div
3. 该腿已在 filled 集合里
4. 选股日之后、今天之前，窗口内日线最低价已经到过早盘均线
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, Optional, Tuple


def parse_date(v: Any) -> Optional[date]:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()[:10]
    try:
        return date.fromisoformat(s)
    except Exception:
        return None


def resolve_trade_date(params: Optional[Dict[str, Any]] = None) -> date:
    trade_d = parse_date((params or {}).get("backtest_trade_date"))
    if trade_d is None:
        trade_d = date.today()
    return trade_d


def entry_window_days(params: Optional[Dict[str, Any]] = None, default: int = 10) -> int:
    try:
        n = int((params or {}).get("entry_window_trading_days", default) or default)
    except (TypeError, ValueError):
        n = default
    return n if n >= 1 else 1


def ex_div_lookback(params: Optional[Dict[str, Any]] = None, default: int = 20) -> int:
    try:
        n = int((params or {}).get("ex_div_lookback", default) or default)
    except (TypeError, ValueError):
        n = default
    return n if n >= 1 else default


def filled_key_set(raw: Any) -> set:
    if isinstance(raw, dict):
        return set(str(k) for k, v in raw.items() if v)
    return set(str(x) for x in (raw or []) if x)


def leg_filled(leg_key: str, filled: Any) -> bool:
    return str(leg_key) in filled_key_set(filled) if not isinstance(filled, (set, frozenset)) else str(leg_key) in filled


def next_trading_day(d0: date) -> date:
    try:
        from strategy_generator_app.trading_calendar import next_trading_day_after

        nd = next_trading_day_after(d0)
        if nd is not None:
            return nd
    except Exception:
        pass
    try:
        from trading_calendar import next_trading_day_after as _n2

        nd = _n2(d0)
        if nd is not None:
            return nd
    except Exception:
        pass
    d = d0 + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def nth_trading_day(d0: date, n: int) -> date:
    """d0 为第 1 个交易日，返回第 n 个（含 d0）。"""
    if n <= 1:
        return d0
    try:
        from strategy_generator_app.trading_calendar import get_trading_dates_in_range_sorted

        lst = get_trading_dates_in_range_sorted(d0, d0 + timedelta(days=400))
        if lst and len(lst) >= n:
            return lst[n - 1]
    except Exception:
        pass
    try:
        from trading_calendar import get_trading_dates_in_range_sorted as _g2

        lst = _g2(d0, d0 + timedelta(days=400))
        if lst and len(lst) >= n:
            return lst[n - 1]
    except Exception:
        pass
    d = d0
    counted = 0
    while counted < n:
        if d.weekday() < 5:
            counted += 1
            if counted == n:
                return d
        d += timedelta(days=1)
    return d


def build_entry_ranges(
    sel_map: Dict[str, Any],
    entry_window: int,
    code6: Callable[[Any], str],
) -> Dict[str, Tuple[date, date]]:
    """选股日的下一交易日到第 entry_window 个交易日。算法与原先 run() 相同。"""
    out: Dict[str, Tuple[date, date]] = {}
    if not isinstance(sel_map, dict) or not sel_map:
        return out
    try:
        from strategy_generator_app.trading_calendar import get_trading_dates_in_range_sorted
    except Exception:
        try:
            from trading_calendar import get_trading_dates_in_range_sorted
        except Exception:
            get_trading_dates_in_range_sorted = None
    cal_list = None
    if get_trading_dates_in_range_sorted is not None:
        try:
            parsed = [parse_date(v) for v in sel_map.values()]
            parsed = [d for d in parsed if d is not None]
            if parsed:
                dmin = min(parsed)
                dmax = max(parsed)
                cal_list = get_trading_dates_in_range_sorted(
                    dmin, dmax + timedelta(days=400)
                )
        except Exception:
            cal_list = None
    for raw_k, raw_v in sel_map.items():
        c6k = code6(raw_k)
        sd = parse_date(raw_v)
        if not c6k or sd is None:
            continue
        if cal_list:
            after = [d for d in cal_list if d > sd]
            if not after:
                continue
            start_d = after[0]
            end_d = after[entry_window - 1] if len(after) >= entry_window else after[-1]
        else:
            start_d = next_trading_day(sd)
            end_d = nth_trading_day(start_d, entry_window)
        out[c6k] = (start_d, end_d)
    return out


def resolve_window(
    c6: str,
    code: Any,
    sel_map: Dict[str, Any],
    entry_ranges: Dict[str, Tuple[date, date]],
    entry_window: int,
    trade_d: date,
    alt_map: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[date], Optional[date], Optional[date], str, bool]:
    """返回 (选股日, 窗口起, 窗口止, 状态, 今天是否因窗口不挂)。

    没有选股日时不因窗口跳过，状态为 no_sel。状态还有 not_started / open / ended。
    """
    raw_sel = None
    if isinstance(sel_map, dict):
        raw_sel = sel_map.get(c6)
        if raw_sel in (None, "") and code is not None:
            raw_sel = sel_map.get(code)
    if raw_sel in (None, "") and isinstance(alt_map, dict):
        raw_sel = alt_map.get(c6)
        if raw_sel in (None, "") and code is not None:
            raw_sel = alt_map.get(code)
    sel_d = parse_date(raw_sel)
    win = entry_ranges.get(c6) if isinstance(entry_ranges, dict) else None
    if win is None:
        if sel_d is not None:
            start_d = next_trading_day(sel_d)
            end_d = nth_trading_day(start_d, entry_window)
        else:
            start_d = end_d = None
    else:
        start_d, end_d = win
    status = "no_sel"
    skip = False
    if sel_d is not None and start_d is not None and end_d is not None:
        if trade_d < start_d:
            status, skip = "not_started", True
        elif trade_d > end_d:
            status, skip = "ended", True
        else:
            status = "open"
    return sel_d, start_d, end_d, status, skip


def already_touched_ma(
    c6: str,
    sel_d: Optional[date],
    start_d: Optional[date],
    end_d: Optional[date],
    ma_period: int,
    trade_d: date,
) -> Tuple[bool, Optional[date]]:
    """日线已跌破则 (True, 触达日)。缺数据或异常时 (False, None)，调用方仍可挂。"""
    if sel_d is None or start_d is None or end_d is None:
        return False, None
    try:
        from utils.first_ma_touch import already_touched_ma_in_entry_window

        hit, touch_d = already_touched_ma_in_entry_window(
            c6,
            selection_date=sel_d,
            before_date=trade_d,
            ma_period=int(ma_period),
            entry_start=start_d,
            entry_end=end_d,
        )
        return bool(hit), touch_d
    except Exception:
        try:
            from first_ma_touch import already_touched_ma_in_entry_window as _fn  # type: ignore

            hit, touch_d = _fn(
                c6,
                selection_date=sel_d,
                before_date=trade_d,
                ma_period=int(ma_period),
                entry_start=start_d,
                entry_end=end_d,
            )
            return bool(hit), touch_d
        except Exception:
            return False, None


def elastic_ex_div_blocked(
    c6: str,
    name: str,
    trade_d: date,
    lookback: int,
) -> bool:
    """弹性买入：只看日线开盘缺口。异常时不拦截。"""
    try:
        from utils.ex_div_gap import has_ex_div_gap

        return bool(
            has_ex_div_gap(
                c6,
                stock_name=name,
                through_date=trade_d,
                lookback=lookback,
            )
        )
    except Exception:
        try:
            from ex_div_gap import has_ex_div_gap as _has2  # type: ignore

            return bool(
                _has2(
                    c6,
                    stock_name=name,
                    through_date=trade_d,
                    lookback=lookback,
                )
            )
        except Exception:
            return False


def single_ex_div_block(
    c6: str,
    name: str,
    trade_d: date,
    lookback: int,
    prices_row: Any = None,
) -> Tuple[bool, str]:
    """单点买入：日线缺口、行情昨收偏离、今开缺口。异常时不拦截。"""
    try:
        from utils.ex_div_gap import should_block_buy_ex_div

        blocked, reason = should_block_buy_ex_div(
            c6,
            stock_name=name,
            through_date=trade_d,
            lookback=lookback,
            prices_row=prices_row,
        )
        return bool(blocked), str(reason or "")
    except Exception:
        try:
            from ex_div_gap import should_block_buy_ex_div as _sb  # type: ignore

            blocked, reason = _sb(
                c6,
                stock_name=name,
                through_date=trade_d,
                lookback=lookback,
                prices_row=prices_row,
            )
            return bool(blocked), str(reason or "")
        except Exception:
            return False, ""


def ex_div_gap_date(
    c6: str,
    name: str,
    trade_d: date,
    lookback: int,
) -> Optional[date]:
    """只给检查列标注日期。拦截与否以 elastic_ex_div_blocked / single_ex_div_block 为准。"""
    try:
        from utils.ex_div_gap import find_ex_div_gap
    except Exception:
        try:
            from ex_div_gap import find_ex_div_gap  # type: ignore
        except Exception:
            return None
    try:
        hit, _gap, gap_d = find_ex_div_gap(
            c6,
            stock_name=name,
            through_date=trade_d,
            lookback=lookback,
        )
        return gap_d if hit else None
    except Exception:
        return None
