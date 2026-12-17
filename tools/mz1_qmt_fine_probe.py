#coding:utf-8
"""MZ1 + QMT-daily hot-reload probe (watch userdata current.py files).

Primary jobs (ONE probe instance -- do not run two):
  1) userdata/mz1_qmt_fine_watch/current.py  -> MZ1 fine backtest (ANT_MZ1_BT|)
  2) userdata/qmt_daily_watch/current.py     -> full-A daily bars (ANT_DAILY|)

Pattern: importlib + mtime. Heartbeat stays on a background thread.
ContextInfo.download_history_data / get_market_data_ex only return on the
model-trading main thread. init only queues. A ContextInfo.run_time timer
(same API as 蚂蚁量化规则, "1nSecond") drives one short slice of
iter_backtest() per callback, then returns. Slice pace adapts to real load:
trading session is locked to a conservative budget (live 蚂蚁量化规则 shares
the thread); off-hours it speeds up while the run_time callback fires on time,
and backs off immediately when the callback is delayed (daily-cache writes,
refresh jobs, other timers). No hardcoded task timetable.
The strategy period stays 日线; handlebar is only an extra nudge.
The background thread must not call ContextInfo.

Deploy: overwrite QMT python/探针.py then restart the 「探针」 model strategy.
A running process keeps the old module until that restart.

Tick-depth one-shot probe is NOT run here.
"""
from __future__ import print_function

import importlib.util
import json
import os
import sys
import time
import traceback
import threading

PROBE_VERSION = "mz1_daily_watch_2.2"

# --- 切片节奏：负载自适应（不按时间表猜）---
# 交易时段：与实盘「蚂蚁量化规则」共用同一主线程，固定保守值，勿放宽。
SLICE_BUDGET_SEC = 0.30
SLICE_GAP_SEC = 0.50
# 非交易时段：按主线程实际压力调节。判据是 run_time 回调间隔 dt
# （timer 是 1nSecond，主线程空时 dt ≈ 1.0s）：
#   dt 准点 → 没人在抢线程 → 逐级加速，多吃一点主线程时间
#   dt 被拖长 → 日线落盘 / 缓存刷新 / 其它定时任务占着 → 立刻减档让路
# 这样盘后既不空等，也不跟落盘抢窗口，无需枚举"今天有哪些任务"。
PACE_BUDGET_MIN = 0.30
PACE_BUDGET_MAX = 1.20
PACE_GAP_MIN = 0.05
PACE_GAP_MAX = 0.50
PACE_UP_STEP = 0.10          # 升档：预算 +0.10s
PACE_UP_GAP_STEP = 0.04      # 升档：让出 -0.04s
PACE_DN_STEP = 0.25          # 降档比升档快（0.25s），抢线程时迅速退让
PACE_DN_GAP_STEP = 0.10
PACE_UP_STREAK = 4           # 连续 4 次准点才升一档，避免抖动
DT_IDLE_SEC = 1.15           # dt ≤ 1.15s：回调准点，主线程空
DT_BUSY_SEC = 1.80           # dt ≥ 1.80s：主线程被别的任务占用
# 交易时段判定（本地时间，含集合竞价与收盘尾撮合）：工作日 09:15-15:05。
TRADING_SESSION_START_MIN = 9 * 60 + 15
TRADING_SESSION_END_MIN = 15 * 60 + 5

# 交易日历：只用来区分「工作日的正常交易日」和「工作日但休市（法定节假日）」。
# 盘后自适应已经能感知主线程压力，这里只解决一件事：
# 休市日主线程上没有实盘报单，不该白白锁在保守档 09:15-15:05。
# 读不到 / 日历没覆盖今天 → 一律按交易日处理（保守锁），宁可慢不抢实盘。
TRADING_CAL_PATHS = [
    r"D:\蚂蚁量化系统\data\trade_calendar.json",
    r"D:\国金证券QMT交易端2\userdata\trade_calendar.json",
]

# 运行时节奏状态（盘后自适应用）
_pace_budget = PACE_BUDGET_MIN
_pace_gap = PACE_GAP_MAX
_pace_idle_streak = 0
_last_cb_ts = 0.0
# 交易日历缓存（按自然日缓存，一天只读一次文件）
_cal_cache_day = None
_cal_state = None  # True / False / None(=未知，按交易日处理)
_cal_warned_day = None


