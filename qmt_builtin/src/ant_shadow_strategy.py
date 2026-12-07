# -*- coding: utf-8 -*-
"""Shadow 联调：tick 驱动。任务来自会话快照，结果打进策略日志。"""
import os
import sys
import time
from typing import Any, Dict, List, Optional

try:
    from keep_half_utils import half_remaining_volume as _kh_half_remaining_volume
except ImportError:
    try:
        from qmt_builtin.keep_half_utils import half_remaining_volume as _kh_half_remaining_volume  # type: ignore
    except ImportError:
        _kh_half_remaining_volume = None  # type: ignore

SHADOW_VERSION = "20261120.1"
SEED_INTERVAL_SEC = 3
AUCTION_SEED_INTERVAL_SEC = 1.0
# 盘中 quotes_recv_at(本机收到推送墙钟) 落后超过该秒数 → full_tick 补种
# 须早于主程序「行情推送停」告警（约 50s），否则会先告警再补种
QUOTE_STALE_SEED_SEC = 18.0

QUOTE_FRESH_GATE_TIMEOUT_SEC = 5.0
# 重载/刚武装后：禁止快照/补种首轮用旧 timetag 开火。结构：
# {"active": bool, "armed_wall": float, "reason": str,
#  "anchor_by_code": {code: last_tick_time}, "log_at": {key: ts}}
_QUOTE_FRESH_GATE = None
_SELL_HIT_TYPES_FOR_QUOTE_GATE = (
    "single_sell_hit",
    "breakthrough_sell_hit",
    "best_sell_hit",
    "cage_sell_hit",
    "grid_sell_hit",
    "scheduled_clear_hit",
)


def _timetag_to_sec(tt: str) -> int:
    s = str(tt or "").strip()
    if len(s) >= 8 and s[2] == ":" and s[5] == ":":
        try:
            return int(s[0:2]) * 3600 + int(s[3:5]) * 60 + int(s[6:8])
        except (TypeError, ValueError):
            return -1
    digits = "".join(c for c in s if c.isdigit())
    if len(digits) >= 6:
        try:
            return int(digits[0:2]) * 3600 + int(digits[2:4]) * 60 + int(digits[4:6])
        except (TypeError, ValueError):
            return -1
    return -1


def _timetag_newer(cur: str, anchor: str) -> bool:
    """行情 timetag 是否严格新于锚点。空 cur 不算新；空锚点时任意非空 cur 算新。"""
    c = str(cur or "").strip()
    a = str(anchor or "").strip()
    if not c:
        return False
    if not a:
        return True
    cs = _timetag_to_sec(c)
    as_ = _timetag_to_sec(a)
    if cs >= 0 and as_ >= 0:
        return cs > as_
    return c > a


def _arm_quote_fresh_gate(reason: str = "reload") -> None:
    """重载/任务刚武装：记下墙钟与各股当前 last_tick_time 作为锚点。"""
    global _QUOTE_FRESH_GATE
    import time as _time

    anchors = {}
    stocks = (_RESULTS or {}).get("stocks") if isinstance(_RESULTS, dict) else {}
    if isinstance(stocks, dict):
        for code, bucket in stocks.items():
            c = str(code or "").strip().upper()
            if not c or not isinstance(bucket, dict):
                continue
            anchors[c] = str(bucket.get("last_tick_time") or "").strip()
    for c in list(_SUBSCRIBED_CODES or []):
        cu = str(c or "").strip().upper()
        if cu and cu not in anchors:
            anchors[cu] = ""
    _QUOTE_FRESH_GATE = {
        "active": True,
        "armed_wall": float(_time.time()),
        "reason": str(reason or "reload"),
        "anchor_by_code": anchors,
        "log_at": {},
    }
    print(
        "[交易核心] quote_fresh_gate armed reason=%s codes=%d timeout=%.0fs"
        % (reason, len(anchors), float(QUOTE_FRESH_GATE_TIMEOUT_SEC))
    )


def _release_quote_fresh_gate_code(code: str, timetag: str) -> None:
    """正常 tick 推进后，该股锚点释放；全部释放则关闭闸。"""
    global _QUOTE_FRESH_GATE
    gate = _QUOTE_FRESH_GATE
    if not isinstance(gate, dict) or not gate.get("active"):
        return
    c = str(code or "").strip().upper()
    if not c:
        return
    anchors = gate.get("anchor_by_code")
    if not isinstance(anchors, dict) or c not in anchors:
        return
    if not _timetag_newer(timetag, str(anchors.get(c) or "")):
        return
    anchors.pop(c, None)
    if not anchors:
        gate["active"] = False
        print("[交易核心] quote_fresh_gate cleared (all codes fresh)")


def _quote_gate_log(key: str, msg: str, *, every_sec: float = 5.0) -> None:
    import time as _time

    gate = _QUOTE_FRESH_GATE if isinstance(_QUOTE_FRESH_GATE, dict) else {}
    log_at = gate.setdefault("log_at", {}) if isinstance(gate, dict) else {}
    now = _time.time()
    last = float(log_at.get(key) or 0) if isinstance(log_at, dict) else 0.0
    if now - last < float(every_sec):
        return
    if isinstance(log_at, dict):
        log_at[key] = now
    print(msg)


def _code_quote_timetag(
    code: str,
    tick_row: Optional[Dict[str, Any]] = None,
    ev: Optional[Dict[str, Any]] = None,
) -> str:
    """取用于新鲜度判断的行情 timetag（不认 recv_at）。"""
    if isinstance(tick_row, dict):
        raw = None
        if ShadowTickRunner is not None:
            try:
                raw = ShadowTickRunner._tick_row_timetag(tick_row)
            except Exception:
                raw = None
        if raw is None:
            raw = tick_row.get("timetag") or tick_row.get("time")
        if ShadowTickRunner is not None:
            try:
                tt = ShadowTickRunner._format_tick_time(raw)
                if tt:
                    return tt
            except Exception:
                pass
        s = str(raw or "").strip()
        if s:
            return s
    if isinstance(ev, dict):
        tt = str(ev.get("tick_time") or "").strip()
        if tt:
            return tt
    stocks = (_RESULTS or {}).get("stocks") if isinstance(_RESULTS, dict) else {}
    bucket = (stocks or {}).get(str(code or "").strip().upper()) or {}
    if isinstance(bucket, dict):
        return str(bucket.get("last_tick_time") or "").strip()
    return ""


def _refresh_code_full_tick(code: str):
    """超时后拉一次 ContextInfo.get_full_tick；返回 (row, tick_time, last_price)。"""
    global _RESULTS
    c = str(code or "").strip().upper()
    if not c:
        return None, "", 0.0
    ctx = _CONTEXT
    if ctx is None or not hasattr(ctx, "get_full_tick"):
        return None, "", 0.0
    try:
        tick_map = ctx.get_full_tick([c])
    except Exception as e:
        print("[交易核心] stale_quote_block full_tick失败 %s: %s" % (c, e))
        return None, "", 0.0
    if not isinstance(tick_map, dict) or not tick_map:
        return None, "", 0.0
    row = None
    if _light_row is not None:
        row = _light_row(tick_map.get(c))
        if not row:
            row = _light_row(tick_map.get(c.lower()) or tick_map.get(c.upper()))
    elif isinstance(tick_map.get(c), dict):
        row = tick_map.get(c)
    if not isinstance(row, dict) or not row:
        return None, "", 0.0
    try:
        lp = float(extract_tick_price(row) or 0)
    except Exception:
        lp = 0.0
    if lp <= 0:
        try:
            lp = float(row.get("lastPrice") or row.get("last_price") or 0)
        except (TypeError, ValueError):
            lp = 0.0
    raw_tt = None
    if ShadowTickRunner is not None:
        try:
            raw_tt = ShadowTickRunner._tick_row_timetag(row)
        except Exception:
            raw_tt = None
    if raw_tt is None:
        raw_tt = row.get("timetag") or row.get("time")
    tick_time = (
        ShadowTickRunner._format_tick_time(raw_tt)
        if ShadowTickRunner is not None
        else str(raw_tt or "")
    )
    if _RESULTS is not None and lp > 0:
        try:
            update_price_snapshot(_RESULTS, c, lp, tick_time, tick_row=row)
        except Exception:
            pass
    return row, str(tick_time or "").strip(), float(lp or 0)


def _prepare_sell_quote_under_gate(
    code: str,
    *,
    ev: Dict[str, Any],
    tick_dict: Optional[Dict[str, Any]],
    last_px: float,
):
    """快照/补种闸：无新 timetag 则等；超时拉 full_tick；仍旧则跳过。

    返回 (action, tick_dict, last_px)
    action: "ok" | "wait" | "block"
    """
    import time as _time

    gate = _QUOTE_FRESH_GATE
    if not isinstance(gate, dict) or not gate.get("active"):
        return "ok", tick_dict, last_px
    c = str(code or "").strip().upper()
    anchors = gate.get("anchor_by_code")
    if not isinstance(anchors, dict) or c not in anchors:
        return "ok", tick_dict, last_px
    anchor = str(anchors.get(c) or "")
    cur_tt = _code_quote_timetag(c, tick_dict, ev)
    if _timetag_newer(cur_tt, anchor):
        _release_quote_fresh_gate_code(c, cur_tt)
        return "ok", tick_dict, last_px

    armed_wall = float(gate.get("armed_wall") or 0)
    elapsed = _time.time() - armed_wall
    reason = str(gate.get("reason") or "reload")
    if elapsed < float(QUOTE_FRESH_GATE_TIMEOUT_SEC):
        _quote_gate_log(
            "wait:%s" % c,
            "[交易核心] stale_quote_wait %s cur=%s anchor=%s elapsed=%.1fs reason=%s"
            % (c, cur_tt or "-", anchor or "-", elapsed, reason),
            every_sec=2.0,
        )
        return "wait", tick_dict, last_px

    row, tt, lp = _refresh_code_full_tick(c)
    if row is not None and _timetag_newer(tt, anchor):
        _release_quote_fresh_gate_code(c, tt)
        use_lp = float(lp or 0) if float(lp or 0) > 0 else float(last_px or 0)
        print(
            "[交易核心] stale_quote_refresh %s new_tt=%s anchor=%s last=%.4f"
            % (c, tt or "-", anchor or "-", use_lp)
        )
        return "ok", row, use_lp

    _quote_gate_log(
        "block:%s" % c,
        "[交易核心] stale_quote_block %s cur=%s refresh_tt=%s anchor=%s reason=%s → 跳过等下一拍"
        % (c, cur_tt or "-", tt or "-", anchor or "-", reason),
        every_sec=5.0,
    )
    return "block", tick_dict, last_px

NIGHT_RETRY_INTERVAL_SEC = 3.0
NIGHT_PENDING_TIMEOUT_SEC = 90.0
# 策略重新运行时 QMT 会先回放图表日线（通常约 3 秒，从第 0 根重放时更久）。
# 回放期间 quickTrade=1 的委托会被 QMT 丢掉、2 会在历史价上真报出去，两个都不能用。
# 所以：回放期间一律不报单，用 is_last_bar() 校准，回到最后一根 K 线再恢复。
STARTUP_TASK_HOLD_SEC = 3.0
_TASKS_HOLD_UNTIL = 0.0
_TASKS_HOLD_NOTE = False
# handlebar 里 is_last_bar()=False 即处于历史回放。夜间无新 K 线时 handlebar 可能不再触发，
# 用「多久没收到 handlebar」兜底清标志，避免夜市单被永久挡住。
REPLAY_STALE_SEC = 120.0
_REPLAY_ACTIVE = False
_LAST_HANDLEBAR_TS = 0.0
_REPLAY_SKIP_NOTE_TS = 0.0
# 今日会话还没载入（QMT 仍挂着昨日会话，通常在 09:15~09:25 集合竞价这段时间）时不判触发。
# 否则会拿昨日的均线值 + 集合竞价虚价判出命中，命中即记 done，而报单又被
# _drop_stale_session 拦下 → 该任务当天彻底作废，后面真跌破也永远不买。
_STALE_EVAL_NOTE = ""
_TRADE_DATES = None  # set of datetime.date，来自 QMT，不读本地日历文件
_TRADE_DATES_LO = None
_TRADE_DATES_HI = None
_TRADE_DATES_ASKED_LO = None
_TRADE_DATES_ASKED_HI = None
_TRADE_DATES_FAIL_ON = None
_ORDERS_ENABLED = True
_MIN_BUY_AMOUNT = 0.0
_BUY_SHRINK_MIN_RATIO_PCT = 0.0
_BUY_BLOCK_ENABLED = False
_BUY_BLOCK_START = "09:30:00"
_BUY_BLOCK_END = "09:31:30"
_PASSORDER_MOD = None
_TICK_RUNNER_MTIME = 0.0
_TICK_RUNNER_MOD = None
ShadowTickRunner = None  # filled by _ensure_tick_runner_module
_light_row = None  # filled by _ensure_tick_runner_module
_NIGHT_LAST_ATTEMPT = {}  # task_id -> unix ts

try:
    from ant_qmt_paths import QMT_BUILTIN_DIR
except ImportError:
    from qmt_builtin.ant_qmt_paths import QMT_BUILTIN_DIR

if QMT_BUILTIN_DIR not in sys.path:
    sys.path.insert(0, QMT_BUILTIN_DIR)


def _load_py_module(module_key, filename):
    """从 QMT python 目录按 mtime 热加载；同 mtime 复用 sys.modules，避免反复 exec 清空绑定。"""
    import importlib.util

    path = os.path.join(QMT_BUILTIN_DIR, filename)
    if not os.path.isfile(path):
        return None
    mod_name = "%s_%d" % (module_key, int(os.path.getmtime(path)))
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _import_rules_io_module():
    """QMT 停启策略不卸载 sys.modules；必须从磁盘热加载 ant_rules_io。"""
    mod = _load_py_module("ant_rules_io", "ant_rules_io.py")
    if mod is not None:
        return mod
    import importlib

    for key in list(sys.modules.keys()):
        if key == "ant_rules_io" or key.startswith("ant_rules_io_"):
            sys.modules.pop(key, None)
    import ant_rules_io as legacy

    return importlib.reload(legacy)


_rio = _import_rules_io_module()
PROJECT_ROOT = _rio.PROJECT_ROOT
RESULTS_FLUSH_INTERVAL_SEC = _rio.RESULTS_FLUSH_INTERVAL_SEC
RULES_RELOAD_INTERVAL_SEC = _rio.RULES_RELOAD_INTERVAL_SEC
append_stock_event = _rio.append_stock_event
collect_subscribe_codes = _rio.collect_subscribe_codes
default_paths = _rio.default_paths
empty_results = _rio.empty_results
ensure_results_trade_date = getattr(_rio, "ensure_results_trade_date", None)
if ensure_results_trade_date is None:
    def ensure_results_trade_date(results, trade_date):  # type: ignore
        return False
extract_tick_price = _rio.extract_tick_price
QUOTE_CANARY_CODE = getattr(_rio, "QUOTE_CANARY_CODE", "000001.SZ")
load_json = _rio.load_json
load_rules_armed = _rio.load_rules_armed
rules_file_signature = _rio.rules_file_signature
save_json_atomic = _rio.save_json_atomic
update_price_snapshot = _rio.update_price_snapshot
prune_results_stocks = getattr(_rio, "prune_results_stocks", None)
if prune_results_stocks is None:
    def prune_results_stocks(results, keep_codes):  # type: ignore
        if not isinstance(results, dict):
            return 0
        stocks = results.get("stocks")
        if not isinstance(stocks, dict):
            return 0
        keep = {str(c).strip().upper() for c in (keep_codes or []) if c}
        removed = 0
        for code in list(stocks.keys()):
            if str(code).strip().upper() not in keep:
                del stocks[code]
                removed += 1
        results["stocks"] = stocks
        return removed


def _ensure_tick_runner_module() -> bool:
    """按 mtime 热加载 ant_tick_runner，避免 QMT 同进程缓存旧版（无 single_buy）。"""
    global _TICK_RUNNER_MTIME, _TICK_RUNNER_MOD, ShadowTickRunner, _light_row
    path = os.path.join(QMT_BUILTIN_DIR, "ant_tick_runner.py")
    mtime = os.path.getmtime(path) if os.path.isfile(path) else 0.0
    if (
        _TICK_RUNNER_MOD is not None
        and ShadowTickRunner is not None
        and _light_row is not None
        and mtime == _TICK_RUNNER_MTIME
    ):
        return False
    mod = _load_py_module("ant_tick_runner", "ant_tick_runner.py")
    if mod is None:
        try:
            import ant_tick_runner as legacy  # noqa: WPS433
        except ImportError:
            from qmt_builtin import ant_tick_runner as legacy  # noqa: WPS433
        import importlib

        for key in list(sys.modules.keys()):
            if key == "ant_tick_runner" or key.startswith("ant_tick_runner_"):
                sys.modules.pop(key, None)
        mod = importlib.reload(legacy)
    _TICK_RUNNER_MOD = mod
    _TICK_RUNNER_MTIME = mtime
    ShadowTickRunner = mod.ShadowTickRunner
    _light_row = mod._light_row
    src_ok = False
    try:
        import inspect

        src_ok = "single_buy" in inspect.getsource(mod.ShadowTickRunner._process_row)
        src_sell = "single_sell" in inspect.getsource(mod.ShadowTickRunner._process_row)
        src_bsell = "breakthrough_sell" in inspect.getsource(mod.ShadowTickRunner._process_row)
        src_elastic = "best_sell" in inspect.getsource(mod.ShadowTickRunner._process_row)
        src_bbuy = "best_buy" in inspect.getsource(mod.ShadowTickRunner._process_row)
        src_cage = "cage_buy" in inspect.getsource(mod.ShadowTickRunner._process_row)
        src_grid = "grid_buy" in inspect.getsource(mod.ShadowTickRunner._process_row)
        src_sc = "scheduled_clear" in inspect.getsource(mod.ShadowTickRunner._process_row)
        src_early = "early_place" in inspect.getsource(mod.ShadowTickRunner._process_row) or (
            "early_order_enabled" in inspect.getsource(mod.ShadowTickRunner.__init__)
        )
    except Exception:
        src_ok = False
        src_sell = False
        src_bsell = False
        src_elastic = False
        src_bbuy = False
        src_cage = False
        src_grid = False
        src_sc = False
        src_early = False
    print(
        "[交易核心] tick_runner 热加载 mtime=%s 单点买=%s 单点卖=%s 突破卖=%s 弹性卖=%s 弹性买=%s 笼子=%s 网格=%s 清仓=%s 提前=%s file=%s"
        % (
            int(mtime),
            src_ok,
            src_sell,
            src_bsell,
            src_elastic,
            src_bbuy,
            src_cage,
            src_grid,
            src_sc,
            src_early,
            path,
        )
    )
    return True

#          tick      ContextInfo handlebar        
_RUNNER = None
_SUB_ID = None
_RESULTS = None
_RULES_PATH = ""
_RESULTS_PATH = ""
_RULES_SIG = ""
_TICK_COUNT = 0
_CONTEXT = None
_IN_HANDLEBAR = False
_DEFERRED_CANCELS = []
_SUBSCRIBED_CODES: List[str] = []
_LAST_SEED_TS = 0.0
_LAST_SEED_LOG_TS = 0.0
_LAST_SEED_LOG_KEY = ""
_LAST_PERIODIC_TS = 0.0
_LAST_FLUSH_TS = 0.0
_LAST_ACCOUNT_SYNC_TS = 0.0
_ACCOUNT_SNAPSHOT_IMPORT_ERR = ""
_ACCOUNT_SNAPSHOT_SKIP_REASON = ""
ACCOUNT_SYNC_INTERVAL_SEC = 5.0
_PENDING_RESUBSCRIBE: Optional[List[str]] = None
_SESSION_MODE = False
_SESSION_MTIME = 0.0
_SESSION_MTIME_FAIL = 0.0
_SESSION_DONE_IDS = set()
_SESSION_DONE_LEGS = set()
_SESSION_BLOCK_NOTE = ""
_ACCOUNT_SNAP_REQUEST = False
_AFTERNOON_OPEN_HB_DAY = ""
_LOGGED_ORDER_N = 0
_CASH_WAIT_REM = {}


