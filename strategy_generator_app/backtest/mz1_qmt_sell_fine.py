# -*- coding: utf-8 -*-
"""马总逻辑1卖 · QMT 模型交易细回测（探针）

生成可粘贴到国金 QMT「模型交易」的动态 Python；在 QMT 内按需
大QMT内置 download_history_data(tick) + ContextInfo.get_market_data_ex(subscribe=False) 回放卖腿（禁 MiniQMT xtdata/58610），
结果用固定前缀 print 到 FormulaOutput，再回灌策略生成回测页。

不解析 datadir 加密 .dat；不落全 A；不走本地 data/ticks 模拟撮合主路径。
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
_TEMPLATE_PATH = Path(__file__).resolve().parent / "_mz1_qmt_sell_strategy_template.py"

DEFAULT_TICK_DEPTH_CALENDAR_DAYS = 29
RESULT_PREFIX = "ANT_MZ1_SELL_BT|"
# 回测时点采样：只把各时点成交价走 RESULT_PREFIX 日志带出，QMT 侧不写任何文件。
# 用于事后在外部复算「早盘闸门/分时分批」等卖出方案；置空 [] 即关闭。
DEFAULT_TSAMPLE_TIMES = [
    "09:35", "10:00", "10:30", "11:00", "11:30",
    "13:00", "13:30", "14:00", "14:30", "14:50", "14:56",
]

# Guojin QMT userdata watch file (probe 探针 hot-reloads this path).
# Model trading Forbidden FileIO on project dir; always write under userdata.
DEFAULT_QMT_USERDATA = Path(r"D:\国金证券QMT交易端2\userdata")
DEFAULT_WATCH_DIR = DEFAULT_QMT_USERDATA / "mz1_qmt_fine_watch"
DEFAULT_WATCH_PATH = DEFAULT_WATCH_DIR / "current.py"

_LAST_WATCH_PATH = None  # type: Optional[Path]
_LAST_WATCH_ERROR = None  # type: Optional[Exception]


def plan_qmt_tick_range(*args, **kwargs):
    """与 mz1_qmt_fine.plan_qmt_tick_range 相同：结合可下窗口和本机已有 tick 给出区间方案。"""
    try:
        from strategy_generator_app.backtest.mz1_qmt_fine import (
            plan_qmt_tick_range as _plan,
        )
    except ImportError:
        from mz1_qmt_fine import plan_qmt_tick_range as _plan  # type: ignore
    return _plan(*args, **kwargs)


STRATEGY_IDS_MZ1_SELL = (
    "strategy_5a1fa73f",  # 开盘涨幅弹性半仓+近涨停弹性半仓
    "strategy_fd561fb3",  # 同上 + T点封板分支
    "strategy_e7c2a91b",  # 同上 + 止损起始时间
    "strategy_c4e8a17d",  # 同上 + 第1日无腿成交清仓
)
STRATEGY_IDS_INTRADAY_NEXT_DAY_SELL = (
    "strategy_c28a378b",
)
STRATEGY_IDS_INTRADAY_SURGE_SELL = (
    "strategy_33aa1c88",
)
STRATEGY_IDS_INTRADAY_FIXED_CLEAR_SELL = (
    "strategy_9b4d2e71",
)
STRATEGY_IDS_QMT_SELL_FINE = (
    STRATEGY_IDS_MZ1_SELL
    + STRATEGY_IDS_INTRADAY_NEXT_DAY_SELL
    + STRATEGY_IDS_INTRADAY_SURGE_SELL
    + STRATEGY_IDS_INTRADAY_FIXED_CLEAR_SELL
)

SELL_VARIANT_MZ1 = "mz1"
SELL_VARIANT_INTRADAY_NEXT_DAY = "intraday_next_day"
SELL_VARIANT_INTRADAY_SURGE = "intraday_surge"
SELL_VARIANT_INTRADAY_FIXED_CLEAR = "intraday_fixed_clear"


@dataclass
class ClampResult:
    start: date
    end: date
    clamped: bool
    reason: str = ""
    dropped_selection_days: List[str] = field(default_factory=list)


def parse_ymd(v: Any) -> Optional[date]:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()[:10].replace("/", "-")
    try:
        return date.fromisoformat(s)
    except Exception:
        return None


def tick_window_bounds(
    *,
    as_of: Optional[date] = None,
    depth_calendar_days: int = DEFAULT_TICK_DEPTH_CALENDAR_DAYS,
) -> Tuple[date, date]:
    end = as_of or date.today()
    start = end - timedelta(days=max(1, int(depth_calendar_days)))
    return start, end


def clamp_range(
    start: Optional[date],
    end: Optional[date],
    *,
    as_of: Optional[date] = None,
    depth_calendar_days: int = DEFAULT_TICK_DEPTH_CALENDAR_DAYS,
) -> ClampResult:
    w0, w1 = tick_window_bounds(as_of=as_of, depth_calendar_days=depth_calendar_days)
    if start is None:
        start = w0
    if end is None:
        end = w1
    if end < start:
        start, end = end, start
    ns, ne = max(start, w0), min(end, w1)
    if ns > ne:
        return ClampResult(
            start=w0,
            end=w1,
            clamped=True,
            reason="请求区间完全在券商 tick 可下窗口之外，已改为窗口全长 %s～%s" % (w0, w1),
        )
    clamped = (ns != start) or (ne != end)
    reason = ""
    if clamped:
        reason = "已按券商 tick 深度钳制为 %s～%s（原 %s～%s）" % (ns, ne, start, end)
    return ClampResult(start=ns, end=ne, clamped=clamped, reason=reason)


def clamp_selection_days(
    selection_dates: List[date],
    *,
    entry_window: int = 10,
    from_t1: bool = True,
    as_of: Optional[date] = None,
    depth_calendar_days: int = DEFAULT_TICK_DEPTH_CALENDAR_DAYS,
) -> ClampResult:
    w0, w1 = tick_window_bounds(as_of=as_of, depth_calendar_days=depth_calendar_days)
    kept: List[date] = []
    dropped: List[str] = []
    for sd in sorted(set(selection_dates)):
        pad = max(1, int(entry_window)) + 8
        s0 = sd + timedelta(days=1 if from_t1 else 0)
        s1 = s0 + timedelta(days=pad)
        if s1 < w0 or s0 > w1:
            dropped.append(sd.isoformat())
            continue
        kept.append(sd)
    if not kept:
        return ClampResult(
            start=w0,
            end=w1,
            clamped=True,
            reason="选股日全部超出 tick 窗口 %s～%s" % (w0, w1),
            dropped_selection_days=dropped,
        )
    first = min(kept)
    last = max(kept)
    raw0 = first + timedelta(days=1 if from_t1 else 0)
    raw1 = last + timedelta(days=max(1, int(entry_window)) + 8)
    cr = clamp_range(raw0, raw1, as_of=as_of, depth_calendar_days=depth_calendar_days)
    cr.dropped_selection_days = dropped
    if dropped:
        cr.clamped = True
        extra = "丢掉 %d 个超窗选股日" % len(dropped)
        cr.reason = (cr.reason + "；" + extra) if cr.reason else extra
    return cr


def _full_code(code6: str) -> str:
    # 统一走 utils/stock_code：920 是北交所新代码段（9 开头），必须判 .BJ
    from utils.stock_code import to_full_code
    return to_full_code(code6)


def _code6(code: str) -> str:
    s = str(code or "").strip()
    if "." in s:
        s = s.split(".", 1)[0]
    return s.zfill(6) if s.isdigit() else s


def load_mz1_strategy_params(root: Optional[Path] = None) -> Dict[str, Any]:
    root = root or ROOT
    path = (
        root
        / "strategy_generator_app"
        / "config"
        / "strategies"
        / "strategy_mz1_ma1020_half.json"
    )
    if not path.is_file():
        return {
            "buy_amount_per_stock": 50000,
            "min_order_amount": 5000,
            "entry_window_trading_days": 10,
            "rise_percent": 0,
        }
    data = json.loads(path.read_text(encoding="utf-8"))
    sp = data.get("strategy_params") or data.get("params") or {}
    if not isinstance(sp, dict):
        sp = {}
    return dict(sp)


def _engine_of(strategy_id: str = "", engine: Any = None, profile: Any = None):
    from utils.strategy_engine import resolve_engine

    return resolve_engine(strategy_id=strategy_id, engine=engine, profile=profile)


def is_mz1_sell_strategy(
    strategy_id: str = "", name: str = "", engine: Any = None, profile: Any = None
) -> bool:
    from utils.strategy_engine import ENGINE_MZ1_SELL

    eng, _prof = _engine_of(strategy_id, engine, profile)
    if eng:
        return eng == ENGINE_MZ1_SELL
    sid = (strategy_id or "").strip()
    if sid in STRATEGY_IDS_MZ1_SELL:
        return True
    n = (name or "").strip()
    if n.startswith("卖") or ("卖出" in n and "买入" not in n):
        if "马总" in n or "fd561" in sid.lower():
            return True
    return ("马总逻辑1" in n) and ("卖" in n)


def is_intraday_next_day_sell_strategy(
    strategy_id: str = "", name: str = "", engine: Any = None, profile: Any = None
) -> bool:
    from utils.strategy_engine import ENGINE_INTRADAY_NEXT_DAY_SELL

    eng, _prof = _engine_of(strategy_id, engine, profile)
    if eng:
        return eng == ENGINE_INTRADAY_NEXT_DAY_SELL
    sid = (strategy_id or "").strip()
    if sid in STRATEGY_IDS_INTRADAY_NEXT_DAY_SELL:
        return True
    n = (name or "").strip()
    return ("盘中买入次日了结" in n) and (("卖" in n) or n.startswith("卖"))


def is_intraday_surge_sell_strategy(
    strategy_id: str = "", name: str = "", engine: Any = None, profile: Any = None
) -> bool:
    from utils.strategy_engine import ENGINE_INTRADAY_SURGE_SELL

    eng, _prof = _engine_of(strategy_id, engine, profile)
    if eng:
        return eng == ENGINE_INTRADAY_SURGE_SELL
    sid = (strategy_id or "").strip()
    if sid in STRATEGY_IDS_INTRADAY_SURGE_SELL:
        return True
    n = (name or "").strip()
    return ("盘中买入冲高卖出" in n) and (("卖" in n) or n.startswith("卖"))


def is_intraday_fixed_clear_sell_strategy(
    strategy_id: str = "", name: str = "", engine: Any = None, profile: Any = None
) -> bool:
    from utils.strategy_engine import ENGINE_INTRADAY_FIXED_CLEAR_SELL

    eng, _prof = _engine_of(strategy_id, engine, profile)
    if eng:
        return eng == ENGINE_INTRADAY_FIXED_CLEAR_SELL
    sid = (strategy_id or "").strip()
    if sid in STRATEGY_IDS_INTRADAY_FIXED_CLEAR_SELL:
        return True
    n = (name or "").strip()
    return ("盘中买入次日固定清仓" in n) and (("卖" in n) or n.startswith("卖"))


def is_qmt_sell_fine_strategy(strategy_id: str = "", name: str = "") -> bool:
    """马总1卖 / 盘中买入次日了结 / 盘中买入冲高卖出 / 盘中买入次日固定清仓：共用「生成卖出QMT细回测」入口。"""
    if is_intraday_surge_sell_strategy(strategy_id, name):
        return True
    if is_intraday_next_day_sell_strategy(strategy_id, name):
        return True
    if is_intraday_fixed_clear_sell_strategy(strategy_id, name):
        return True
    if is_mz1_sell_strategy(strategy_id, name):
        return True
    sid = (strategy_id or "").strip()
    return sid in STRATEGY_IDS_QMT_SELL_FINE


def sell_variant_for(strategy_id: str = "", name: str = "") -> str:
    if is_intraday_surge_sell_strategy(strategy_id, name):
        return SELL_VARIANT_INTRADAY_SURGE
    if is_intraday_fixed_clear_sell_strategy(strategy_id, name):
        return SELL_VARIANT_INTRADAY_FIXED_CLEAR
    if is_intraday_next_day_sell_strategy(strategy_id, name):
        return SELL_VARIANT_INTRADAY_NEXT_DAY
    return SELL_VARIANT_MZ1


def parse_strategy_code_drop_constants(strategy_code: str = "") -> Dict[str, float]:
    """从 strategy_code 解析 DROP_PERCENT_* / CLEAR_GAIN_* / STOP_LOSS_FROM_BUY_PCT 等常量。

    细回测不执行策略 run()，必须显式把代码里的调参常量灌进 CFG.params，
    否则只会吃到 strategy_params 里过期的 open_drop_percent 等字段。
    单位：DROP_PERCENT_* 为百分点（2.0=2%）；CLEAR_GAIN_* 为小数（0.10=10%）。
    """
    out: Dict[str, float] = {}
    text = strategy_code or ""
    if not text.strip():
        return out
    patterns = {
        "open_drop_percent": r"DROP_PERCENT_OPEN_PULL\s*=\s*([-+]?\d+(?:\.\d+)?)",
        "drop_percent": r"DROP_PERCENT_OPEN\s*=\s*([-+]?\d+(?:\.\d+)?)",
        "lu_drop_percent": r"DROP_PERCENT_LU\s*=\s*([-+]?\d+(?:\.\d+)?)",
        "lu_high_offset": r"LU_HIGH_OFFSET\s*=\s*([-+]?\d+(?:\.\d+)?)",
        "clear_drop_percent_main": r"DROP_PERCENT_CLEAR_MAIN\s*=\s*([-+]?\d+(?:\.\d+)?)",
        "clear_drop_percent": r"DROP_PERCENT_CLEAR_GROWTH\s*=\s*([-+]?\d+(?:\.\d+)?)",
        "stop_loss_from_buy_percent": r"STOP_LOSS_FROM_BUY_PCT\s*=\s*([-+]?\d+(?:\.\d+)?)",
        "clear_gain_main": r"CLEAR_GAIN_MAIN\s*=\s*([-+]?\d+(?:\.\d+)?)",
        "clear_gain_growth": r"CLEAR_GAIN_GROWTH\s*=\s*([-+]?\d+(?:\.\d+)?)",
        "profit_keep_pct": r"PROFIT_KEEP_PCT\s*=\s*([-+]?\d+(?:\.\d+)?)",
        "trail_pullback_pct": r"TRAIL_PULLBACK_PCT\s*=\s*([-+]?\d+(?:\.\d+)?)",
        "surge_gain_4": r"SURGE_GAIN_4\s*=\s*([-+]?\d+(?:\.\d+)?)",
        "surge_gain_6": r"SURGE_GAIN_6\s*=\s*([-+]?\d+(?:\.\d+)?)",
        "surge_gain_8": r"SURGE_GAIN_8\s*=\s*([-+]?\d+(?:\.\d+)?)",
        "no_new_high_days": r"NO_NEW_HIGH_DAYS\s*=\s*([-+]?\d+(?:\.\d+)?)",
    }
    for key, pat in patterns.items():
        m = re.search(pat, text)
        if not m:
            continue
        try:
            out[key] = float(m.group(1))
        except (TypeError, ValueError):
            continue
    return out


def parse_strategy_code_str_constants(strategy_code: str = "") -> Dict[str, str]:
    """解析 strategy_code 中的字符串常量（如 CLEAR_BRANCH_AT）。"""
    out: Dict[str, str] = {}
    text = strategy_code or ""
    m = re.search(r'CLEAR_BRANCH_AT\s*=\s*["\']([^"\']+)["\']', text)
    if m:
        out["clear_branch_at"] = str(m.group(1)).strip()
    m = re.search(r'STOP_LOSS_ARM_AT\s*=\s*["\']([^"\']+)["\']', text)
    if m:
        out["stop_arm_at"] = str(m.group(1)).strip()
    m = re.search(r'SCHEDULED_CLEAR_MODE\s*=\s*["\']([^"\']+)["\']', text)
    if m:
        out["scheduled_clear_mode"] = str(m.group(1)).strip()
    for key, pat in (
        ("strength_clear_name", r'NAME_STRENGTH_CLEAR\s*=\s*["\']([^"\']+)["\']'),
        ("trail_rule_name", r'NAME_TRAIL\s*=\s*["\']([^"\']+)["\']'),
        ("stop_cost_rule_name", r'NAME_STOP_COST\s*=\s*["\']([^"\']+)["\']'),
        ("no_new_high_rule_name", r'NAME_NO_NEW_HIGH\s*=\s*["\']([^"\']+)["\']'),
        ("open_rule_name", r'NAME_OPEN50\s*=\s*["\']([^"\']+)["\']'),
        ("lu_rule_name", r'NAME_LU10\s*=\s*["\']([^"\']+)["\']'),
    ):
        m = re.search(pat, text)
        if m:
            out[key] = str(m.group(1)).strip()
    return out


def strategy_uses_strength_keep(
    strategy_code: str = "",
    strategy_id: str = "",
    engine: Any = None,
    profile: Any = None,
) -> bool:
    """强势留半只在策略 JSON 的 profile 写成 strength_keep 时打开。

    代码里残留的 NAME_STRENGTH_CLEAR / UNCONDITIONAL_CLEAR_TRIGGER 不再打开它。
    """
    _ = strategy_code
    from utils.strategy_engine import uses_strength_keep

    return uses_strength_keep(strategy_id=strategy_id, engine=engine, profile=profile)


def build_qmt_strategy_source(
    *,
    codes: List[str],
    start: date,
    end: date,
    initial_positions: Optional[Dict[str, Dict[str, Any]]] = None,
    scheduled_buy_fills: Optional[List[dict]] = None,
    params: Optional[Dict[str, Any]] = None,
    from_t1: bool = True,
    sell_hold_from_next_day: int = 2,
    scheduled_clear_time: str = "14:56:00",
    run_tag: str = "",
    strategy_generation_time: str = "09:25",
    strategy_run_start_time: str = "09:30",
    strategy_run_end_time: str = "15:00",
    first_buy_dates: Optional[Dict[str, str]] = None,
    last_buy_dates: Optional[Dict[str, str]] = None,
    sell_variant: str = "",
    strategy_id: str = "",
    strategy_name: str = "",
    strategy_code: str = "",
) -> str:
    """Embed CFG for sell fine BT (continuous multi-day; holdings injected)."""
    pool = []
    for raw in codes or []:
        c6 = _code6(raw)
        if not c6 or c6 == "000000":
            continue
        pool.append(_full_code(c6))
    init_pos = {}  # type: Dict[str, Dict[str, Any]]
    for k, v in (initial_positions or {}).items():
        c6 = _code6(k)
        if not c6 or not isinstance(v, dict):
            continue
        try:
            vol = int(v.get("volume") or 0)
        except (TypeError, ValueError):
            vol = 0
        if vol <= 0:
            continue
        row = dict(v)
        row["volume"] = vol
        init_pos[c6] = row
        pool.append(_full_code(c6))
    fills_out = []  # type: List[dict]
    for f in scheduled_buy_fills or []:
        if not isinstance(f, dict):
            continue
        c6 = _code6(f.get("code") or f.get("stock_code"))
        if not c6:
            continue
        pool.append(_full_code(c6))
        row = dict(f)
        row["code"] = c6
        fills_out.append(row)
    pool = sorted(set(pool))
    tag = run_tag or datetime.now().strftime("%Y%m%d_%H%M%S")

    def _norm_hm(s, default):
        s = str(s or "").strip() or default
        parts = s.split(":")
        try:
            h = int(parts[0])
            m = int(parts[1]) if len(parts) > 1 else 0
            sec = int(float(parts[2])) if len(parts) > 2 else 0
        except Exception:
            return default
        if len(parts) > 2:
            return "%02d:%02d:%02d" % (h, m, sec)
        return "%02d:%02d" % (h, m)

    gen_t = _norm_hm(strategy_generation_time, "09:25")
    rs_t = _norm_hm(strategy_run_start_time, "09:30")
    re_t = _norm_hm(strategy_run_end_time, "15:00")
    clear_t = _norm_hm(scheduled_clear_time, "14:56:00")
    if clear_t.count(":") == 1:
        clear_t = clear_t + ":00"
    sp = dict(params or {})
    try:
        ui_n = int(sell_hold_from_next_day)
    except (TypeError, ValueError):
        ui_n = 2
    if ui_n < 1:
        ui_n = 1
    # 持有天数必须由界面值强制覆盖：params 里常残留旧的 engine_n（如界面改成1，
    # params 仍是 scheduled_clear_on_sell_day=3/sell_hold_trading_days=3），
    # setdefault 不覆盖旧值会让引擎读到旧的 hold_n，清仓晚一天。
    sp["sell_hold_from_next_day"] = ui_n
    sp["scheduled_clear_on_sell_day"] = ui_n + 1
    sp["sell_hold_trading_days"] = ui_n + 1
    sp.setdefault("scheduled_clear_time", clear_t)
    sp.setdefault("from_t1", bool(from_t1))
    # 盘中次日了结 params 别名 → 模板统一字段
    if "open_drop_percent" in sp and "drop_percent" not in sp:
        sp["drop_percent"] = sp.get("open_drop_percent")
    if "clear_drop_percent_main" in sp and "clear_drop_main" not in sp:
        sp["clear_drop_main"] = sp.get("clear_drop_percent_main")
    if "clear_drop_percent" in sp and "clear_drop_growth" not in sp:
        sp["clear_drop_growth"] = sp.get("clear_drop_percent")
    variant = (sell_variant or "").strip()
    if not variant:
        variant = sell_variant_for(strategy_id, strategy_name)
    if variant not in (
        SELL_VARIANT_MZ1,
        SELL_VARIANT_INTRADAY_NEXT_DAY,
        SELL_VARIANT_INTRADAY_SURGE,
        SELL_VARIANT_INTRADAY_FIXED_CLEAR,
    ):
        variant = SELL_VARIANT_MZ1
    if variant == SELL_VARIANT_INTRADAY_NEXT_DAY:
        # 细回测以 strategy_code 常量为主（用户改 DROP_PERCENT_OPEN_PULL 必须生效）；
        # strategy_params.open_drop_percent 常为创建时的 2.0，会盖住代码常量 → 0/3 结果相同。
        code_drops = parse_strategy_code_drop_constants(strategy_code)
        code_strs = parse_strategy_code_str_constants(strategy_code)
        if "open_drop_percent" in code_drops:
            sp["open_drop_percent"] = float(code_drops["open_drop_percent"])
            sp["drop_percent"] = float(code_drops["open_drop_percent"])
        else:
            sp.setdefault("open_drop_percent", 2.0)
        if "clear_drop_percent_main" in code_drops:
            sp["clear_drop_percent_main"] = float(code_drops["clear_drop_percent_main"])
            sp["clear_drop_main"] = float(code_drops["clear_drop_percent_main"])
        if "clear_drop_percent" in code_drops:
            sp["clear_drop_percent"] = float(code_drops["clear_drop_percent"])
            sp["clear_drop_growth"] = float(code_drops["clear_drop_percent"])
        if "clear_gain_main" in code_drops:
            sp["clear_gain_main"] = float(code_drops["clear_gain_main"])
        if "clear_gain_growth" in code_drops:
            sp["clear_gain_growth"] = float(code_drops["clear_gain_growth"])
        if code_strs.get("clear_branch_at"):
            sp["clear_branch_at"] = code_strs["clear_branch_at"]
        else:
            sp.setdefault("clear_branch_at", "09:50:00")
        # 界面缺省持有1日 → 引擎日序 2；若调用方未传 hold，上面 ui_n 可能仍是2，此处不强行改 ui_n
    elif variant == SELL_VARIANT_INTRADAY_SURGE:
        # 冲高卖出：仅灌三档涨幅；不再注入 clear_branch / clear_gain / clear_drop
        code_drops = parse_strategy_code_drop_constants(strategy_code)
        for _sk, _ck in (
            ("surge_gain_4", "surge_gain_4"),
            ("surge_gain_6", "surge_gain_6"),
            ("surge_gain_8", "surge_gain_8"),
        ):
            if _sk in code_drops:
                sp[_ck] = float(code_drops[_sk])
        sp.setdefault("surge_gain_4", 0.04)
        sp.setdefault("surge_gain_6", 0.06)
        sp.setdefault("surge_gain_8", 0.08)
    elif variant == SELL_VARIANT_INTRADAY_FIXED_CLEAR:
        # 固定时点无条件清仓：不挂「当前价回撤弹性」腿、不挂 T 点/涨幅清仓腿，
        # 只保留 scheduled_clear_time 到点后全仓清掉（模板内 force=True）。
        # 这样卖点唯一，便于和 A/B 做单变量对照。
        sp["open_drop_percent"] = 999.0
        sp["clear_gain_main"] = 0.0
        sp["clear_gain_growth"] = 0.0
        sp["clear_drop_percent_main"] = 0.0
        sp["clear_drop_percent"] = 0.0
        sp["scheduled_clear_mode"] = ""
    fb = {}
    for k, v in (first_buy_dates or {}).items():
        c6 = _code6(k)
        if c6 and v:
            fb[c6] = str(v)[:10]
    lb = {}
    for k, v in (last_buy_dates or {}).items():
        c6 = _code6(k)
        if c6 and v:
            lb[c6] = str(v)[:10]
    # 近涨停半仓：选股日映射 + 价差（代码常量可灌入 params）
    code_drops_all = parse_strategy_code_drop_constants(strategy_code)
    if "lu_high_offset" in code_drops_all:
        sp["lu_high_offset"] = float(code_drops_all["lu_high_offset"])
    else:
        sp.setdefault("lu_high_offset", 0.01)
    if "lu_drop_percent" in code_drops_all and "lu_drop_percent" not in (params or {}):
        sp.setdefault("lu_drop_percent", float(code_drops_all["lu_drop_percent"]))
    if "stop_loss_from_buy_percent" in code_drops_all:
        # 以策略代码 STOP_LOSS_FROM_BUY_PCT 为准，避免细回测读不到该参数、0 与非 0 结果相同
        sp["stop_loss_from_buy_percent"] = float(code_drops_all["stop_loss_from_buy_percent"])
    else:
        sp.setdefault("stop_loss_from_buy_percent", 0.0)
    code_strs_all = parse_strategy_code_str_constants(strategy_code)
    day1_clear_if_no_leg = bool(
        re.search(r"(?m)^\s*DAY1_CLEAR_IF_NO_LEG\s*=\s*True\b", strategy_code or "")
    )
    strength_keep = variant == SELL_VARIANT_MZ1 and strategy_uses_strength_keep(
        strategy_code, strategy_id=strategy_id
    )
    # 马总卖 fd561fb3 的清仓腿带 CLEAR_BRANCH_AT；5a1fa73f 没有。次日了结默认开。
    # 强势留半这只策略明确不挂 T 点，残留常量也不能打开封板。
    clear_branch_enabled = (not strength_keep) and (
        variant == SELL_VARIANT_INTRADAY_NEXT_DAY or bool(code_strs_all.get("clear_branch_at"))
    )
    if strength_keep:
        if "drop_percent" in code_drops_all:
            sp["drop_percent"] = float(code_drops_all["drop_percent"])
        if "lu_drop_percent" in code_drops_all:
            sp["lu_drop_percent"] = float(code_drops_all["lu_drop_percent"])
        if "no_new_high_days" in code_drops_all:
            sp["no_new_high_days"] = int(code_drops_all["no_new_high_days"])
        else:
            sp.setdefault("no_new_high_days", 3)
    if code_strs_all.get("clear_branch_at"):
        sp["clear_branch_at"] = code_strs_all["clear_branch_at"]
    elif clear_branch_enabled:
        sp.setdefault("clear_branch_at", "09:50:00")
    # 强势留半只属于强势那只策略。T 点等其它马总卖没写 SCHEDULED_CLEAR_MODE 时，
    # 第 N 日按涨停外把剩余全部卖掉，不默认留半。代码里写了则跟代码。
    clear_mode = str(code_strs_all.get("scheduled_clear_mode") or "").strip()
    if not clear_mode and strength_keep:
        clear_mode = "strength_half_or_full"
    if "profit_keep_pct" in code_drops_all:
        sp["profit_keep_pct"] = float(code_drops_all["profit_keep_pct"])
    else:
        sp.setdefault("profit_keep_pct", 6.0)
    if "trail_pullback_pct" in code_drops_all:
        sp["trail_pullback_pct"] = float(code_drops_all["trail_pullback_pct"])
    else:
        sp.setdefault("trail_pullback_pct", 5.0)
    sp["scheduled_clear_mode"] = clear_mode

    sel_map_cfg = {}
    raw_sel = sp.get("selection_date_by_code") or {}
    if isinstance(raw_sel, dict):
        for k, v in raw_sel.items():
            c6s = _code6(k)
            if c6s and v:
                sel_map_cfg[c6s] = str(v)[:10]

    cfg = {
        "codes": pool,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "initial_positions": init_pos,
        "scheduled_buy_fills": fills_out,
        "params": sp,
        "from_t1": bool(from_t1),
        "sell_hold_from_next_day": ui_n,
        "scheduled_clear_time": clear_t,
        "selection_date_by_code": sel_map_cfg,
        "first_buy_dates": fb,
        "last_buy_dates": lb,
        "run_tag": tag,
        "result_prefix": RESULT_PREFIX,
        "strategy_generation_time": gen_t,
        "strategy_run_start_time": rs_t,
        "strategy_run_end_time": re_t,
        "sell_variant": variant,
        "strategy_id": str(strategy_id or ""),
        "strategy_name": str(strategy_name or ""),
        "clear_branch_at": str(sp.get("clear_branch_at") or "09:50:00"),
        "stop_arm_at": str(code_strs_all.get("stop_arm_at") or ""),
        "day1_clear_if_no_leg": bool(day1_clear_if_no_leg),
        "clear_branch_enabled": bool(clear_branch_enabled),
        "scheduled_clear_mode": str(clear_mode or ""),
        "profit_keep_pct": float(sp.get("profit_keep_pct") or 6.0),
        "trail_pullback_pct": float(sp.get("trail_pullback_pct") or 5.0),
        "sell_profile": "strength_keep" if strength_keep else "",
        "suppress_gain_clear": bool(strength_keep),
        "strength_unconditional": bool(strength_keep),
        "strength_clear_name": str(code_strs_all.get("strength_clear_name") or "马总1卖-到期强弱留半或清仓"),
        "trail_rule_name": str(code_strs_all.get("trail_rule_name") or "马总1卖-持有期最高价回落清仓"),
        "stop_cost_rule_name": str(code_strs_all.get("stop_cost_rule_name") or "马总1卖-到期后跌破买入价"),
        "no_new_high_rule_name": str(code_strs_all.get("no_new_high_rule_name") or "马总1卖-连续不创新高清仓"),
        "open_rule_name": str(code_strs_all.get("open_rule_name") or ""),
        "lu_rule_name": str(code_strs_all.get("lu_rule_name") or ""),
        "no_new_high_days": int(sp.get("no_new_high_days") or 3),
        "tsample_times": list(sp.get("tsample_times") or DEFAULT_TSAMPLE_TIMES),
    }
    cfg_json = json.dumps(cfg, ensure_ascii=False, indent=2)
    tmpl = _TEMPLATE_PATH.read_text(encoding="utf-8")
    if "___CFG_JSON___" not in tmpl:
        raise RuntimeError("QMT sell template missing ___CFG_JSON___ placeholder")
    return tmpl.replace("___CFG_JSON___", cfg_json)

def default_out_dir(root: Optional[Path] = None, *, sell_variant: str = "") -> Path:
    root = root or ROOT
    variant = (sell_variant or "").strip()
    if variant == SELL_VARIANT_INTRADAY_SURGE:
        d = root / "data" / "intraday_surge_qmt_sell_backtest"
    elif variant == SELL_VARIANT_INTRADAY_NEXT_DAY:
        d = root / "data" / "intraday_nextday_qmt_sell_backtest"
    elif variant == SELL_VARIANT_INTRADAY_FIXED_CLEAR:
        d = root / "data" / "intraday_fixedclear_qmt_sell_backtest"
    else:
        d = root / "data" / "mz1_qmt_sell_backtest"
    d.mkdir(parents=True, exist_ok=True)
    return d


def history_sell_csv_dir(root: Optional[Path] = None, *, sell_variant: str = "") -> Path:
    """卖出明细 CSV 建议目录（与盘中买入明细同树）。"""
    root = root or ROOT
    if (sell_variant or "").strip() in (
        SELL_VARIANT_INTRADAY_NEXT_DAY,
        SELL_VARIANT_INTRADAY_SURGE,
        SELL_VARIANT_INTRADAY_FIXED_CLEAR,
    ):
        d = root / "history_data" / "马总盘中策略"
    else:
        d = root / "history_data" / "增强选股回测"
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_watch_path() -> Path:
    return Path(DEFAULT_WATCH_PATH)


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> Path:
    """Write via temp + os.replace so the probe never loads a half-written file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding=encoding)
    os.replace(str(tmp), str(path))
    return path