def _load_calendar_dates():
    """读出交易日历里的日期集合；任何一路可用即可，全失败返回 None。"""
    for path in TRADING_CAL_PATHS:
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f) or {}
            raw = payload.get("dates") if isinstance(payload, dict) else None
            if not raw:
                continue
            days = set()
            for item in raw:
                s = str(item or "").strip()[:10]
                if len(s) == 10 and s[4] == "-" and s[7] == "-":
                    days.add(s)
            if days:
                return days
        except Exception:
            continue
    return None


def _is_trading_day(lt=None):
    """True=交易日, False=休市, None=日历不可用/未覆盖今天（按交易日处理）。"""
    global _cal_cache_day, _cal_state
    try:
        lt = lt or time.localtime()
        today = time.strftime("%Y-%m-%d", lt)
    except Exception:
        return None
    if _cal_cache_day == today:
        return _cal_state
    days = _load_calendar_dates()
    _cal_cache_day = today
    if not days:
        _cal_state = None
    elif today < min(days) or today > max(days):
        # 日历过期（只到某年某月）：不敢断言，按交易日处理
        _cal_state = None
    else:
        _cal_state = today in days
    return _cal_state


def _in_trading_session(lt=None):
    """是否「真正的交易时段」：交易日 09:15-15:05。

    周末直接 False；工作日但休市（法定节假日）也 False —— 那时主线程没有
    实盘报单，交给负载自适应更划算。日历不可用则按交易日锁保守档。
    """
    try:
        lt = lt or time.localtime()
        if int(lt.tm_wday) >= 5:
            return False
        hm = int(lt.tm_hour) * 60 + int(lt.tm_min)
        if not (TRADING_SESSION_START_MIN <= hm <= TRADING_SESSION_END_MIN):
            return False
        return _is_trading_day(lt) is not False
    except Exception:
        # 判定出错就退回保守（占用交易时段），只在变慢的方向上出错
        return True


def _observe_callback(dt):
    """用 run_time 回调间隔感知主线程负载，动态调整切片预算。

    只在非交易时段生效；交易时段始终用固定保守值保护实盘。
    加速慢、减速快的非对称设计：宁可少提速，也不跟落盘/定时任务抢。
    """
    global _pace_budget, _pace_gap, _pace_idle_streak
    if dt <= 0:
        _pace_idle_streak = 0
        return
    if dt > 30:
        # 刚从一个长阻塞（下载/落盘/整点任务）里回来：先让路，从最低档重新爬
        _pace_idle_streak = 0
        if (_pace_budget, _pace_gap) != (PACE_BUDGET_MIN, PACE_GAP_MAX):
            _pace_budget, _pace_gap = PACE_BUDGET_MIN, PACE_GAP_MAX
            _plog("probe", "pace reset budget_ms=%d gap_ms=%d dt_ms=%d"
                  % (int(PACE_BUDGET_MIN * 1000), int(PACE_GAP_MAX * 1000), int(dt * 1000)))
        return
    if _in_trading_session():
        _pace_idle_streak = 0
        if (_pace_budget, _pace_gap) != (SLICE_BUDGET_SEC, SLICE_GAP_SEC):
            _pace_budget, _pace_gap = SLICE_BUDGET_SEC, SLICE_GAP_SEC
            _plog("probe", "pace -> session lock budget_ms=%d gap_ms=%d"
                  % (int(SLICE_BUDGET_SEC * 1000), int(SLICE_GAP_SEC * 1000)))
        return
    # 自己吃得多时，回调本身也会被推晚，阈值跟着放松，避免自激降档
    busy_thr = max(DT_BUSY_SEC, _pace_budget + 0.90)
    if dt >= busy_thr:
        _pace_idle_streak = 0
        b = round(max(PACE_BUDGET_MIN, _pace_budget - PACE_DN_STEP), 2)
        g = round(min(PACE_GAP_MAX, _pace_gap + PACE_DN_GAP_STEP), 2)
        if (b, g) != (_pace_budget, _pace_gap):
            _pace_budget, _pace_gap = b, g
            _plog("probe", "pace down budget_ms=%d gap_ms=%d dt_ms=%d"
                  % (int(b * 1000), int(g * 1000), int(dt * 1000)))
        return
    if dt <= DT_IDLE_SEC:
        _pace_idle_streak += 1
        if _pace_idle_streak >= PACE_UP_STREAK:
            _pace_idle_streak = 0
            b = round(min(PACE_BUDGET_MAX, _pace_budget + PACE_UP_STEP), 2)
            g = round(max(PACE_GAP_MIN, _pace_gap - PACE_UP_GAP_STEP), 2)
            if (b, g) != (_pace_budget, _pace_gap):
                _pace_budget, _pace_gap = b, g
                _plog("probe", "pace up budget_ms=%d gap_ms=%d dt_ms=%d"
                      % (int(b * 1000), int(g * 1000), int(dt * 1000)))