def peek_results():
    """供入口文件在大 QMT 作用域内拉取资金后写入 results。"""
    return _RESULTS


def _get_passorder_mod():
    global _PASSORDER_MOD
    mod = _load_py_module("ant_passorder", "ant_passorder.py")
    if mod is not None:
        _PASSORDER_MOD = mod
        # 热加载新模块后从 builtins 回灌绑定
        if hasattr(mod, "bind_runtime_globals") and not getattr(mod, "is_bound", lambda: False)():
            try:
                mod.bind_runtime_globals(None)
            except Exception:
                pass
    return _PASSORDER_MOD


def _task_leg_key(task):
    leg = str((task or {}).get("leg_key") or "").strip()
    if leg:
        return leg
    meta = (task or {}).get("metadata") or {}
    if isinstance(meta, dict):
        return str(meta.get("leg_key") or "").strip()
    return ""


def _remember_finished(task_id, stock_code="", leg_key=""):
    """记下本进程已结束的一笔。会话重载时压住外面重发的同一笔。"""
    tid = str(task_id or "").strip()
    if tid:
        _SESSION_DONE_IDS.add(tid)
    code = str(stock_code or "").strip().upper()
    leg = str(leg_key or "").strip()
    if code and leg:
        _SESSION_DONE_LEGS.add((code, leg))


def _disarm_task_in_rules_armed(task_id: str) -> None:
    """下单成功后只记在本进程。不再改 rules_armed.json。"""
    tid = str(task_id or "").strip()
    if not tid:
        return
    _remember_finished(tid)
    print("[交易核心] 任务已结束，会话重载时保持关闭: %s" % tid)


def _forget_finished(task_id, stock_code="", leg_key=""):
    """去掉本进程已结束标记，供等资金再次执行后继续触发。"""
    tid = str(task_id or "").strip()
    if tid:
        drop = [
            k
            for k in list(_SESSION_DONE_IDS)
            if str(k) == tid or str(k).startswith(tid + "@g")
        ]
        for k in drop:
            _SESSION_DONE_IDS.discard(k)
    code = str(stock_code or "").strip().upper()
    leg = str(leg_key or "").strip()
    if not (code and leg) and tid:
        t = _find_runner_task(tid)
        if isinstance(t, dict):
            if not code:
                code = str(t.get("stock_code") or "").strip().upper()
            if not leg:
                leg = _task_leg_key(t)
    if code and leg:
        _SESSION_DONE_LEGS.discard((code, leg))


def _reopen_cash_wait_task(task_id: str, stock_code: str = "", leg_key: str = "") -> None:
    """从会话已结束和 runner done 中解开，让等资金任务能再次触发。"""
    tid = str(task_id or "").strip()
    if not tid:
        return
    prefix = tid + "@g"
    _forget_finished(tid, stock_code, leg_key)
    try:
        if _RUNNER is not None:
            for st in (_RUNNER._states or {}).values():
                ids = getattr(st, "done_task_ids", None)
                if not ids:
                    continue
                for k in [x for x in list(ids) if str(x) == tid or str(x).startswith(prefix)]:
                    ids.discard(k)
            if hasattr(_RUNNER, "dump_done_task_ids") and _RESULTS is not None:
                _RESULTS["done_task_ids"] = _RUNNER.dump_done_task_ids()
        elif isinstance(_RESULTS, dict) and isinstance(_RESULTS.get("done_task_ids"), list):
            done = list(_RESULTS.get("done_task_ids") or [])
            new_done = [
                x for x in done if str(x) != tid and not str(x).startswith(prefix)
            ]
            if len(new_done) != len(done):
                _RESULTS["done_task_ids"] = new_done
    except Exception as e:
        print("[交易核心] 解开等资金任务错误: %s" % e)


def _task_cash_wait_open(task) -> bool:
    """武装任务仍在等资金（剩余量够一手）。"""
    if not isinstance(task, dict):
        return False
    tid = str(task.get("task_id") or "").strip()
    rem = None
    if tid and tid in _CASH_WAIT_REM:
        try:
            rem = int(_CASH_WAIT_REM[tid])
        except (TypeError, ValueError):
            rem = None
    if rem is None:
        for key in ("remaining_volume", "max_volume"):
            if task.get(key) is None:
                continue
            try:
                rem = int(task.get(key) or 0)
                break
            except (TypeError, ValueError):
                rem = None
    if not bool(task.get("cash_wait_active")) and not (tid and tid in _CASH_WAIT_REM):
        return False
    if rem is None:
        return bool(task.get("cash_wait_active"))
    return rem >= 100


def _mark_grid_point_in_rules_armed(task_id: str, grid_index: int, all_done: bool = False) -> None:
    """网格点位记在本进程。全部完成才把整笔标成结束。不再写 rules_armed.json。"""
    tid = str(task_id or "").strip()
    if not tid:
        return
    try:
        gi = int(grid_index)
    except (TypeError, ValueError):
        return
    _remember_finished("%s@g%d" % (tid, gi))
    if all_done:
        _remember_finished(tid)
    print("[交易核心] 网格已记下 %s g=%s all=%s" % (tid, gi, all_done))


def _seed_done_from_results_orders() -> None:
    """用已成功下过的本地 orders 填充 done_task_ids，避免重跑策略后复打。"""
    global _RESULTS, _RUNNER
    if _RUNNER is None or not isinstance(_RESULTS, dict):
        return
    ids = list(_RESULTS.get("done_task_ids") or [])
    for o in _RESULTS.get("orders") or []:
        if not isinstance(o, dict):
            continue
        tid = str(o.get("task_id") or "").strip()
        if not tid:
            continue
        msg = str(o.get("msg") or "")
        st = str(o.get("status") or "").lower()
        ev = str(o.get("event_type") or "")
        if msg == "passorder_called" or st in ("submitted", "filled", "error", "skipped"):
            # 提前挂单不算 done，确认/成交才锁定
            if bool(o.get("early_order")) and st != "filled" and ev != "early_confirm":
                continue
            # 夜市/定时清仓：须柜台已报后才锁定，废单允许重试
            if ev in (
                "night_buy_hit",
                "night_sell_hit",
                "scheduled_clear_hit",
            ) or "夜市" in str(o.get("strategy_name") or "") or "定时清仓" in str(
                o.get("strategy_name") or ""
            ):
                try:
                    bst = int(o.get("broker_status")) if o.get("broker_status") is not None else -1
                except (TypeError, ValueError):
                    bst = -1
                if bst == 57 or st == "error":
                    continue
                if bst not in (50, 51, 52, 55, 56) and st != "filled":
                    continue
            gi = o.get("grid_index")
            key = tid
            if gi is not None and (
                ev.startswith("grid_")
                or ev == "early_confirm"
            ):
                try:
                    key = "%s@g%d" % (tid, int(gi))
                except (TypeError, ValueError):
                    key = tid
            if st == "skipped":
                sysid = str(o.get("order_sysid") or "")
                cash_block = str(o.get("cash_block") or "")
                if sysid in ("NO_CASH", "SKIPPED_MIN_BUY") or cash_block:
                    if _task_cash_wait_open(_find_runner_task(tid)):
                        continue
            if key not in ids:
                ids.append(key)
    try:
        _RUNNER.hydrate_done_task_ids(ids)
        _RESULTS["done_task_ids"] = _RUNNER.dump_done_task_ids()
    except Exception as e:
        print("[交易核心] 种子 done_task_ids 错误: %s" % e)
    try:
        for t in list(getattr(_RUNNER, "tasks", None) or []):
            if _task_cash_wait_open(t):
                _reopen_cash_wait_task(
                    str(t.get("task_id") or ""),
                    str(t.get("stock_code") or ""),
                    _task_leg_key(t),
                )
    except Exception as e:
        print("[交易核心] 解开等资金种子错误: %s" % e)


def _as_date(d):
    from datetime import datetime, date as date_cls

    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, date_cls):
        return d
    s = str(d or "").strip()[:10]
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        try:
            return datetime.strptime(s, "%Y-%m-%d").date()
        except ValueError:
            return None
    return None


def _parse_qmt_trade_date(item):
    from datetime import datetime, date as date_cls

    if isinstance(item, datetime):
        return item.date()
    if isinstance(item, date_cls):
        return item
    if isinstance(item, (int, float)):
        n = int(item)
        if 19900101 <= n <= 21001231:
            try:
                return datetime.strptime("%08d" % n, "%Y%m%d").date()
            except ValueError:
                return None
        try:
            sec = float(item) / 1000.0 if n > 10 ** 12 else float(item)
            return datetime.fromtimestamp(sec).date()
        except Exception:
            return None
    s = str(item or "").strip().replace("-", "").replace("/", "")[:8]
    if len(s) == 8 and s.isdigit():
        try:
            return datetime.strptime(s, "%Y%m%d").date()
        except ValueError:
            return None
    return None


def _fetch_qmt_trade_dates(start_d, end_d):
    """向 QMT 要交易日。只用 ContextInfo，不走 xtdata（会连 mini 端口 58610）。"""
    start_s = start_d.strftime("%Y%m%d")
    end_s = end_d.strftime("%Y%m%d")
    chunks = []
    ctx = _CONTEXT
    fn = getattr(ctx, "get_trading_dates", None) if ctx is not None else None
    if callable(fn):
        for args in (
            ("000300.SH", start_s, end_s, 80, "1d"),
            ("SH000300", start_s, end_s, 80, "1d"),
        ):
            try:
                raw = fn(*args)
            except Exception:
                raw = None
            if raw:
                chunks.append(raw)
                break
    found = set()
    for raw in chunks:
        for item in list(raw or []):
            dd = _parse_qmt_trade_date(item)
            if dd is not None:
                found.add(dd)
    return found


def _ensure_trade_dates(dd):
    """内存里要盖住 dd。同一窗口问过一次就不再反复调用。"""
    global _TRADE_DATES, _TRADE_DATES_LO, _TRADE_DATES_HI
    global _TRADE_DATES_ASKED_LO, _TRADE_DATES_ASKED_HI, _TRADE_DATES_FAIL_ON
    from datetime import datetime, timedelta

    if (
        _TRADE_DATES is not None
        and _TRADE_DATES_LO is not None
        and _TRADE_DATES_HI is not None
        and _TRADE_DATES_LO <= dd <= _TRADE_DATES_HI
    ):
        return
    if (
        _TRADE_DATES_ASKED_LO is not None
        and _TRADE_DATES_ASKED_HI is not None
        and _TRADE_DATES_ASKED_LO <= dd <= _TRADE_DATES_ASKED_HI
    ):
        return
    today = datetime.now().date()
    if _TRADE_DATES_FAIL_ON == today:
        return
    start = min(dd, today) - timedelta(days=10)
    end = max(dd, today) + timedelta(days=30)
    _TRADE_DATES_ASKED_LO = start
    _TRADE_DATES_ASKED_HI = end
    found = _fetch_qmt_trade_dates(start, end)
    if not found:
        _TRADE_DATES_FAIL_ON = today
        print("[交易核心] QMT 交易日不可用，改按周一到周五", flush=True)
        return
    _TRADE_DATES = found
    _TRADE_DATES_LO = min(found)
    _TRADE_DATES_HI = max(found)
    _TRADE_DATES_FAIL_ON = None
    print(
        "[交易核心] 交易日来自 QMT %s..%s 共%d天"
        % (_TRADE_DATES_LO.isoformat(), _TRADE_DATES_HI.isoformat(), len(found)),
        flush=True,
    )


def _is_trading_day_local(d):
    """用 QMT 交易日列表。列表盖住的日期以名单为准，盖不住才看周一到周五。"""
    dd = _as_date(d)
    if dd is None:
        try:
            return d.weekday() < 5
        except Exception:
            return False
    _ensure_trade_dates(dd)
    if (
        _TRADE_DATES is not None
        and _TRADE_DATES_LO is not None
        and _TRADE_DATES_HI is not None
        and _TRADE_DATES_LO <= dd <= _TRADE_DATES_HI
    ):
        return dd in _TRADE_DATES
    return dd.weekday() < 5


def _next_trading_day_915(after_date=None):
    from datetime import datetime, time as dtime, timedelta

    base = after_date or (datetime.now().date() + timedelta(days=1))
    check = base
    for _ in range(12):
        if _is_trading_day_local(check):
            return datetime.combine(check, dtime(9, 15))
        check = check + timedelta(days=1)
    return datetime.combine(datetime.now().date() + timedelta(days=1), dtime(9, 15))


def _arm_startup_task_hold():
    """把「开始处理任务」推到现在起 3 秒之后。重复调用只往后延，不往前缩。"""
    global _TASKS_HOLD_UNTIL
    deadline = time.time() + float(STARTUP_TASK_HOLD_SEC)
    if deadline > float(_TASKS_HOLD_UNTIL or 0):
        _TASKS_HOLD_UNTIL = deadline


def _startup_tasks_held() -> bool:
    """启动回放窗口内不判触发、不下单。窗口结束打一行。"""
    global _TASKS_HOLD_NOTE, _TASKS_HOLD_UNTIL
    until = float(_TASKS_HOLD_UNTIL or 0)
    if until <= 0:
        return False
    if time.time() < until:
        if not _TASKS_HOLD_NOTE:
            _TASKS_HOLD_NOTE = True
            print(
                "[交易核心] 启动回放中，前%.0f秒不处理任务"
                % float(STARTUP_TASK_HOLD_SEC),
                flush=True,
            )
        return True
    if _TASKS_HOLD_NOTE:
        _TASKS_HOLD_NOTE = False
        print("[交易核心] 启动等待结束，开始处理任务", flush=True)
    _TASKS_HOLD_UNTIL = 0.0
    return False


def _night_market_window_active():
    """与图表夜市定时器一致：非交易日 / 9:15 前 / 19:29:59.9 后 → 可挂，直至下一交易日 9:15。"""
    from datetime import datetime, time as dtime, timedelta

    now = datetime.now()
    end_at = _next_trading_day_915(now.date() + timedelta(days=1))
    # 若当天是交易日且尚未到 9:15，结束点为当天 9:15
    if _is_trading_day_local(now.date()) and now.time() < dtime(9, 15):
        end_at = datetime.combine(now.date(), dtime(9, 15))
    if now >= end_at:
        return False
    if not _is_trading_day_local(now.date()):
        return True
    if now.time() < dtime(9, 15):
        return True
    start = datetime.combine(now.date(), dtime(19, 29, 59, 900000))
    return now >= start


def _night_task_done(tid: str) -> bool:
    tid = str(tid or "").strip()
    if not tid or _RUNNER is None:
        return False
    try:
        for st in (_RUNNER._states or {}).values():
            if tid in getattr(st, "done_task_ids", set()):
                return True
    except Exception:
        pass
    try:
        if tid in list((_RESULTS or {}).get("done_task_ids") or []):
            return True
    except Exception:
        pass
    return False


def _mark_night_task_done(code: str, tid: str) -> None:
    global _RESULTS
    tid = str(tid or "").strip()
    code = str(code or "").strip().upper()
    if not tid:
        return
    try:
        if _RUNNER is not None:
            st = (_RUNNER._states or {}).get(code)
            if st is None and code:
                # 仍写入任意 state 的 done 集合：取第一个
                for _c, st2 in (_RUNNER._states or {}).items():
                    st = st2
                    break
            if st is not None:
                st.done_task_ids.add(tid)
            if hasattr(_RUNNER, "dump_done_task_ids") and _RESULTS is not None:
                _RESULTS["done_task_ids"] = _RUNNER.dump_done_task_ids()
    except Exception:
        pass
    _disarm_task_in_rules_armed(tid)


