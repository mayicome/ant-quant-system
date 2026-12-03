# -*- coding: utf-8 -*-
"""大 QMT 内置 passorder 封装（股票/ETF 限价买入/卖出，以及清仓用的市价卖出）。"""
import math
import os
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

PASSORDER_VERSION = "20261117.1"
_SIBLING_MODS = {}


def _sibling_mod(filename):
    """按 mtime 加载同目录模块。QMT 不卸载已导入的旧模块。"""
    import importlib.util
    import sys

    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)
    try:
        mtime = int(os.path.getmtime(path)) if os.path.isfile(path) else 0
    except OSError:
        mtime = 0
    cached = _SIBLING_MODS.get(filename)
    if cached is not None and cached[0] == mtime and mtime:
        return cached[1]
    if not mtime:
        return None
    stem = filename[:-3] if filename.endswith(".py") else filename
    name = "%s_%d" % (stem, mtime)
    mod = sys.modules.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    _SIBLING_MODS[filename] = (mtime, mod)
    return mod


def _position_entry_mod():
    return _sibling_mod("ant_position_entry_dates.py")


def _filled_legs_mod():
    return _sibling_mod("ant_filled_legs.py")

# QMT 注入的 passorder（由入口文件 bind_runtime_globals 绑定）
_PASSORDER = None

OP_STOCK_BUY = 23
OP_STOCK_SELL = 24
ORDER_TYPE_SHARES = 1101  # 单股单账号按股数
PR_LIMIT = 11  # 指定价
# A 股市价申报类型（与 xtconstant / passorder prType 编号一致，不是限价 11）
PR_SH_CONVERT_5_LIMIT = 43  # 沪市/北交所：最优五档即时成交剩转限价
PR_SZ_CONVERT_5_CANCEL = 47  # 深市：最优五档即时成交剩余撤销


_CANCEL = None


def bind_runtime_globals(g: Optional[Dict[str, Any]] = None) -> bool:
    """从入口策略 globals()/builtins 绑定 passorder / cancel。"""
    global _PASSORDER, _CANCEL
    sources = []
    cancel_sources = []
    if isinstance(g, dict):
        sources.append(g.get("passorder"))
        cancel_sources.append(g.get("cancel"))
    try:
        import builtins

        sources.append(getattr(builtins, "passorder", None))
        cancel_sources.append(getattr(builtins, "cancel", None))
    except Exception:
        builtins = None  # type: ignore
    bound = False
    for fn in sources:
        if callable(fn):
            _PASSORDER = fn
            try:
                if builtins is not None:
                    builtins.passorder = fn
            except Exception:
                pass
            bound = True
            break
    for fn in cancel_sources:
        if callable(fn):
            _CANCEL = fn
            try:
                if builtins is not None:
                    builtins.cancel = fn
            except Exception:
                pass
            break
    if bound and not getattr(bind_runtime_globals, "_logged_ok", False):
        print("[下单] 绑定成功 cancel=%s" % bool(callable(_CANCEL)))
        bind_runtime_globals._logged_ok = True  # type: ignore[attr-defined]
    if not bound:
        print("[下单] 绑定失败: 策略 globals 中未找到 passorder")
    return bound


def is_bound() -> bool:
    if callable(_PASSORDER):
        return True
    try:
        import builtins

        return callable(getattr(builtins, "passorder", None))
    except Exception:
        return False


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _price_precision(stock_code: str) -> int:
    c6 = str(stock_code or "").split(".")[0]
    if len(c6) == 6 and (c6.startswith("5") or c6.startswith(("15", "16", "18"))):
        return 3
    return 2


def _round_price(stock_code: str, price: float) -> float:
    prec = _price_precision(stock_code)
    mul = 10 ** prec
    return math.floor(float(price) * mul + 0.5) / mul


def _min_tick(stock_code: str) -> float:
    return 10 ** (-_price_precision(stock_code))


def _ask1(tick_row: Optional[Dict[str, Any]]) -> float:
    if not isinstance(tick_row, dict):
        return 0.0
    raw = tick_row.get("askPrice")
    try:
        if isinstance(raw, (list, tuple)) and raw:
            v = float(raw[0])
            return v if v > 0 else 0.0
        if raw is not None:
            v = float(raw)
            return v if v > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0
    return 0.0