def write_watch_strategy_file(
    source: str,
    *,
    watch_path: Optional[Path] = None,
) -> Path:
    """Atomic write of strategy source to QMT userdata watch path for 探针."""
    target = Path(watch_path) if watch_path else default_watch_path()
    # Prefer utf-8; QMT importlib loads by path and respects coding cookie in file.
    return atomic_write_text(target, source, encoding="utf-8")


def write_qmt_strategy_file(
    source: str,
    *,
    out_path: Optional[Path] = None,
    root: Optional[Path] = None,
    also_gbk_copy: bool = True,
    also_watch: bool = True,
    watch_path: Optional[Path] = None,
    sell_variant: str = "",
) -> Path:
    """Write timestamped backup under data/*_qmt_sell_backtest/, and optionally
    atomic-drop to userdata/mz1_qmt_fine_watch/current.py for the hot-reload probe.
    """
    variant = (sell_variant or "").strip()
    out_dir = default_out_dir(root, sell_variant=variant)
    if out_path is None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        prefix = (
            "intraday_surge_qmt_sell_"
            if variant == SELL_VARIANT_INTRADAY_SURGE
            else "intraday_fixedclear_qmt_sell_"
            if variant == SELL_VARIANT_INTRADAY_FIXED_CLEAR
            else "intraday_nextday_qmt_sell_"
            if variant == SELL_VARIANT_INTRADAY_NEXT_DAY
            else "mz1_qmt_sell_"
        )
        out_path = out_dir / ("%s%s.py" % (prefix, stamp))
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(source, encoding="utf-8")
    if also_gbk_copy:
        gbk_path = out_path.with_suffix(".gbk.py")
        try:
            gbk_path.write_text(source, encoding="gbk", errors="replace")
        except Exception:
            pass
    global _LAST_WATCH_PATH, _LAST_WATCH_ERROR
    _LAST_WATCH_PATH = None
    _LAST_WATCH_ERROR = None
    if also_watch:
        try:
            wp = write_watch_strategy_file(source, watch_path=watch_path)
            _LAST_WATCH_PATH = wp
        except Exception as e:
            _LAST_WATCH_ERROR = e
    return out_path



