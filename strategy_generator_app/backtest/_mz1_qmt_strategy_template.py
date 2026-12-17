#coding:utf-8
"""马总逻辑1 细回测 · QMT 模型交易动态策略（由蚂蚁量化系统生成）

推荐：主程序「探针」热加载本文件（写到 userdata/mz1_qmt_fine_watch/current.py）。
亦可：模型交易 → 新建策略 → Python → 粘贴本文件 → 保存 → 启动（一次性）。
结果：print 到 userdata/log/XtClient_FormulaOutput_YYYYMMDD.log，前缀见 CFG.result_prefix
勿写 D:\\蚂蚁量化系统（Forbidden FileIO）；落盘仅尝试 QMT userdata。
Python 需 3.6 兼容；tick/日线只用大 QMT 内置 download_history_data + ContextInfo.get_market_data_ex(subscribe=False)；禁止 MiniQMT xtdata（58610）。
"""
from __future__ import print_function

import json
import os
import time
import traceback
from datetime import date, datetime, timedelta

# ===== embedded config =====
CFG = json.loads(r"""___CFG_JSON___""")
PREFIX = CFG.get("result_prefix") or "ANT_MZ1_BT|"
# ===========================

# 高价腿闸门默认值（与实盘 strategy_mz1_highleg_only 的 HIGH_LEG_GATE_RATIO 同口径）：
#   高价腿触发价 / 选股日收盘价 < 该值 → 本票整票不买，且本选股周期内永久放弃
#   （后续交易日比值回升也不再挂）；0 = 不判断。
#   CFG.high_leg_gate_ratio 显式给出时以 CFG 为准。
HIGH_LEG_GATE_RATIO_DEFAULT = 0.957

# 开盘砸穿默认值（与实盘 OPEN_GAP_BREAK_PCT 同口径）：
#   触发线 = MA10 / MA20 触发价的高者；开盘价 <= 触发线 × (1 - 该值) → 整票不买，
#   且本选股周期内永久放弃。0.04 = 4%，0 = 不判断。
#   CFG.open_gap_break_pct 显式给出时以 CFG 为准。
OPEN_GAP_BREAK_PCT_DEFAULT = 0.04


def _ensure_unicodedata():
    try:
        import unicodedata  # noqa: F401
        return "ok"
    except Exception:
        pass
    import sys
    import types
    m = types.ModuleType("unicodedata")

    def normalize(form, unistr):
        return unistr

    def category(c):
        return "Lo"

    m.normalize = normalize
    m.category = category
    m.unidata_version = "9.0.0"
    m.ucd_3_2_0 = m
    sys.modules["unicodedata"] = m
    return "stub"


_UNICODEDATA_STATUS = _ensure_unicodedata()


def _log(msg):
    line = "%sLOG|%s" % (PREFIX, msg)
    try:
        print(line)
    except Exception:
        pass


def _emit(kind, payload):
    try:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        body = str(payload)
    try:
        print("%s%s|%s" % (PREFIX, kind, body))
    except Exception:
        pass


def _parse_d(s):
    try:
        return date(int(s[0:4]), int(s[5:7]), int(s[8:10]))
    except Exception:
        return None


def _code6(full_code):
    s = str(full_code or "").strip()
    if "." in s:
        s = s.split(".", 1)[0]
    if s.isdigit():
        return s.zfill(6)
    return s


def _resolve_fn(name):
    """Resolve QMT builtin APIs only (globals / builtins / __main__).

    Do NOT load MiniQMT xtdata modules (port 58610 / illegal-IP popup).
    Same rule as ant_shadow / ant_tick_cache_io / big-QMT migration notes.
    """
    if name in globals() and callable(globals().get(name)):
        return globals().get(name)
    try:
        import builtins
    except ImportError:
        builtins = None
    if builtins is not None:
        fn = getattr(builtins, name, None)
        if callable(fn):
            return fn
    try:
        import __main__ as main_mod

        fn = getattr(main_mod, name, None)
        if callable(fn):
            return fn
    except Exception:
        pass
    return None


def _call_download(ContextInfo, full_code, period, start_s, end_s):
    """Fill local history via ContextInfo or builtin download_history_data.

    Official: download_history_data(code, period, YYYYMMDD, YYYYMMDD).
    Ban MiniQMT xtdata download path (port 58610).
    """
    fn = None
    if ContextInfo is not None:
        fn = getattr(ContextInfo, "download_history_data", None)
    if not callable(fn):
        fn = _resolve_fn("download_history_data")
    if not callable(fn):
        return "no_download_history_data"
    try:
        fn(full_code, period, start_s, end_s)
        return ""
    except TypeError:
        try:
            fn(full_code, period, start_s, end_s, None)
            return ""
        except Exception as e:
            return str(e)[:200]
    except Exception as e:
        return str(e)[:200]


def _datadir_roots():
    return (
        r"D:\国金证券QMT交易端2\datadir",
        r"D:\国金证券QMT交易端\datadir",
    )


def _market_of(full_code):
    s = str(full_code or "").strip().upper()
    if "." in s:
        suf = s.split(".", 1)[1]
        if suf in ("SH", "SZ", "BJ"):
            return suf
    c6 = _code6(s)
    # 920 是北交所新代码段（9 开头），先判 BJ，避免落进 5/6/9 的 SH 分支
    if c6.startswith(("4", "8", "920")):
        return "BJ"
    if c6.startswith(("5", "6", "9")):
        return "SH"
    return "SZ"


def _daily_ymds_from_dat(full_code):
    """YYYYMMDD from datadir/{SH|SZ|BJ}/86400/{code}.DAT.

    QMT daily file: 8-byte header, then 64-byte bars. Byte 0 of each bar is a
    local Unix timestamp (uint32). None if the file cannot be read.
    """
    try:
        c6 = _code6(full_code)
        if not c6:
            return None
        mkt = _market_of(full_code)
        saw = False
        for root in _datadir_roots():
            path = os.path.join(root, mkt, "86400", c6 + ".DAT")
            if not os.path.isfile(path):
                alt = os.path.join(root, mkt, "86400", c6 + ".dat")
                if os.path.isfile(alt):
                    path = alt
                else:
                    continue
            saw = True
            try:
                import struct
                fh = open(path, "rb")
                try:
                    data = fh.read()
                finally:
                    fh.close()
            except OSError:
                return None
            if len(data) < 72:
                return []
            n = (len(data) - 8) // 64
            out = []
            seen_d = set()
            for i in range(n):
                v = struct.unpack_from("<I", data, 8 + i * 64)[0]
                if v < 631152000 or v > 4102444800:
                    continue
                try:
                    ymd = datetime.fromtimestamp(v).strftime("%Y%m%d")
                except Exception:
                    continue
                if ymd not in seen_d:
                    seen_d.add(ymd)
                    out.append(ymd)
            out.sort()
            return out
        if not saw:
            return None
        return []
    except Exception:
        return None