def _bid1(tick_row: Optional[Dict[str, Any]]) -> float:
    if not isinstance(tick_row, dict):
        return 0.0
    raw = tick_row.get("bidPrice")
    try:
        if isinstance(raw, (list, tuple)) and raw:
            v = float(raw[0])
            return v if v > 0 else 0.0
        if raw is not None:
            v = float(raw)
            return v if v > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0
    return 0.0


def _bid2(tick_row: Optional[Dict[str, Any]]) -> float:
    """买二价。bidPrice 为多档列表时取第 2 档；无买二返回 0。"""
    if not isinstance(tick_row, dict):
        return 0.0
    raw = tick_row.get("bidPrice")
    try:
        if isinstance(raw, (list, tuple)) and len(raw) >= 2:
            v = float(raw[1])
            return v if v > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0
    return 0.0


# 跌停价计算：QMT 全推 tick 不带 lowLimit，只能按昨收×(1-幅度)自己算。
_SELL_LIMIT_CACHE = {}  # code6 -> (date_str, limit_down)


def _sell_limit_ratio(stock_code: str, stock_name: str = "") -> float:
    """涨跌停幅度（小数）。优先仓库 utils.limit_ratio，失败按代码前缀兜底。"""
    try:
        import sys as _sys
        root = ""
        try:
            from ant_qmt_paths import PROJECT_ROOT

            root = str(PROJECT_ROOT or "").strip()
        except Exception:
            pass
        if root and root not in _sys.path:
            _sys.path.insert(0, root)
        from utils.limit_ratio import get_limit_ratio

        return float(get_limit_ratio(stock_code, stock_name))
    except Exception:
        pass
    c = str(stock_code or "").split(".")[0]
    if c.startswith(("300", "301", "688", "689")):
        return 0.20
    if c.startswith(("8", "4", "920")):
        return 0.30
    return 0.10


def _limit_down_price(stock_code: str, tick_row=None, stock_name: str = "") -> float:
    """跌停价（A 股四舍五入）。昨收取 tick 的 lastClose/preClose。带当日缓存。"""
    row = tick_row if isinstance(tick_row, dict) else {}
    pc = 0.0
    for key in ("lastClose", "preClose", "pre_close", "last_close", "prevClose"):
        try:
            v = float(row.get(key) or 0)
        except (TypeError, ValueError):
            v = 0.0
        if v > 0:
            pc = v
            break
    if pc <= 0:
        return 0.0
    c6 = str(stock_code or "").split(".")[0][:6]
    try:
        import datetime as _dt

        day = _dt.date.today().isoformat()
    except Exception:
        day = ""
    cached = _SELL_LIMIT_CACHE.get(c6)
    if cached and cached[0] == day and cached[1] > 0:
        return cached[1]
    ratio = _sell_limit_ratio(stock_code, stock_name)
    ld = _round_price(stock_code, pc * (1.0 - ratio))
    if ld > 0:
        _SELL_LIMIT_CACHE[c6] = (day, ld)
    return ld


_BUY_LIMIT_CACHE = {}  # code6 -> (date_str, limit_up)


def _limit_up_price(stock_code: str, tick_row=None, stock_name: str = "") -> float:
    """涨停价（A 股四舍五入）。昨收取 tick 的 lastClose/preClose。带当日缓存。"""
    row = tick_row if isinstance(tick_row, dict) else {}
    pc = 0.0
    for key in ("lastClose", "preClose", "pre_close", "last_close", "prevClose"):
        try:
            v = float(row.get(key) or 0)
        except (TypeError, ValueError):
            v = 0.0
        if v > 0:
            pc = v
            break
    if pc <= 0:
        return 0.0
    c6 = str(stock_code or "").split(".")[0][:6]
    try:
        import datetime as _dt

        day = _dt.date.today().isoformat()
    except Exception:
        day = ""
    cached = _BUY_LIMIT_CACHE.get(c6)
    if cached and cached[0] == day and cached[1] > 0:
        return cached[1]
    ratio = _sell_limit_ratio(stock_code, stock_name)
    lu = _round_price(stock_code, pc * (1.0 + ratio))
    if lu > 0:
        _BUY_LIMIT_CACHE[c6] = (day, lu)
    return lu