def last_watch_path():
    return _LAST_WATCH_PATH


def last_watch_write_error():
    return _LAST_WATCH_ERROR


_LINE_RE = re.compile(re.escape(RESULT_PREFIX) + r"([A-Z_]+)\|(.*)$")


def _trade_dedupe_key(t: dict) -> tuple:
    """Stable key for identical fill rows (guards multi-run log noise)."""
    return (
        str(t.get("code") or ""),
        str(t.get("leg") or ""),
        str(t.get("date") or ""),
        str(t.get("time") or ""),
        str(t.get("price") if t.get("price") is not None else ""),
        str(t.get("volume") if t.get("volume") is not None else ""),
        str(t.get("rule") or ""),
    )


def _dedupe_trades(trades: List[dict]) -> List[dict]:
    out: List[dict] = []
    seen = set()
    for t in trades or []:
        if not isinstance(t, dict):
            continue
        k = _trade_dedupe_key(t)
        if k in seen:
            continue
        seen.add(k)
        out.append(t)
    return out


def parse_formula_output_text(text: str) -> Dict[str, Any]:
    """Parse FormulaOutput lines.

    QMT keeps one growing log for the day; the same script may also be
    executed more than once. Keep only the *last* run's TRADE rows (the
    final START..SUMMARY block), then dedupe identical fills.
    """
    runs: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    all_logs: List[str] = []
    all_errors: List[str] = []

    def _open_run(start_payload: Optional[dict] = None) -> Dict[str, Any]:
        sp = start_payload if isinstance(start_payload, dict) else {}
        run = {
            "start": sp,
            "run_tag": str(sp.get("run_tag") or ""),
            "trades": [],
            "summary": {},
            "logs": [],
            "errors": [],
        }
        runs.append(run)
        return run

    for raw in (text or "").splitlines():
        line = raw.strip()
        idx = line.find("ANT_MZ1_SELL_BT|")
        if idx < 0:
            continue
        line = line[idx:]
        m = _LINE_RE.match(line)
        if not m:
            continue
        kind, body = m.group(1), m.group(2)
        if kind == "LOG":
            all_logs.append(body)
            if current is not None:
                current["logs"].append(body)
            continue
        try:
            payload = json.loads(body)
        except Exception:
            payload = {"raw": body}
        if kind == "START":
            current = _open_run(payload if isinstance(payload, dict) else {})
        elif kind == "TRADE" and isinstance(payload, dict):
            if current is None:
                current = _open_run({})
            current["trades"].append(payload)
        elif kind == "SUMMARY" and isinstance(payload, dict):
            if current is None:
                current = _open_run(payload)
            current["summary"] = payload
            tag = str(payload.get("run_tag") or "")
            if tag and not current.get("run_tag"):
                current["run_tag"] = tag
        elif kind == "ERROR":
            err = str(payload)
            all_errors.append(err)
            if current is not None:
                current["errors"].append(err)

    chosen: Optional[Dict[str, Any]] = None
    for run in runs:
        if run.get("summary") or run.get("trades") or run.get("start"):
            chosen = run

    start = (chosen or {}).get("start") or {}
    summary = (chosen or {}).get("summary") or {}
    raw_trades = list((chosen or {}).get("trades") or [])
    trades = _dedupe_trades(raw_trades)
    logs = list((chosen or {}).get("logs") or all_logs[-50:])
    errors = list((chosen or {}).get("errors") or [])
    if not errors and all_errors:
        errors = all_errors[-5:]

    return {
        "start": start,
        "trades": trades,
        "summary": summary,
        "logs": logs,
        "errors": errors,
        "trade_count": len(trades),
        "run_tag": str(
            (chosen or {}).get("run_tag")
            or summary.get("run_tag")
            or start.get("run_tag")
            or ""
        ),
        "runs_in_log": len(runs),
        "raw_trade_count_in_run": len(raw_trades),
        "raw_trade_count_all_runs": sum(len(r.get("trades") or []) for r in runs),
    }