def _api_daily_ymds(ContextInfo, full_code, start_s, end_s):
    """Daily dates from get_market_data_ex. None means the read failed."""
    try:
        daily, err = _get_market(ContextInfo, full_code, "1d", start_s, end_s)
        if err:
            return None
        ymds = []
        seen = set()
        seq = []
        if hasattr(daily, "index"):
            try:
                seq = list(daily.index)
            except Exception:
                seq = []
        parsed = _as_ymd_list(seq) if seq else []
        if not any(parsed):
            parsed = _as_ymd_list(_series(daily, "time", "stamp", "stime"))
        for y in parsed:
            if y and y not in seen:
                seen.add(y)
                ymds.append(y)
        ymds.sort()
        return ymds
    except Exception:
        return None


def _local_daily_ymds(ContextInfo, full_code, start_s, end_s):
    """Dates used by the skip check. A covering 86400 DAT wins over the API."""
    disk = _daily_ymds_from_dat(full_code)
    if disk and _daily_range_covered(disk, start_s, end_s):
        return disk
    api = _api_daily_ymds(ContextInfo, full_code, start_s, end_s)
    if api and _daily_range_covered(api, start_s, end_s):
        return api
    if api:
        return api
    if disk is not None:
        return disk
    return api


def _daily_range_covered(ymds, daily_start, end_s):
    """True only when local daily bars reach the requested end and the lookback."""
    if not ymds:
        return False
    if str(ymds[-1]) < str(end_s):
        return False
    first = str(ymds[0])
    ask = str(daily_start)
    if first <= ask:
        return True
    try:
        d0 = date(int(first[0:4]), int(first[4:6]), int(first[6:8]))
        d_ask = date(int(ask[0:4]), int(ask[4:6]), int(ask[6:8]))
        gap = (d0 - d_ask).days
        if 0 <= gap <= 10:
            return True
    except Exception:
        return False
    return False


def _local_tick_ymds(full_code):
    """YYYYMMDD set of non-empty tick files. None if datadir cannot be listed."""
    try:
        c6 = _code6(full_code)
        if not c6:
            return None
        mkt = _market_of(full_code)
        saw_root = False
        for root in _datadir_roots():
            base = os.path.join(root, mkt, "0")
            if not os.path.isdir(base):
                continue
            saw_root = True
            folder = os.path.join(base, c6)
            try:
                names = os.listdir(folder)
            except OSError:
                return set()
            out = set()
            for fn in names:
                if len(fn) < 12 or not fn[:8].isdigit():
                    continue
                if not fn.lower().endswith(".dat"):
                    continue
                try:
                    sz = os.path.getsize(os.path.join(folder, fn))
                except OSError:
                    return None
                if sz > 0:
                    out.add(fn[:8])
            return out
        if not saw_root:
            return None
        return set()
    except Exception:
        return None


# mz1_qmt_fine.DEFAULT_TICK_DEPTH_CALENDAR_DAYS：自然日，不是交易日。
DEFAULT_TICK_DEPTH_CALENDAR_DAYS = 29


def _tick_depth_floor_ymd():
    """Earliest day download_history_data(tick) can still fetch. date.today() inside QMT."""
    try:
        floor = date.today() - timedelta(days=DEFAULT_TICK_DEPTH_CALENDAR_DAYS)
        return floor.strftime("%Y%m%d")
    except Exception:
        return ""


def _tick_download_plan(tick_days, files, depth_ymd, req_start, req_end):
    """Decide whether a tick download can add anything.

    Returns ('skip', ''), ('skip_old', '') or ('download', start_ymd).
    Days older than the broker depth are never requested. A download start
    is clamped up to that floor; the end stays req_end.
    """
    missing_old = []
    missing_in = []
    known = files is not None
    for ymd in tick_days or []:
        if known and ymd in files:
            continue
        if depth_ymd and ymd < depth_ymd:
            missing_old.append(ymd)
        else:
            missing_in.append(ymd)
    if missing_in:
        dl_start = req_start or depth_ymd or ""
        if depth_ymd and (not dl_start or dl_start < depth_ymd):
            dl_start = depth_ymd
        if req_end and dl_start and dl_start > req_end:
            return "skip_old", ""
        return "download", dl_start
    if missing_old:
        return "skip_old", ""
    return "skip", ""


def _extract_payload(data, full_code):
    if data is None:
        return None
    if isinstance(data, dict):
        if full_code in data:
            return data.get(full_code)
        c6 = _code6(full_code)
        if c6 in data:
            return data.get(c6)
        if len(data) == 1:
            return list(data.values())[0]
    return data


def _nrows(payload):
    if payload is None:
        return 0
    if isinstance(payload, dict):
        for k in ("time", "lastPrice", "last", "close", "Open"):
            v = payload.get(k)
            if isinstance(v, (list, tuple)):
                return len(v)
        try:
            return len(next(iter(payload.values())))
        except Exception:
            return 0
    try:
        return len(payload)
    except Exception:
        return 0


def _get_market(ContextInfo, full_code, period, start_s, end_s):
    """Read local bars via ContextInfo.get_market_data_ex(..., subscribe=False).

    Guojin binds this to get_market_data2; wrong kwargs (field_list/stock_list)
    raise Boost ArgumentError. Prefer official positional fields+stock_code.
    No fallback to MiniQMT xtdata (port 58610).
    """
    if ContextInfo is None:
        return None, "no_ContextInfo"
    fn = getattr(ContextInfo, "get_market_data_ex", None)
    if not callable(fn):
        return None, "no_ctx_get_market_data_ex"
    fields = []
    stocks = [full_code]
    last_err = ""
    # 1) Official style: positional fields + stock_code, kwargs for the rest
    try:
        data = fn(
            fields,
            stocks,
            period=period,
            start_time=start_s,
            end_time=end_s,
            count=-1,
            dividend_type="none",
            fill_data=False,
            subscribe=False,
        )
        return _extract_payload(data, full_code), ""
    except Exception as e:
        last_err = str(e)[:200]
    # 2) Fully positional (list stock)
    try:
        data = fn(fields, stocks, period, start_s, end_s, -1, "none", False, False)
        return _extract_payload(data, full_code), ""
    except Exception as e:
        last_err = str(e)[:200]
    # 3) Fully positional (single stock str) — matches some get_market_data2 bindings
    try:
        data = fn(fields, full_code, period, start_s, end_s, -1, "none", False, False)
        return _extract_payload(data, full_code), ""
    except Exception as e:
        last_err = str(e)[:200]
    # 4) Older get_market_data if present
    fn2 = getattr(ContextInfo, "get_market_data", None)
    if callable(fn2):
        try:
            data = fn2(
                fields,
                stock_code=stocks,
                start_time=start_s,
                end_time=end_s,
                skip_paused=True,
                period=period,
                dividend_type="none",
                count=-1,
            )
            return _extract_payload(data, full_code), ""
        except Exception as e:
            last_err = str(e)[:200]
    return None, last_err or "get_market_failed"