def _slice_params():
    """返回本轮切片 (budget_s, gap_s)。交易时段固定，盘后按实测负载。"""
    if _in_trading_session():
        return SLICE_BUDGET_SEC, SLICE_GAP_SEC
    return _pace_budget, _pace_gap


# Proven on this install: 蚂蚁量化规则 calls run_time(..., "1nSecond", ...)
# and the callback keeps firing while the model period stays 日线 (86400).
SLICE_TIMER_NAME = "probe_slice_timer"
SLICE_TIMER_PERIOD = "1nSecond"
SLICE_TIMER_START = "2024-01-01 09:00:00"

# Fixed watch paths under Guojin QMT userdata (project dir is Forbidden FileIO).
WATCH_SPECS = [
    {
        "name": "mz1",
        "watch_dir": r"D:\国金证券QMT交易端2\userdata\mz1_qmt_fine_watch",
        "mod_prefix": "mz1_watch_",
        "log_tag": "mz1-probe",
        "error_prefix": "ANT_MZ1_BT|ERROR|",
        "clear_prefixes": ("mz1_watch_strategy", "mz1_watch_"),
    },
    {
        "name": "daily",
        "watch_dir": r"D:\国金证券QMT交易端2\userdata\qmt_daily_watch",
        "mod_prefix": "qmt_daily_watch_",
        "log_tag": "daily-probe",
        "error_prefix": "ANT_DAILY|ERROR|",
        "clear_prefixes": ("qmt_daily_watch_",),
    },
]


POLL_INTERVAL_SEC = 1.0
STABLE_NEED = 2

_last_check_ts = 0.0
_bg_stop = False
_bg_thread = None
_ctx = None
_run_lock = threading.Lock()
_active = None  # {"spec", "mtime", "gen", "steps"}
_next_slice_ts = 0.0
_strategy_ident = None
_slice_busy = False
_offthread_logged = False

# per-watch state
_states = {}


def _state(name):
    st = _states.get(name)
    if st is None:
        st = {
            "last_mtime": 0,
            "stable_mtime": 0,
            "stable_hits": 0,
            "loaded_mtime": 0,
            "pending_mtime": 0,
            "mod": None,
        }
        _states[name] = st
    return st


def _plog(tag, msg):
    line = "[%s] %s" % (tag, msg)
    try:
        print(line, flush=True)
    except TypeError:
        try:
            print(line)
        except Exception:
            pass
    except Exception:
        try:
            print(line)
        except Exception:
            pass


def _emit_error(spec, msg):
    try:
        print("%s%s" % (spec["error_prefix"], msg))
    except Exception:
        pass
    _plog(spec["log_tag"], "error %s" % msg)


def _ensure_watch_dir(spec):
    d = spec["watch_dir"]
    try:
        if not os.path.isdir(d):
            os.makedirs(d)
            _plog(spec["log_tag"], "created watch dir %s" % d)
        return True
    except Exception as e:
        _plog(spec["log_tag"], "watch dir not writable: %s (%s)" % (d, e))
        return False


def _watch_file(spec):
    return os.path.join(spec["watch_dir"], "current.py")


def _file_mtime_size(path):
    try:
        st = os.stat(path)
        return int(st.st_mtime), int(st.st_size)
    except OSError:
        return 0, 0