def parse_formula_output_file(path: Path) -> Dict[str, Any]:
    path = Path(path)
    raw = path.read_bytes()
    text = None
    for enc in ("utf-8", "gbk", "utf-16", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except Exception:
            continue
    if text is None:
        text = raw.decode("utf-8", errors="replace")
    result = parse_formula_output_text(text)
    result["source_path"] = str(path)
    return result


def _fmt_trade_time(tm) -> str:
    """Normalize TRADE time to HH:MM:SS (accepts epoch ms/ns or HH:MM:SS)."""
    if tm is None:
        return ""
    from datetime import datetime as _dt

    if isinstance(tm, _dt):
        return tm.strftime("%H:%M:%S")
    s = str(tm).strip()
    if not s:
        return ""
    if len(s) >= 8 and s[2:3] == ":" and s[5:6] == ":":
        return s[:8]
    try:
        v = float(s)
    except Exception:
        v = None
    if v is not None and v == v and v > 0:
        try:
            if v >= 1e17:
                return _dt.fromtimestamp(v / 1e9).strftime("%H:%M:%S")
            if v >= 1e14:
                return _dt.fromtimestamp(v / 1e6).strftime("%H:%M:%S")
            if v >= 1e12:
                return _dt.fromtimestamp(v / 1e3).strftime("%H:%M:%S")
            if v >= 1e9:
                return _dt.fromtimestamp(v).strftime("%H:%M:%S")
        except Exception:
            pass
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) >= 13:
        try:
            return _dt.fromtimestamp(float(digits[:13]) / 1e3).strftime("%H:%M:%S")
        except Exception:
            pass
    if len(digits) >= 14:
        return "%s:%s:%s" % (digits[-6:-4], digits[-4:-2], digits[-2:])
    return s