def _series(payload, *names):
    if payload is None:
        return []
    # get_market_data_ex returns pandas.DataFrame (columns=fields, index=time)
    cols = getattr(payload, "columns", None)
    if cols is not None and hasattr(payload, "__getitem__"):
        for n in names:
            try:
                if n in cols:
                    return list(payload[n].values)
            except Exception:
                pass
        if "time" in names or "stamp" in names:
            try:
                return list(payload.index)
            except Exception:
                pass
        return []
    if isinstance(payload, dict):
        for n in names:
            v = payload.get(n)
            if isinstance(v, (list, tuple)) and len(v) > 0:
                return list(v)
            # DataFrame-like values nested under field names
            try:
                if hasattr(v, "tolist"):
                    out = list(v.tolist())
                    if out:
                        return out
            except Exception:
                pass
        return []
    return []


def _as_ymd_list(ts_list):
    """Normalize bar timestamps to YYYYMMDD.

    QMT/pandas may give datetime, YYYYMMDD int, or epoch ms/ns (np.int64).
    Taking digits[:8] of a nanosecond stamp yields garbage like 17862912.
    """
    out = []
    for t in ts_list:
        try:
            if isinstance(t, datetime):
                out.append(t.strftime("%Y%m%d"))
                continue
            if isinstance(t, date):
                out.append(t.strftime("%Y%m%d"))
                continue
            # numpy.datetime64
            if type(t).__name__ == "datetime64" or hasattr(t, "dtype") and "datetime64" in str(getattr(t, "dtype", "")):
                try:
                    import pandas as pd
                    out.append(pd.Timestamp(t).strftime("%Y%m%d"))
                    continue
                except Exception:
                    pass
            # numeric epoch or YYYYMMDD
            try:
                v = float(t.item() if hasattr(t, "item") else t)
            except Exception:
                v = None
            if v is not None and v == v:  # not NaN
                if v >= 1e17:  # nanoseconds
                    dt = datetime.fromtimestamp(v / 1e9)
                    out.append(dt.strftime("%Y%m%d"))
                    continue
                if v >= 1e14:  # microseconds
                    dt = datetime.fromtimestamp(v / 1e6)
                    out.append(dt.strftime("%Y%m%d"))
                    continue
                if v >= 1e12:  # milliseconds
                    dt = datetime.fromtimestamp(v / 1e3)
                    out.append(dt.strftime("%Y%m%d"))
                    continue
                if v >= 1e9:  # seconds
                    dt = datetime.fromtimestamp(v)
                    out.append(dt.strftime("%Y%m%d"))
                    continue
                if v >= 1e7:  # YYYYMMDD as number
                    out.append(str(int(v))[:8])
                    continue
            s = str(t)
            digits = "".join(ch for ch in s if ch.isdigit())
            if len(digits) >= 17:  # ns as digit string
                dt = datetime.fromtimestamp(float(digits) / 1e9)
                out.append(dt.strftime("%Y%m%d"))
            elif len(digits) >= 14:  # YYYYMMDDhhmmss
                out.append(digits[:8])
            elif len(digits) >= 8:
                # only trust if looks like 19xx/20xx
                y = digits[:8]
                if y.startswith("19") or y.startswith("20"):
                    out.append(y)
                else:
                    out.append("")
            else:
                out.append("")
        except Exception:
            out.append("")
    return out


def _weekday_days(start_d, end_d):
    days = []
    d = start_d
    while d <= end_d:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def _nth_weekday(start_d, n):
    if n <= 1:
        return start_d
    d = start_d
    counted = 0
    while counted < n:
        if d.weekday() < 5:
            counted += 1
            if counted == n:
                return d
        d += timedelta(days=1)
    return d


def _entry_bounds(sel_d, entry_window, from_t1):
    if sel_d is None:
        return None, None
    start = sel_d + timedelta(days=1)
    while start.weekday() >= 5:
        start += timedelta(days=1)
    if not from_t1:
        start = sel_d
        while start.weekday() >= 5:
            start += timedelta(days=1)
    end = _nth_weekday(start, max(1, int(entry_window)))
    return start, end


def _ma_from_daily(closes, idx, period):
    if idx is None or idx < 0 or idx + 1 < period:
        return None
    chunk = closes[idx + 1 - period : idx + 1]
    try:
        vals = [float(x) for x in chunk]
    except Exception:
        return None
    if len(vals) < period:
        return None
    return sum(vals) / float(period)


def _ma_intersection_price(closes, idx, period):
    """「跌破 MA(N)」的临界价 —— 与实盘口径一致。

    实盘触发价取行情字段「10日」「20日」，由
    key_price_calculator._calculate_ma_intersection_price() 计算，
    其中 days_needed = period - 1，即前 N-1 个收盘均值。

    数学依据：若当日价 P 使 MA(N) = (S_{N-1} + P) / N，
    则 P < MA(N) ⟺ P < S_{N-1} / (N-1)。
    所以「前 N-1 个收盘均值」就是盘前即可固定的跌破临界价。

    例：MA10 → 前 9 个收盘均值；MA20 → 前 19 个。
    （不要传 N —— 那是 N 日均线本身，不是跌破临界价。）
    """
    n = max(2, int(period or 10))
    return _ma_from_daily(closes, idx, n - 1)


def _parse_hms(s):
    """HH:mm or HH:mm:ss -> (h,m,sec) or None."""
    s = str(s or "").strip()
    if not s:
        return None
    parts = s.replace(".", ":").split(":")
    try:
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
        sec = int(float(parts[2])) if len(parts) > 2 else 0
    except Exception:
        return None
    if h < 0 or h > 23 or m < 0 or m > 59 or sec < 0 or sec > 59:
        return None
    return (h, m, sec)


def _hms_to_sec(hms):
    if not hms:
        return None
    return int(hms[0]) * 3600 + int(hms[1]) * 60 + int(hms[2])


def _tick_tod_sec(tm):
    """Tick stamp -> seconds since midnight, or None."""
    if tm is None:
        return None
    if isinstance(tm, datetime):
        return tm.hour * 3600 + tm.minute * 60 + tm.second
    # datetime.time
    if hasattr(tm, "hour") and hasattr(tm, "minute") and not hasattr(tm, "year"):
        try:
            return int(tm.hour) * 3600 + int(tm.minute) * 60 + int(getattr(tm, "second", 0) or 0)
        except Exception:
            pass
    s = _fmt_tick_time(tm)
    if not s or len(s) < 8 or s[2] != ":":
        return None
    hms = _parse_hms(s[:8])
    return _hms_to_sec(hms)