def _load_watch_module(spec, path, mtime):
    st = _state(spec["name"])
    for key in list(sys.modules.keys()):
        for pref in spec.get("clear_prefixes") or ():
            if key == pref.rstrip("_") or str(key).startswith(pref):
                sys.modules.pop(key, None)
                break
    mod_name = "%s%d" % (spec["mod_prefix"], int(mtime))
    spec_obj = importlib.util.spec_from_file_location(mod_name, path)
    if spec_obj is None or spec_obj.loader is None:
        raise RuntimeError("spec_from_file_location failed: %s" % path)
    mod = importlib.util.module_from_spec(spec_obj)
    sys.modules[mod_name] = mod
    spec_obj.loader.exec_module(mod)
    mod._WATCH_MTIME = int(mtime)
    st["mod"] = mod
    return mod


def _open_iter(ContextInfo, spec, mtime):
    """Load current.py and return its iter_backtest generator. Main thread only."""
    path = _watch_file(spec)
    mod = _load_watch_module(spec, path, mtime)
    fn = getattr(mod, "iter_backtest", None)
    if not callable(fn):
        raise RuntimeError("current.py has no iter_backtest(); refusing monolithic run_backtest")
    gen = fn(ContextInfo)
    if gen is None or not hasattr(gen, "__next__"):
        raise RuntimeError("iter_backtest() did not return a generator")
    return gen


def _close_active(mark_loaded):
    global _active
    job = _active
    _active = None
    if not job:
        return
    spec = job["spec"]
    st = _state(spec["name"])
    if mark_loaded:
        st["loaded_mtime"] = int(job["mtime"])
        _plog(spec["log_tag"], "reloaded mtime=%d ran steps=%d" % (int(job["mtime"]), int(job["steps"])))
    else:
        st["loaded_mtime"] = int(job["mtime"])
        _plog(spec["log_tag"], "stopped mtime=%d steps=%d" % (int(job["mtime"]), int(job["steps"])))


def _pick_pending_spec():
    for spec in WATCH_SPECS:
        st = _state(spec["name"])
        mtime, size = _file_mtime_size(_watch_file(spec))
        if mtime <= 0 or size <= 0:
            continue
        if int(mtime) == int(st.get("loaded_mtime") or 0):
            continue
        if int(st.get("stable_hits") or 0) < int(STABLE_NEED):
            continue
        return spec, int(mtime)
    return None, 0


def _drive_slice(ContextInfo):
    """Advance the active generator for at most one slice, then return."""
    global _active, _next_slice_ts
    now = time.time()
    if now < float(_next_slice_ts or 0):
        return
    budget, gap = _slice_params()
    if _active is None:
        spec, mtime = _pick_pending_spec()
        if spec is None:
            return
        try:
            gen = _open_iter(ContextInfo, spec, mtime)
        except Exception:
            tb = traceback.format_exc()
            _emit_error(spec, tb[-1500:].replace("\n", " | "))
            _state(spec["name"])["loaded_mtime"] = int(mtime)
            _next_slice_ts = time.time() + float(gap)
            return
        _active = {"spec": spec, "mtime": int(mtime), "gen": gen, "steps": 0}
        _plog(spec["log_tag"], "slice-run start mtime=%d budget_ms=%d gap_ms=%d" % (
            int(mtime), int(budget * 1000), int(gap * 1000),
        ))
    job = _active
    gen = job["gen"]
    spec = job["spec"]
    t0 = time.time()
    steps = 0
    finished = False
    failed = False
    try:
        while (time.time() - t0) < float(budget):
            try:
                next(gen)
            except StopIteration:
                finished = True
                break
            steps += 1
    except Exception:
        failed = True
        tb = traceback.format_exc()
        _emit_error(spec, tb[-1500:].replace("\n", " | "))
        _plog(spec["log_tag"], "slice error:\n%s" % tb[-2000:])
    elapsed_ms = int((time.time() - t0) * 1000)
    job["steps"] = int(job["steps"]) + steps
    if finished or failed:
        _close_active(True)
    else:
        _plog(
            "probe",
            "yielded %s slice_ms=%d steps=%d gap_ms=%d total_steps=%d"
            % (spec["name"], elapsed_ms, steps, int(gap * 1000), int(job["steps"])),
        )
    _next_slice_ts = time.time() + float(gap)


