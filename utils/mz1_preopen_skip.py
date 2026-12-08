# -*- coding: utf-8 -*-
"""马总逻辑1开盘前即可确定的跳过检查。

覆盖两份买入策略（参数、窗口、已成交腿、除权函数各自按其 run()）：
- 弹性：strategy_mz1_ma1020_half（规则名「马总1-跌破MA10/MA20」）
- 单点：strategy_dacdcef1（规则名「马总1单点-跌破MA10/MA20」）
腿键均为 code:MA10 / code:MA20，与各自 run() 里 leg_key 一致。

与对应 strategy_code 的 run() 对下列条件的判断保持一致（不看今日盘中现价，
也不请求 MiniQMT / xtdata）：

1. 已出买入窗口（选股日当天不买，从下一交易日起连续
   entry_window_trading_days，默认 10；未开窗今天同样不会挂，
   但股票池「检查」不因此勾选，避免被当成可以删除）
2. 近 ex_div_lookback（默认 20）交易日疑似除权 → 整只不再挂
3. 该腿已买过（params._filled_legs 与 data/filled_legs.json 合并，
   与生成策略注入 _filled_legs 的来源一致；不连 QMT 做持仓对账）
4. 基准日之前，窗口内日线已出现最低价跌破早盘均线
   （utils.first_ma_touch.already_touched_ma_in_entry_window）

基准日（trade_date）怎么取：
- 显式传 trade_date / params.backtest_trade_date → 原样使用；
- 否则按「盘后为次日选股」自动切换：
  · 交易日 15:00 前（盘前/盘中）→ 今天；
  · 交易日 15:00 后，且当日日线已同步到 daily_cache → 下一交易日；
  · 交易日 15:00 后但当日日线尚未同步 → 暂按今天，并在结果里提示重新检查；
  · 非交易日 → 下一交易日。
生成侧仍用 mz1_buy_gates.resolve_trade_date（date.today()），本模块的盘后切换只影响「检查」。
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

# 与弹性版 / 单点版 run() 中 LEG_SPECS 一致（leg_id 同为 MA10/MA20，规则名不同）
LEG_SPECS = (
    ("MA10", "10日", "马总1-跌破MA10", 10),
    ("MA20", "20日", "马总1-跌破MA20", 20),
)
SINGLE_LEG_SPECS = (
    ("MA10", "10日", "马总1单点-跌破MA10", 10),
    ("MA20", "20日", "马总1单点-跌破MA20", 20),
)

MZ1_STRATEGY_ID = "strategy_mz1_ma1020_half"
MZ1_STRATEGY_NAME = "买：马总逻辑1-涨停后跌破MA10/20各1/2"
MZ1_SINGLE_STRATEGY_ID = "strategy_dacdcef1"
MZ1_SINGLE_STRATEGY_NAME = "买：马总逻辑1-涨停后跌破MA10/20各1/2-单点"


def is_mz1_single_buy_strategy(
    *,
    strategy_id: Any = "",
    name: Any = "",
    strategy_code: Any = "",
    params: Any = None,
    engine: Any = None,
    profile: Any = None,
) -> bool:
    """是否为马总逻辑1「单点」买入策略。engine 有值时不再看名字。"""
    _ = params
    from utils.strategy_engine import ENGINE_MZ1_BUY, PROFILE_MA_SINGLE, resolve_engine

    eng, prof = resolve_engine(strategy_id=strategy_id, engine=engine, profile=profile)
    if eng:
        return eng == ENGINE_MZ1_BUY and prof == PROFILE_MA_SINGLE
    sid = str(strategy_id or "").strip()
    if sid == MZ1_SINGLE_STRATEGY_ID:
        return True
    nm = str(name or "").strip()
    if nm == MZ1_SINGLE_STRATEGY_NAME:
        return True
    if "马总逻辑1" in nm and "跌破MA10" in nm and "MA20" in nm and "单点" in nm:
        return True
    code = str(strategy_code or "")
    if "马总1单点-跌破MA10" in code and "马总1单点-跌破MA20" in code:
        return True
    return False


def is_mz1_elastic_buy_strategy(
    *,
    strategy_id: Any = "",
    name: Any = "",
    strategy_code: Any = "",
    params: Any = None,
    engine: Any = None,
    profile: Any = None,
) -> bool:
    """是否为马总逻辑1「弹性 / best_buy」买入策略（不含单点）。engine 有值时不再看名字。"""
    from utils.strategy_engine import ENGINE_MZ1_BUY, PROFILE_MA_ELASTIC, resolve_engine

    eng, prof = resolve_engine(strategy_id=strategy_id, engine=engine, profile=profile)
    if eng:
        return eng == ENGINE_MZ1_BUY and prof == PROFILE_MA_ELASTIC
    if is_mz1_single_buy_strategy(
        strategy_id=strategy_id, name=name, strategy_code=strategy_code, params=params
    ):
        return False
    sid = str(strategy_id or "").strip()
    if sid == MZ1_STRATEGY_ID:
        return True
    nm = str(name or "").strip()
    if nm == MZ1_STRATEGY_NAME:
        return True
    if "马总逻辑1" in nm and "跌破MA10" in nm and "MA20" in nm:
        return True
    code = str(strategy_code or "")
    if "马总1-跌破MA10" in code and "马总1-跌破MA20" in code:
        return True
    return False


def is_mz1_buy_strategy(
    *,
    strategy_id: Any = "",
    name: Any = "",
    strategy_code: Any = "",
    params: Any = None,
    engine: Any = None,
    profile: Any = None,
) -> bool:
    """弹性版或单点版：股票池「检查」都可按各自 run() 的开盘前条件核对。开盘买入不算。"""
    kw = dict(
        strategy_id=strategy_id,
        name=name,
        strategy_code=strategy_code,
        params=params,
        engine=engine,
        profile=profile,
    )
    return is_mz1_single_buy_strategy(**kw) or is_mz1_elastic_buy_strategy(**kw)


def resolve_mz1_pool_check_variant(
    *,
    strategy_id: Any = "",
    name: Any = "",
    strategy_code: Any = "",
    params: Any = None,
    variant: Any = None,
    engine: Any = None,
    profile: Any = None,
) -> str:
    """返回 'single' 或 'elastic'。显式 variant 优先；有 engine 时按 profile。"""
    raw = str(variant or "").strip().lower()
    if raw in ("single", "elastic"):
        return raw
    if is_mz1_single_buy_strategy(
        strategy_id=strategy_id,
        name=name,
        strategy_code=strategy_code,
        params=params,
        engine=engine,
        profile=profile,
    ):
        return "single"
    return "elastic"


def leg_specs_for_variant(variant: str):
    if str(variant or "").strip().lower() == "single":
        return SINGLE_LEG_SPECS
    return LEG_SPECS


def _parse_d(v: Any) -> Optional[date]:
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


def _code6(c: Any) -> str:
    s = str(c or "").strip()
    if "." in s:
        s = s.split(".", 1)[0]
    if s.isdigit():
        return s.zfill(6)
    digits = "".join(ch for ch in s if ch.isdigit())
    if not digits:
        return ""
    return digits.zfill(6)[-6:]


def _next_td(d0: date) -> date:
    """与 run() 相同，走 mz1_buy_gates.next_trading_day。"""
    from utils.mz1_buy_gates import next_trading_day

    return next_trading_day(d0)


def _nth_td(d0: date, n: int) -> date:
    """与 run() 相同，走 mz1_buy_gates.nth_trading_day。"""
    from utils.mz1_buy_gates import nth_trading_day

    return nth_trading_day(d0, n)


def resolve_trade_date(params: Optional[Dict[str, Any]] = None) -> date:
    """与 run() 一致：有 backtest_trade_date 用它，否则 date.today()。

    「检查」不用它，用 resolve_check_trade_date（盘后自动切下一交易日）。
    """
    trade_d = _parse_d((params or {}).get("backtest_trade_date"))
    if trade_d is None:
        trade_d = date.today()
    return trade_d


# 收盘小时（15:00 起算盘后）：之后的「检查」默认服务次日选股
MARKET_CLOSE_HOUR = 15
# 判定「当日日线已同步」的 CSV 数量门槛。A 股约 5000 只，取 100 避免个别先落盘误判为全量。
_DAILY_READY_MIN_CODES = 100
_DAILY_READY_CACHE: Dict[str, bool] = {}


def _is_trading_day(d: date) -> bool:
    """d 是否交易日；日历不可用时退回周一至周五。"""
    try:
        from strategy_generator_app.trading_calendar import (
            get_trading_dates_in_range_sorted,
        )

        return bool(get_trading_dates_in_range_sorted(d, d))
    except Exception:
        pass
    try:
        from trading_calendar import (  # type: ignore
            get_trading_dates_in_range_sorted as _g2,
        )

        return bool(_g2(d, d))
    except Exception:
        return d.weekday() < 5


def _next_trading_day_after(d: date) -> date:
    try:
        from utils.mz1_buy_gates import next_trading_day

        return next_trading_day(d)
    except Exception:
        d2 = d + timedelta(days=1)
        while d2.weekday() >= 5:
            d2 += timedelta(days=1)
        return d2


def _daily_ready_for(day: date) -> bool:
    """当日日线是否已同步到 daily_cache。

    优先看 manifest.sync_trade_date + ok_count（秒级）；用它兜不住的
    （manifest 还没更新到该日）再数 CSV 末行日期（扫全目录，约 2 秒）。
    ok_count 要求覆盖一半以上，避免同步刚起步就误判为「已就绪」。
    """
    key = day.isoformat()
    if key in _DAILY_READY_CACHE:
        return _DAILY_READY_CACHE[key]
    ok = False
    try:
        from utils.daily_cache_reader import load_manifest

        mf = load_manifest() or {}
        if str(mf.get("sync_trade_date") or "")[:10] == key:
            try:
                ok_n = int(mf.get("ok_count") or 0)
                uni_n = int(mf.get("universe_count") or 0)
            except (TypeError, ValueError):
                ok_n, uni_n = 0, 0
            if ok_n >= max(_DAILY_READY_MIN_CODES, int(uni_n * 0.5)):
                ok = True
    except Exception:
        ok = False
    if not ok:
        try:
            from utils.daily_cache_reader import count_codes_with_day

            ok = int(count_codes_with_day(key) or 0) >= _DAILY_READY_MIN_CODES
        except Exception:
            ok = False
    _DAILY_READY_CACHE[key] = ok
    return ok


def _last_daily_date(c6: str) -> Optional[date]:
    """该票 daily_cache 末行日期；读不到返回 None。仅用于结果里标注数据截至。"""
    try:
        from utils.daily_cache_reader import csv_path_for_code

        p = csv_path_for_code(c6)
    except Exception:
        return None
    if not p or not os.path.isfile(p):
        return None
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 400))
            tail = f.read().decode("utf-8", "replace").strip().splitlines()
        for line in reversed(tail):
            if not line:
                continue
            d = _parse_d(line.split(",")[0][:10])
            if d is not None:
                return d
    except OSError:
        return None
    return None


def resolve_check_trade_date(
    params: Optional[Dict[str, Any]] = None,
    *,
    now: Optional[datetime] = None,
    project_root: Optional[str] = None,
) -> Tuple[date, str, str]:
    """「检查」用基准日：盘后/非交易日自动切到下一交易日。

    返回 (基准日, 依据说明, 提示)。提示非空时应在界面上展示。
    生成侧不受影响，仍用 resolve_trade_date / mz1_buy_gates.resolve_trade_date。
    """
    _ = project_root
    override = _parse_d((params or {}).get("backtest_trade_date"))
    if override is not None:
        return override, "指定日期（backtest_trade_date）", ""
    now = now or datetime.now()
    today = now.date()
    if not _is_trading_day(today):
        nd = _next_trading_day_after(today)
        return nd, "今天 %s 非交易日，取下一交易日" % today.isoformat(), ""
    if now.hour < MARKET_CLOSE_HOUR:
        return today, "交易日内、15:00 前，按今天", ""
    if _daily_ready_for(today):
        nd = _next_trading_day_after(today)
        return (
            nd,
            "%s 已收盘且当日日线已同步，按下一交易日" % today.isoformat(),
            "",
        )
    return (
        today,
        "盘后但当日日线未同步，暂按今天",
        "今日（%s）日线还没同步到本地，本次结果未包含今日走势；"
        "等日线同步完成后再点「检查」，即可得到下一交易日口径。" % today.isoformat(),
    )


def merge_filled_leg_keys(
    params: Optional[Dict[str, Any]] = None,
    project_root: Optional[str] = None,
) -> Set[str]:
    """合并策略 params._filled_legs 与 data/filled_legs.json。

    与生成策略时注入 params._filled_legs 的来源一致；
    不查询 QMT 持仓，因此不做「可用<100 则清腿」对账。
    """
    disk_legs: Set[str] = set()
    try:
        from utils.filled_legs import load_leg_keys

        disk_legs = set(load_leg_keys(project_root) or [])
    except Exception:
        try:
            from filled_legs import load_leg_keys as _lk  # type: ignore

            disk_legs = set(_lk(project_root) or [])
        except Exception:
            disk_legs = set()
    cur = (params or {}).get("_filled_legs") or []
    if isinstance(cur, dict):
        merged = set(str(k) for k, v in cur.items() if v) | disk_legs
    else:
        merged = set(str(x) for x in cur if x) | disk_legs
    return merged


def drop_closed_filled_legs(
    filled: Iterable[str],
    *,
    project_root: Optional[str] = None,
    positions: Optional[Dict[str, Any]] = None,
) -> Set[str]:
    """剔除已平仓票的残留腿键，避免"检查"误报"已买过"。

    已平仓判据（任一成立即剔除，均无证据则保留，保守防误放行）：
    A. 账本 meta 里该代码卖出量 >= 买入量（有买有卖且已对冲完）；
    B. 持仓快照里明确出现该代码且 volume < 100（系统已确认空仓）。
    快照缺票 + 账本无卖出记录 → 保留（可能只是取不到持仓）。
    """
    out = set(str(x) for x in (filled or []) if x)
    if not out:
        return out

    def _leg_c6(leg: str) -> str:
        # 腿键 code:MA10 / code:MA20 / code:YYYYMMDD；先取冒号前代码
        # （直接 _code6 整串会把 MA20 的 20 拼进去 -> 037720）
        return _code6(str(leg).split(":", 1)[0])

    # 判据 A：账本 meta 买卖对冲
    closed_by_book: Set[str] = set()
    if project_root:
        try:
            from utils.filled_legs import load_all

            meta = (load_all(project_root) or {}).get("meta") or {}
            buy_vol: Dict[str, int] = {}
            sell_vol: Dict[str, int] = {}
            for k, v in meta.items():
                c6 = _leg_c6(k)
                if not c6 or not isinstance(v, dict):
                    continue
                try:
                    vol = int(v.get("volume") or 0)
                except (TypeError, ValueError):
                    vol = 0
                side = str(v.get("side") or "")
                if side == "buy":
                    buy_vol[c6] = buy_vol.get(c6, 0) + vol
                elif side == "sell":
                    sell_vol[c6] = sell_vol.get(c6, 0) + vol
            closed_by_book = {c for c, b in buy_vol.items() if b > 0 and sell_vol.get(c, 0) >= b}
        except Exception:
            pass

    # 判据 B：持仓快照明确 volume<100
    pos_map: Dict[str, int] = {}
    if positions is None and project_root:
        try:
            rp = os.path.join(str(project_root), "data", "results.json")
            with open(rp, "r", encoding="utf-8") as f:
                positions = (json.load(f).get("positions") or {})
        except Exception:
            positions = None
    for k, v in (positions or {}).items():
        c6 = _code6(k)
        if not c6:
            continue
        try:
            vol = int(float(v.get("volume") or v.get("can_use_volume") or 0)) if isinstance(v, dict) else int(float(v or 0))
        except (TypeError, ValueError):
            vol = 0
        pos_map[c6] = max(pos_map.get(c6, 0), vol)

    drop: Set[str] = set()
    for leg in out:
        c6 = _leg_c6(leg)
        if c6 in closed_by_book:
            drop.add(leg)
        elif c6 in pos_map and pos_map[c6] < 100:
            drop.add(leg)
    if drop:
        out -= drop
    return out


def _entry_range_by_code(
    sel_map: Dict[str, Any],
    entry_window: int,
) -> Dict[str, Tuple[date, date]]:
    """预计算每只股票入场窗口，与 run() 共用 mz1_buy_gates.build_entry_ranges。"""
    from utils.mz1_buy_gates import build_entry_ranges

    return build_entry_ranges(sel_map or {}, entry_window, _code6)


def _already_touched(
    c6: str,
    sel_d: Optional[date],
    start_d: Optional[date],
    end_d: Optional[date],
    ma_period: int,
    trade_d: date,
) -> Tuple[bool, Optional[date]]:
    """与 run() 共用 mz1_buy_gates.already_touched_ma。"""
    from utils.mz1_buy_gates import already_touched_ma

    return already_touched_ma(c6, sel_d, start_d, end_d, ma_period, trade_d)


def _parse_ex_div_day(reason: Any) -> Optional[date]:
    s = str(reason or "")
    key = "day="
    if key not in s:
        return None
    raw = s.split(key, 1)[1].strip().replace("gap=", " ").split()[0]
    return _parse_d(raw[:10])


def _has_ex_div(
    c6: str,
    name: str,
    trade_d: date,
    lookback: int,
    *,
    variant: str = "elastic",
) -> Tuple[bool, Optional[date]]:
    """与对应 run() 共用除权判断。检查不拉行情，单点版 prices_row 不传。"""
    from utils.mz1_buy_gates import (
        elastic_ex_div_blocked,
        ex_div_gap_date,
        single_ex_div_block,
    )

    if str(variant or "").strip().lower() == "single":
        blocked, _reason = single_ex_div_block(
            c6, name, trade_d, lookback, prices_row=None
        )
    else:
        blocked = elastic_ex_div_blocked(c6, name, trade_d, lookback)
    if not blocked:
        return False, None
    return True, ex_div_gap_date(c6, name, trade_d, lookback)


def _fmt_d(d: Optional[date]) -> str:
    return d.isoformat() if d else ""


def should_check_for_removal(row: Dict[str, Any]) -> bool:
    """是否勾选以便删除：确实不会再挂。

    未开窗只表示窗口开始前（含选股日当天）不买，开窗后仍可能挂，因此不勾选。
    已出窗口、疑似除权、两腿都已买过或窗口内日线已跌破，仍勾选。
    仅一腿不挂不勾选。此函数只服务于股票池「检查」勾选，不改变真实挂买逻辑。
    """
    if row.get("ex_div"):
        return True
    ws = str(row.get("window_status") or "")
    if ws == "ended":
        return True
    legs = row.get("legs") or {}
    specs = row.get("leg_specs") or LEG_SPECS
    if specs and all(
        bool((legs.get(leg_id) or {}).get("reasons"))
        for leg_id, *_ in specs
    ):
        return True
    return False


def format_row_label(row: Dict[str, Any]) -> str:
    """列表里展示的检查说明，前置「基准 MM-DD」。"""
    body = _format_row_label_body(row)
    td = str(row.get("trade_date") or "").strip()[:10]
    if not td:
        return body
    return "【基准 %s】%s" % (td[5:], body or "—")


def _format_row_label_body(row: Dict[str, Any]) -> str:
    """检查说明正文（不含基准日前缀）。"""
    parts: List[str] = []
    ws = str(row.get("window_status") or "")
    if ws == "ended":
        parts.append("整只出窗口")
    elif ws == "not_started":
        if should_check_for_removal(row):
            parts.append("未开窗")
        else:
            parts.append("基准日不挂（未开窗），先不要删")
    if row.get("ex_div"):
        ed = _fmt_d(row.get("ex_div_date"))
        parts.append("疑似除权（%s）" % ed if ed else "疑似除权")
    legs = row.get("legs") or {}
    hangable: List[str] = []
    specs = row.get("leg_specs") or LEG_SPECS
    for leg_id, _, _, _ in specs:
        info = legs.get(leg_id) or {}
        reasons = list(info.get("reasons") or [])
        if "filled" in reasons:
            parts.append("%s 已买过" % leg_id)
        if "already_touched" in reasons:
            td = _fmt_d(info.get("touch_date"))
            if td:
                parts.append("%s 日线已跌破（%s）" % (leg_id, td))
            else:
                parts.append("%s 日线已跌破" % leg_id)
        if not info.get("skip"):
            hangable.append(leg_id)
    if row.get("skip_both"):
        return "；".join(parts) if parts else "两腿都不会挂"
    if hangable and parts:
        parts.append("、".join(hangable) + " 仍可挂")
        return "；".join(parts)
    if hangable and not parts:
        if ws == "no_sel":
            return "无选股日（按生成逻辑仍可挂）"
        return "两腿均可挂"
    return "；".join(parts) if parts else ""


def check_mz1_pool_preopen(
    codes: Sequence[Any],
    params: Optional[Dict[str, Any]] = None,
    *,
    project_root: Optional[str] = None,
    names: Optional[Dict[str, str]] = None,
    trade_date: Any = None,
    filled_keys: Optional[Iterable[str]] = None,
    strategy_id: Any = "",
    name: Any = "",
    strategy_code: Any = "",
    variant: Any = None,
    engine: Any = None,
    profile: Any = None,
) -> List[Dict[str, Any]]:
    """逐只、逐腿核对开盘前跳过条件。不拉盘中现价。

    返回列表，每项含 code/label/skip_both/window_status/legs 等。
    variant/strategy_* 用于选择弹性或单点的规则名与除权函数；
    腿键仍是 code:MA10 / code:MA20，已成交腿取该策略 params._filled_legs
    与 data/filled_legs.json 的合并（与生成注入来源一致）。
    """
    params = params or {}
    variant = resolve_mz1_pool_check_variant(
        strategy_id=strategy_id,
        name=name,
        strategy_code=strategy_code,
        params=params,
        variant=variant,
        engine=engine,
        profile=profile,
    )
    specs = leg_specs_for_variant(variant)
    try:
        entry_window = int(params.get("entry_window_trading_days", 10) or 10)
    except (TypeError, ValueError):
        entry_window = 10
    if entry_window < 1:
        entry_window = 1
    try:
        ex_lookback = int(params.get("ex_div_lookback", 20) or 20)
    except (TypeError, ValueError):
        ex_lookback = 20
    if ex_lookback < 1:
        ex_lookback = 20

    sel_map_raw = params.get("selection_date_by_code") or {}
    if not isinstance(sel_map_raw, dict):
        sel_map_raw = {}
    sel_map: Dict[str, Any] = {}
    for k, v in sel_map_raw.items():
        c6 = _code6(k)
        if c6:
            sel_map[c6] = v

    trade_d = _parse_d(trade_date)
    if trade_d is None:
        trade_d, trade_basis, trade_note = resolve_check_trade_date(
            params, project_root=project_root
        )
    else:
        trade_basis, trade_note = "手动指定日期", ""

    if filled_keys is None:
        filled = merge_filled_leg_keys(params, project_root)
        # 剔除已平仓票的残留腿键（快照明确 volume<100 且账本有卖出腿）
        filled = drop_closed_filled_legs(filled, project_root=project_root)
    else:
        filled = set(str(x) for x in filled_keys if x)

    name_map = names or {}
    entry_range = _entry_range_by_code(sel_map, entry_window)
    from utils.mz1_buy_gates import resolve_window

    rows: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for code in codes or []:
        c6 = _code6(code)
        if not c6 or c6 in seen:
            continue
        seen.add(c6)
        name = str(name_map.get(c6) or name_map.get(code) or "")
        sel_d, start_d, end_d, window_status, window_skip = resolve_window(
            c6,
            code,
            sel_map,
            entry_range,
            entry_window,
            trade_d,
            alt_map=sel_map_raw if isinstance(sel_map_raw, dict) else None,
        )

        ex_hit, ex_d = _has_ex_div(
            c6, name, trade_d, ex_lookback, variant=variant
        )

        legs: Dict[str, Dict[str, Any]] = {}
        for leg_id, _field, _rule_name, ma_period in specs:
            leg_key = "%s:%s" % (c6, leg_id)
            reasons: List[str] = []
            touch_d = None
            if leg_key in filled:
                reasons.append("filled")
            hit, touch_d = _already_touched(
                c6, sel_d, start_d, end_d, ma_period, trade_d
            )
            if hit:
                reasons.append("already_touched")
            # 整只跳过时两腿都不会挂（与 run() 在挂腿循环前 continue 一致）
            skip = bool(reasons) or window_skip or bool(ex_hit)
            legs[leg_id] = {
                "skip": skip,
                "reasons": reasons,
                "touch_date": touch_d,
                "leg_key": leg_key,
                "rule_name": _rule_name,
            }

        skip_both = bool(window_skip or ex_hit) or all(
            (legs.get(leg_id) or {}).get("skip") for leg_id, _, _, _ in specs
        )
        row: Dict[str, Any] = {
            "code": c6,
            "name": name,
            "variant": variant,
            "leg_specs": specs,
            "selection_date": _fmt_d(sel_d),
            "window_status": window_status,
            "window_start": _fmt_d(start_d),
            "window_end": _fmt_d(end_d),
            "trade_date": _fmt_d(trade_d),
            "check_basis": trade_basis,
            "check_note": trade_note,
            "daily_last_date": _fmt_d(_last_daily_date(c6)),
            "ex_div": bool(ex_hit),
            "ex_div_date": ex_d,
            "legs": legs,
            "stock_skip": bool(window_skip or ex_hit),
            "skip_both": bool(skip_both),
        }
        # skip_both 仍表示今天不会挂（含未开窗）；check_select 才用于勾选删除
        row["check_select"] = should_check_for_removal(row)
        row["label"] = format_row_label(row)
        rows.append(row)
    return rows