def _first_break_price(times, lasts, lows, trigger, rise_pct, run_start_hms=None, run_end_hms=None):
    """与实盘 / 「运行回测」best_buy 一致（只用 lastPrice，不用 tick low）：
    先等 last 严格跌破触发价，再追踪破后最低价；当 last 回升到
    最低价*(1+rise_pct/100) 且高于最低价时买入。
    rise_pct=0：不再创新低（出现高于最低价的 tick）即买。
    只在 [run_start, run_end] 内看 tick（含端点）；窗口前的 tick 忽略。
    lows 保留参数以兼容调用，不参与判定。
    """
    if trigger is None or trigger <= 0:
        return None, None
    trigger = float(trigger)
    rise = float(rise_pct or 0)
    n = min(len(lasts), len(times))
    start_sec = _hms_to_sec(run_start_hms)
    end_sec = _hms_to_sec(run_end_hms)
    triggered = False
    lowest = 0.0
    for i in range(n):
        try:
            last = float(lasts[i])
        except Exception:
            continue
        # QMT tick often has 0 placeholders before auction; never treat as touch
        if last <= 0:
            continue
        if start_sec is not None or end_sec is not None:
            tod = _tick_tod_sec(times[i])
            if tod is None:
                continue
            if start_sec is not None and tod < start_sec:
                continue
            if end_sec is not None and tod > end_sec:
                continue
        if not triggered:
            # 与实盘 ant_tick_runner / simulator 一致：严格 < 才算跌破
            if last < trigger:
                triggered = True
                lowest = last
            continue
        if last < lowest or lowest <= 0:
            lowest = last
            continue
        target = lowest * (1.0 + rise / 100.0)
        if last >= target and last > lowest:
            return last, times[i]
    return None, None


def _first_touch_price(times, lasts, lows, trigger, run_start_hms=None, run_end_hms=None):
    """与实盘 / 「运行回测」single_buy 一致（只用 lastPrice，不用 tick low）：
    运行窗口内第一次 last <= 触发价即买。lows 保留参数以兼容调用，不参与判定。
    """
    if trigger is None or trigger <= 0:
        return None, None
    trigger = float(trigger)
    n = min(len(lasts), len(times))
    start_sec = _hms_to_sec(run_start_hms)
    end_sec = _hms_to_sec(run_end_hms)
    for i in range(n):
        try:
            last = float(lasts[i])
        except Exception:
            continue
        if last <= 0:
            continue
        if start_sec is not None or end_sec is not None:
            tod = _tick_tod_sec(times[i])
            if tod is None:
                continue
            if start_sec is not None and tod < start_sec:
                continue
            if end_sec is not None and tod > end_sec:
                continue
        if last <= trigger:
            return last, times[i]
    return None, None


def _vol_for(amount, price, min_order):
    if price is None or price <= 0:
        return 0
    px = float(price)
    v = max(100, int(float(amount) / px / 100.0) * 100)
    # bump to clear min_order (100-share lot) instead of dropping the fill
    need = int(float(min_order) / px / 100.0) * 100
    if need * px < float(min_order):
        need += 100
    if need > v:
        v = need
    if v <= 0 or v * px < float(min_order):
        return 0
    return v


def _fmt_tick_time(tm):
    """Tick stamp -> HH:MM:SS (QMT often gives epoch ms/ns)."""
    if tm is None:
        return ""
    if isinstance(tm, datetime):
        return tm.strftime("%H:%M:%S")
    try:
        v = float(tm.item() if hasattr(tm, "item") else tm)
    except Exception:
        v = None
    if v is not None and v == v and v > 0:
        try:
            if v >= 1e17:  # ns
                return datetime.fromtimestamp(v / 1e9).strftime("%H:%M:%S")
            if v >= 1e14:  # us
                return datetime.fromtimestamp(v / 1e6).strftime("%H:%M:%S")
            if v >= 1e12:  # ms
                return datetime.fromtimestamp(v / 1e3).strftime("%H:%M:%S")
            if v >= 1e9:  # sec
                return datetime.fromtimestamp(v).strftime("%H:%M:%S")
            # YYYYMMDDhhmmss or hhmmss
            s = str(int(v))
            if len(s) >= 14:
                return "%s:%s:%s" % (s[-6:-4], s[-4:-2], s[-2:])
            if len(s) == 6:
                return "%s:%s:%s" % (s[0:2], s[2:4], s[4:6])
        except Exception:
            pass
    s = str(tm).strip()
    if not s:
        return ""
    # already HH:MM:SS
    if len(s) >= 8 and s[2] == ":" and s[5] == ":":
        return s[:8]
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) >= 14:
        return "%s:%s:%s" % (digits[-6:-4], digits[-4:-2], digits[-2:])
    if len(digits) >= 12:  # epoch ms as digits
        try:
            return datetime.fromtimestamp(float(digits[:13]) / 1e3).strftime("%H:%M:%S")
        except Exception:
            pass
    return s


def _open_by_ymd(ContextInfo, full_code, daily_start, end_s):
    """开盘价腿专用：返回 {yyyymmdd: 当日 open}，仅 trigger_mode=open 时调用。"""
    daily, err = _get_market(ContextInfo, full_code, "1d", daily_start, end_s)
    d_times = _series(daily, "time", "stamp")
    d_open = _series(daily, "open", "Open", "openPrice", "open_price")
    d_ymd = _as_ymd_list(d_times)
    out = {}
    for i, y in enumerate(d_ymd):
        if not y or i >= len(d_open):
            continue
        try:
            op = float(d_open[i])
        except (TypeError, ValueError):
            continue
        if op > 0:
            out[y] = op
    return out


def _daily_maps(ContextInfo, full_code, daily_start, end_s):
    """Return (ymds_ord, closes_ord, low_by_ymd, open_by_ymd) ascending by ymd."""
    daily, err = _get_market(ContextInfo, full_code, "1d", daily_start, end_s)
    d_times = _series(daily, "time", "stamp")
    d_close = _series(daily, "close", "Close", "lastPrice")
    d_low = _series(daily, "low", "Low")
    d_open = _series(daily, "open", "Open", "openPrice", "open_price")
    d_ymd = _as_ymd_list(d_times)
    close_by_ymd = {}
    low_by_ymd = {}
    open_by_ymd = {}
    for i, y in enumerate(d_ymd):
        if not y:
            continue
        if i < len(d_close):
            try:
                close_by_ymd[y] = float(d_close[i])
            except Exception:
                pass
        if i < len(d_low):
            try:
                low_by_ymd[y] = float(d_low[i])
            except Exception:
                pass
        if i < len(d_open):
            try:
                open_by_ymd[y] = float(d_open[i])
            except Exception:
                pass
    ymds_ord = sorted(close_by_ymd.keys())
    closes_ord = [close_by_ymd[y] for y in ymds_ord]
    return ymds_ord, closes_ord, low_by_ymd, open_by_ymd, err, daily


def _idx_before_ymd(ymds_ord, ymd):
    """Largest index with ymds_ord[i] < ymd (exclusive today for morning MA)."""
    idx = None
    for i, y in enumerate(ymds_ord):
        if y >= ymd:
            idx = i - 1
            break
    if idx is None and ymds_ord and ymds_ord[-1] < ymd:
        idx = len(ymds_ord) - 1
    if idx is not None and idx < 0:
        idx = None
    return idx