def _poll_one(ContextInfo, spec):
    st = _state(spec["name"])
    path = _watch_file(spec)
    mtime, size = _file_mtime_size(path)
    if mtime <= 0:
        return
    if mtime == st["loaded_mtime"]:
        st["stable_mtime"] = mtime
        st["stable_hits"] = 0
        return
    if mtime == st["stable_mtime"] and size > 0:
        st["stable_hits"] += 1
    else:
        st["stable_mtime"] = mtime
        st["stable_hits"] = 1
        _plog(
            spec["log_tag"],
            "mtime bump seen mtime=%d size=%d loaded=%d"
            % (int(mtime), int(size), int(st["loaded_mtime"]))
        )
    st["last_mtime"] = mtime
    if st["stable_hits"] < int(STABLE_NEED):
        return
    st["pending_mtime"] = mtime


def _poll(ContextInfo):
    """Main thread only. Do not call this from the heartbeat thread."""
    global _last_check_ts
    now = time.time()
    if (now - _last_check_ts) < float(POLL_INTERVAL_SEC):
        return
    _last_check_ts = now
    for spec in WATCH_SPECS:
        try:
            _poll_one(ContextInfo, spec)
        except Exception:
            try:
                _plog(spec["log_tag"], "poll error: %s" % traceback.format_exc()[-400:])
            except Exception:
                pass


def _emit_alive():
    try:
        parts = []
        for spec in WATCH_SPECS:
            st = _state(spec["name"])
            mtime, size = _file_mtime_size(_watch_file(spec))
            parts.append(
                "%s mtime=%d size=%d loaded=%d"
                % (spec["name"], int(mtime), int(size), int(st["loaded_mtime"]))
            )
        busy = "busy" if _active is not None else "idle"
        _plog(
            "probe",
            "alive watching %s | lock=%s queue=0 timer-sliced"
            % (" | ".join(parts), busy),
        )
    except Exception:
        try:
            _plog("probe", "alive")
        except Exception:
            pass


def _bg_poll_loop():
    """Heartbeat only. Never calls ContextInfo or _poll."""
    global _bg_stop
    alive_every = 30.0
    last_alive = 0.0
    _plog("probe", "bg heartbeat enter (no ContextInfo)")
    while not _bg_stop:
        try:
            time.sleep(float(POLL_INTERVAL_SEC))
        except Exception:
            break
        if _bg_stop:
            break
        now = time.time()
        if (now - last_alive) >= alive_every:
            last_alive = now
            _emit_alive()
    try:
        _plog("probe", "bg heartbeat exit")
    except Exception:
        pass


def _start_threads():
    global _bg_thread, _bg_stop
    _bg_stop = False
    try:
        if _bg_thread is not None and getattr(_bg_thread, "is_alive", lambda: False)():
            _plog("probe", "bg heartbeat already alive")
        else:
            _bg_thread = threading.Thread(
                target=_bg_poll_loop, name="probe-bg", args=()
            )
            try:
                _bg_thread.daemon = True
            except Exception:
                pass
            _bg_thread.start()
            _plog("probe", "bg heartbeat started")
    except Exception as e:
        _plog("probe", "bg heartbeat failed: %s" % e)


def _seed_existing():
    """Remember files but do not mark them loaded.

    loaded_mtime stays 0 so the run_time callback slices whatever current.py
    is already on disk. init itself does not run the job.
    """
    for spec in WATCH_SPECS:
        st = _state(spec["name"])
        mtime, size = _file_mtime_size(_watch_file(spec))
        if mtime > 0 and size > 0:
            st["last_mtime"] = mtime
            st["stable_mtime"] = mtime
            st["stable_hits"] = int(STABLE_NEED)
            st["pending_mtime"] = mtime
            st["loaded_mtime"] = 0
            _plog(
                spec["log_tag"],
                "existing current.py queued for timer slices mtime=%d size=%d"
                % (mtime, size),
            )
        else:
            _plog(spec["log_tag"], "waiting for current.py")


def _on_strategy_thread():
    ident = _strategy_ident
    if ident is None:
        return False
    try:
        return threading.current_thread().ident == ident
    except Exception:
        return False


def _note_offthread():
    global _offthread_logged
    if _offthread_logged:
        return
    _offthread_logged = True
    _plog("probe", "timer not on strategy thread; skip download")