def _parse_order_at_ts(o) -> float:
    import time as _time
    from datetime import datetime as _dt

    raw = str((o or {}).get("at") or (o or {}).get("order_time") or "").strip()
    if not raw:
        return 0.0
    try:
        return _dt.strptime(raw[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S").timestamp()
    except Exception:
        try:
            return float(_time.time())
        except Exception:
            return 0.0


def _night_is_pending(tid: str) -> bool:
    """已 passorder 且未废单、未已报 → pending（超时后允许重试）。"""
    tid = str(tid or "").strip()
    if not tid or not isinstance(_RESULTS, dict):
        return False
    import time as _time

    now = _time.time()
    for o in reversed(list(_RESULTS.get("orders") or [])):
        if not isinstance(o, dict):
            continue
        if str(o.get("task_id") or "") != tid:
            continue
        ev = str(o.get("event_type") or "")
        if ev not in ("night_buy_hit", "night_sell_hit"):
            continue
        try:
            bst = int(o.get("broker_status")) if o.get("broker_status") is not None else -1
        except (TypeError, ValueError):
            bst = -1
        st = str(o.get("status") or "").lower()
        if bst == 57 or st == "error":
            return False
        if bst in (50, 51, 52, 55, 56) or st == "filled":
            return False
        msg = str(o.get("msg") or "")
        if msg == "passorder_called" or st in ("submitted", "passorder_called"):
            age = now - (_parse_order_at_ts(o) or now)
            if age > float(NIGHT_PENDING_TIMEOUT_SEC):
                return False
            return True
        return False
    return False


def _finalize_night_market_orders() -> bool:
    """柜台已报后 disarm + 记 done，供图表按已报回写。"""
    if not isinstance(_RESULTS, dict):
        return False
    changed = False
    for o in list(_RESULTS.get("orders") or []):
        if not isinstance(o, dict):
            continue
        ev = str(o.get("event_type") or "")
        if ev not in ("night_buy_hit", "night_sell_hit"):
            continue
        tid = str(o.get("task_id") or "").strip()
        if not tid or bool(o.get("night_confirmed")):
            continue
        try:
            bst = int(o.get("broker_status")) if o.get("broker_status") is not None else -1
        except (TypeError, ValueError):
            bst = -1
        st = str(o.get("status") or "").lower()
        if bst not in (50, 51, 52, 55, 56) and st != "filled":
            continue
        code = str(o.get("stock_code") or "").strip().upper()
        _mark_night_task_done(code, tid)
        o["night_confirmed"] = True
        changed = True
        print(
            "[交易核心] 夜市确认 %s tid=%s bst=%s sysid=%s"
            % (code, tid, bst, o.get("order_sysid"))
        )
    return changed


def _poll_night_market_events():
    """时间窗内对已武装夜市规则发出挂单事件（不依赖 tick）。"""
    global _NIGHT_LAST_ATTEMPT
    if not _ORDERS_ENABLED or _RUNNER is None:
        return []
    if not _night_market_window_active():
        return []
    import time as _time

    now = _time.time()
    events = []
    for t in list(getattr(_RUNNER, "tasks", None) or []):
        if not isinstance(t, dict) or not t.get("enabled", True):
            continue
        rtype = str(t.get("rule_type") or "").strip()
        if rtype not in ("night_buy", "night_sell"):
            continue
        tid = str(t.get("task_id") or "").strip()
        code = str(t.get("stock_code") or "").strip().upper()
        trig = float(t.get("trigger_price") or 0)
        vol = int(t.get("max_volume") or 0)
        if not tid or not code or trig <= 0 or vol <= 0:
            continue
        if _night_task_done(tid):
            continue
        if _night_is_pending(tid):
            continue
        last = float(_NIGHT_LAST_ATTEMPT.get(tid) or 0)
        if now - last < float(NIGHT_RETRY_INTERVAL_SEC):
            continue
        _NIGHT_LAST_ATTEMPT[tid] = now
        events.append(
            {
                "type": "night_buy_hit" if rtype == "night_buy" else "night_sell_hit",
                "stock_code": code,
                "task_id": tid,
                "trigger_price": trig,
                "last_price": trig,
                "max_volume": vol,
                "msg": "night_market",
            }
        )
    return events


def _clear_done_task(stock_code: str, task_id: str) -> None:
    """下单失败或等资金解锁，便于修复后同价重试。"""
    tid_key = str(task_id or "").strip()
    if not tid_key:
        return
    try:
        if "@g" in tid_key:
            _SESSION_DONE_IDS.discard(tid_key)
            if _RUNNER is not None:
                for st in (_RUNNER._states or {}).values():
                    ids = getattr(st, "done_task_ids", None)
                    if ids is not None:
                        ids.discard(tid_key)
                if hasattr(_RUNNER, "dump_done_task_ids") and _RESULTS is not None:
                    _RESULTS["done_task_ids"] = _RUNNER.dump_done_task_ids()
        else:
            _reopen_cash_wait_task(tid_key, str(stock_code or ""))
        print("[交易核心] 解锁任务以便重试: %s" % tid_key)
    except Exception as e:
        print("[交易核心] 解锁任务错误: %s" % e)


def _refresh_orders_enabled(rules: Optional[dict] = None) -> None:
    global _ORDERS_ENABLED
    data = rules
    if data is None and _RULES_PATH and os.path.isfile(_RULES_PATH):
        try:
            data = load_rules_armed(_RULES_PATH)
        except Exception:
            data = None
    if isinstance(data, dict) and "orders_enabled" in data:
        _ORDERS_ENABLED = bool(data.get("orders_enabled"))
    else:
        _ORDERS_ENABLED = True
    _refresh_min_buy_amount(data if isinstance(data, dict) else rules)
    _refresh_buy_shrink_min_ratio_pct(data if isinstance(data, dict) else rules)
    _refresh_buy_block_window(data if isinstance(data, dict) else rules)


def _refresh_min_buy_amount(rules: Optional[dict] = None) -> None:
    """从 rules_armed 刷新全局最小买入金额。"""
    global _MIN_BUY_AMOUNT
    data = rules
    if data is None and _RULES_PATH and os.path.isfile(_RULES_PATH):
        try:
            data = load_rules_armed(_RULES_PATH)
        except Exception:
            data = None
    try:
        _MIN_BUY_AMOUNT = max(0.0, float((data or {}).get("min_buy_amount") or 0))
    except (TypeError, ValueError):
        _MIN_BUY_AMOUNT = 0.0
    if _MIN_BUY_AMOUNT > 0:
        print("[交易核心] 最低买入金额=%.2f" % _MIN_BUY_AMOUNT)



def _refresh_buy_shrink_min_ratio_pct(rules: Optional[dict] = None) -> None:
    """从 rules_armed 刷新买入缩量最低比例(%)。"""
    global _BUY_SHRINK_MIN_RATIO_PCT
    data = rules
    if data is None and _RULES_PATH and os.path.isfile(_RULES_PATH):
        try:
            data = load_rules_armed(_RULES_PATH)
        except Exception:
            data = None
    try:
        _BUY_SHRINK_MIN_RATIO_PCT = max(
            0.0, min(100.0, float((data or {}).get("buy_shrink_min_ratio_pct") or 0))
        )
    except (TypeError, ValueError):
        _BUY_SHRINK_MIN_RATIO_PCT = 0.0
    if _BUY_SHRINK_MIN_RATIO_PCT > 0:
        print("[交易护栏] 买入缩量最低比例=%.0f%%" % _BUY_SHRINK_MIN_RATIO_PCT)


def _parse_hms_to_seconds(raw: str) -> int:
    parts = str(raw or "").strip().split(":")
    try:
        h = int(parts[0]) if len(parts) > 0 else 0
        m = int(parts[1]) if len(parts) > 1 else 0
        s = int(parts[2]) if len(parts) > 2 else 0
        return h * 3600 + m * 60 + s
    except (TypeError, ValueError):
        return 0


def _refresh_buy_block_window(rules: Optional[dict] = None) -> None:
    """从 rules_armed 刷新开盘禁买时间窗。"""
    global _BUY_BLOCK_ENABLED, _BUY_BLOCK_START, _BUY_BLOCK_END
    data = rules
    if data is None and _RULES_PATH and os.path.isfile(_RULES_PATH):
        try:
            data = load_rules_armed(_RULES_PATH)
        except Exception:
            data = None
    data = data or {}
    _BUY_BLOCK_ENABLED = bool(data.get("buy_block_window_enabled"))
    _BUY_BLOCK_START = str(data.get("buy_block_start") or "09:30:00").strip()
    _BUY_BLOCK_END = str(data.get("buy_block_end") or "09:31:30").strip()
    if _BUY_BLOCK_ENABLED:
        print(
            "[交易核心] 开盘禁买 enabled=True %s-%s"
            % (_BUY_BLOCK_START, _BUY_BLOCK_END)
        )


def _is_in_buy_block_window() -> bool:
    """与图表一致：启用且当前时点落在 [start, end]（含端点）。"""
    if not _BUY_BLOCK_ENABLED:
        return False
    from datetime import datetime as _dt

    now = _dt.now()
    now_s = now.hour * 3600 + now.minute * 60 + now.second
    start_s = _parse_hms_to_seconds(_BUY_BLOCK_START)
    end_s = _parse_hms_to_seconds(_BUY_BLOCK_END)
    if start_s <= end_s:
        return start_s <= now_s <= end_s
    return now_s >= start_s or now_s <= end_s


def _attach_event_context_to_order(record: dict, ev: dict) -> None:
    """把事件里的真突破明细/指标带到订单记录，供执行记录详情展示。"""
    if not isinstance(record, dict) or not isinstance(ev, dict):
        return
    detail = str(ev.get("detail") or "").strip()
    if detail:
        record.setdefault("detail", detail)
        record.setdefault("true_breakthrough_detail", detail)
    if ev.get("true_breakthrough_passed") is not None:
        record.setdefault("true_breakthrough_passed", ev.get("true_breakthrough_passed"))
    elif str(ev.get("type") or "") == "tb_pass" or str(ev.get("event_type") or "") == "tb_pass":
        record.setdefault("true_breakthrough_passed", True)
    metrics = ev.get("metrics")
    if isinstance(metrics, dict) and metrics:
        record.setdefault("metrics", metrics)
    try:
        lp = float(ev.get("last_price") or 0)
    except (TypeError, ValueError):
        lp = 0.0
    if lp > 0:
        record.setdefault("last_price", lp)
    # 已执行分支：事件/任务上的腿键、规则名
    for src_key, dst_key in (
        ("leg_key", "leg_key"),
        ("rule_name", "rule_name"),
        ("name", "rule_name"),
    ):
        val = str(ev.get(src_key) or "").strip()
        if val and not str(record.get(dst_key) or "").strip():
            record[dst_key] = val
    _enrich_order_leg_from_task(record, str(ev.get("task_id") or record.get("task_id") or ""))


def _enrich_order_leg_from_task(record: dict, task_id: str = "") -> None:
    """从内存里的会话任务补 leg_key / rule_name。不读 rules_armed.json。"""
    if not isinstance(record, dict):
        return
    tid = str(task_id or record.get("task_id") or "").strip()
    if record.get("leg_key") and record.get("rule_name"):
        return
    task = None
    if tid and _RUNNER is not None:
        try:
            for t in list(getattr(_RUNNER, "tasks", None) or []):
                if not isinstance(t, dict):
                    continue
                if str(t.get("task_id") or "").strip() == tid:
                    task = t
                    break
        except Exception:
            task = None
    if isinstance(task, dict):
        meta = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
        if not record.get("leg_key"):
            lk = str(task.get("leg_key") or meta.get("leg_key") or "").strip()
            if lk:
                record["leg_key"] = lk
        if not record.get("rule_name"):
            rn = str(meta.get("rule_name") or "").strip()
            if rn:
                record["rule_name"] = rn


def _finalize_buy_block_skip(
    *,
    po,
    code: str,
    tid: str,
    ev_type: str,
    gi_raw,
    uid: str,
    px: float,
    vol: int,
    strategy_name: str,
    ev: dict,
) -> None:
    """命中禁买窗：与图表一致 — 跳过下单并结束任务（不重试到窗外）。"""
    from datetime import datetime as _dt

    msg = "命中开盘禁买时间窗，未下单（%s-%s）" % (_BUY_BLOCK_START, _BUY_BLOCK_END)
    record = {
        "stock_code": code,
        "side": "buy",
        "price": float(px or 0),
        "volume": 0,
        "status": "skipped",
        "msg": msg,
        "strategy_name": strategy_name,
        "task_id": tid,
        "event_type": ev_type,
        "user_order_id": uid,
        "at": _dt.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "buy_block_window": True,
        "order_sysid": "SKIPPED_BUY_WINDOW",
    }
    _attach_event_context_to_order(record, ev)
    if gi_raw is not None and ev_type == "grid_buy_hit":
        try:
            record["grid_index"] = int(gi_raw)
        except (TypeError, ValueError):
            pass
    po.append_order_record(_RESULTS, record)
    ev["order"] = {
        "ok": False,
        "price": record.get("price"),
        "volume": 0,
        "status": "skipped",
        "msg": msg,
    }
    print(
        "[交易核心] 委托开盘禁买跳过 %s tid=%s px=%s vol=%s msg=%s"
        % (code, tid, px, vol, msg)
    )
    if tid:
        if ev_type == "grid_buy_hit" and gi_raw is not None:
            try:
                gi = int(gi_raw)
            except (TypeError, ValueError):
                gi = -1
            all_done = False
            try:
                st = _RUNNER._states.get(code) if _RUNNER is not None else None
                if st is not None and tid in getattr(st, "done_task_ids", set()):
                    all_done = True
            except Exception:
                all_done = False
            _mark_grid_point_in_rules_armed(tid, gi, all_done=all_done)
        else:
            _disarm_task_in_rules_armed(tid)


def _finalize_band_hard_pass_skip(
    *,
    po,
    code: str,
    tid: str,
    uid: str,
    px: float,
    vol: int,
    ev: dict,
) -> None:
    """价格带硬pass：不写实盘单，写入 skipped 订单供图表/交易记录回写。"""
    from datetime import datetime as _dt

    detail = str(ev.get("detail") or "").strip()
    msg = str(ev.get("msg") or "band_hard_pass").strip() or "band_hard_pass"
    record = {
        "stock_code": code,
        "side": "buy",
        "price": float(px or 0),
        "volume": 0,
        "status": "skipped",
        "msg": msg,
        "detail": detail,
        "true_breakthrough_detail": detail,
        "true_breakthrough_passed": True,
        "strategy_name": str(ev.get("strategy_name") or "蚂蚁-突破买入"),
        "task_id": tid,
        "event_type": "tb_fail",
        "user_order_id": uid,
        "at": _dt.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "band_hard_pass": True,
        "order_sysid": "BAND_HARD_PASS",
        "last_price": float(ev.get("last_price") or px or 0),
        "max_volume": int(vol or 0),
    }
    po.append_order_record(_RESULTS, record)
    ev["order"] = {
        "ok": False,
        "price": record.get("price"),
        "volume": 0,
        "status": "skipped",
        "msg": msg,
    }
    print(
        "[交易核心] 委托价格带硬通过跳过 %s tid=%s px=%s detail=%s"
        % (code, tid, px, (detail[:80] + "...") if len(detail) > 80 else detail)
    )
    if tid:
        _disarm_task_in_rules_armed(tid)


def _mark_buy_task_done(code: str, tid: str, gi_raw=None) -> None:
    """本笔终结：写入 done，避免 tick 继续触发。"""
    tid = str(tid or "").strip()
    code = str(code or "").strip().upper()
    if not tid or _RUNNER is None:
        return
    try:
        st = (_RUNNER._states or {}).get(code)
        if st is None and code:
            for _c, st2 in (_RUNNER._states or {}).items():
                st = st2
                break
        if st is not None and hasattr(st, "done_task_ids"):
            if gi_raw is not None:
                try:
                    st.done_task_ids.add("%s@g%d" % (tid, int(gi_raw)))
                except (TypeError, ValueError):
                    st.done_task_ids.add(tid)
            else:
                st.done_task_ids.add(tid)
        if hasattr(_RUNNER, "dump_done_task_ids") and _RESULTS is not None:
            _RESULTS["done_task_ids"] = _RUNNER.dump_done_task_ids()
    except Exception as e:
        print("[交易核心] 标记买入完成错误: %s" % e)


def _finalize_order_below_min_skip(
    *,
    po,
    code: str,
    tid: str,
    ev_type: str,
    gi_raw,
    uid: str,
    px: float,
    vol: int,
    strategy_name: str,
    ev: dict,
    cash_msg: str,
    early_order: bool = False,
) -> None:
    """本笔买入金额低于最小下限：跳过并结束任务（不每 tick 重试）。"""
    _finalize_buy_cash_end_skip(
        po=po,
        code=code,
        tid=tid,
        ev_type=ev_type,
        gi_raw=gi_raw,
        uid=uid,
        px=px,
        vol=vol,
        strategy_name=strategy_name,
        ev=ev,
        cash_msg=cash_msg,
        cash_block="order_below_min",
        order_sysid="SKIPPED_MIN_BUY",
        early_order=early_order,
        log_tag="委托低于最低金额结束",
    )


def _finalize_no_cash_skip(
    *,
    po,
    code: str,
    tid: str,
    ev_type: str,
    gi_raw,
    uid: str,
    px: float,
    vol: int,
    strategy_name: str,
    ev: dict,
    cash_msg: str,
    reason_code: str = "no_cash",
    early_order: bool = False,
) -> None:
    """资金不足：跳过并结束任务（须图表人工「再次执行」，禁止自动连打）。"""
    _finalize_buy_cash_end_skip(
        po=po,
        code=code,
        tid=tid,
        ev_type=ev_type,
        gi_raw=gi_raw,
        uid=uid,
        px=px,
        vol=vol,
        strategy_name=strategy_name,
        ev=ev,
        cash_msg=cash_msg,
        cash_block=str(reason_code or "no_cash"),
        order_sysid="NO_CASH",
        early_order=early_order,
        log_tag="委托资金不足结束",
    )


_CASH_WAIT_LOG_AT = {}  # tid -> unix ts



def _flag_true(v) -> bool:
    if v is True:
        return True
    if v is False or v is None:
        return False
    s = str(v).strip().lower()
    return s in ("1", "true", "yes", "y", "on")


def _task_or_event_names(ev, tid: str) -> str:
    parts = []
    if isinstance(ev, dict):
        parts.append(str(ev.get("strategy_name") or ev.get("name") or ""))
        meta = ev.get("metadata") if isinstance(ev.get("metadata"), dict) else {}
        parts.append(str(meta.get("rule_name") or ""))
    t = _find_runner_task(tid)
    if isinstance(t, dict):
        parts.append(str(t.get("strategy_name") or t.get("name") or ""))
        meta = t.get("metadata") if isinstance(t.get("metadata"), dict) else {}
        parts.append(str(meta.get("rule_name") or ""))
    return " ".join(parts)


def _want_market_clear_sell(ev, ev_type: str, tid: str) -> bool:
    """仅涨停即清仓(single_sell_hit)与定时清仓走市价；开板突破卖保持限价。"""
    if ev_type not in ("single_sell_hit", "scheduled_clear_hit"):
        return False
    if "开板突破卖" in _task_or_event_names(ev, tid):
        return False
    if isinstance(ev, dict) and _flag_true(ev.get("use_market_order")):
        return True
    t = _find_runner_task(tid)
    return bool(isinstance(t, dict) and _flag_true(t.get("use_market_order")))


def _tick_bid1(tick_row) -> float:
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


def _market_sell_risk_block(code: str, last_px: float, tick_row) -> bool:
    """对齐交易系统 risk_control「中止市价卖出」：买一低于最新价 90% 则不下市价单。"""
    bid = _tick_bid1(tick_row)
    try:
        last = float(last_px or 0)
    except (TypeError, ValueError):
        last = 0.0
    if bid <= 0 or last <= 0:
        return False
    return bid < last * 0.90


def _find_runner_task(tid: str):
    if not tid or _RUNNER is None:
        return None
    try:
        for t in list(getattr(_RUNNER, "tasks", None) or []):
            if isinstance(t, dict) and str(t.get("task_id") or "") == str(tid):
                return t
    except Exception:
        return None
    return None


def _task_cash_wait_active(tid: str) -> bool:
    t = _find_runner_task(tid)
    return bool(t and t.get("cash_wait_active"))


def _defer_no_cash_while_waiting(
    *,
    code: str,
    tid: str,
    ev_type: str,
    gi_raw,
    px: float,
    vol: int,
    cash_msg: str,
    ev: dict,
) -> None:
    """再次执行后的等资金模式：不结束、不写订单记录，仅解锁以便有钱后再试。"""
    import time as _time

    ev["order"] = {
        "ok": False,
        "price": float(px or 0),
        "volume": int(vol or 0),
        "status": "waiting_cash",
        "msg": cash_msg,
        "cash_wait": True,
    }
    now = _time.time()
    last = float(_CASH_WAIT_LOG_AT.get(str(tid) or "") or 0)
    if now - last >= 60.0:
        _CASH_WAIT_LOG_AT[str(tid) or ""] = now
        print(
            "[交易核心] 等资金中（不结束）%s tid=%s px=%s vol=%s msg=%s"
            % (code, tid, px, vol, cash_msg)
        )
    _unlock_order_task(code, tid, gi_raw, ev_type)


def _update_cash_wait_remaining_on_armed(tid: str, remaining: int) -> None:
    """部分成交后更新武装任务剩余量，保持 enabled。"""
    rem = max(0, int(remaining or 0))
    t = _find_runner_task(tid)
    if isinstance(t, dict):
        t["max_volume"] = rem
        t["remaining_volume"] = rem
        t["cash_wait_active"] = rem >= 100
        if rem < 100:
            t["enabled"] = False
    if tid:
        _CASH_WAIT_REM[str(tid)] = rem
    print("[交易核心] 等资金剩余量已更新 %s rem=%d" % (tid, rem))


def _finalize_buy_cash_end_skip(
    *,
    po,
    code: str,
    tid: str,
    ev_type: str,
    gi_raw,
    uid: str,
    px: float,
    vol: int,
    strategy_name: str,
    ev: dict,
    cash_msg: str,
    cash_block: str,
    order_sysid: str,
    early_order: bool = False,
    log_tag: str = "委托资金门控结束",
) -> None:
    """买入资金类门控：记 skipped 并结束任务（不 unlock 重试）。"""
    from datetime import datetime as _dt

    record = {
        "stock_code": code,
        "side": "buy",
        "price": float(px or 0),
        "volume": 0,
        "status": "skipped",
        "msg": cash_msg,
        "strategy_name": strategy_name,
        "task_id": tid,
        "event_type": ev_type,
        "user_order_id": uid,
        "at": _dt.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "cash_block": str(cash_block or "no_cash"),
        "order_sysid": str(order_sysid or "NO_CASH"),
    }
    _attach_event_context_to_order(record, ev)
    if early_order:
        record["early_order"] = True
    if gi_raw is not None and ev_type in ("grid_buy_hit", "early_place"):
        try:
            record["grid_index"] = int(gi_raw)
        except (TypeError, ValueError):
            pass
    po.append_order_record(_RESULTS, record)
    ev["order"] = {
        "ok": False,
        "price": record.get("price"),
        "volume": 0,
        "status": "skipped",
        "msg": cash_msg,
    }
    print(
        "[交易核心] %s %s tid=%s px=%s vol=%s msg=%s"
        % (log_tag, code, tid, px, vol, cash_msg)
    )
    if early_order:
        ekey = _early_key_from_ev(tid, gi_raw)
        try:
            if _RUNNER is not None and hasattr(_RUNNER, "clear_early_state"):
                _RUNNER.clear_early_state(ekey)
        except Exception:
            pass
    _mark_buy_task_done(code, tid, gi_raw)
    if tid:
        if ev_type in ("grid_buy_hit", "early_place") and gi_raw is not None:
            try:
                gi = int(gi_raw)
            except (TypeError, ValueError):
                gi = -1
            _mark_grid_point_in_rules_armed(tid, gi, all_done=True)
        else:
            _disarm_task_in_rules_armed(tid)



def _position_row(code: str):
    """持仓行：优先 results.positions，其次账户快照回调缓存 _CACHED_POSITIONS。"""
    code = str(code or "").strip().upper()
    if not code:
        return None
    short = code.split(".")[0]
    if isinstance(_RESULTS, dict):
        pos_map = _RESULTS.get("positions") or {}
        if isinstance(pos_map, dict):
            prow = pos_map.get(code) or pos_map.get(short)
            if isinstance(prow, dict):
                return prow
    try:
        snap = _load_py_module("ant_account_snapshot", "ant_account_snapshot.py")
        cached = getattr(snap, "_CACHED_POSITIONS", None) if snap is not None else None
        if isinstance(cached, dict):
            prow = cached.get(code) or cached.get(short)
            if isinstance(prow, dict):
                return prow
    except Exception:
        pass
    return None


def _position_can_use_volume(code: str) -> int:
    """从内存持仓读可卖量（未整手对齐）。缺记录视为 0。"""
    prow = _position_row(code)
    if not isinstance(prow, dict):
        return 0
    try:
        return int(float(prow.get("can_use_volume") or prow.get("volume") or 0))
    except (TypeError, ValueError):
        return 0


def _position_volume(code: str) -> int:
    prow = _position_row(code)
    if not isinstance(prow, dict):
        return 0
    try:
        return int(float(prow.get("volume") or 0))
    except (TypeError, ValueError):
        return 0


_OPEN_SELL_STATUSES = (
    "submitted",
    "pending",
    "accepted",
    "partial",
    "partial_filled",
    "已报",
    "部成",
    "已报待撤",
)


def _share_int(row: dict, key: str) -> int:
    try:
        return int(float(row.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def _broker_status_int(row: dict) -> int:
    try:
        return int(row.get("broker_status"))
    except (TypeError, ValueError):
        return -1


def _stale_local_placeholder_sell(row: dict, now_ts=None) -> bool:
    """QMT 本地 xt 占位号且迟迟没等到柜台合同号/成交回报 → 不再算占仓。

    passorder 调用后 QMT 先给 xt 前缀本地号；真正进柜台会回填 6350xxxx 并给
    broker_status / filled。若一直是 xt + submitted，说明单没进柜台（风控拒/丢单），
    继续把它当「已冻结可卖量」会把后续卖腿误判成无可用仓（2026-12-07 000002）。
    60 秒宽限保留「已报未成交」的正常占仓，防同一轮重复卖。
    """
    sid = str(row.get("order_sysid") or "").strip()
    if not sid.lower().startswith("xt"):
        return False
    if row.get("broker_status") not in (None, "", 0, "0"):
        return False
    st = str(row.get("status") or "").strip().lower()
    if st not in ("submitted", "pending", "accepted"):
        return False
    at = str(row.get("at") or row.get("order_time") or "").strip()
    if not at:
        return False
    try:
        from datetime import datetime as _dt

        _s = at.replace("T", " ").strip()[:19]
        _t0 = _dt.strptime(_s, "%Y-%m-%d %H:%M:%S").timestamp()
        _now = float(now_ts) if now_ts is not None else time.time()
        return (_now - _t0) >= 60.0
    except Exception:
        return False


def _sell_row_still_open(row: dict) -> int:
    """未完成卖单的剩余股数。已成、已撤、废单返回 0。"""
    if _stale_local_placeholder_sell(row):
        return 0
    st = str(row.get("status") or "").strip().lower()
    bst = str(row.get("broker_status_text") or "").strip()
    bi = _broker_status_int(row)
    if st in ("filled", "cancelled", "canceled", "rejected", "skipped"):
        return 0
    if bst in ("已成", "已撤", "部撤", "废单") or bi in (53, 54, 56, 57):
        return 0
    openish = (
        st in _OPEN_SELL_STATUSES
        or bst in ("已报", "部成", "已报待撤", "部成待撤")
        or bi in (50, 51, 52, 55)
    )
    if not openish:
        return 0
    return max(0, _share_int(row, "volume") - _share_int(row, "traded_volume"))


def _price_close(a, b) -> bool:
    try:
        return abs(float(a) - float(b)) < 0.001
    except (TypeError, ValueError):
        return False


def _sell_rows(key: str, code: str, short: str) -> list:
    rows = (_RESULTS or {}).get(key) or []
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        oc = str(row.get("stock_code") or "").strip().upper()
        if oc != code and oc.split(".")[0] != short:
            continue
        if str(row.get("side") or "").lower() != "sell":
            continue
        out.append(row)
    return out


def _match_broker_sell(local: dict, broker_rows: list, used: set) -> object:
    """同一笔卖单在 orders 与 broker_orders 各有一行时只认柜台那一行。"""
    local_sysid = str(local.get("order_sysid") or "").strip()
    local_vol = _share_int(local, "volume")
    local_px = local.get("price")
    for i, broker in enumerate(broker_rows):
        if i in used:
            continue
        broker_sysid = str(broker.get("order_sysid") or "").strip()
        if (
            local_sysid
            and local_sysid != "NO_AVAIL"
            and broker_sysid
            and local_sysid == broker_sysid
        ):
            used.add(i)
            return broker
        broker_vol = _share_int(broker, "volume")
        broker_px = broker.get("price")
        if broker_px in (None, "", 0, 0.0):
            broker_px = broker.get("traded_price")
        if local_vol > 0 and broker_vol == local_vol and _price_close(local_px, broker_px):
            used.add(i)
            return broker
    return None


def _local_open_sell_volume(code: str) -> int:
    """本地未完成卖单剩余量（用于校正尚未刷进 can_use 的占仓）。

    同一笔卖单在 orders 和 broker_orders 里各有一行时只算一次。
    两行都还是已报时，700 股会被加成 1400，另一条半仓就被算成可用 0。
    柜台已成、已撤、废单的不再占仓。
    """
    code = str(code or "").strip().upper()
    if not code or not isinstance(_RESULTS, dict):
        return 0
    short = code.split(".")[0]
    broker_rows = _sell_rows("broker_orders", code, short)
    local_rows = _sell_rows("orders", code, short)
    used = set()
    total = 0
    for local in local_rows:
        matched = _match_broker_sell(local, broker_rows, used)
        if matched is not None:
            total += _sell_row_still_open(matched)
        else:
            total += _sell_row_still_open(local)
    for i, broker in enumerate(broker_rows):
        if i in used:
            continue
        total += _sell_row_still_open(broker)
    return int(total)


def _effective_can_use_volume(code: str) -> int:
    """内存可卖量，并用本地未完成卖单校正偏高的旧 can_use（不重复扣已冻结）。"""
    can_use = max(0, int(_position_can_use_volume(code) or 0))
    vol = max(0, int(_position_volume(code) or 0))
    reserved = max(0, int(_local_open_sell_volume(code) or 0))
    if vol > 0 and reserved > 0:
        implied = max(0, vol - reserved)
        # 柜台已反映冻结时 can_use<=implied；未刷新时 can_use 偏高，取较小值
        return min(can_use, implied)
    return can_use


def _finalize_sell_no_avail_skip(
    *,
    po,
    code: str,
    tid: str,
    ev_type: str,
    gi_raw,
    uid: str,
    px: float,
    planned_vol: int,
    can_use: int,
    strategy_name: str,
    ev: dict,
    msg: str,
    not_ready: bool = False,
) -> None:
    """卖出可用仓为 0：记 skipped 并结束任务（不排队、不 unlock 重试）。"""
    from datetime import datetime as _dt

    record = {
        "stock_code": code,
        "side": "sell",
        "price": float(px or 0),
        "volume": 0,
        "status": "skipped",
        "msg": msg,
        "strategy_name": strategy_name,
        "task_id": tid,
        "event_type": ev_type,
        "user_order_id": uid,
        "at": _dt.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "sell_block": "no_avail",
        "planned_volume": int(planned_vol or 0),
        "can_use_volume": int(can_use or 0),
        "order_sysid": "NO_AVAIL",
    }
    if not_ready:
        record["position_not_ready"] = True
    _attach_event_context_to_order(record, ev)
    if gi_raw is not None and ev_type == "grid_sell_hit":
        try:
            record["grid_index"] = int(gi_raw)
        except (TypeError, ValueError):
            pass
    po.append_order_record(_RESULTS, record)
    ev["order"] = {
        "ok": False,
        "price": record.get("price"),
        "volume": 0,
        "status": "skipped",
        "msg": msg,
        "sell_block": "no_avail",
        "planned_volume": int(planned_vol or 0),
        "can_use_volume": int(can_use or 0),
    }
    print(
        "[交易核心] 委托无可用仓结束 %s tid=%s planned=%s can_use=%s msg=%s"
        % (code, tid, planned_vol, can_use, msg)
    )
    _mark_buy_task_done(code, tid, gi_raw)
    if tid:
        if ev_type == "grid_sell_hit" and gi_raw is not None:
            try:
                gi = int(gi_raw)
            except (TypeError, ValueError):
                gi = -1
            _mark_grid_point_in_rules_armed(tid, gi, all_done=True)
        else:
            _disarm_task_in_rules_armed(tid)


def _available_cash() -> float:
    acc = (_RESULTS or {}).get("account") if isinstance(_RESULTS, dict) else None
    if not isinstance(acc, dict):
        return 0.0
    try:
        return float(acc.get("cash") or acc.get("available") or 0)
    except (TypeError, ValueError):
        return 0.0


def _assess_buy_volume(price: float, volume: int):
    """买入门控（与图表 _assess_buy_cash_requirements 对齐）。

    最小买入只卡本笔价×量（与可用现金无关）。
    返回 (ok, adjusted_volume, reason_code, message)。
    """
    px = float(price or 0)
    vol = int(volume or 0)
    min_buy = float(_MIN_BUY_AMOUNT or 0)
    if px <= 0 or vol <= 0:
        return False, 0, "bad_params", "价格或数量无效，未下单"
    cash = _available_cash()
    required = px * vol
    # 最小买入：只看本笔委托金额，与可用现金无关 → 结束任务
    if min_buy > 0 and required < min_buy:
        return (
            False,
            0,
            "order_below_min",
            "买入金额低于最小买入金额，未下单（约%.2f元 < 最小%.2f元）"
            % (required, min_buy),
        )
    if cash <= 0:
        return (
            False,
            0,
            "no_cash",
            "无可用资金，未下单（需要约%.2f元，可用%.2f元）" % (required, cash),
        )
    if required > cash:
        max_vol = int(cash / px / 100) * 100
        if max_vol <= 0:
            return (
                False,
                0,
                "no_cash",
                "可用资金不足100股，未下单（需要约%.2f元，可用%.2f元）"
                % (required, cash),
            )
        adj_amt = px * max_vol
        # 缩量后变成小单：暂缓（等资金够），不按最小买入结束大单任务
        if min_buy > 0 and adj_amt < min_buy:
            return (
                False,
                0,
                "no_cash",
                "现金不足且缩量后低于最小买入，暂不下单（约%.2f元 < 最小%.2f元，避免小单）"
                % (adj_amt, min_buy),
            )
        # 缩量比例门控：能买股数/计划股数 低于设定比例 → 等同 no_cash
        shrink_min_pct = float(_BUY_SHRINK_MIN_RATIO_PCT or 0)
        if shrink_min_pct > 0 and vol > 0:
            ratio_pct = (float(max_vol) / float(vol)) * 100.0
            if ratio_pct < shrink_min_pct:
                return (
                    False,
                    0,
                    "no_cash",
                    "现金可买比例过低未下单（可买%d股/计划%d股=%.0f%% < 最低%.0f%%，需约%.2f元，可用%.2f元）"
                    % (max_vol, vol, ratio_pct, shrink_min_pct, required, cash),
                )
        return True, max_vol, "shrunk", "现金不足，缩量至%d股" % max_vol
    return True, vol, "ok", ""


def _unlock_order_task(code: str, tid: str, gi_raw, ev_type: str) -> None:
    unlock_key = tid
    if gi_raw is not None and ev_type in ("grid_buy_hit", "grid_sell_hit"):
        try:
            unlock_key = "%s@g%d" % (tid, int(gi_raw))
        except (TypeError, ValueError):
            unlock_key = tid
    _clear_done_task(code, unlock_key)


def _early_key_from_ev(tid: str, gi_raw) -> str:
    if gi_raw is not None:
        try:
            return "%s@g%d" % (tid, int(gi_raw))
        except (TypeError, ValueError):
            pass
    return str(tid)


def _defer_early_cancel(item):
    """全推回调里不调 cancel()。官方不给 quickTrade，效果等同 0，回调里常被丢掉。"""
    tid = str(item.get("task_id") or "")
    sysid = str(item.get("order_sysid") or "")
    gi = item.get("grid_index")
    for old in _DEFERRED_CANCELS:
        if str(old.get("task_id") or "") != tid:
            continue
        if str(old.get("order_sysid") or "") != sysid:
            continue
        if old.get("grid_index") != gi:
            continue
        return
    _DEFERRED_CANCELS.append(dict(item))


def _mark_deferred_cancel(tid, gi_raw, status, msg, sysid):
    if not isinstance(_RESULTS, dict):
        return
    for o in reversed(list(_RESULTS.get("orders") or [])):
        if not isinstance(o, dict):
            continue
        if str(o.get("event_type") or "") != "early_cancel":
            continue
        if str(o.get("task_id") or "") != str(tid or ""):
            continue
        if str(o.get("status") or "") != "cancel_deferred":
            continue
        if gi_raw is not None:
            try:
                if int(o.get("grid_index")) != int(gi_raw):
                    continue
            except (TypeError, ValueError):
                continue
        o["status"] = status
        o["msg"] = msg
        if sysid:
            o["order_sysid"] = sysid
        return


def _flush_handlebar_cancels(ContextInfo):
    """只在 handlebar 里调 cancel()。run_time 和全推回调都不发。"""
    global _DEFERRED_CANCELS
    if _tasks_held():
        return 0
    sent = 0
    try:
        import ant_cancel_request as _cancel_req

        sent += int(_cancel_req.process_pending_cancels(ContextInfo) or 0)
    except Exception as e:
        print("[交易核心] 撤单请求错误: %s" % e)
    if not _DEFERRED_CANCELS:
        return sent
    po = _get_passorder_mod()
    if po is None:
        return sent
    pending = list(_DEFERRED_CANCELS)
    _DEFERRED_CANCELS = []
    for item in pending:
        tid = str(item.get("task_id") or "")
        gi_raw = item.get("grid_index")
        tries = int(item.get("tries") or 0) + 1
        sysid = str(item.get("order_sysid") or "") or _find_early_order_sysid(tid, gi_raw)
        ok, reason, crec = False, "no_sysid", {}
        if not sysid and tries < 8:
            item["tries"] = tries
            _DEFERRED_CANCELS.append(item)
            continue
        if sysid and hasattr(po, "cancel_order_sysid"):
            ok, reason, crec = po.cancel_order_sysid(ContextInfo, sysid)
        msg = str(reason or (crec or {}).get("msg") or "")
        status = "cancel_sent" if ok else "error"
        _mark_deferred_cancel(tid, gi_raw, status, msg, sysid)
        code = str(item.get("stock_code") or "")
        print(
            "[交易核心] handlebar撤单 %s sysid=%s ok=%s msg=%s"
            % (code, sysid or "-", ok, msg)
        )
        if ok:
            sent += 1
    return sent


def _find_early_order_sysid(tid: str, gi_raw=None) -> str:
    """从 results.orders 找提前单的柜台合同号。"""
    if not isinstance(_RESULTS, dict):
        return ""
    ekey = _early_key_from_ev(tid, gi_raw)
    prefer_uid = ""
    try:
        if _RUNNER is not None:
            st = (_RUNNER._early or {}).get(ekey) or {}
            prefer_uid = str(st.get("user_order_id") or "")
    except Exception:
        prefer_uid = ""
    best = ""
    for o in reversed(list(_RESULTS.get("orders") or [])):
        if not isinstance(o, dict):
            continue
        if str(o.get("task_id") or "") != tid:
            continue
        if not bool(o.get("early_order")) and str(o.get("event_type") or "") != "early_place":
            continue
        if gi_raw is not None:
            try:
                if int(o.get("grid_index")) != int(gi_raw):
                    continue
            except (TypeError, ValueError):
                continue
        st = str(o.get("status") or "").lower()
        if st in ("cancelled", "skipped", "error", "cancel_sent"):
            continue
        sysid = str(o.get("order_sysid") or "").strip()
        uid = str(o.get("user_order_id") or o.get("pass_uid") or "")
        if prefer_uid and uid and prefer_uid not in uid and uid not in prefer_uid:
            if not sysid:
                continue
        if sysid:
            return sysid
        if not best:
            best = str(o.get("pass_uid") or o.get("user_order_id") or "")
    return best


def _session_block_reason():
    """今日会话在 15:30 前可按行情下单。过了 15:30 停止当日行情触发。日期不是今天时先不下单，等动态加载，不闩死。"""
    if _RUNNER is None:
        return None
    session_day = str(getattr(_RUNNER, "trade_date", "") or "").strip()
    if len(session_day) != 8 or not session_day.isdigit():
        return None
    today = time.strftime("%Y%m%d")
    from datetime import datetime

    now = datetime.now()
    after_close = (now.hour, now.minute) >= (15, 30)
    if session_day == today:
        if after_close:
            return "after_close"
        return None
    return "wrong_day"


def _drop_stale_session(for_night=False):
    """返回 True 表示这轮不要按行情触发下单。夜市委托在 15:30 之后仍可下。"""
    global _SESSION_BLOCK_NOTE
    reason = _session_block_reason()
    if reason is None:
        _SESSION_BLOCK_NOTE = ""
        return False
    if for_night and reason == "after_close":
        return False
    note = "%s|%s" % (time.strftime("%Y%m%d"), reason)
    if note != _SESSION_BLOCK_NOTE:
        _SESSION_BLOCK_NOTE = note
        session_day = str(getattr(_RUNNER, "trade_date", "") or "")
        if reason == "after_close":
            print(
                "[交易核心] 已过15:30，当日行情触发停止下单。夜市委托仍可下。"
                "下一交易日会话动态加载后恢复。",
                flush=True,
            )
        else:
            print(
                "[交易核心] 会话交易日=%s 不是今天=%s，载入今日会话前不下单。"
                % (session_day, time.strftime("%Y%m%d")),
                flush=True,
            )
    return True


def _stale_session_eval_blocked() -> bool:
    """今日会话未载入时返回 True：只更新价，不判触发。

    09:15~09:25 集合竞价这一段，QMT 内存里往往还是昨天的会话，均线触发价也是昨天算的，
    竞价虚价一穿就判命中。命中会立刻记 done，而报单在 _drop_stale_session 被拦下，
    结果任务当天彻底作废，真跌破也再不买。所以这段时间干脆不判。
    """
    global _STALE_EVAL_NOTE
    if _session_block_reason() != "wrong_day":
        return False
    sess = str(getattr(_RUNNER, "trade_date", "") or "")
    note = "%s|%s" % (time.strftime("%Y%m%d"), sess)
    if note != _STALE_EVAL_NOTE:
        _STALE_EVAL_NOTE = note
        print(
            "[交易核心] 今日会话未载入(内存会话=%s)：只更新现价，不判触发，等会话载入后再判"
            % (sess or "-"),
            flush=True,
        )
    return True


def _set_replay_state(in_replay: bool) -> None:
    """handlebar 每根 K 线校准一次：is_last_bar()=False 表示还在回放历史。"""
    global _REPLAY_ACTIVE, _LAST_HANDLEBAR_TS
    _LAST_HANDLEBAR_TS = time.time()
    in_replay = bool(in_replay)
    if in_replay == bool(_REPLAY_ACTIVE):
        return
    _REPLAY_ACTIVE = in_replay
    if in_replay:
        print(
            "[交易核心] 检测到历史回放(is_last_bar=False)：暂停报单，等最后一根K线",
            flush=True,
        )
    else:
        print("[交易核心] 回放结束(已到最后一根K线)：恢复报单", flush=True)


def _replay_active() -> bool:
    """是否仍在历史回放。handlebar 长时间没来（夜间）则清标志，放行夜市单。"""
    global _REPLAY_ACTIVE
    if not _REPLAY_ACTIVE:
        return False
    idle = time.time() - float(_LAST_HANDLEBAR_TS or 0)
    if idle > float(REPLAY_STALE_SEC):
        _REPLAY_ACTIVE = False
        print(
            "[交易核心] 回放标志超时清除(%.0fs 无handlebar)，恢复报单" % idle,
            flush=True,
        )
        return False
    return True


def _tasks_held() -> bool:
    """启动保护 + 历史回放：都不判触发、不报单。"""
    return _startup_tasks_held() or _replay_active()


def _live_quick_trade():
    """handlebar 里用 1：回放历史 K 线时 QMT 会丢掉，不会送出真实委托。

    全推行情回调、run_time 和 handlebar 回放都不在正常 handlebar 计时里。
    回放期间这里也给 1（宁可被丢，不能按历史价真报），真正拦单在 _tasks_held()。
    """
    if _IN_HANDLEBAR or _replay_active():
        return 1
    return 2


def _handle_order_events(ContextInfo, events, datas, quote_gate: bool = False, quick_trade=None) -> bool:
    """对 single_buy/sell 与真突破 tb_pass 调 passorder；返回是否写入了订单记录。"""
    global _RESULTS, _REPLAY_SKIP_NOTE_TS
    night_only = bool(events) and all(
        str((ev or {}).get("type") or "") in ("night_buy_hit", "night_sell_hit")
        for ev in events
    )
    if _drop_stale_session(for_night=night_only):
        return False
    if not events or _RESULTS is None:
        return False
    if _replay_active():
        # 最后一道闸：任何没走 _tasks_held() 的新路径，回放期间也不许报单
        now_ts = time.time()
        if now_ts - float(_REPLAY_SKIP_NOTE_TS or 0) >= 5.0:
            _REPLAY_SKIP_NOTE_TS = now_ts
            print(
                "[交易核心] 历史回放中，跳过 %d 条触发不下单" % len(events),
                flush=True,
            )
        return False
    if not _ORDERS_ENABLED:
        return False
    po = _get_passorder_mod()
    if po is None:
        print("[交易核心] 缺少 passorder 模块")
        return False
    try:
        qt = int(_live_quick_trade() if quick_trade is None else quick_trade)
    except (TypeError, ValueError):
        qt = 1
    if qt < 1:
        qt = 1
    changed = False
    for ev in events:
        ev_type = str(ev.get("type") or "")
        if ev_type not in (
            "single_buy_hit",
            "single_sell_hit",
            "tb_pass",
            "tb_fail",
            "breakthrough_sell_hit",
            "best_sell_hit",
            "best_buy_hit",
            "cage_buy_hit",
            "cage_sell_hit",
            "grid_buy_hit",
            "grid_sell_hit",
            "scheduled_clear_hit",
            "scheduled_clear_skip",
            "early_place",
            "early_cancel",
            "early_confirm",
            "night_buy_hit",
            "night_sell_hit",
        ):
            continue
        code = str(ev.get("stock_code") or "").strip().upper()
        if not code:
            continue
        # 价格带硬pass：真突破已过但深位/上沿作废 → skipped 订单，不 passorder
        if ev_type == "tb_fail":
            msg = str(ev.get("msg") or "").strip()
            detail = str(ev.get("detail") or "")
            is_band_hp = msg == "band_hard_pass" or (
                ("硬pass" in detail or "真突破放弃" in detail or "首次真突破放弃" in detail)
                and ("有效下沿" in detail or "硬上沿" in detail or "买入参考价" in detail)
            )
            if not is_band_hp:
                continue
            tid = str(ev.get("task_id") or "")
            uid = tid.replace(":", "_")
            last_px = float(ev.get("last_price") or 0)
            vol = int(ev.get("max_volume") or 0)
            _finalize_band_hard_pass_skip(
                po=po,
                code=code,
                tid=tid,
                uid=uid,
                px=last_px,
                vol=vol,
                ev=ev,
            )
            changed = True
            continue
        tick_row = None
        if isinstance(datas, dict):
            tick_row = datas.get(code) or datas.get(code.lower())
            if tick_row is not None and not isinstance(tick_row, dict):
                tick_row = _light_row(tick_row)
        last_px = float(ev.get("last_price") or 0)
        trig = float(ev.get("trigger_price") or 0)
        vol = int(ev.get("max_volume") or 0)
        tid = str(ev.get("task_id") or "")
        uid = tid.replace(":", "_")
        gi_raw = ev.get("grid_index")
        if gi_raw is not None and ev_type in (
            "grid_buy_hit",
            "grid_sell_hit",
            "early_place",
            "early_cancel",
            "early_confirm",
        ):
            try:
                uid = "%s_g%d" % (uid, int(gi_raw))
            except (TypeError, ValueError):
                pass
        tick_dict = tick_row if isinstance(tick_row, dict) else None

        # ---- 夜市委托：规则价限价，成功后待柜台已报再 disarm ----
        if ev_type in ("night_buy_hit", "night_sell_hit"):
            px = float(trig or 0)
            if px <= 0:
                px = float(last_px or 0)
            if ev_type == "night_buy_hit":
                if _is_in_buy_block_window():
                    _finalize_buy_block_skip(
                        po=po,
                        code=code,
                        tid=tid,
                        ev_type=ev_type,
                        gi_raw=gi_raw,
                        uid=uid,
                        px=px,
                        vol=vol,
                        strategy_name="蚂蚁-夜市买入",
                        ev=ev,
                    )
                    changed = True
                    continue
                ok_cash, vol_adj, reason_code, cash_msg = _assess_buy_volume(px, vol)
                if not ok_cash:
                    if reason_code == "order_below_min":
                        _finalize_order_below_min_skip(
                            po=po,
                            code=code,
                            tid=tid,
                            ev_type=ev_type,
                            gi_raw=gi_raw,
                            uid=uid,
                            px=px,
                            vol=vol,
                            strategy_name="蚂蚁-夜市买入",
                            ev=ev,
                            cash_msg=cash_msg,
                            early_order=False,
                        )
                        changed = True
                        continue
                    if _task_cash_wait_active(tid):
                        _defer_no_cash_while_waiting(
                            code=code,
                            tid=tid,
                            ev_type=ev_type,
                            gi_raw=gi_raw,
                            px=px,
                            vol=vol,
                            cash_msg=cash_msg,
                            ev=ev,
                        )
                        changed = True
                        continue
                    _finalize_no_cash_skip(
                        po=po,
                        code=code,
                        tid=tid,
                        ev_type=ev_type,
                        gi_raw=gi_raw,
                        uid=uid,
                        px=px,
                        vol=vol,
                        strategy_name="蚂蚁-夜市买入",
                        ev=ev,
                        cash_msg=cash_msg,
                        reason_code=reason_code,
                        early_order=False,
                    )
                    changed = True
                    continue
                vol = int(vol_adj)
                ok, reason, record = po.place_limit_buy(
                    ContextInfo,
                    code,
                    px,
                    vol,
                    strategy_name="蚂蚁-夜市买入",
                    user_order_id=uid,
                    quick_trade=qt,
                )
                side_tag = "夜市买"
            else:
                ok, reason, record = po.place_limit_sell(
                    ContextInfo,
                    code,
                    px,
                    vol,
                    strategy_name="蚂蚁-夜市卖出",
                    user_order_id=uid,
                    quick_trade=qt,
                )
                side_tag = "夜市卖"
            record["task_id"] = tid
            record["event_type"] = ev_type
            po.append_order_record(_RESULTS, record)
            ev["order"] = {
                "ok": bool(ok),
                "price": record.get("price"),
                "volume": record.get("volume"),
                "status": record.get("status"),
                "msg": record.get("msg") or reason,
            }
            print(
                "[交易核心] 委托 %s %s ok=%s px=%s vol=%s msg=%s"
                % (side_tag, code, ok, record.get("price"), record.get("volume"), record.get("msg"))
            )
            # 不 disarm / 不记 done；废单或失败由轮询重试
            changed = True
            continue

        # ---- 提前下单：挂 / 撤 / 确认 ----
        if ev_type == "early_place":
            is_buy = True
            try:
                ekey = _early_key_from_ev(tid, gi_raw)
                kind = ""
                if _RUNNER is not None:
                    est = (_RUNNER._early or {}).get(ekey) or {}
                    kind = str(est.get("kind") or "")
                    if est.get("user_order_id"):
                        uid = str(est.get("user_order_id"))
                if kind in ("single_sell", "grid_sell"):
                    is_buy = False
                elif kind in ("single_buy", "grid_buy"):
                    is_buy = True
                else:
                    # 无状态时按价量方向：买入目标低于现价
                    is_buy = float(trig or 0) < float(last_px or 0) or float(trig) <= 0
            except Exception:
                is_buy = True
            px = float(trig or 0)
            if px <= 0:
                px = float(last_px or 0)
            if is_buy:
                ok_cash, vol_adj, reason_code, cash_msg = _assess_buy_volume(px, vol)
                if not ok_cash:
                    if reason_code == "order_below_min":
                        _finalize_order_below_min_skip(
                            po=po,
                            code=code,
                            tid=tid,
                            ev_type=ev_type,
                            gi_raw=gi_raw,
                            uid=uid,
                            px=px,
                            vol=vol,
                            strategy_name="蚂蚁-提前买入",
                            ev=ev,
                            cash_msg=cash_msg,
                            early_order=True,
                        )
                        changed = True
                        continue
                    if _task_cash_wait_active(tid):
                        _defer_no_cash_while_waiting(
                            code=code,
                            tid=tid,
                            ev_type=ev_type,
                            gi_raw=gi_raw,
                            px=px,
                            vol=vol,
                            cash_msg=cash_msg,
                            ev=ev,
                        )
                        changed = True
                        continue
                    _finalize_no_cash_skip(
                        po=po,
                        code=code,
                        tid=tid,
                        ev_type=ev_type,
                        gi_raw=gi_raw,
                        uid=uid,
                        px=px,
                        vol=vol,
                        strategy_name="蚂蚁-提前买入",
                        ev=ev,
                        cash_msg=cash_msg,
                        reason_code=reason_code,
                        early_order=True,
                    )
                    changed = True
                    continue
                vol = int(vol_adj)
                ok, reason, record = po.place_limit_buy(
                    ContextInfo,
                    code,
                    px,
                    vol,
                    strategy_name="蚂蚁-提前买入",
                    user_order_id=uid,
                    quick_trade=qt,
                )
                side_tag = "提前买"
            else:
                ok, reason, record = po.place_limit_sell(
                    ContextInfo,
                    code,
                    px,
                    vol,
                    strategy_name="蚂蚁-提前卖出",
                    user_order_id=uid,
                    quick_trade=qt,
                )
                side_tag = "提前卖"
            record["task_id"] = tid
            record["event_type"] = ev_type
            record["early_order"] = True
            if gi_raw is not None:
                try:
                    record["grid_index"] = int(gi_raw)
                except (TypeError, ValueError):
                    pass
            po.append_order_record(_RESULTS, record)
            ev["order"] = {
                "ok": bool(ok),
                "price": record.get("price"),
                "volume": record.get("volume"),
                "status": record.get("status"),
                "msg": record.get("msg") or reason,
            }
            print(
                "[交易核心] 委托 %s %s ok=%s px=%s vol=%s msg=%s"
                % (side_tag, code, ok, record.get("price"), record.get("volume"), record.get("msg"))
            )
            if not ok:
                ekey = _early_key_from_ev(tid, gi_raw)
                try:
                    if _RUNNER is not None and hasattr(_RUNNER, "clear_early_state"):
                        _RUNNER.clear_early_state(ekey)
                except Exception:
                    pass
            changed = True
            continue

        if ev_type == "early_cancel":
            from datetime import datetime as _dt

            sysid = _find_early_order_sysid(tid, gi_raw)
            # cancel() 不能带 quickTrade。全推回调里调用等同 quickTrade=0，常被丢掉。
            if not _IN_HANDLEBAR:
                _defer_early_cancel({
                    "task_id": tid,
                    "grid_index": gi_raw,
                    "order_sysid": sysid,
                    "stock_code": code,
                    "tries": 0,
                })
                ok, reason, crec = False, "deferred_to_handlebar", {}
                status = "cancel_deferred"
            else:
                ok, reason, crec = False, "no_sysid", {}
                if sysid and hasattr(po, "cancel_order_sysid"):
                    ok, reason, crec = po.cancel_order_sysid(ContextInfo, sysid)
                status = "cancel_sent" if ok else "error"
            record = {
                "stock_code": code,
                "side": "cancel",
                "price": float(trig or last_px or 0),
                "volume": int(vol or 0),
                "status": status,
                "msg": str(reason or crec.get("msg") or ""),
                "strategy_name": "蚂蚁-提前撤单",
                "task_id": tid,
                "event_type": ev_type,
                "early_order": True,
                "order_sysid": sysid,
                "user_order_id": uid,
                "at": _dt.now().strftime("%Y-%m-%dT%H:%M:%S"),
            }
            if gi_raw is not None:
                try:
                    record["grid_index"] = int(gi_raw)
                except (TypeError, ValueError):
                    pass
            po.append_order_record(_RESULTS, record)
            print(
                "[交易核心] 提前撤单 %s sysid=%s ok=%s msg=%s"
                % (code, sysid, ok, record.get("msg"))
            )
            changed = True
            continue

        if ev_type == "early_confirm":
            from datetime import datetime as _dt

            side = "buy"
            for o in reversed(list((_RESULTS or {}).get("orders") or [])):
                if not isinstance(o, dict):
                    continue
                if str(o.get("task_id") or "") != tid:
                    continue
                if str(o.get("event_type") or "") != "early_place":
                    continue
                if gi_raw is not None:
                    try:
                        if int(o.get("grid_index")) != int(gi_raw):
                            continue
                    except (TypeError, ValueError):
                        continue
                side = str(o.get("side") or "buy").lower()
                break
            else:
                # 无挂单记录时：现价相对触发价
                side = "buy" if float(last_px or 0) <= float(trig or 0) else "sell"
            is_buy = side != "sell"
            record = {
                "stock_code": code,
                "side": "buy" if is_buy else "sell",
                "price": float(trig or last_px or 0),
                "volume": int(vol or 0),
                "status": "filled",
                "msg": "early_confirm",
                "strategy_name": "蚂蚁-提前确认",
                "task_id": tid,
                "event_type": ev_type,
                "early_order": True,
                "user_order_id": uid,
                "at": _dt.now().strftime("%Y-%m-%dT%H:%M:%S"),
            }
            if gi_raw is not None:
                try:
                    record["grid_index"] = int(gi_raw)
                except (TypeError, ValueError):
                    pass
            # 回填合同号便于列表对齐
            sysid = _find_early_order_sysid(tid, gi_raw)
            if sysid:
                record["order_sysid"] = sysid
            _enrich_order_leg_from_task(record, tid)
            po.append_order_record(_RESULTS, record)
            if gi_raw is not None:
                try:
                    gi = int(gi_raw)
                except (TypeError, ValueError):
                    gi = -1
                all_done = False
                try:
                    st = _RUNNER._states.get(code) if _RUNNER is not None else None
                    if st is not None and tid in getattr(st, "done_task_ids", set()):
                        all_done = True
                except Exception:
                    all_done = False
                _mark_grid_point_in_rules_armed(tid, gi, all_done=all_done)
            elif tid:
                _disarm_task_in_rules_armed(tid)
            print(
                "[交易核心] early_confirm %s tid=%s px=%s vol=%s"
                % (code, tid, record.get("price"), record.get("volume"))
            )
            changed = True
            continue

        # 定时清仓跳过：只回写状态，不下单
        if ev_type == "scheduled_clear_skip":
            from datetime import datetime as _dt

            record = {
                "stock_code": code,
                "side": "sell",
                "price": float(last_px or trig or 0),
                "volume": int(vol or 0),
                "status": "skipped",
                "msg": str(ev.get("detail") or ev.get("msg") or "skipped"),
                "strategy_name": "蚂蚁-定时清仓",
                "task_id": tid,
                "event_type": ev_type,
                "user_order_id": uid,
                "at": _dt.now().strftime("%Y-%m-%dT%H:%M:%S"),
            }
            po.append_order_record(_RESULTS, record)
            ev["order"] = {
                "ok": False,
                "price": record.get("price"),
                "volume": record.get("volume"),
                "status": "skipped",
                "msg": record.get("msg"),
            }
            if tid:
                _disarm_task_in_rules_armed(tid)
            print(
                "[交易核心] 委托定时清仓跳过 %s px=%s vol=%s msg=%s"
                % (code, record.get("price"), record.get("volume"), record.get("msg"))
            )
            changed = True
            continue
        if ev_type == "best_sell_hit":
            # 触发下单前看可用仓：优先内存（results + 持仓回调缓存），
            # 仅缺持仓行/持仓告警时才打柜台 sync；0 → 失败结束；少于计划量 → 按可用下。
            planned = int(vol or 0)
            sync_ok = False
            prow = _position_row(code)
            pos_alert = (
                (_RESULTS or {}).get("position_alert")
                if isinstance(_RESULTS, dict)
                else None
            )
            need_sync = (prow is None) or (
                isinstance(pos_alert, dict) and pos_alert.get("active")
            )
            if need_sync:
                try:
                    snap = _load_py_module(
                        "ant_account_snapshot", "ant_account_snapshot.py"
                    )
                    if (
                        snap is not None
                        and hasattr(snap, "sync_account_snapshot_to_results")
                        and _RESULTS is not None
                    ):
                        snap.sync_account_snapshot_to_results(ContextInfo, _RESULTS)
                        sync_ok = True
                        prow = _position_row(code)
                except Exception as e:
                    print("[交易核心] 弹性卖持仓同步失败: %s" % e)
            can_use_raw = _effective_can_use_volume(code)
            can_use = (int(can_use_raw) // 100) * 100
            not_ready = bool(
                isinstance(pos_alert, dict) and pos_alert.get("active")
            ) or (prow is None and not sync_ok and can_use <= 0)
            if planned <= 0:
                # max_volume=0：清仓语义，按可用全卖
                order_vol = can_use
            elif can_use <= 0:
                order_vol = 0
            elif can_use < planned:
                order_vol = can_use
            else:
                order_vol = planned
            order_vol = (int(order_vol) // 100) * 100
            if order_vol <= 0:
                ready_note = "，持仓快照可疑/未就绪" if not_ready else ""
                msg = (
                    "无可用仓位，弹性卖失败结束（计划%d股，可用%d股%s）"
                    % (planned, can_use, ready_note)
                )
                _finalize_sell_no_avail_skip(
                    po=po,
                    code=code,
                    tid=tid,
                    ev_type=ev_type,
                    gi_raw=gi_raw,
                    uid=uid,
                    px=float(last_px or trig or 0),
                    planned_vol=planned,
                    can_use=can_use,
                    strategy_name="蚂蚁-弹性卖出",
                    ev=ev,
                    msg=msg,
                    not_ready=not_ready,
                )
                changed = True
                continue
            if planned > 0 and order_vol < planned:
                print(
                    "[交易核心] 弹性卖按可用裁剪 %s planned=%s can_use=%s -> %s"
                    % (code, planned, can_use, order_vol)
                )
            elif planned <= 0:
                print(
                    "[交易核心] 弹性卖清仓用量 %s can_use=%s -> %s"
                    % (code, can_use, order_vol)
                )
            vol = order_vol
        if ev_type == "scheduled_clear_hit":
            # 生成时 max_volume 常为全仓；盘中弹性/突破已卖后须按可卖量截断，否则柜台废单。
            # 先强制刷持仓；若快照空，则用「任务量 - 当日已卖成交」兜底。
            try:
                snap = _load_py_module(
                    "ant_account_snapshot", "ant_account_snapshot.py"
                )
                if (
                    snap is not None
                    and hasattr(snap, "sync_account_snapshot_to_results")
                    and _RESULTS is not None
                ):
                    snap.sync_account_snapshot_to_results(ContextInfo, _RESULTS)
            except Exception as e:
                print("[交易核心] 定时清仓持仓同步失败: %s" % e)
            pos_map = (_RESULTS or {}).get("positions") or {}
            prow = None
            if isinstance(pos_map, dict):
                prow = pos_map.get(code) or pos_map.get(code.split(".")[0])
            avail = 0
            if isinstance(prow, dict):
                try:
                    avail = int(
                        float(prow.get("can_use_volume") or prow.get("volume") or 0)
                    )
                except (TypeError, ValueError):
                    avail = 0
            avail = (avail // 100) * 100
            if avail <= 0 and vol > 0:
                sold = 0
                for o in (_RESULTS or {}).get("orders") or []:
                    if not isinstance(o, dict):
                        continue
                    if str(o.get("stock_code") or "").strip().upper() != code:
                        continue
                    if str(o.get("side") or "").lower() != "sell":
                        continue
                    try:
                        tv = int(float(o.get("traded_volume") or 0))
                    except (TypeError, ValueError):
                        tv = 0
                    if tv <= 0 and str(o.get("broker_status_text") or "") in (
                        "已成",
                        "部成",
                    ):
                        try:
                            tv = int(float(o.get("volume") or 0))
                        except (TypeError, ValueError):
                            tv = 0
                    if tv > 0:
                        sold += tv
                clipped = ((max(0, int(vol) - sold)) // 100) * 100
                if clipped > 0:
                    print(
                        "[交易核心] scheduled_clear clip by filled %s req=%s sold=%s -> %s"
                        % (code, vol, sold, clipped)
                    )
                    avail = clipped
            if avail <= 0:
                print("[交易核心] 定时清仓跳过 无持仓 %s" % code)
                if tid:
                    _disarm_task_in_rules_armed(tid)
                continue
            if vol <= 0 or vol > avail:
                print(
                    "[交易核心] scheduled_clear clip vol %s %s -> %s"
                    % (code, vol, avail)
                )
                vol = avail
            mode = str(ev.get("clear_volume_mode") or "").strip()
            if mode == "half_remaining":
                try:
                    moa = float(ev.get("min_order_amount") or 5000)
                except (TypeError, ValueError):
                    moa = 5000.0
                if _kh_half_remaining_volume is None:
                    print("[交易核心] 强势留半工具缺失，按剩余全卖 %s" % code)
                    mode = "remaining"
                else:
                    half_vol, why = _kh_half_remaining_volume(avail, price=float(last_px or 0), min_order_amount=moa)
                    half_vol = (int(half_vol or 0) // 100) * 100
                    if half_vol <= 0:
                        print("[交易核心] 定时清仓跳过 半仓无可用 %s avail=%s" % (code, avail))
                        if tid:
                            _disarm_task_in_rules_armed(tid)
                        continue
                    print(
                        "[交易核心] scheduled_clear half_remaining %s avail=%s -> %s (%s)"
                        % (code, avail, half_vol, why)
                    )
                    vol = half_vol
        # 单点/突破/笼子/网格卖出：任务里的 max_volume 是「生成那一刻可用仓」的静态值，
        # 盘中前面几条腿可能已经成交，报单前必须按实时可卖量再裁一次。
        # 2026-12-07 000002：14:12 已卖 3300，14:16:46 快照 u=3300，14:17「涨停即清仓」
        # 仍按 6600 报单被柜台拒；14:19「单点卖出2」按 3400 同样被拒。
        # best_sell_hit / scheduled_clear_hit 上面已有各自的裁剪，这里不重复处理。
        if ev_type in (
            "single_sell_hit",
            "breakthrough_sell_hit",
            "cage_sell_hit",
            "grid_sell_hit",
        ):
            try:
                _snap = _load_py_module(
                    "ant_account_snapshot", "ant_account_snapshot.py"
                )
                if (
                    _snap is not None
                    and hasattr(_snap, "sync_account_snapshot_to_results")
                    and _RESULTS is not None
                ):
                    _snap.sync_account_snapshot_to_results(ContextInfo, _RESULTS)
            except Exception as _e:
                print("[交易核心] 单点卖持仓同步失败: %s" % _e)
            _prow = _position_row(code)
            _can = (int(_effective_can_use_volume(code) or 0) // 100) * 100
            if _can <= 0:
                if _prow is None:
                    # 连持仓行都没有：快照未就绪，解开任务等下一拍，不误杀腿
                    _unlock_order_task(code, tid, gi_raw, ev_type)
                    ev["order"] = {
                        "ok": False,
                        "price": float(last_px or trig or 0),
                        "volume": int(vol or 0),
                        "status": "stale_position_wait",
                        "msg": "position_not_ready",
                    }
                    print("[交易核心] 单点卖持仓快照未就绪，等下一拍 %s" % code)
                    continue
                _finalize_sell_no_avail_skip(
                    po=po,
                    code=code,
                    tid=tid,
                    ev_type=ev_type,
                    gi_raw=gi_raw,
                    uid=uid,
                    px=float(last_px or trig or 0),
                    planned_vol=int(vol or 0),
                    can_use=0,
                    strategy_name="蚂蚁-单点卖出",
                    ev=ev,
                    msg="无可用仓位，单点卖失败结束（计划%d股，可用0股）" % int(vol or 0),
                )
                changed = True
                continue
            if vol <= 0 or vol > _can:
                print(
                    "[交易核心] 单点卖按可用裁剪 %s %s -> %s（清仓腿按剩余可用全卖）"
                    % (code, vol, _can)
                )
                vol = _can
        if ev_type in (
            "single_sell_hit",
            "breakthrough_sell_hit",
            "best_sell_hit",
            "cage_sell_hit",
            "grid_sell_hit",
            "scheduled_clear_hit",
        ):
            is_buy_order = False
            if quote_gate:
                _g_act, tick_dict, last_px = _prepare_sell_quote_under_gate(
                    code, ev=ev, tick_dict=tick_dict, last_px=last_px
                )
                if _g_act in ("wait", "block"):
                    _unlock_order_task(code, tid, gi_raw, ev_type)
                    ev["order"] = {
                        "ok": False,
                        "price": float(last_px or 0),
                        "volume": int(vol or 0),
                        "status": "stale_quote_wait" if _g_act == "wait" else "stale_quote_block",
                        "msg": "stale_quote_block" if _g_act == "block" else "stale_quote_wait",
                    }
                    continue
            # 闸已放行（timetag 已新或超时刷新成功）：可用买一/新现价；
            # 若仍无盘口且 quote_gate，禁止静默用触发价凑限价。
            # 下单瞬间优先用当前 tick 现价，避免事件里旧 last_price 参与兜底。
            if isinstance(tick_dict, dict):
                for _k in (
                    "lastPrice",
                    "last",
                    "price",
                ):
                    try:
                        _lp = float(tick_dict.get(_k) or 0)
                    except (TypeError, ValueError):
                        _lp = 0.0
                    if _lp > 0:
                        last_px = _lp
                        break
            if ev_type == "best_sell_hit":
                strategy_name = "蚂蚁-弹性卖出"
                side_tag = "弹性卖"
            elif ev_type == "breakthrough_sell_hit":
                strategy_name = "蚂蚁-突破卖出"
                side_tag = "突破卖"
            elif ev_type == "cage_sell_hit":
                strategy_name = "蚂蚁-笼子卖出"
                side_tag = "笼子卖"
            elif ev_type == "grid_sell_hit":
                strategy_name = "蚂蚁-网格卖出"
                side_tag = "网格卖"
            elif ev_type == "scheduled_clear_hit":
                strategy_name = "蚂蚁-定时清仓"
                side_tag = "定时清仓"
            else:
                strategy_name = "蚂蚁-单点卖出"
                side_tag = "单点卖"
            use_mkt = _want_market_clear_sell(ev, ev_type, tid)
            if use_mkt:
                if quote_gate and _tick_bid1(tick_dict) <= 0:
                    _unlock_order_task(code, tid, gi_raw, ev_type)
                    _quote_gate_log(
                        "nobook:%s" % code,
                        "[交易核心] stale_quote_block %s 无买一，市价卖出等待下一拍" % code,
                        every_sec=5.0,
                    )
                    ev["order"] = {
                        "ok": False,
                        "price": float(last_px or 0),
                        "volume": int(vol or 0),
                        "status": "stale_quote_block",
                        "msg": "stale_quote_no_book",
                    }
                    continue
                if _market_sell_risk_block(code, last_px, tick_dict):
                    bid = _tick_bid1(tick_dict)
                    _unlock_order_task(code, tid, gi_raw, ev_type)
                    print(
                        "[交易核心] 中止市价卖出 %s 买1=%s 最新=%s 阈值=0.90"
                        % (code, bid, last_px)
                    )
                    ev["order"] = {
                        "ok": False,
                        "price": float(last_px or 0),
                        "volume": int(vol or 0),
                        "status": "risk_block",
                        "msg": "中止市价卖出",
                    }
                    continue
                if not hasattr(po, "place_market_sell"):
                    print("[交易核心] 缺少 place_market_sell，拒绝用限价冒充市价 %s" % code)
                    ev["order"] = {
                        "ok": False,
                        "price": float(last_px or 0),
                        "volume": int(vol or 0),
                        "status": "error",
                        "msg": "place_market_sell_missing",
                    }
                    continue
                ok, reason, record = po.place_market_sell(
                    ContextInfo,
                    code,
                    vol,
                    strategy_name=strategy_name,
                    user_order_id=uid,
                    ref_price=float(last_px or trig or 0),
                    quick_trade=qt,
                )
            else:
                sell_px, sell_src = po.resolve_sell_limit_price(
                    code,
                    last_price=last_px,
                    trigger_price=trig,
                    tick_row=tick_dict,
                    allow_last_price_fallback=True,
                    with_source=True,
                )
                if quote_gate and float(sell_px or 0) <= 0:
                    _unlock_order_task(code, tid, gi_raw, ev_type)
                    _quote_gate_log(
                        "nobook:%s" % code,
                        "[交易核心] stale_quote_block %s 无可用卖出价 → 跳过等下一拍" % code,
                        every_sec=5.0,
                    )
                    ev["order"] = {
                        "ok": False,
                        "price": float(last_px or 0),
                        "volume": int(vol or 0),
                        "status": "stale_quote_block",
                        "msg": "stale_quote_no_book",
                    }
                    continue
                ok, reason, record = po.place_limit_sell(
                    ContextInfo,
                    code,
                    sell_px,
                    vol,
                    strategy_name=strategy_name,
                    user_order_id=uid,
                    price_source=sell_src,
                    quick_trade=qt,
                )
        elif ev_type == "tb_pass":
            buy_px, buy_src = po.resolve_buy_limit_price(
                code,
                last_price=last_px,
                trigger_price=trig,
                tick_row=tick_dict,
                with_source=True,
            )
            strategy_name = "蚂蚁-突破买入"
            side_tag = "突破买"
            is_buy_order = True
        elif ev_type == "best_buy_hit":
            buy_px, buy_src = po.resolve_buy_limit_price(
                code,
                last_price=last_px,
                trigger_price=trig,
                tick_row=tick_dict,
                with_source=True,
            )
            strategy_name = "蚂蚁-弹性买入"
            side_tag = "弹性买"
            is_buy_order = True
        elif ev_type == "cage_buy_hit":
            buy_px, buy_src = po.resolve_buy_limit_price(
                code,
                last_price=last_px,
                trigger_price=trig,
                tick_row=tick_dict,
                with_source=True,
            )
            strategy_name = "蚂蚁-笼子买入"
            side_tag = "笼子买"
            is_buy_order = True
        elif ev_type == "grid_buy_hit":
            buy_px, buy_src = po.resolve_buy_limit_price(
                code,
                last_price=last_px,
                trigger_price=trig,
                tick_row=tick_dict,
                with_source=True,
            )
            strategy_name = "蚂蚁-网格买入"
            side_tag = "网格买"
            is_buy_order = True
        else:
            buy_px, buy_src = po.resolve_buy_limit_price(
                code,
                last_price=last_px,
                trigger_price=trig,
                tick_row=tick_dict,
                with_source=True,
            )
            strategy_name = "蚂蚁-单点买入"
            side_tag = "单点买"
            is_buy_order = True

        if is_buy_order:
            if _is_in_buy_block_window():
                _finalize_buy_block_skip(
                    po=po,
                    code=code,
                    tid=tid,
                    ev_type=ev_type,
                    gi_raw=gi_raw,
                    uid=uid,
                    px=buy_px,
                    vol=vol,
                    strategy_name=strategy_name,
                    ev=ev,
                )
                changed = True
                continue
            ok_cash, vol_adj, reason_code, cash_msg = _assess_buy_volume(buy_px, vol)
            if not ok_cash:
                if reason_code == "order_below_min":
                    _finalize_order_below_min_skip(
                        po=po,
                        code=code,
                        tid=tid,
                        ev_type=ev_type,
                        gi_raw=gi_raw,
                        uid=uid,
                        px=buy_px,
                        vol=vol,
                        strategy_name=strategy_name,
                        ev=ev,
                        cash_msg=cash_msg,
                        early_order=False,
                    )
                    changed = True
                    continue
                if _task_cash_wait_active(tid):
                    _defer_no_cash_while_waiting(
                        code=code,
                        tid=tid,
                        ev_type=ev_type,
                        gi_raw=gi_raw,
                        px=buy_px,
                        vol=vol,
                        cash_msg=cash_msg,
                        ev=ev,
                    )
                    changed = True
                    continue
                _finalize_no_cash_skip(
                    po=po,
                    code=code,
                    tid=tid,
                    ev_type=ev_type,
                    gi_raw=gi_raw,
                    uid=uid,
                    px=buy_px,
                    vol=vol,
                    strategy_name=strategy_name,
                    ev=ev,
                    cash_msg=cash_msg,
                    reason_code=reason_code,
                    early_order=False,
                )
                changed = True
                continue
            vol = int(vol_adj)
            ok, reason, record = po.place_limit_buy(
                ContextInfo,
                code,
                buy_px,
                vol,
                strategy_name=strategy_name,
                user_order_id=uid,
                price_source=buy_src,
                quick_trade=qt,
            )
        record["task_id"] = tid
        record["event_type"] = ev_type
        _attach_event_context_to_order(record, ev)
        ep = str(ev.get("executed_endpoint") or "").strip()
        if ep in ("low", "high"):
            record["executed_endpoint"] = ep
        if gi_raw is not None and ev_type in ("grid_buy_hit", "grid_sell_hit"):
            try:
                record["grid_index"] = int(gi_raw)
            except (TypeError, ValueError):
                pass
        # 等资金模式：先把剩余量写入订单，供主程序回写
        if (
            ok
            and tid
            and is_buy_order
            and _task_cash_wait_active(tid)
        ):
            try:
                before = int(
                    (_find_runner_task(tid) or {}).get("max_volume")
                    or record.get("volume")
                    or vol
                    or 0
                )
            except (TypeError, ValueError):
                before = int(vol or 0)
            try:
                ordered = int(record.get("volume") or vol or 0)
            except (TypeError, ValueError):
                ordered = int(vol or 0)
            rem = max(0, before - ordered)
            record["cash_wait_active"] = True
            record["remaining_volume"] = rem
            record["planned_volume_before"] = before
        po.append_order_record(_RESULTS, record)
        ev["order"] = {
            "ok": bool(ok),
            "price": record.get("price"),
            "volume": record.get("volume"),
            "status": record.get("status"),
            "msg": record.get("msg") or reason,
        }
        print(
            "[交易核心] 委托 %s %s ok=%s px=%s vol=%s msg=%s"
            % (side_tag, code, ok, record.get("price"), record.get("volume"), record.get("msg"))
        )
        if not ok and str(reason or record.get("msg") or "") in (
            "passorder_unbound",
            "no_context",
            "no_account_id",
            "bad_params",
        ):
            _unlock_order_task(code, tid, gi_raw, ev_type)
        elif ok and tid:
            if ev_type in ("grid_buy_hit", "grid_sell_hit") and gi_raw is not None:
                try:
                    gi = int(gi_raw)
                except (TypeError, ValueError):
                    gi = -1
                all_done = False
                try:
                    # 看内存 done：同一 task 是否已把全部点位与整单 tid 记入
                    st = None
                    if _RUNNER is not None:
                        st = _RUNNER._states.get(code)
                    if st is not None and tid in getattr(st, "done_task_ids", set()):
                        all_done = True
                except Exception:
                    all_done = False
                _mark_grid_point_in_rules_armed(tid, gi, all_done=all_done)
            elif bool(record.get("cash_wait_active")):
                rem = 0
                try:
                    rem = int(record.get("remaining_volume") or 0)
                except (TypeError, ValueError):
                    rem = 0
                if rem >= 100:
                    _update_cash_wait_remaining_on_armed(tid, rem)
                    _unlock_order_task(code, tid, gi_raw, ev_type)
                    print(
                        "[交易核心] 等资金部分成交，剩余%d股继续等待 %s"
                        % (rem, code)
                    )
                else:
                    record["remaining_volume"] = 0
                    _update_cash_wait_remaining_on_armed(tid, 0)
                    _disarm_task_in_rules_armed(tid)
            else:
                _disarm_task_in_rules_armed(tid)
        changed = True
    return changed


def _log_armed_tasks(rules: Optional[dict]) -> None:
    tasks = (rules or {}).get("tasks") or []
    n_tasks = len(tasks)
    parents = []
    seen = set()
    for t in tasks:
        if not isinstance(t, dict):
            continue
        meta = t.get("metadata") or {}
        parent = ""
        if isinstance(meta, dict):
            parent = str(meta.get("parent_task_id") or "").strip()
        if not parent:
            tid = str(t.get("task_id") or "").strip()
            parent = tid.split(":", 1)[0].strip() if tid else ""
        if parent and parent not in seen:
            seen.add(parent)
            parents.append(parent)
    try:
        rl = _load_result_log_mod()
        if rl is not None and hasattr(rl, "emit_armed_ack"):
            sig = ""
            try:
                if _RULES_PATH:
                    sig = str(rules_file_signature(_RULES_PATH) or "")
            except Exception:
                sig = ""
            sub_n = None
            try:
                sub_n = len(_SUBSCRIBED_CODES or [])
            except Exception:
                sub_n = None
            rl.emit_armed_ack(n_tasks, sig=sig, parents=parents, subscribe_count=sub_n)
    except Exception as e:
        print("[交易核心] 武装ACK输出失败: %s" % e)
    print("[交易核心] 已武装任务=%d parents=%d" % (n_tasks, len(parents)))


def _load_session_rules():
    """有 USE_SESSION 且带任务时用这份快照。否则返回 None。"""
    mod = _load_py_module("ant_session_local", "ant_session_local.py")
    if mod is None or not getattr(mod, "USE_SESSION", False):
        return None
    data = getattr(mod, "SESSION", None)
    if isinstance(data, str):
        import json as _json

        try:
            data = _json.loads(data)
        except Exception:
            return None
    if not isinstance(data, dict):
        return None
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        print("[交易核心] 会话快照没有任务列表，保留内存里的任务", flush=True)
        return None
    return data


def _session_snapshot_mtime():
    path = os.path.join(QMT_BUILTIN_DIR, "ant_session_local.py")
    try:
        if not os.path.isfile(path):
            return 0.0
        return float(os.path.getmtime(path))
    except Exception:
        return 0.0


def request_account_snapshot():
    """下次主线程轮询时查一次持仓、委托和资金，并写入策略日志。"""
    global _ACCOUNT_SNAP_REQUEST
    _ACCOUNT_SNAP_REQUEST = True


def take_account_snapshot_request():
    global _ACCOUNT_SNAP_REQUEST
    if not _ACCOUNT_SNAP_REQUEST:
        return False
    _ACCOUNT_SNAP_REQUEST = False
    return True


def init(ContextInfo):
    global _RUNNER, _SUB_ID, _RESULTS, _RULES_PATH, _RESULTS_PATH, _RULES_SIG, _TICK_COUNT, _CONTEXT, _SUBSCRIBED_CODES
    global _SESSION_MODE, _SESSION_MTIME
    _CONTEXT = ContextInfo
    _arm_startup_task_hold()
    _ensure_tick_runner_module()
    _RULES_PATH, _RESULTS_PATH = default_paths(PROJECT_ROOT)
    session = _load_session_rules()
    _SESSION_MODE = True
    _SESSION_MTIME = _session_snapshot_mtime()
    if session is not None:
        rules = session
        print(
            "[交易核心] 会话快照 tasks=%d 来自 ant_session_local.py"
            % len(rules.get("tasks") or []),
            flush=True,
        )
    else:
        rules = {"tasks": [], "trade_date": ""}
        print("[交易核心] 没有会话快照，等交易程序写入后再加载", flush=True)
    _refresh_orders_enabled(rules)
    _RULES_SIG = "session"
    _RUNNER = ShadowTickRunner(rules, mode="shadow")
    # 启动时空任务不打 n:0 armed，避免盖住稍后的真实回执；有任务才 ACK
    if len(rules.get("tasks") or []) > 0:
        _log_armed_tasks(rules)
    else:
        print("[交易核心] 启动暂无任务，跳过空武装回执", flush=True)
    _RESULTS = empty_results(mode="shadow", trade_date=str(rules.get("trade_date") or ""))
    if not isinstance(_RESULTS, dict):
        _RESULTS = empty_results(mode="shadow", trade_date=str(rules.get("trade_date") or ""))
    _RESULTS.setdefault("stocks", {})
    _RESULTS.setdefault("orders", [])
    try:
        if ensure_results_trade_date(_RESULTS, str(rules.get("trade_date") or "")):
            print("[交易核心] 换日清空盘中OHLC trade_date=%s" % rules.get("trade_date"))
            _flush_results_to_disk(force=True)
    except Exception:
        pass
    try:
        _RUNNER.hydrate_elastic_states(_RESULTS.get("elastic_states") or {})
        if hasattr(_RUNNER, "hydrate_cage_states"):
            _RUNNER.hydrate_cage_states(_RESULTS.get("cage_states") or {})
        if hasattr(_RUNNER, "hydrate_early_states"):
            _RUNNER.hydrate_early_states(_RESULTS.get("early_states") or {})
    except Exception:
        pass
    try:
        _seed_done_from_results_orders()
    except Exception:
        pass
    _TICK_COUNT = 0

    pool_watch = rules.get("strategy_pool_watch") or []
    subscribe_codes = collect_subscribe_codes(
        rules.get("tasks") or [],
        rules.get("watch_codes"),
        pool_watch,
    )
    _SUBSCRIBED_CODES = list(subscribe_codes)
    _subscribe_codes(ContextInfo, subscribe_codes)
    removed = prune_results_stocks(_RESULTS, subscribe_codes)
    if removed:
        print("[交易核心] 已裁剪 results.stocks removed=%d keep=%d" % (removed, len(subscribe_codes)))
        _flush_results_to_disk(force=True)
    print(
        "[交易核心] 就绪 版本=%s trade_date=%s tasks=%d watch=%d pool_watch=%d "
        "subscribe=%d orders_enabled=%s"
        % (
            SHADOW_VERSION,
            rules.get("trade_date"),
            len(_RUNNER.stock_codes()),
            len(rules.get("watch_codes") or []),
            len(pool_watch),
            len(subscribe_codes),
            _ORDERS_ENABLED,
        )
    )

    try:
        snap = _load_py_module("ant_account_snapshot", "ant_account_snapshot.py")
        if snap is None or not hasattr(snap, "bind_trading_account"):
            print("[交易核心] set_account 跳过: 缺少 ant_account_snapshot")
        else:
            ok_acc, acc_info = snap.bind_trading_account(ContextInfo)
            if ok_acc:
                print("[交易核心] set_account 成功 type=%s" % acc_info)
            else:
                print("[交易核心] set_account 跳过: %s" % acc_info)
    except Exception as e:
        print("[交易核心] set_account 错误: %s: %s" % (type(e).__name__, e))

    if rules.get("ui_boot"):
        request_account_snapshot()
    # 定时器会立刻跑。回放从这里才开始，再把任务处理推迟 3 秒。
    _arm_startup_task_hold()
    try:
        ContextInfo.run_time(
            "periodic_sync",
            "%dnSecond" % int(RULES_RELOAD_INTERVAL_SEC),
            "2024-01-01 09:00:00",
            "SH",
        )
    except Exception as e:
        print("[交易核心] run_time 不可用: %s" % e)
    # 初始化完成信息已并入上方「就绪」一行


def handlebar(ContextInfo):
    """主线程：run_time 的补充（实盘下约每 3s 触发）。"""
    global _CONTEXT, _IN_HANDLEBAR
    _CONTEXT = ContextInfo
    _IN_HANDLEBAR = True
    # is_last_bar()=False → 正在回放历史 K 线，期间一律不报单（见 _tasks_held）
    try:
        _set_replay_state(not bool(ContextInfo.is_last_bar()))
    except Exception:
        pass
    try:
        try:
            _flush_handlebar_cancels(ContextInfo)
        except Exception as e:
            print("[交易核心] handlebar撤单错误: %s" % e)
        periodic_sync(ContextInfo)
    except KeyboardInterrupt:
        # 模型交易手动停止会注入 KeyboardInterrupt；勿打印深栈
        return
    except Exception as e:
        print("[交易核心] handlebar 周期错误: %s" % e)
    finally:
        _IN_HANDLEBAR = False


def periodic_sync(ContextInfo):
    """主线程入口：禁止在 tick 回调或后台线程调用。"""
    global _CONTEXT, _LAST_PERIODIC_TS
    _CONTEXT = ContextInfo
    try:
        _periodic_sync_body(ContextInfo)
    except KeyboardInterrupt:
        return


def _periodic_sync_body(ContextInfo):
    global _LAST_PERIODIC_TS, _RUNNER, _RESULTS
    now = time.time()
    if _tasks_held():
        return
    if now - _LAST_PERIODIC_TS < float(RULES_RELOAD_INTERVAL_SEC) * 0.8:
        return
    _LAST_PERIODIC_TS = now
    _process_pending_resubscribe(ContextInfo)
    reload_rules_if_changed(ContextInfo, allow_resubscribe=True)
    _maybe_seed_snapshots(force=False)
    # mid-run liveness heartbeat: 无 tick（午休等）时仍约 60s 打一枪 ANTRES hb，
    # 便于交易端判断影子策略仍活着；策略停掉后心跳自然过期。
    try:
        _publish_result_log([], "", force_hb=False)
    except Exception:
        pass
    # tick 回调停掉时：用 results.stocks 已有价格判触发并回写 skipped/委托
    try:
        if _RUNNER is not None and _RESULTS is not None and hasattr(
            _RUNNER, "evaluate_price_map"
        ):
            snap_events = _RUNNER.evaluate_price_map(_RESULTS.get("stocks") or {})
            if snap_events:
                _apply_runner_events(snap_events, {}, quote_gate=True)
    except Exception as e:
        print("[交易核心] 快照触发错误: %s" % e)
    try:
        night_fin = _finalize_night_market_orders()
        night_ev = _poll_night_market_events()
        night_ord = False
        if night_ev:
            for nev in night_ev:
                print(
                    "[交易核心] %s %s %s trig=%s"
                    % (
                        nev.get("stock_code"),
                        nev.get("type"),
                        nev.get("msg"),
                        nev.get("trigger_price"),
                    )
                )
            night_ord = _handle_order_events(ContextInfo, night_ev, {})
        if night_fin or night_ord:
            _flush_results_to_disk(force=True)
    except KeyboardInterrupt:
        raise
    except Exception as e:
        print("[交易核心] 夜市轮询错误: %s" % e)
    _flush_results_to_disk(force=True)

    # seal structure: at most 1 per cycle; live-only still allowed inside module
    n_seal = 0
    try:
        import ant_seal_request as _seal_req

        n_seal = _seal_req.process_pending_seals(ContextInfo, max_items=1)
        if n_seal:
            _flush_results_to_disk(force=True)
    except KeyboardInterrupt:
        raise
    except Exception as e:
        print("[交易核心] 封单结构请求错误: %s" % e)

    # recommendation: at most 1 per cycle, only when seal idle this cycle; never handlebar
    # live-only still allowed inside module (_BUSY + max_items=1)
    if not n_seal:
        try:
            import ant_rec_request as _rec_req

            n_rec = _rec_req.process_pending_recs(ContextInfo, max_items=1)
            if n_rec:
                _flush_results_to_disk(force=True)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print("[交易核心] 推荐值请求错误: %s" % e)


def _maybe_sync_account_snapshot(ContextInfo) -> None:
    """周期性将模型交易账户资金/持仓写入 results.json。"""
    global _RESULTS, _LAST_ACCOUNT_SYNC_TS, _ACCOUNT_SNAPSHOT_IMPORT_ERR, _ACCOUNT_SNAPSHOT_SKIP_REASON
    if _RESULTS is None:
        return
    now = time.time()
    if now - _LAST_ACCOUNT_SYNC_TS < float(ACCOUNT_SYNC_INTERVAL_SEC):
        return
    try:
        snap = _load_py_module("ant_account_snapshot", "ant_account_snapshot.py")
        if snap is None or not hasattr(snap, "sync_account_snapshot_to_results"):
            _LAST_ACCOUNT_SYNC_TS = now
            msg = "ant_account_snapshot missing"
            if msg != _ACCOUNT_SNAPSHOT_IMPORT_ERR:
                _ACCOUNT_SNAPSHOT_IMPORT_ERR = msg
                print("[交易核心] 账户快照导入错误: %s" % msg)
            return
        sync_fn = snap.sync_account_snapshot_to_results
        _ACCOUNT_SNAPSHOT_IMPORT_ERR = ""
    except Exception as e:
        _LAST_ACCOUNT_SYNC_TS = now
        msg = "%s: %s" % (type(e).__name__, e)
        if msg != _ACCOUNT_SNAPSHOT_IMPORT_ERR:
            _ACCOUNT_SNAPSHOT_IMPORT_ERR = msg
            print("[交易核心] 账户快照导入错误: %s" % msg)
        return
    try:
        ok, reason = sync_fn(ContextInfo, _RESULTS)
    except Exception as e:
        _LAST_ACCOUNT_SYNC_TS = now
        print("[交易核心] 账户快照错误: %s: %s" % (type(e).__name__, e))
        return
    _LAST_ACCOUNT_SYNC_TS = now
    if ok:
        _ACCOUNT_SNAPSHOT_SKIP_REASON = ""
    elif reason != _ACCOUNT_SNAPSHOT_SKIP_REASON:
        _ACCOUNT_SNAPSHOT_SKIP_REASON = reason
        print("[交易核心] 账户快照跳过: %s" % reason)


def _process_pending_resubscribe(ContextInfo) -> None:
    global _PENDING_RESUBSCRIBE, _SUBSCRIBED_CODES
    pending = _PENDING_RESUBSCRIBE
    if not pending:
        return
    _PENDING_RESUBSCRIBE = None
    _SUBSCRIBED_CODES = list(pending)
    _subscribe_codes(ContextInfo, pending)
    print("[交易核心] 重新订阅完成（延迟） codes=%d" % len(pending))


# QMT run_time may resolve the first timer name; keep alias on strategy module.
shadow_sync = periodic_sync


def flush_results(ContextInfo):
    _flush_results_to_disk()


def _harvest_finished_trades():
    if _RUNNER is not None:
        try:
            for tid in _RUNNER.dump_done_task_ids() or []:
                _remember_finished(str(tid))
        except Exception:
            pass
    for order in (_RESULTS or {}).get("orders") or []:
        if not isinstance(order, dict):
            continue
        status = str(order.get("status") or "").lower()
        if status not in ("submitted", "filled"):
            continue
        _remember_finished(
            str(order.get("task_id") or ""),
            str(order.get("stock_code") or ""),
            str(order.get("leg_key") or ""),
        )
        gi = order.get("grid_index")
        tid = str(order.get("task_id") or "").strip()
        if tid and gi is not None:
            try:
                _remember_finished("%s@g%d" % (tid, int(gi)))
            except (TypeError, ValueError):
                pass


def _merge_finished_into_rules(rules):
    _harvest_finished_trades()
    held = 0
    for task in rules.get("tasks") or []:
        if not isinstance(task, dict):
            continue
        tid = str(task.get("task_id") or "").strip()
        code = str(task.get("stock_code") or "").strip().upper()
        leg = _task_leg_key(task)
        if tid and tid in _CASH_WAIT_REM:
            rem = int(_CASH_WAIT_REM[tid])
            task["max_volume"] = rem
            task["remaining_volume"] = rem
            task["cash_wait_active"] = rem >= 100
            if rem < 100:
                task["enabled"] = False
        if tid and _task_cash_wait_open(task):
            was_done = bool(
                tid in _SESSION_DONE_IDS
                or (code and leg and (code, leg) in _SESSION_DONE_LEGS)
            )
            _reopen_cash_wait_task(tid, code, leg)
            if was_done:
                print("[交易核心] 等资金再次执行，已解除保持关闭: %s" % tid)
        else:
            finished = bool(tid and tid in _SESSION_DONE_IDS)
            if code and leg and (code, leg) in _SESSION_DONE_LEGS:
                finished = True
                if tid:
                    _SESSION_DONE_IDS.add(tid)
            if finished and task.get("enabled", True):
                task["enabled"] = False
                held += 1
        grids = []
        prefix = (tid + "@g") if tid else ""
        if prefix:
            for key in _SESSION_DONE_IDS:
                if str(key).startswith(prefix):
                    try:
                        grids.append(int(str(key)[len(prefix):]))
                    except (TypeError, ValueError):
                        pass
        if grids:
            prev = []
            for raw_g in task.get("executed_grids") or []:
                try:
                    prev.append(int(raw_g))
                except (TypeError, ValueError):
                    pass
            task["executed_grids"] = sorted(set(prev + grids))
    return held


def _reload_session_if_changed(ContextInfo, allow_resubscribe=True):
    global _SESSION_MTIME, _SESSION_MTIME_FAIL
    if _RUNNER is None:
        return
    mtime = _session_snapshot_mtime()
    if mtime <= 0 or mtime == _SESSION_MTIME:
        return
    rules = _load_session_rules()
    if not rules:
        if mtime != _SESSION_MTIME_FAIL:
            _SESSION_MTIME_FAIL = mtime
            print("[交易核心] 会话文件已变但没有读到任务，保留内存任务", flush=True)
        return
    _SESSION_MTIME = mtime
    _SESSION_MTIME_FAIL = 0.0
    held = _merge_finished_into_rules(rules)
    print(
        "[交易核心] 会话快照已变，重新加载 tasks=%d 已结束保持关闭=%d"
        % (len(rules.get("tasks") or []), held),
        flush=True,
    )
    _apply_reloaded_rules(ContextInfo, rules, allow_resubscribe=allow_resubscribe, runner_reloaded=False)
    if rules.get("ui_boot"):
        request_account_snapshot()


def _apply_reloaded_rules(ContextInfo, rules, allow_resubscribe=True, runner_reloaded=False):
    global _RUNNER, _RULES_SIG, _RESULTS, _SUBSCRIBED_CODES, _PENDING_RESUBSCRIBE
    _refresh_orders_enabled(rules)
    if runner_reloaded:
        _RUNNER = ShadowTickRunner(rules, mode="shadow")
        try:
            _RUNNER.hydrate_elastic_states((_RESULTS or {}).get("elastic_states") or {})
            if hasattr(_RUNNER, "hydrate_cage_states"):
                _RUNNER.hydrate_cage_states((_RESULTS or {}).get("cage_states") or {})
            if hasattr(_RUNNER, "hydrate_early_states"):
                _RUNNER.hydrate_early_states((_RESULTS or {}).get("early_states") or {})
            _seed_done_from_results_orders()
        except Exception:
            pass
        tasks_changed, codes_changed = True, True
        print("[交易核心] tick_runner 热加载后已重建 runner")
    else:
        tasks_changed, codes_changed = _RUNNER.reload_rules(rules)
    _RULES_SIG = "session" if _SESSION_MODE else rules_file_signature(_RULES_PATH)
    if _RESULTS is not None:
        td = str(rules.get("trade_date") or _RESULTS.get("trade_date") or "")
        try:
            if ensure_results_trade_date(_RESULTS, td):
                print("[交易核心] 规则重载换日清空盘中OHLC trade_date=%s" % td)
                _flush_results_to_disk(force=True)
            else:
                _RESULTS["trade_date"] = td
        except Exception:
            _RESULTS["trade_date"] = td
    subscribe_codes = collect_subscribe_codes(
        rules.get("tasks") or [],
        rules.get("watch_codes"),
        rules.get("strategy_pool_watch"),
    )
    subscribe_changed = set(subscribe_codes) != set(_SUBSCRIBED_CODES)
    n_tasks = len(rules.get("tasks") or [])
    n_pool = len(rules.get("strategy_pool_watch") or [])
    print(
        "[交易核心] 规则重载: tasks=%d pool_watch=%d subscribe=%d"
        % (n_tasks, n_pool, len(subscribe_codes))
    )
    _log_armed_tasks(rules)
    if codes_changed or subscribe_changed:
        if allow_resubscribe:
            _SUBSCRIBED_CODES = list(subscribe_codes)
        else:
            _PENDING_RESUBSCRIBE = list(subscribe_codes)
            print(
                "[交易核心] 规则重载: 重新订阅已延迟 codes=%d"
                % len(subscribe_codes)
            )
    # 任务/订阅确实变了才闩门：仅弹性运行态回写造成的会话重载不应挡卖出
    if tasks_changed or codes_changed or subscribe_changed or runner_reloaded:
        _arm_quote_fresh_gate("session_reload" if _SESSION_MODE else "rules_reload")
    else:
        print("[交易核心] 规则重载: 任务与订阅未变，不闩行情新鲜门")
    if codes_changed or subscribe_changed:
        if allow_resubscribe:
            _subscribe_codes(ContextInfo, subscribe_codes)
            if _RESULTS is not None:
                removed = prune_results_stocks(_RESULTS, subscribe_codes)
                if removed:
                    print("[交易核心] 规则重载: 已裁剪股票 removed=%d" % removed)
            print("[交易核心] 规则重载: 重新订阅完成")
    elif tasks_changed:
        print("[交易核心] 规则重载: 任务已更新（触发价/参数）")


def reload_rules_if_changed(ContextInfo, *, allow_resubscribe: bool = True):
    global _RUNNER, _RULES_SIG, _RESULTS, _SUBSCRIBED_CODES, _PENDING_RESUBSCRIBE
    if _SESSION_MODE:
        _reload_session_if_changed(ContextInfo, allow_resubscribe=allow_resubscribe)
        return
    if _RUNNER is None or not _RULES_PATH:
        return
    runner_reloaded = _ensure_tick_runner_module()
    sig = rules_file_signature(_RULES_PATH)
    if (not runner_reloaded) and sig == _RULES_SIG:
        return
    rules = load_rules_armed(_RULES_PATH)
    _refresh_orders_enabled(rules)
    if runner_reloaded:
        _RUNNER = ShadowTickRunner(rules, mode="shadow")
        try:
            _RUNNER.hydrate_elastic_states((_RESULTS or {}).get("elastic_states") or {})
            if hasattr(_RUNNER, "hydrate_cage_states"):
                _RUNNER.hydrate_cage_states((_RESULTS or {}).get("cage_states") or {})
            if hasattr(_RUNNER, "hydrate_early_states"):
                _RUNNER.hydrate_early_states((_RESULTS or {}).get("early_states") or {})
            _seed_done_from_results_orders()
        except Exception:
            pass
        tasks_changed, codes_changed = True, True
        print("[交易核心] tick_runner 热加载后已重建 runner")
    else:
        tasks_changed, codes_changed = _RUNNER.reload_rules(rules)
    _RULES_SIG = sig
    if _RESULTS is not None:
        td = str(rules.get("trade_date") or _RESULTS.get("trade_date") or "")
        try:
            if ensure_results_trade_date(_RESULTS, td):
                print("[交易核心] 规则重载换日清空盘中OHLC trade_date=%s" % td)
                _flush_results_to_disk(force=True)
            else:
                _RESULTS["trade_date"] = td
        except Exception:
            _RESULTS["trade_date"] = td
    subscribe_codes = collect_subscribe_codes(
        rules.get("tasks") or [],
        rules.get("watch_codes"),
        rules.get("strategy_pool_watch"),
    )
    subscribe_changed = set(subscribe_codes) != set(_SUBSCRIBED_CODES)
    n_tasks = len(rules.get("tasks") or [])
    n_pool = len(rules.get("strategy_pool_watch") or [])
    print(
        "[交易核心] 规则重载: tasks=%d pool_watch=%d subscribe=%d"
        % (n_tasks, n_pool, len(subscribe_codes))
    )
    _log_armed_tasks(rules)
    if codes_changed or subscribe_changed:
        if allow_resubscribe:
            _SUBSCRIBED_CODES = list(subscribe_codes)
        else:
            _PENDING_RESUBSCRIBE = list(subscribe_codes)
            print(
                "[交易核心] 规则重载: 重新订阅已延迟 codes=%d"
                % len(subscribe_codes)
            )
    # 更新订阅列表后记锚点，再真正 subscribe/seed，避免首轮旧盘口开火
    _arm_quote_fresh_gate("rules_reload")
    if codes_changed or subscribe_changed:
        if allow_resubscribe:
            _subscribe_codes(ContextInfo, subscribe_codes)
            if _RESULTS is not None:
                removed = prune_results_stocks(_RESULTS, subscribe_codes)
                if removed:
                    print("[交易核心] 规则重载: 已裁剪股票 removed=%d" % removed)
            print("[交易核心] 规则重载: 重新订阅完成")
    elif tasks_changed:
        print("[交易核心] 规则重载: 任务已更新（触发价/参数）")


def _subscribe_codes(ContextInfo, codes):
    global _SUB_ID, _CONTEXT
    if _SUB_ID:
        try:
            ContextInfo.unsubscribe_quote(_SUB_ID)
            print("[交易核心] 取消订阅成功 sub_id=%s" % _SUB_ID)
        except Exception as e:
            print("[交易核心] 取消订阅失败: %s" % e)
        _SUB_ID = None
    if not codes:
        print("[交易核心] 订阅跳过: 无代码（已取消订阅）")
        _publish_result_log([], "", force_hb=True)
        return
    try:
        _CONTEXT = ContextInfo
        _SUB_ID = ContextInfo.subscribe_whole_quote(list(codes), callback=_on_tick)
        print(f"[交易核心] subscribe_whole_quote codes={len(codes)} sub_id={_SUB_ID}")
        # 全推进本地缓存需要一瞬；竞价阶段再 seed 一次提高 9:25 命中率（不拉长生成器等待）
        _maybe_seed_snapshots(force=True)
        try:
            time.sleep(0.35)
        except Exception:
            pass
        _maybe_seed_snapshots(force=True)
    except Exception as e:
        print(f"[交易核心] 订阅失败: {e}")


def _tick_time_lag_sec(tick_hhmmss: str, now=None) -> Optional[float]:
    """last_tick_time(HH:MM:SS) 相对墙钟的滞后秒数；无法解析则 None。"""
    from datetime import datetime as _dt

    s = str(tick_hhmmss or "").strip()
    if len(s) < 8:
        return None
    now = now or _dt.now()
    try:
        parts = s[:8].split(":")
        t = now.replace(
            hour=int(parts[0]),
            minute=int(parts[1]),
            second=int(float(parts[2])),
            microsecond=0,
        )
        lag = (now - t).total_seconds()
        if lag < -120:
            return None
        return max(0.0, lag)
    except Exception:
        return None


def _iso_recv_age_sec(raw, now=None) -> Optional[float]:
    """quotes_recv_at / quote_recv_at（ISO）相对墙钟秒数。"""
    from datetime import datetime as _dt

    s = str(raw or "").strip()
    if not s:
        return None
    now = now or _dt.now()
    try:
        if "T" in s:
            dt = _dt.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
        elif " " in s:
            dt = _dt.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
        else:
            return None
        return max(0.0, (now - dt).total_seconds())
    except Exception:
        return None


def _in_continuous_quote_watch(now=None) -> bool:
    """连续竞价监控窗（含午后）；集合竞价另有更勤 seed。

    非交易日不做墙钟过期补种：当天无推送，否则会每 ~18s 刷一次 full_tick。
    """
    from datetime import datetime as _dt
    from datetime import time as dt_time

    now = now or _dt.now()
    if not _is_trading_day_local(now.date()):
        return False
    t = now.time()
    return (dt_time(9, 30) <= t <= dt_time(11, 30)) or (
        dt_time(13, 0) <= t <= dt_time(15, 0)
    )


def _codes_need_seed() -> bool:
    global _RESULTS, _SUBSCRIBED_CODES
    if _RESULTS is None or not _SUBSCRIBED_CODES:
        return False
    from datetime import datetime as _dt

    stocks = _RESULTS.get("stocks") or {}
    now = _dt.now()
    watch = _in_continuous_quote_watch(now)
    in_open_auction = False
    try:
        in_open_auction = bool(_rio._in_opening_call_auction_window())
    except Exception:
        in_open_auction = now.hour == 9 and 15 <= now.minute < 30
    for code in _SUBSCRIBED_CODES:
        bucket = stocks.get(code) or {}
        if float(bucket.get("last_price") or 0) <= 0:
            return True
        # 9:15–9:30 竞价：update_price_snapshot 故意不写今开，不能因此每秒 full_tick 补种
        if not in_open_auction and float(bucket.get("today_open") or 0) <= 0:
            return True
    # 订阅推送墙钟过期 → full_tick 补种（不看 sticky timetag / 价格是否变动）
    if watch:
        gag = _iso_recv_age_sec((_RESULTS or {}).get("quotes_recv_at"), now)
        if gag is None:
            # 尚无全局墙钟：看单票；都没有则补种一次把字段种上
            any_recv = False
            for code in _SUBSCRIBED_CODES:
                if _iso_recv_age_sec((stocks.get(code) or {}).get("quote_recv_at"), now) is not None:
                    any_recv = True
                    break
            if not any_recv:
                return True
        elif gag >= float(QUOTE_STALE_SEED_SEC):
            return True
    return False


def _maybe_seed_snapshots(force: bool = False) -> None:
    """9:25–9:30 等时段 tick 回调可能为空，用 get_full_tick 补 results.json。"""
    global _LAST_SEED_TS, _SUBSCRIBED_CODES
    import time
    from datetime import datetime

    if not _SUBSCRIBED_CODES:
        return
    now = time.time()
    if not force:
        # 集合竞价窗口更勤快地 seed（连续 tick 稀少）
        interval = float(SEED_INTERVAL_SEC)
        try:
            t = datetime.now().time()
            if t.hour == 9 and 15 <= t.minute < 30:
                interval = float(AUCTION_SEED_INTERVAL_SEC)
        except Exception:
            pass
        if now - _LAST_SEED_TS < interval:
            return
        if not _codes_need_seed():
            return
    # 过期补种时打一行，避免 silently 卡死
    if (not force) and _in_continuous_quote_watch():
        try:
            gag = _iso_recv_age_sec((_RESULTS or {}).get("quotes_recv_at"))
            if gag is not None and gag >= float(QUOTE_STALE_SEED_SEC):
                print(
                    "[交易核心] 行情推送墙钟过期 recv_lag=%.0fs → full_tick 补种"
                    % gag
                )
        except Exception:
            pass
    changed = _seed_snapshots_from_full_tick(_SUBSCRIBED_CODES)
    _LAST_SEED_TS = now
    if changed:
        _flush_results_to_disk()


def _seed_snapshots_from_full_tick(codes: List[str]) -> bool:
    """用全推缓存灌 results.stocks。

    只用 ContextInfo.get_full_tick（与 subscribe_whole_quote 同一路缓存）。
    不走 xtdata.get_full_tick，那条会连 mini 端口并弹出非法 IP。
    """
    global _RESULTS, _CONTEXT, _RUNNER
    if _RESULTS is None or not codes:
        return False

    code_list = [str(c).strip().upper() for c in codes if str(c or "").strip()]
    if not code_list:
        return False

    tick_map = None
    source = ""
    ctx = _CONTEXT
    if ctx is not None and hasattr(ctx, "get_full_tick"):
        try:
            tick_map = ctx.get_full_tick(list(code_list))
            if isinstance(tick_map, dict) and tick_map:
                source = "ContextInfo"
        except Exception as e:
            print("[交易核心] 种子 ContextInfo.get_full_tick 失败: %s" % e)
            tick_map = None

    if not isinstance(tick_map, dict) or not tick_map:
        return False

    changed = False
    seeded = 0
    tick_datas = {}
    for stock_code in code_list:
        row = _light_row(tick_map.get(stock_code))
        if not row:
            # 有的版本 key 大小写不一致
            row = _light_row(tick_map.get(stock_code.lower()) or tick_map.get(stock_code.upper()))
        if not row:
            continue
        lp = extract_tick_price(row)
        if lp <= 0:
            continue
        tick_datas[stock_code] = row
        # 只用官方 timetag；缺则空串，便于暴露行情时间问题（不用 time/墙钟兜底）
        raw_tt = None
        if ShadowTickRunner is not None:
            raw_tt = ShadowTickRunner._tick_row_timetag(row)
        else:
            raw_tt = row.get("timetag")
        tick_time = (
            ShadowTickRunner._format_tick_time(raw_tt)
            if ShadowTickRunner is not None
            else ""
        )
        if update_price_snapshot(_RESULTS, stock_code, lp, tick_time, tick_row=row):
            changed = True
            seeded += 1
    if seeded:
        global _LAST_SEED_LOG_TS, _LAST_SEED_LOG_KEY
        log_key = "%d/%d|%s" % (seeded, len(code_list), source or "?")
        now_ts = time.time()
        in_open_auction = False
        try:
            in_open_auction = bool(_rio._in_opening_call_auction_window())
        except Exception:
            pass
        quiet_auction = in_open_auction and log_key == _LAST_SEED_LOG_KEY
        if (not quiet_auction) or (now_ts - float(_LAST_SEED_LOG_TS or 0) >= 120.0):
            print(
                "[交易核心] 已种子 %d/%d codes 来自 full_tick via %s"
                % (seeded, len(code_list), source or "?")
            )
            _LAST_SEED_LOG_TS = now_ts
            _LAST_SEED_LOG_KEY = log_key
    # 补种只写价时，若 tick 回调停掉就不会触发规则。把 full_tick 也送进 runner。
    # 启动保护/历史回放期间只写价，不判触发。
    if tick_datas and _RUNNER is not None and not _tasks_held() and not _stale_session_eval_blocked():
        try:
            events = _RUNNER.on_quote_dict(tick_datas)
        except Exception as e:
            print("[交易核心] seed 触发错误: %s" % e)
            events = []
        if events:
            _apply_runner_events(events, tick_datas, quote_gate=True)
            changed = True
    return changed


def _apply_runner_events(events, datas, quote_gate: bool = False) -> bool:
    """打印、passorder/跳过、写 results.orders 与 done_task_ids。"""
    global _RUNNER, _RESULTS
    if not events or _RESULTS is None:
        return False
    for ev in events:
        code = str(ev.get("stock_code") or "")
        print(
            "[交易核心] %s %s %s trig=%s %s"
            % (
                code,
                ev.get("type"),
                ev.get("tick_time"),
                ev.get("trigger_price"),
                ev.get("msg"),
            )
        )
        if ev.get("detail"):
            print("[交易核心] 详情: %s" % ev.get("detail"))
    try:
        _handle_order_events(_CONTEXT, events, datas or {}, quote_gate=bool(quote_gate))
    except Exception as e:
        print("[交易核心] 委托处理错误: %s: %s" % (type(e).__name__, e))
    try:
        if _RUNNER is not None:
            done_ids = _RUNNER.dump_done_task_ids()
            prev_done = (_RESULTS or {}).get("done_task_ids")
            if done_ids != prev_done:
                _RESULTS["done_task_ids"] = done_ids
            if hasattr(_RUNNER, "dump_early_states"):
                early_dumped = _RUNNER.dump_early_states()
                prev_early = (_RESULTS or {}).get("early_states")
                if early_dumped != prev_early:
                    _RESULTS["early_states"] = early_dumped
    except Exception:
        pass
    for ev in events:
        append_stock_event(
            _RESULTS,
            str(ev.get("stock_code") or ""),
            ev,
            last_tick_time=str(ev.get("tick_time") or ""),
        )
    return True


def _on_tick(datas):
    _on_tick_body(datas)


def _on_tick_body(datas):
    global _RUNNER, _RESULTS, _TICK_COUNT
    global _RUNNER, _RESULTS, _TICK_COUNT
    if _RUNNER is None or _RESULTS is None:
        return
    if not isinstance(datas, dict):
        return

    price_changed = False
    last_tick_time = ""
    for stock_code, stock_data in datas.items():
        code = str(stock_code or "").strip().upper()
        if not code:
            continue
        row = _light_row(stock_data)
        if not row:
            continue
        lp = extract_tick_price(row)
        if lp <= 0:
            continue
        raw_tt = None
        if ShadowTickRunner is not None:
            raw_tt = ShadowTickRunner._tick_row_timetag(row)
        else:
            raw_tt = row.get("timetag")
        tick_time = (
            ShadowTickRunner._format_tick_time(raw_tt)
            if ShadowTickRunner is not None
            else ""
        )
        if tick_time:
            last_tick_time = tick_time
        if _is_canary_only(code):
            continue
        if update_price_snapshot(_RESULTS, code, lp, tick_time, tick_row=row):
            price_changed = True
        if tick_time:
            _release_quote_fresh_gate_code(code, tick_time)

    if _tasks_held():
        if price_changed:
            _flush_results_to_disk(force=False)
        return

    # 今日会话未载入时只刷新现价，不判触发：命中会被记成 done 但报单被拦，
    # 任务当天就废了（09:15~09:25 集合竞价的虚价最容易踩这个坑）。
    if _stale_session_eval_blocked():
        if price_changed:
            _flush_results_to_disk(force=False)
        return

    try:
        events = _RUNNER.on_quote_dict(datas)
    except Exception as e:
        print(f"[交易核心] on_tick 错误: {e}")
        return

    _TICK_COUNT += 1
    if _TICK_COUNT == 1:
        print("[交易核心] 收到首个 tick")

    for ev in events:
        code = str(ev.get("stock_code") or "")
        print(
            f"[交易核心] {code} {ev.get('type')} {ev.get('tick_time')} "
            f"trig={ev.get('trigger_price')} {ev.get('msg')}"
        )
        if ev.get("detail"):
            print(f"[交易核心] 详情: {ev.get('detail')}")
        price_changed = True

    order_changed = False
    try:
        # 全推回调不在 handlebar 里，实盘必须显式 2（不能靠 _IN_HANDLEBAR 推断，
        # 否则 handlebar 正在跑时会误降成 1 被丢单）。回放期间已在 _tasks_held/
        # _handle_order_events 里提前拦掉，走不到这里。
        order_changed = _handle_order_events(_CONTEXT, events, datas, quick_trade=2)
    except Exception as e:
        print("[交易核心] 委托处理错误: %s: %s" % (type(e).__name__, e))

    elastic_changed = False
    try:
        dumped = _RUNNER.dump_elastic_states()
        prev = (_RESULTS or {}).get("elastic_states")
        if dumped != prev:
            _RESULTS["elastic_states"] = dumped
            elastic_changed = True
        if hasattr(_RUNNER, "dump_cage_states"):
            cage_dumped = _RUNNER.dump_cage_states()
            prev_cage = (_RESULTS or {}).get("cage_states")
            if cage_dumped != prev_cage:
                _RESULTS["cage_states"] = cage_dumped
                elastic_changed = True
        if hasattr(_RUNNER, "dump_early_states"):
            early_dumped = _RUNNER.dump_early_states()
            prev_early = (_RESULTS or {}).get("early_states")
            if early_dumped != prev_early:
                _RESULTS["early_states"] = early_dumped
                elastic_changed = True
        done_ids = _RUNNER.dump_done_task_ids()
        prev_done = (_RESULTS or {}).get("done_task_ids")
        if done_ids != prev_done:
            _RESULTS["done_task_ids"] = done_ids
            elastic_changed = True
    except Exception:
        pass

    for ev in events:
        code = str(ev.get("stock_code") or "")
        append_stock_event(
            _RESULTS,
            code,
            ev,
            last_tick_time=str(ev.get("tick_time") or ""),
        )

    if price_changed or order_changed or elastic_changed:
        _flush_results_to_disk(force=bool(order_changed or elastic_changed))
    _publish_result_log(events, last_tick_time)


def _is_canary_only(code):
    """探针没有自己的任务时，只用来维持行情回调，不写现价。"""
    c = str(code or "").strip().upper()
    canary = str(QUOTE_CANARY_CODE or "").strip().upper()
    if not c or c != canary:
        return False
    tasks = {}
    try:
        if _RUNNER is not None:
            tasks = _RUNNER._tasks_by_code or {}
    except Exception:
        tasks = {}
    prefix = c.split(".")[0]
    for key in tasks:
        ks = str(key or "").strip().upper()
        if ks == c or ks.split(".")[0] == prefix:
            return False
    return True


def _load_result_log_mod():
    return _load_py_module("ant_result_log", "ant_result_log.py")


def _afternoon_open_heartbeat_due(tick_time):
    """13:00:05 之后，第一笔下午行情时间强制打一拍，躲开 60 秒节流。"""
    from datetime import datetime
    from datetime import time as dt_time

    now = datetime.now()
    wall = now.time()
    if wall < dt_time(13, 0, 5) or wall > dt_time(15, 0):
        return False
    day = now.strftime("%Y%m%d")
    if _AFTERNOON_OPEN_HB_DAY == day:
        return False
    text = str(tick_time or "").strip()
    if " " in text:
        text = text.split()[-1]
    parts = text.split(":")
    if len(parts) < 2:
        return False
    try:
        sec = int(float(parts[2])) if len(parts) > 2 else 0
        clock = dt_time(int(parts[0]), int(parts[1]), sec)
    except (TypeError, ValueError):
        return False
    if clock < dt_time(13, 0) or clock > dt_time(15, 0):
        return False
    return True


def _publish_result_log(events=None, tick_time="", force_hb=False):
    """变化打进 FormulaOutput。不写 results.json。"""
    global _AFTERNOON_OPEN_HB_DAY
    open_hb = (not force_hb) and _afternoon_open_heartbeat_due(tick_time)
    if open_hb:
        force_hb = True
    rl = _load_result_log_mod()
    if rl is None:
        return
    n = 0
    try:
        if _RUNNER is not None:
            n = len(_RUNNER.stock_codes() or [])
    except Exception:
        n = 0
    try:
        rl.heartbeat(
            n,
            tick_time,
            force=bool(force_hb),
            subscribe_count=len(_SUBSCRIBED_CODES or []),
        )
        if open_hb:
            from datetime import datetime

            _AFTERNOON_OPEN_HB_DAY = datetime.now().strftime("%Y%m%d")
    except Exception:
        pass
    for ev in events or []:
        try:
            rl.emit_event(ev)
        except Exception:
            pass
    global _LOGGED_ORDER_N
    try:
        orders = list((_RESULTS or {}).get("orders") or [])
        if len(orders) < _LOGGED_ORDER_N:
            _LOGGED_ORDER_N = 0
        for rec in orders[_LOGGED_ORDER_N:]:
            rl.emit_order(rec)
        _LOGGED_ORDER_N = len(orders)
    except Exception:
        pass
    if _RUNNER is None:
        return
    try:
        elastic = _RUNNER.dump_elastic_states()
        cage = _RUNNER.dump_cage_states() if hasattr(_RUNNER, "dump_cage_states") else {}
        early = _RUNNER.dump_early_states() if hasattr(_RUNNER, "dump_early_states") else {}
        done = _RUNNER.dump_done_task_ids()
        rl.publish_runner_state(elastic, cage, early, done)
    except Exception:
        pass


def _flush_results_to_disk(force: bool = False):
    """结果只留在内存。外部交易程序读策略日志再写 results.json。"""
    return