def _already_touched_leg(ymds_ord, closes_ord, low_by_ymd, sel_d, entry_window, from_t1, before_d, ma_period):
    """选股日后挂单窗内、before_d 之前（不含当日）日线是否已跌破早盘 MA。"""
    if sel_d is None or before_d is None:
        return False
    e0, e1 = _entry_bounds(sel_d, entry_window, from_t1)
    if e0 is None:
        return False
    period = max(2, int(ma_period or 10))
    need_prior = period - 1
    d = e0
    while d < before_d and d <= e1:
        if d.weekday() < 5:
            ymd = d.strftime("%Y%m%d")
            idx = _idx_before_ymd(ymds_ord, ymd)
            if idx is not None and idx + 1 >= need_prior:
                # align first_ma_touch: morning N-day = prior N-1 closes
                ma_px = _ma_from_daily(closes_ord, idx, need_prior)
                low_v = low_by_ymd.get(ymd)
                if ma_px is not None and low_v is not None and low_v > 0 and low_v <= ma_px:
                    return True
        d += timedelta(days=1)
    return False


def _selection_close_price_ord(ymds_ord, closes_ord, sel_d):
    """选股日（或之前最后一个交易日）收盘价；缺失返回 None（不拦截）。

    注意：必须取「<= 选股日」的最后一根，不能用 _idx_before_ymd（它是严格小于，
    选股日恰好是序列第一根时会返回 None → 闸门失效）。这里用 bisect_right-1。
    """
    if sel_d is None or not ymds_ord or not closes_ord:
        return None
    ymd = sel_d.strftime("%Y%m%d")
    try:
        from bisect import bisect_right
        idx = bisect_right(ymds_ord, ymd) - 1
    except Exception:
        idx = -1
        for i, y in enumerate(ymds_ord):
            if y <= ymd:
                idx = i
            else:
                break
    if idx < 0 or idx >= len(closes_ord):
        return None
    try:
        v = float(closes_ord[idx])
    except Exception:
        return None
    return v if v > 0 else None


def _gate_ever_blocked_ord(ymds_ord, closes_ord, sel_d, day, entry_window, from_t1, gate):
    """挂单窗内是否曾出现「高价腿触发价 / 选股日收盘 < gate」。

    范围 = max(窗口首日, 选股日次一交易日) ~ min(窗口末日, 当日)，含当日；
    命中一次即认定本票本选股周期内已放弃（与实盘 _gate_ever_blocked 同口径）。
    返回 (最早命中日 ymd, 该日比值) 或 None。
    """
    if not gate or float(gate) <= 0 or sel_d is None or day is None:
        return None
    sel_close = _selection_close_price_ord(ymds_ord, closes_ord, sel_d)
    if not sel_close:
        return None
    e0, e1 = _entry_bounds(sel_d, entry_window, from_t1)
    if e0 is None:
        return None
    last = day if day < e1 else e1
    ymd_lo = e0.strftime("%Y%m%d")
    ymd_hi = last.strftime("%Y%m%d")
    for i, y in enumerate(ymds_ord):
        if y < ymd_lo or y > ymd_hi:
            continue
        trig = []
        if i >= 9:
            t10 = _ma_intersection_price(closes_ord, i - 1, 10)
            if t10 is not None and float(t10) > 0:
                trig.append(float(t10))
        if i >= 19:
            t20 = _ma_intersection_price(closes_ord, i - 1, 20)
            if t20 is not None and float(t20) > 0:
                trig.append(float(t20))
        if not trig:
            continue
        ratio = max(trig) / float(sel_close)
        if ratio < float(gate):
            return (y, ratio)
    return None


def _open_gap_blocked_ord(ymds_ord, closes_ord, open_by_ymd, sel_d, day,
                          entry_window, from_t1, pct):
    """挂单窗内是否出现「开盘价 <= 触发线 × (1 - pct)」。

    触发线 = MA10 / MA20 触发价（前 9 / 前 19 个收盘均值）中的高者。
    范围 = 窗口首日 ~ min(窗口末日, 当日)，含当日；命中即本选股周期内永久放弃。
    返回 (最早命中日 ymd, 当日开盘, 当日触发线) 或 None。
    """
    if not pct or float(pct) <= 0 or sel_d is None or day is None or not open_by_ymd:
        return None
    e0, e1 = _entry_bounds(sel_d, entry_window, from_t1)
    if e0 is None:
        return None
    last = day if day < e1 else e1
    ymd_lo = e0.strftime("%Y%m%d")
    ymd_hi = last.strftime("%Y%m%d")
    for i, y in enumerate(ymds_ord):
        if y < ymd_lo or y > ymd_hi:
            continue
        op = open_by_ymd.get(y)
        if op is None or op <= 0:
            continue
        trig = []
        if i >= 9:
            t10 = _ma_intersection_price(closes_ord, i - 1, 10)
            if t10 is not None and float(t10) > 0:
                trig.append(float(t10))
        if i >= 19:
            t20 = _ma_intersection_price(closes_ord, i - 1, 20)
            if t20 is not None and float(t20) > 0:
                trig.append(float(t20))
        if not trig:
            continue
        line = max(trig)
        if float(op) <= line * (1.0 - float(pct)):
            return (y, float(op), line)
    return None


def _high_leg_only_legs(legs, c6, filled, ymds_ord, closes_ord, low_by_ymd,
                        sel_d, entry_window, from_t1, day, gate_ratio=0.0,
                        open_by_ymd=None, open_gap_pct=0.0):
    """「只买高价腿」——与实盘 strategy_mz1_highleg_only.run() 同口径。

    判定只用「当日开盘前」的状态（filled 为跨日已成交腿；日线跌破看 day 之前）：
      ① 任一腿已触发过（已成交 filled 或日线已跌破 already_touched）
         → 后一腿全部 disable，不补票，返回空；
      ② 两腿都从未触发（全新票）→ 只保留触发价更高的那条腿，低价腿 disable；
         同价时保留靠前的腿（MA10）；
      ③ 高价腿触发价 / 选股日收盘价 < gate_ratio → 整票不买，返回空（标 GATE）。
    """
    triggered = []
    for _lid, _mp, _ln, _per in legs:
        lk = "%s:%s" % (c6, _lid)
        if lk in filled:
            triggered.append("%s(filled)" % _lid)
            continue
        if _already_touched_leg(
            ymds_ord, closes_ord, low_by_ymd, sel_d, entry_window, from_t1, day, _per
        ):
            triggered.append("%s(already_touched)" % _lid)
    if triggered:
        return (), triggered
    cand = [t for t in legs if t[1] is not None and float(t[1]) > 0]
    if cand and float(gate_ratio or 0) > 0:
        # 回溯挂单窗内每一天：只要历史上被拦过一次，本选股周期内就不再考虑
        hit = _gate_ever_blocked_ord(
            ymds_ord, closes_ord, sel_d, day, entry_window, from_t1, gate_ratio
        )
        if hit:
            return (), ["GATE:%s:%.4f<%.4f" % (
                hit[0], hit[1], float(gate_ratio))]
    if cand and float(open_gap_pct or 0) > 0:
        # 开盘价直接砸穿触发线 N% 以上 → 整票不买，且本选股周期内永久放弃
        hit_g = _open_gap_blocked_ord(
            ymds_ord, closes_ord, open_by_ymd, sel_d, day, entry_window, from_t1,
            open_gap_pct,
        )
        if hit_g:
            return (), ["OPEN_GAP:%s:%.2f<%.2f" % (
                hit_g[0], hit_g[1], hit_g[2])]
    if len(cand) >= 2:
        best = cand[0]
        for t in cand[1:]:
            if float(t[1]) > float(best[1]):
                best = t
        return (best,), []
    return tuple(cand), []