def _on_strategy_tick(ContextInfo, where):
    """One poll plus at most one slice. Caller must be the strategy thread."""
    global _ctx, _slice_busy, _last_cb_ts
    if ContextInfo is None:
        ContextInfo = _ctx
    if not _on_strategy_thread():
        _note_offthread()
        return
    # 回调间隔本身就是主线程压力的免费探针（timer 正常应 1 秒一次）：
    # 别处有日线落盘/缓存刷新占线程时，回调会被拖晚，据此自动减档让路。
    try:
        _now = time.time()
        _dt = (_now - _last_cb_ts) if _last_cb_ts > 0 else 0.0
        _last_cb_ts = _now
        if _dt > 0:
            _observe_callback(_dt)
    except Exception:
        pass
    if _slice_busy:
        return
    _ctx = ContextInfo
    _slice_busy = True
    try:
        _poll(ContextInfo)
        _drive_slice(ContextInfo)
    except KeyboardInterrupt:
        return
    except Exception:
        try:
            _plog("probe", "%s error: %s" % (where, traceback.format_exc()[-500:]))
        except Exception:
            pass
    finally:
        _slice_busy = False


def probe_slice_timer(ContextInfo):
    """run_time callback. QMT invokes this on the strategy thread."""
    _on_strategy_tick(ContextInfo, "timer")


def _arm_slice_timer(ContextInfo):
    try:
        ContextInfo.run_time(
            SLICE_TIMER_NAME,
            SLICE_TIMER_PERIOD,
            SLICE_TIMER_START,
            "SH",
        )
        _plog(
            "probe",
            "run_time armed name=%s interval=%s" % (SLICE_TIMER_NAME, SLICE_TIMER_PERIOD),
        )
    except Exception as e:
        _plog("probe", "run_time failed: %s" % e)


def init(ContextInfo):
    global _last_check_ts, _ctx, _bg_stop, _strategy_ident, _slice_busy, _offthread_logged
    global _active, _next_slice_ts, _last_cb_ts
    global _pace_budget, _pace_gap, _pace_idle_streak
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    _last_check_ts = 0.0
    _active = None
    _next_slice_ts = 0.0
    _last_cb_ts = 0.0
    _pace_budget = PACE_BUDGET_MIN
    _pace_gap = PACE_GAP_MAX
    _pace_idle_streak = 0
    _states.clear()
    _slice_busy = False
    _offthread_logged = False
    try:
        _strategy_ident = threading.current_thread().ident
    except Exception:
        _strategy_ident = None
    _plog(
        "probe",
        "version=%s timer-main interval=%s "
        "session lock budget_ms=%d gap_ms=%d | offhours adaptive "
        "budget_ms=%d..%d gap_ms=%d..%d (dt_idle<=%dms dt_busy>=%dms)"
        % (
            PROBE_VERSION,
            SLICE_TIMER_PERIOD,
            int(SLICE_BUDGET_SEC * 1000),
            int(SLICE_GAP_SEC * 1000),
            int(PACE_BUDGET_MIN * 1000),
            int(PACE_BUDGET_MAX * 1000),
            int(PACE_GAP_MIN * 1000),
            int(PACE_GAP_MAX * 1000),
            int(DT_IDLE_SEC * 1000),
            int(DT_BUSY_SEC * 1000),
        ),
    )
    for spec in WATCH_SPECS:
        _ensure_watch_dir(spec)
        _plog(spec["log_tag"], "watching %s" % _watch_file(spec))

    td = _is_trading_day()
    _plog(
        "probe",
        "trade_day today=%s state=%s cal_cache_day=%s (unknown=按交易日锁保守档)"
        % (
            time.strftime("%Y-%m-%d", time.localtime()),
            {True: "yes", False: "no"}.get(td, "unknown"),
            _cal_cache_day,
        ),
    )

    try:
        if hasattr(ContextInfo, "set_universe"):
            ContextInfo.set_universe(["000001.SZ"])
    except Exception:
        pass

    _ctx = ContextInfo
    _seed_existing()
    _start_threads()
    _arm_slice_timer(ContextInfo)
    _plog("probe", "init returned; slices run from run_time")


def handlebar(ContextInfo):
    """Optional nudge. Daily bars rarely call this; the timer does the work."""
    global _strategy_ident
    if _strategy_ident is None:
        try:
            _strategy_ident = threading.current_thread().ident
        except Exception:
            pass
    _on_strategy_tick(ContextInfo, "handlebar")