def _exchange_of(stock_code: str) -> str:
    """根据代码后缀或数字前缀判断交易所：SH / SZ / BJ。"""
    c = str(stock_code or "").strip().upper()
    if "." in c:
        suf = c.rsplit(".", 1)[-1]
        if suf in ("SH", "SZ", "BJ"):
            return suf
        c = c.split(".", 1)[0]
    digits = "".join(ch for ch in c if ch.isdigit())[:6]
    # 北交所 4/8/920 必须排在 SH 判断之前：920 是 9 开头，旧逻辑会误判成 SH
    if digits.startswith(("4", "8", "920")):
        return "BJ"
    if digits.startswith(("6", "5", "9")):
        return "SH"
    return "SZ"


def resolve_market_sell_pr_type(stock_code: str) -> int:
    """清仓市价卖出的交易所申报类型。

    沪市/北交所：43 最优五档即时成交剩转限价（剩余转为限价，避免残量悄无声息消失）。
    深市无五档剩转限价：47 最优五档即时成交剩余撤销。
    不是限价 11，也不是用跌停价伪装的市价。
    """
    if _exchange_of(stock_code) == "SZ":
        return PR_SZ_CONVERT_5_CANCEL
    return PR_SH_CONVERT_5_LIMIT


def market_pr_type_name(pr_type: int) -> str:
    mapping = {
        PR_SH_CONVERT_5_LIMIT: "最优五档即时成交剩转限价",
        PR_SZ_CONVERT_5_CANCEL: "最优五档即时成交剩余撤销",
        PR_LIMIT: "指定价",
    }
    try:
        pt = int(pr_type)
    except (TypeError, ValueError):
        return "未知"
    return mapping.get(pt, "prType=%s" % pt)


def resolve_buy_limit_price(
    stock_code: str,
    *,
    last_price: float = 0.0,
    trigger_price: float = 0.0,
    tick_row: Optional[Dict[str, Any]] = None,
    with_source: bool = False,
):
    """买入限价：优先卖一+1跳，否则现价+1跳，否则触发价；再套涨停上限。

    涨停价按昨收×(1+幅度)本地算；任何候选高于涨停价一律钳到涨停价，避免废单。
    with_source=True 时返回 (价格, 来源说明)，默认只返回价格（兼容旧调用）。
    """
    tick = _min_tick(stock_code)
    ask = _ask1(tick_row)
    if ask > 0:
        px = _round_price(stock_code, ask + tick)
        note = "卖一+1跳(ask=%g)" % ask
    else:
        lp = float(last_price or 0)
        if lp > 0:
            px = _round_price(stock_code, lp + tick)
            note = "现价+1跳(last=%g)" % lp
        else:
            trig = float(trigger_price or 0)
            if trig > 0:
                px = _round_price(stock_code, trig)
                note = "触发价(trig=%g)" % trig
            else:
                return (0.0, "无价可用") if with_source else 0.0

    # 涨停上限：clamp 到涨停价，绝不挂高于涨停的非法价
    lu = _limit_up_price(stock_code, tick_row)
    if lu > 0 and px > lu + 1e-9:
        px = _round_price(stock_code, lu)
        note += "|涨停clamp(lu=%g)" % lu

    return (px, note) if with_source else px