def iter_backtest(ContextInfo):
    codes = list(CFG.get("codes") or [])
    sel_map = CFG.get("selection_date_by_code") or {}
    daily_pools = CFG.get("daily_pools") or {}
    start_d = _parse_d(CFG.get("start"))
    end_d = _parse_d(CFG.get("end"))
    entry_window = int(CFG.get("entry_window_trading_days") or 10)
    amount_per = float(CFG.get("buy_amount_per_stock") or 50000)
    min_order = float(CFG.get("min_order_amount") or 5000)
    rise_pct = float(CFG.get("rise_percent") or 0)
    fill_mode = str(CFG.get("fill_mode") or "best_buy").strip() or "best_buy"
    if fill_mode != "single_buy":
        fill_mode = "best_buy"
    trigger_mode = str(CFG.get("trigger_mode") or "ma").strip().lower()
    if trigger_mode != "open":
        trigger_mode = "ma"
    # 只买高价腿：与实盘 enabled=False 同口径，见 _high_leg_only_legs
    high_leg_only = bool(CFG.get("high_leg_only"))
    # 高价腿闸门：缺省与实盘一致（0.957）；显式传 0 表示不判断
    try:
        hl_gate = float(CFG.get("high_leg_gate_ratio", HIGH_LEG_GATE_RATIO_DEFAULT))
    except (TypeError, ValueError):
        hl_gate = float(HIGH_LEG_GATE_RATIO_DEFAULT)
    if hl_gate < 0:
        hl_gate = 0.0
    # 开盘砸穿：缺省与实盘一致（0.04 = 4%）；显式传 0 表示不判断
    try:
        gap_pct = float(CFG.get("open_gap_break_pct", OPEN_GAP_BREAK_PCT_DEFAULT))
    except (TypeError, ValueError):
        gap_pct = float(OPEN_GAP_BREAK_PCT_DEFAULT)
    if gap_pct < 0:
        gap_pct = 0.0
    from_t1 = bool(CFG.get("from_t1", True))
    run_start_hms = _parse_hms(CFG.get("strategy_run_start_time") or "09:30")
    run_end_hms = _parse_hms(CFG.get("strategy_run_end_time") or "15:00")
    gen_hms = _parse_hms(CFG.get("strategy_generation_time") or "09:25")
    half = amount_per / 2.0
    if fill_mode == "single_buy":
        leg_ma10 = "马总1单点-跌破MA10"
        leg_ma20 = "马总1单点-跌破MA20"
        leg_open = "开盘单点买入"
    else:
        leg_ma10 = "马总1-跌破MA10"
        leg_ma20 = "马总1-跌破MA20"
        leg_open = "开盘弹性买入"

    def _fill_leg(times, lasts, lows, trigger):
        if fill_mode == "single_buy":
            return _first_touch_price(
                times, lasts, lows, trigger,
                run_start_hms=run_start_hms, run_end_hms=run_end_hms,
            )
        return _first_break_price(
            times, lasts, lows, trigger, rise_pct,
            run_start_hms=run_start_hms, run_end_hms=run_end_hms,
        )

    open_cache = {}

    def _leg_open_px(full_code, ymd):
        """当日开盘价（trigger_mode=open 专用），带缓存。"""
        if full_code not in open_cache:
            open_cache[full_code] = _open_by_ymd(ContextInfo, full_code, start_s, end_s)
        return open_cache[full_code].get(ymd)

    if start_d is None or end_d is None:
        _emit("ERROR", {"msg": "bad start/end"})
        return

    start_s = start_d.strftime("%Y%m%d")
    end_s = end_d.strftime("%Y%m%d")
    daily_start = (start_d - timedelta(days=60)).strftime("%Y%m%d")

    _emit("START", {
        "run_tag": CFG.get("run_tag"),
        "start": CFG.get("start"),
        "end": CFG.get("end"),
        "n_codes": len(codes),
        "n_daily_pools": len(daily_pools) if isinstance(daily_pools, dict) else 0,
        "mode": "daily_pools" if daily_pools else "static_pool",
        "fill_mode": fill_mode,
        "strategy_generation_time": CFG.get("strategy_generation_time") or "09:25",
        "strategy_run_start_time": CFG.get("strategy_run_start_time") or "09:30",
        "strategy_run_end_time": CFG.get("strategy_run_end_time") or "15:00",
        "unicodedata": _UNICODEDATA_STATUS,
    })

    # union codes for download
    dl_codes = list(codes)
    if isinstance(daily_pools, dict):
        seen = set(_code6(c) for c in dl_codes)
        for _day_key, info in daily_pools.items():
            if not isinstance(info, dict):
                continue
            for c in (info.get("codes") or []):
                c6 = _code6(c)
                if c6 and c6 not in seen:
                    seen.add(c6)
                    if "." in str(c):
                        dl_codes.append(str(c))
                    else:
                        # 重建全代码：920 是北交所新代码段（9 开头），先判 BJ
                        if c6.startswith(("4", "8", "920")):
                            dl_codes.append(c6 + ".BJ")
                        elif c6.startswith(("5", "6", "9")):
                            dl_codes.append(c6 + ".SH")
                        else:
                            dl_codes.append(c6 + ".SZ")

    days = _weekday_days(start_d, end_d)
    use_daily_pools = bool(isinstance(daily_pools, dict) and daily_pools)

    def _tick_days_for(full_code):
        """Entry-window days this code will actually read. Empty means unknown."""
        c6 = _code6(full_code)
        out = []
        seen = set()

        def _add(day):
            ymd = day.strftime("%Y%m%d")
            if ymd not in seen:
                seen.add(ymd)
                out.append(ymd)

        if use_daily_pools:
            for day in days:
                info = daily_pools.get(day.isoformat()) or daily_pools.get(day.strftime("%Y-%m-%d"))
                if not isinstance(info, dict):
                    continue
                hit = False
                for raw in (info.get("codes") or []):
                    if _code6(raw) == c6:
                        hit = True
                        break
                if not hit:
                    continue
                day_sel = info.get("selection_date_by_code") or {}
                sel_raw = day_sel.get(c6) or day_sel.get(full_code)
                sel_d = _parse_d(sel_raw) if sel_raw else None
                if sel_d:
                    e0, e1 = _entry_bounds(sel_d, entry_window, from_t1)
                else:
                    e0, e1 = start_d, end_d
                if e0 is None:
                    e0, e1 = start_d, end_d
                if day < e0 or day > e1:
                    continue
                _add(day)
            return out
        sel_raw = sel_map.get(c6) or sel_map.get(full_code)
        sel_d = _parse_d(sel_raw) if sel_raw else None
        if sel_d:
            e0, e1 = _entry_bounds(sel_d, entry_window, from_t1)
        else:
            e0, e1 = start_d, end_d
        if e0 is None:
            e0, e1 = start_d, end_d
        for day in days:
            if e0 <= day <= e1:
                _add(day)
        return out

    tick_depth_ymd = _tick_depth_floor_ymd()
    n_dl = len(dl_codes)
    n_skip_1d = 0
    n_dl_1d = 0
    n_skip_tick = 0
    n_skip_tick_old = 0
    n_dl_tick = 0
    for i_dl, full_code in enumerate(dl_codes):
        yield
        ymds = _local_daily_ymds(ContextInfo, full_code, daily_start, end_s)
        if ymds is None or not _daily_range_covered(ymds, daily_start, end_s):
            err = _call_download(ContextInfo, full_code, "1d", daily_start, end_s)
            n_dl_1d += 1
            if err:
                _log("download 1d %s %s" % (full_code, err))
            else:
                _log("download 1d %s" % full_code)
            ymds = _local_daily_ymds(ContextInfo, full_code, daily_start, end_s)
        else:
            n_skip_1d += 1
        tick_days = _tick_days_for(full_code)
        if ymds is not None and _daily_range_covered(ymds, daily_start, end_s):
            have = set(ymds)
            tick_days = [y for y in tick_days if y in have]
        files = _local_tick_ymds(full_code)
        action, dl_tick_start = _tick_download_plan(
            tick_days, files, tick_depth_ymd, start_s, end_s
        )
        if action == "download":
            err = _call_download(ContextInfo, full_code, "tick", dl_tick_start, end_s)
            n_dl_tick += 1
            if err:
                _log("download tick %s %s" % (full_code, err))
            else:
                _log("download tick %s" % full_code)
        elif action == "skip_old":
            n_skip_tick_old += 1
        else:
            n_skip_tick += 1
        done_dl = i_dl + 1
        if done_dl % 25 == 0 or done_dl == n_dl:
            _log(
                "progress download %d/%d %s skipped_1d=%d downloaded_1d=%d skipped_tick=%d skipped_tick_old=%d downloaded_tick=%d"
                % (done_dl, n_dl, full_code, n_skip_1d, n_dl_1d, n_skip_tick, n_skip_tick_old, n_dl_tick)
            )
    _log(
        "cache summary skipped_1d=%d downloaded_1d=%d skipped_tick=%d skipped_tick_old=%d downloaded_tick=%d"
        % (n_skip_1d, n_dl_1d, n_skip_tick, n_skip_tick_old, n_dl_tick)
    )

    filled = set(str(x) for x in (CFG.get("filled_legs") or []) if x)
    trades = []
    skip = {"no_ma": 0, "no_last": 0, "no_break": 0, "no_vol": 0, "days_checked": 0, "already": 0, "out_window": 0, "high_leg_off": 0, "gate_off": 0, "gate_dropped": 0, "open_gap_off": 0}
    # generation_time kept in CFG/START; trigger uses run_start/run_end only (align local simulator).
    _ = gen_hms

    # cache daily maps per full_code
    daily_cache = {}

    def _full_from_c6(c6):
        c6 = _code6(c6)
        # 920 是北交所新代码段（9 开头），先判 BJ，避免落进 5/6/9 的 SH 分支
        if c6.startswith(("4", "8", "920")):
            return c6 + ".BJ"
        if c6.startswith(("5", "6", "9")):
            return c6 + ".SH"
        return c6 + ".SZ"

    def _ensure_daily(full_code):
        if full_code in daily_cache:
            return daily_cache[full_code]
        ymds_ord, closes_ord, low_by_ymd, open_by_ymd, err, _daily = _daily_maps(
            ContextInfo, full_code, daily_start, end_s
        )
        daily_cache[full_code] = (ymds_ord, closes_ord, low_by_ymd, open_by_ymd, err)
        return daily_cache[full_code]

    if use_daily_pools:
        for day in days:
            day_key = day.isoformat()
            info = daily_pools.get(day_key) or daily_pools.get(day.strftime("%Y-%m-%d"))
            if not isinstance(info, dict):
                continue
            day_codes = list(info.get("codes") or [])
            day_sel = info.get("selection_date_by_code") or {}
            if not day_codes:
                continue
            for raw_code in day_codes:
                yield
                full_code = str(raw_code)
                if "." not in full_code:
                    full_code = _full_from_c6(full_code)
                c6 = _code6(full_code)
                sel_raw = day_sel.get(c6) or day_sel.get(full_code) or day_sel.get(raw_code)
                sel_d = _parse_d(sel_raw) if sel_raw else None
                if sel_d:
                    e0, e1 = _entry_bounds(sel_d, entry_window, from_t1)
                else:
                    e0, e1 = start_d, end_d
                if e0 is None:
                    e0, e1 = start_d, end_d
                if day < e0 or day > e1:
                    skip["out_window"] += 1
                    continue

                ymds_ord, closes_ord, low_by_ymd, open_by_ymd, err = _ensure_daily(full_code)
                ymd = day.strftime("%Y%m%d")
                idx = _idx_before_ymd(ymds_ord, ymd)
                # 跌破临界价 = 前 N-1 个收盘均值（与实盘行情字段「10日/20日」同口径）
                ma10 = _ma_intersection_price(closes_ord, idx, 10)
                ma20 = _ma_intersection_price(closes_ord, idx, 20)

                tick, terr = _get_market(ContextInfo, full_code, "tick", ymd, ymd)
                if terr or _nrows(tick) <= 0:
                    continue
                t_times = _series(tick, "time", "stamp")
                t_last = _series(tick, "lastPrice", "last", "close", "LastPrice", "price")
                t_low = _series(tick, "low", "Low")
                if not t_last:
                    skip["no_last"] += 1
                    continue

                if trigger_mode == "open":
                    op = _leg_open_px(full_code, ymd)
                    legs = (("OPEN", op, leg_open, 0),) if op is not None else ()
                else:
                    legs = (
                        ("MA10", ma10, leg_ma10, 10),
                        ("MA20", ma20, leg_ma20, 20),
                    )
                    if high_leg_only:
                        # 与实盘 enabled 同口径：只用当日开盘前的触发历史判定
                        legs, _hl_trig = _high_leg_only_legs(
                            legs, c6, filled, ymds_ord, closes_ord, low_by_ymd,
                            sel_d, entry_window, from_t1, day, gate_ratio=hl_gate,
                            open_by_ymd=open_by_ymd, open_gap_pct=gap_pct,
                        )
                        if not legs:
                            if _hl_trig and str(_hl_trig[0]).startswith("GATE:"):
                                if str(_hl_trig[0]).split(":")[1] == ymd:
                                    skip["gate_off"] += 1
                                else:
                                    skip["gate_dropped"] += 1
                            elif _hl_trig and str(_hl_trig[0]).startswith("OPEN_GAP:"):
                                skip["open_gap_off"] += 1
                            else:
                                skip["high_leg_off"] += 1
                            continue
                for leg, ma_px, leg_name, ma_period in legs:
                    key = "%s:%s" % (c6, leg)
                    if key in filled:
                        continue
                    if trigger_mode != "open" and _already_touched_leg(
                        ymds_ord, closes_ord, low_by_ymd, sel_d, entry_window, from_t1, day, ma_period
                    ):
                        skip["already"] += 1
                        continue
                    if ma_px is None:
                        skip["no_ma"] += 1
                        continue
                    skip["days_checked"] += 1
                    fill_px, fill_tm = _fill_leg(t_times, t_last, t_low, ma_px)
                    if fill_px is None:
                        skip["no_break"] += 1
                        continue
                    leg_amount = amount_per if trigger_mode == "open" else half
                    vol = _vol_for(leg_amount, fill_px, min_order)
                    if vol <= 0:
                        skip["no_vol"] += 1
                        continue
                    filled.add(key)
                    row = {
                        "code": c6,
                        "full_code": full_code,
                        "leg": leg,
                        "rule": leg_name,
                        "date": day.isoformat(),
                        "time": _fmt_tick_time(fill_tm),
                        "trigger": round(float(ma_px), 4),
                        "price": round(float(fill_px), 4),
                        "volume": int(vol),
                        "amount": round(float(fill_px) * vol, 2),
                        "selection_date": sel_d.isoformat() if sel_d else "",
                    }
                    trades.append(row)
                    _emit("TRADE", row)
    else:
        # legacy: static pool + entry window scan
        for full_code in codes:
            c6 = _code6(full_code)
            sel_raw = sel_map.get(c6) or sel_map.get(full_code)
            sel_d = _parse_d(sel_raw) if sel_raw else None
            if sel_d:
                e0, e1 = _entry_bounds(sel_d, entry_window, from_t1)
            else:
                e0, e1 = start_d, end_d
            if e0 is None:
                e0, e1 = start_d, end_d

            ymds_ord, closes_ord, low_by_ymd, open_by_ymd, err = _ensure_daily(full_code)
            for day in days:
                yield
                if day < e0 or day > e1:
                    continue
                ymd = day.strftime("%Y%m%d")
                idx = _idx_before_ymd(ymds_ord, ymd)
                # 跌破临界价 = 前 N-1 个收盘均值（与实盘行情字段「10日/20日」同口径）
                ma10 = _ma_intersection_price(closes_ord, idx, 10)
                ma20 = _ma_intersection_price(closes_ord, idx, 20)

                tick, terr = _get_market(ContextInfo, full_code, "tick", ymd, ymd)
                if terr or _nrows(tick) <= 0:
                    continue
                t_times = _series(tick, "time", "stamp")
                t_last = _series(tick, "lastPrice", "last", "close", "LastPrice", "price")
                t_low = _series(tick, "low", "Low")
                if not t_last:
                    skip["no_last"] += 1
                    continue

                if trigger_mode == "open":
                    op = _leg_open_px(full_code, ymd)
                    legs = (("OPEN", op, leg_open, 0),) if op is not None else ()
                else:
                    legs = (
                        ("MA10", ma10, leg_ma10, 10),
                        ("MA20", ma20, leg_ma20, 20),
                    )
                    if high_leg_only:
                        # 与实盘 enabled 同口径：只用当日开盘前的触发历史判定
                        legs, _hl_trig = _high_leg_only_legs(
                            legs, c6, filled, ymds_ord, closes_ord, low_by_ymd,
                            sel_d, entry_window, from_t1, day, gate_ratio=hl_gate,
                            open_by_ymd=open_by_ymd, open_gap_pct=gap_pct,
                        )
                        if not legs:
                            if _hl_trig and str(_hl_trig[0]).startswith("GATE:"):
                                if str(_hl_trig[0]).split(":")[1] == ymd:
                                    skip["gate_off"] += 1
                                else:
                                    skip["gate_dropped"] += 1
                            elif _hl_trig and str(_hl_trig[0]).startswith("OPEN_GAP:"):
                                skip["open_gap_off"] += 1
                            else:
                                skip["high_leg_off"] += 1
                            continue
                for leg, ma_px, leg_name, ma_period in legs:
                    key = "%s:%s" % (c6, leg)
                    if key in filled:
                        continue
                    if trigger_mode != "open" and _already_touched_leg(
                        ymds_ord, closes_ord, low_by_ymd, sel_d, entry_window, from_t1, day, ma_period
                    ):
                        skip["already"] += 1
                        continue
                    if ma_px is None:
                        skip["no_ma"] += 1
                        continue
                    skip["days_checked"] += 1
                    fill_px, fill_tm = _fill_leg(t_times, t_last, t_low, ma_px)
                    if fill_px is None:
                        skip["no_break"] += 1
                        continue
                    leg_amount = amount_per if trigger_mode == "open" else half
                    vol = _vol_for(leg_amount, fill_px, min_order)
                    if vol <= 0:
                        skip["no_vol"] += 1
                        continue
                    filled.add(key)
                    row = {
                        "code": c6,
                        "full_code": full_code,
                        "leg": leg,
                        "rule": leg_name,
                        "date": day.isoformat(),
                        "time": _fmt_tick_time(fill_tm),
                        "trigger": round(float(ma_px), 4),
                        "price": round(float(fill_px), 4),
                        "volume": int(vol),
                        "amount": round(float(fill_px) * vol, 2),
                        "selection_date": sel_d.isoformat() if sel_d else "",
                    }
                    trades.append(row)
                    _emit("TRADE", row)

    _emit("SUMMARY", {
        "run_tag": CFG.get("run_tag"),
        "trade_count": len(trades),
        "filled_legs": sorted(filled),
        "start": CFG.get("start"),
        "end": CFG.get("end"),
        "skip": skip,
    })
    _log("done trades=%d" % len(trades))



def run_backtest(ContextInfo):
    """One-shot paste entry. The probe drives iter_backtest() and yields between steps."""
    gen = iter_backtest(ContextInfo)
    try:
        while True:
            next(gen)
    except StopIteration:
        return


def init(ContextInfo):
    try:
        run_backtest(ContextInfo)
    except Exception:
        _emit("ERROR", {"msg": traceback.format_exc()[-1500:]})


def handlebar(ContextInfo):
    return