def trades_to_backtest_rows(trades: List[dict]) -> List[dict]:
    """映射为 GUI `_fill_backtest_trades_table` 期望字段。"""
    rows = []
    for t in trades or []:
        trig = t.get("trigger")
        tip = ("触发价=%s" % trig) if trig is not None else ""
        rows.append(
            {
                "code": t.get("code"),
                "date": t.get("date") or "",
                "time": _fmt_trade_time(t.get("time")),
                "选股日": t.get("selection_date") or "",
                "side": "sell",
                "price": t.get("price"),
                "volume": t.get("volume"),
                "amount": t.get("amount"),
                "position_after": "",
                "rule_name": t.get("rule") or t.get("leg") or "",
                "leg_key": t.get("leg") or "",
                "trigger_info": tip,
                "start_date": "",
                "end_date": "",
                "来源": (
                    "QMT卖出细回测-盘中冲高卖出"
                    if str(t.get("variant") or "") == SELL_VARIANT_INTRADAY_SURGE
                    or str(t.get("rule") or "").startswith("盘中冲高卖出")
                    else "QMT卖出细回测-盘中固定清仓"
                    if str(t.get("variant") or "") == SELL_VARIANT_INTRADAY_FIXED_CLEAR
                    or str(t.get("rule") or "").startswith("盘中固定清仓")
                    else "QMT卖出细回测-盘中次日了结"
                    if str(t.get("variant") or "") == SELL_VARIANT_INTRADAY_NEXT_DAY
                    or str(t.get("rule") or "").startswith("盘中次日了结")
                    else "QMT卖出细回测"
                ),
            }
        )
    return rows