def resolve_sell_limit_price(
    stock_code: str,
    *,
    last_price: float = 0.0,
    trigger_price: float = 0.0,
    tick_row: Optional[Dict[str, Any]] = None,
    allow_last_price_fallback: bool = True,
    with_source: bool = False,
):
    """卖出限价（贴买盘口径）：min(买二[带2跳闸门], 现价-2跳, 买一-1跳)，再套跌停下限。

    - 有买一：候选 = 买一-1跳 + 现价-2跳；买二仅在 (买一-买二)<=2跳 时纳入。
    - 无买一：直接用现价-2跳（allow_last_price_fallback=False 时禁止）。
    - 现价/触发价都没有：触发价兜底。
    - 跌停价按昨收×(1-幅度)本地算；任何候选低于跌停价一律钳到跌停价，避免废单。
    with_source=True 时返回 (价格, 来源说明)，默认只返回价格（兼容旧调用）。
    """
    tick = _min_tick(stock_code)
    bid = _bid1(tick_row)
    lp = float(last_price or 0)
    # 闸期内无买一：禁止用现价兜底，直接拒绝（必须在构建候选前判断）
    if bid <= 0 and not allow_last_price_fallback:
        return (0.0, "无买一且闸期禁兜底") if with_source else 0.0
    candidates = []  # (价格, 来源标签)

    if bid > 0:
        candidates.append((_round_price(stock_code, max(tick, bid - tick)), "买一-1跳(bid=%g)" % bid))
        bid2 = _bid2(tick_row)
        if bid2 > 0 and (bid - bid2) <= 2 * tick + 1e-9:
            candidates.append((_round_price(stock_code, max(tick, bid2)), "买二(bid2=%g)" % bid2))
    if lp > 0:
        candidates.append((_round_price(stock_code, max(tick, lp - 2 * tick)), "现价-2跳(last=%g)" % lp))

    if not candidates:
        trig = float(trigger_price or 0)
        if trig > 0:
            return (_round_price(stock_code, trig), "触发价(trig=%g)" % trig) if with_source else _round_price(stock_code, trig)
        return (0.0, "无价可用") if with_source else 0.0

    # 取最小价；同价时按更保守的来源标签拼接，便于日志追溯
    px, note = min(candidates, key=lambda x: x[0])
    if len(candidates) > 1:
        ties = [n for p, n in candidates if abs(p - px) < 1e-9]
        note = "min[" + "+".join(ties) + "]"

    # 跌停下限：clamp 到跌停价，绝不挂低于跌停的非法价
    ld = _limit_down_price(stock_code, tick_row)
    if ld > 0 and px < ld - 1e-9:
        px = _round_price(stock_code, ld)
        note += "|跌停clamp(ld=%g)" % ld

    return (px, note) if with_source else px


def _resolve_account_id(ContextInfo) -> str:
    try:
        from ant_account_snapshot import resolve_account_id

        return str(resolve_account_id(ContextInfo) or "").strip()
    except Exception:
        return ""


def _norm_volume(volume: int) -> int:
    vol = int(volume or 0)
    if vol <= 0:
        return 0
    # A 股/ETF 通常 100 股整数倍
    if vol < 100:
        return 0
    return (vol // 100) * 100


def place_limit_buy(
    ContextInfo,
    stock_code: str,
    price: float,
    volume: int,
    *,
    strategy_name: str = "蚂蚁-单点买入",
    user_order_id: str = "",
    quick_trade: int = 1,
    price_source: str = "",
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    限价买入。返回 (ok, reason, record)。
    ok=True 表示已调用 passorder（不代表一定成交）。
    price_source 仅用于日志与记录，标注委托价来源（如 卖一+1跳）。
    """
    code = str(stock_code or "").strip().upper()
    px = _round_price(code, float(price or 0))
    vol = _norm_volume(int(volume or 0))
    record: Dict[str, Any] = {
        "side": "buy",
        "stock_code": code,
        "price": px,
        "volume": vol,
        "strategy_name": str(strategy_name or "蚂蚁-单点买入"),
        "user_order_id": str(user_order_id or ""),
        "at": _now_iso(),
        "status": "error",
        "msg": "",
    }
    if price_source:
        record["price_source"] = str(price_source)
    if not code or px <= 0 or vol <= 0:
        record["msg"] = "bad_params"
        return False, record["msg"], record
    if ContextInfo is None:
        record["msg"] = "no_context"
        return False, record["msg"], record
    fn = _PASSORDER
    if not callable(fn):
        try:
            import builtins

            fn = getattr(builtins, "passorder", None)
        except Exception:
            fn = None
    if not callable(fn):
        record["msg"] = "passorder_unbound"
        return False, record["msg"], record
    aid = _resolve_account_id(ContextInfo)
    if not aid:
        record["msg"] = "no_account_id"
        return False, record["msg"], record
    record["account_id"] = aid
    raw_uid = str(user_order_id or "")
    # QMT userOrderId 限长 32：保留末尾（含 rule_id），避免多规则撞车
    pass_uid = raw_uid[-32:] if len(raw_uid) > 32 else raw_uid
    record["user_order_id"] = raw_uid
    record["pass_uid"] = pass_uid
    try:
        # passorder(opType, orderType, accountid, orderCode, prType, price, volume,
        #           strategyName, quickTrade, userOrderId, ContextInfo)
        fn(
            OP_STOCK_BUY,
            ORDER_TYPE_SHARES,
            aid,
            code,
            PR_LIMIT,
            float(px),
            int(vol),
            str(strategy_name or "蚂蚁-单点买入"),
            int(quick_trade),
            pass_uid,
            ContextInfo,
        )
        record["status"] = "submitted"
        record["msg"] = "passorder_called"
        print(
            "[下单] 买入 %s px=%s vol=%s account=%s uid=%s src=%s qt=%s"
            % (code, px, vol, aid, user_order_id, price_source or "-", int(quick_trade))
        )
        return True, "ok", record
    except Exception as e:
        record["msg"] = "%s: %s" % (type(e).__name__, e)
        print("[下单] 买入失败 %s: %s" % (code, record["msg"]))
        return False, record["msg"], record


def place_limit_sell(
    ContextInfo,
    stock_code: str,
    price: float,
    volume: int,
    *,
    strategy_name: str = "蚂蚁-单点卖出",
    user_order_id: str = "",
    quick_trade: int = 1,
    price_source: str = "",
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    限价卖出。返回 (ok, reason, record)。
    ok=True 表示已调用 passorder（不代表一定成交）。
    price_source 仅用于日志与记录，标注委托价来源（如 买一-1跳）。
    """
    code = str(stock_code or "").strip().upper()
    px = _round_price(code, float(price or 0))
    vol = _norm_volume(int(volume or 0))
    record: Dict[str, Any] = {
        "side": "sell",
        "stock_code": code,
        "price": px,
        "volume": vol,
        "strategy_name": str(strategy_name or "蚂蚁-单点卖出"),
        "user_order_id": str(user_order_id or ""),
        "at": _now_iso(),
        "status": "error",
        "msg": "",
    }
    if price_source:
        record["price_source"] = str(price_source)
    if not code or px <= 0 or vol <= 0:
        record["msg"] = "bad_params"
        return False, record["msg"], record
    if ContextInfo is None:
        record["msg"] = "no_context"
        return False, record["msg"], record
    fn = _PASSORDER
    if not callable(fn):
        try:
            import builtins

            fn = getattr(builtins, "passorder", None)
        except Exception:
            fn = None
    if not callable(fn):
        record["msg"] = "passorder_unbound"
        return False, record["msg"], record
    aid = _resolve_account_id(ContextInfo)
    if not aid:
        record["msg"] = "no_account_id"
        return False, record["msg"], record
    record["account_id"] = aid
    raw_uid = str(user_order_id or "")
    pass_uid = raw_uid[-32:] if len(raw_uid) > 32 else raw_uid
    record["user_order_id"] = raw_uid
    record["pass_uid"] = pass_uid
    try:
        fn(
            OP_STOCK_SELL,
            ORDER_TYPE_SHARES,
            aid,
            code,
            PR_LIMIT,
            float(px),
            int(vol),
            str(strategy_name or "蚂蚁-单点卖出"),
            int(quick_trade),
            pass_uid,
            ContextInfo,
        )
        record["status"] = "submitted"
        record["msg"] = "passorder_called"
        print(
            "[下单] 卖出 %s px=%s vol=%s account=%s uid=%s src=%s qt=%s"
            % (code, px, vol, aid, user_order_id, price_source or "-", int(quick_trade))
        )
        return True, "ok", record
    except Exception as e:
        record["msg"] = "%s: %s" % (type(e).__name__, e)
        print("[下单] 卖出失败 %s: %s" % (code, record["msg"]))
        return False, record["msg"], record

def place_market_sell(
    ContextInfo,
    stock_code: str,
    volume: int,
    *,
    strategy_name: str = "蚂蚁-市价卖出",
    user_order_id: str = "",
    quick_trade: int = 1,
    ref_price: float = 0.0,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    交易所市价卖出。返回 (ok, reason, record)。
    ok=True 表示已调用 passorder（不代表一定成交）。
    价格参数传 0（市价申报由交易所按盘口成交）；ref_price 仅写入记录便于对照。
    """
    code = str(stock_code or "").strip().upper()
    vol = _norm_volume(int(volume or 0))
    pr_type = resolve_market_sell_pr_type(code)
    try:
        ref_px = float(ref_price or 0)
    except (TypeError, ValueError):
        ref_px = 0.0
    record: Dict[str, Any] = {
        "side": "sell",
        "stock_code": code,
        "price": 0.0,
        "ref_price": ref_px,
        "volume": vol,
        "pr_type": int(pr_type),
        "pr_type_name": market_pr_type_name(pr_type),
        "order_price_type": "market",
        "strategy_name": str(strategy_name or "蚂蚁-市价卖出"),
        "user_order_id": str(user_order_id or ""),
        "at": _now_iso(),
        "status": "error",
        "msg": "",
    }
    if not code or vol <= 0:
        record["msg"] = "bad_params"
        return False, record["msg"], record
    if int(pr_type) == int(PR_LIMIT):
        record["msg"] = "refused_limit_prtype"
        return False, record["msg"], record
    if ContextInfo is None:
        record["msg"] = "no_context"
        return False, record["msg"], record
    fn = _PASSORDER
    if not callable(fn):
        try:
            import builtins

            fn = getattr(builtins, "passorder", None)
        except Exception:
            fn = None
    if not callable(fn):
        record["msg"] = "passorder_unbound"
        return False, record["msg"], record
    aid = _resolve_account_id(ContextInfo)
    if not aid:
        record["msg"] = "no_account_id"
        return False, record["msg"], record
    record["account_id"] = aid
    raw_uid = str(user_order_id or "")
    pass_uid = raw_uid[-32:] if len(raw_uid) > 32 else raw_uid
    record["user_order_id"] = raw_uid
    record["pass_uid"] = pass_uid
    try:
        fn(
            OP_STOCK_SELL,
            ORDER_TYPE_SHARES,
            aid,
            code,
            int(pr_type),
            0.0,
            int(vol),
            str(strategy_name or "蚂蚁-市价卖出"),
            int(quick_trade),
            pass_uid,
            ContextInfo,
        )
        record["status"] = "submitted"
        record["msg"] = "passorder_called"
        print(
            "[下单] 市价卖出 %s prType=%s(%s) vol=%s account=%s uid=%s qt=%s"
            % (code, pr_type, market_pr_type_name(pr_type), vol, aid, user_order_id, int(quick_trade))
        )
        return True, "ok", record
    except Exception as e:
        record["msg"] = "%s: %s" % (type(e).__name__, e)
        print("[下单] 市价卖出失败 %s: %s" % (code, record["msg"]))
        return False, record["msg"], record


def cancel_order_sysid(
    ContextInfo,
    order_sysid: str,
    *,
    account_type: str = "STOCK",
) -> Tuple[bool, str, Dict[str, Any]]:
    """调用 QMT cancel(orderId, accountId, accountType, ContextInfo)。"""
    sysid = str(order_sysid or "").strip()
    record: Dict[str, Any] = {
        "side": "cancel",
        "order_sysid": sysid,
        "at": _now_iso(),
        "status": "error",
        "msg": "",
    }
    if not sysid or sysid in ("0", "-1"):
        record["msg"] = "bad_sysid"
        return False, record["msg"], record
    if ContextInfo is None:
        record["msg"] = "no_context"
        return False, record["msg"], record
    fn = _CANCEL
    if not callable(fn):
        try:
            import builtins

            fn = getattr(builtins, "cancel", None)
        except Exception:
            fn = None
    if not callable(fn):
        record["msg"] = "cancel_unbound"
        return False, record["msg"], record
    aid = _resolve_account_id(ContextInfo)
    if not aid:
        record["msg"] = "no_account_id"
        return False, record["msg"], record
    record["account_id"] = aid
    try:
        fn(sysid, aid, str(account_type or "STOCK"), ContextInfo)
        record["status"] = "cancel_sent"
        record["msg"] = "cancel_called"
        print("[下单] 撤单 sysid=%s account=%s" % (sysid, aid))
        return True, "ok", record
    except Exception as e:
        record["msg"] = "%s: %s" % (type(e).__name__, e)
        print("[下单] 撤单失败: %s" % record["msg"])
        return False, record["msg"], record


def append_order_record(results: Dict[str, Any], record: Dict[str, Any]) -> None:
    if not isinstance(results, dict) or not isinstance(record, dict):
        return
    orders = results.setdefault("orders", [])
    if not isinstance(orders, list):
        orders = []
        results["orders"] = orders
    orders.append(dict(record))
    if len(orders) > 200:
        results["orders"] = orders[-200:]
    results["updated_at"] = _now_iso()
    # 买入成交记建仓日：只打日志，不读写 json
    try:
        _ped = _position_entry_mod()
        if _ped is not None:
            _ped.note_from_order_record(record)
    except Exception:
        pass
    # 成交打腿日志。腿名用订单上已有的，不读 json。
    try:
        _fl = _filled_legs_mod()
        if _fl is not None:
            _fl.note_from_order_record(record)
    except Exception:
        pass
