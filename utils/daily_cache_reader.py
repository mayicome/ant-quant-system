# -*- coding: utf-8 -*-
"""读取大 QMT 内置同步的 data/daily_cache/ 日线 CSV。"""
from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime, timedelta
from typing import Any, Dict, Literal, Optional

import pandas as pd

from utils.daily_adjust_paths import cache_dir_for, full_dir_for, normalize_adjust

AdjustKind = Literal["none", "qfq"]

logger = logging.getLogger(__name__)

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = cache_dir_for("none")
MANIFEST_PATH = os.path.join(CACHE_DIR, "manifest.json")
MIN_VALID_CLOSE = 0.0

# 历史选股/回测：该日之前优先合并 data/daily_full（rolling daily_cache 往往从年中才有）
PREFER_DAILY_FULL_BEFORE = date(2026, 1, 1)
# cache 首日距 as_of 不足这么多自然日时，也并入 daily_full 补均线回溯
_MIN_CACHE_HISTORY_CAL_DAYS = 60

# 进程内日线 DF 缓存：(code, mtime) -> 全量已清洗 DataFrame；through_date 再切片
_DAILY_DF_CACHE: Dict[tuple, pd.DataFrame] = {}
_DAILY_DF_CACHE_MAX = 512
# 合并 full+cache 的进程内缓存：(code, full_mtime, cache_mtime) -> DataFrame
_MERGED_DAILY_CACHE: Dict[tuple, pd.DataFrame] = {}
_MERGED_DAILY_CACHE_MAX = 256


def get_cache_dir(adjust: str | None = None) -> str:
    return cache_dir_for(adjust)


def full_daily_csv_path(stock_code: str, adjust: str | None = None) -> str:
    full_code = to_full_stock_code(stock_code)
    return os.path.join(full_dir_for(adjust), f"{full_code}.csv")


def load_manifest(path: str | None = None) -> Dict[str, Any]:
    target = path or MANIFEST_PATH
    if not os.path.isfile(target):
        return {}
    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_manifest(data: Dict[str, Any], path: str | None = None) -> bool:
    target = path or MANIFEST_PATH
    try:
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        return True
    except Exception:
        logger.warning("write manifest failed: %s", target, exc_info=True)
        return False


# 日线齐全门槛：磁盘覆盖达到 universe_count 的这个比例才封 completed。
COMPLETED_COVERAGE_RATIO = 0.99


def count_codes_with_day(day: str, *, stocks_only: bool = True) -> int:
    """数 daily_cache 里末行日期等于目标日的 CSV（默认排除 ETF）。"""
    day = str(day or "")[:10]
    if not day or not os.path.isdir(CACHE_DIR):
        return 0
    etf = set()
    if stocks_only:
        etf_path = os.path.join(_PROJECT_ROOT, "data", "etf_universe.json")
        try:
            with open(etf_path, "r", encoding="utf-8") as f:
                etf_data = json.load(f)
            for raw in etf_data.get("codes") or []:
                c = str(raw or "").strip().upper()
                if not c:
                    continue
                if "." not in c:
                    c6 = "".join(ch for ch in c if ch.isdigit())[-6:].zfill(6)
                    if len(c6) != 6:
                        continue
                    from utils.stock_code import to_full_code

                    c = to_full_code(c6)
                etf.add(c.split("/")[-1])
        except Exception:
            pass
    n = 0
    for name in os.listdir(CACHE_DIR):
        if not name.lower().endswith(".csv"):
            continue
        stem = name[:-4].strip().upper()
        if stocks_only and stem in etf:
            continue
        try:
            with open(os.path.join(CACHE_DIR, name), "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 240))
                tail = f.read().decode("utf-8", "replace").strip().splitlines()
            if tail and tail[-1].split(",")[0][:10] == day:
                n += 1
        except OSError:
            continue
    return n


def seal_manifest_for_day(
    day: str,
    *,
    covered: Optional[int] = None,
    miss: int = 0,
    base: Optional[int] = None,
    trigger: Optional[str] = None,
    primary_source: Optional[str] = None,
    primary_path: Optional[str] = None,
    ratio: float = COMPLETED_COVERAGE_RATIO,
    manifest_path: str | None = None,
    write: bool = True,
) -> Dict[str, Any]:
    """统一的 99% 覆盖判定 + manifest 写入。

    covered 为 None 时按磁盘末行统计；base 为 None 时用 manifest.universe_count。
    trigger/source/path 为 None 时保留 manifest 原值，避免补洞覆盖掉 QMT 来源标记。
    返回判定明细，调用方只管打日志，不再自己写 99% 逻辑。
    """
    day = str(day or "")[:10]
    data = load_manifest(manifest_path)
    if not data or not day:
        return {"ok": False, "reason": "no_manifest_or_day", "day": day}

    n_cov = int(covered) if covered is not None else count_codes_with_day(day)
    if base is not None and int(base) > 0:
        n_base = int(base)
    else:
        n_base = int(data.get("universe_count") or 0) or max(n_cov, 1)
    n_base = max(1, n_base)
    need = max(1, int(n_base * float(ratio)))
    success = n_cov >= need

    prev_sync = str(data.get("sync_trade_date") or "")[:10]
    # 历史日一律不动 manifest：成功时不回退 sync_trade_date，失败时更不能
    # 把已完成的当天标记改成 running（COS 只在 completed 时打包）。
    if prev_sync and day < prev_sync:
        return {
            "ok": success,
            "day": day,
            "covered": n_cov,
            "base": n_base,
            "need": need,
            "ratio": round(float(n_cov) / float(n_base), 4),
            "status": data.get("status"),
            "action": "skipped_rollback",
            "skipped_rollback": True,
            "written": False,
        }

    data["ok_count"] = n_cov
    data["fail_count"] = int(miss or 0)
    data["skip_count"] = 0
    data["coverage_ok_ratio"] = round(float(n_cov) / float(n_base), 4)
    if trigger is not None:
        data["trigger"] = trigger
    if primary_source is not None:
        data["primary_source"] = primary_source
    if primary_path is not None:
        data["primary_path"] = primary_path

    if success:
        data["sync_trade_date"] = day
        data["status"] = "completed"
        data["finished_at"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        action = "completed"
    else:
        # 同一天曾被误标 completed → 撤回；否则未到门槛保持 running。
        if prev_sync == day and data.get("status") == "completed":
            data.pop("finished_at", None)
            action = "retracted"
        else:
            action = "running"
        data["status"] = "running"
        data["pending_trade_date"] = day

    if write:
        write_manifest(data, manifest_path)
    return {
        "ok": success,
        "day": day,
        "covered": n_cov,
        "base": n_base,
        "need": need,
        "ratio": data["coverage_ok_ratio"],
        "status": data["status"],
        "action": action,
        "written": bool(write),
    }


def get_sync_trade_date() -> Optional[date]:
    raw = str(load_manifest().get("sync_trade_date") or "").strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def to_full_stock_code(stock_code: str) -> str:
    """全项目统一入口：委托 utils.stock_code.to_full_code。

    canonical=True：即使输入带后缀也按 6 位代码重算，能纠正上游写错的
    920xxx.SZ / 920xxx.SH，避免 daily_cache 找不到 920xxx.BJ.csv。
    """
    from utils.stock_code import to_full_code

    return to_full_code(stock_code, canonical=True)


def csv_path_for_code(stock_code: str, adjust: str | None = None) -> str:
    return os.path.join(get_cache_dir(adjust), to_full_stock_code(stock_code) + ".csv")


def cache_file_exists(stock_code: str, adjust: str | None = None) -> bool:
    return os.path.isfile(csv_path_for_code(stock_code, adjust=adjust))


def _valid_close_mask(df: pd.DataFrame) -> pd.Series:
    close = pd.to_numeric(df.get("close"), errors="coerce").fillna(0)
    vol = pd.to_numeric(df.get("volume"), errors="coerce").fillna(0)
    o = pd.to_numeric(df.get("open"), errors="coerce").fillna(0)
    h = pd.to_numeric(df.get("high"), errors="coerce").fillna(0)
    l = pd.to_numeric(df.get("low"), errors="coerce").fillna(0)
    ok_close = close > MIN_VALID_CLOSE
    not_zero_fill = ~((vol <= 0) & (o == h) & (h == l) & (l == close))
    return ok_close & not_zero_fill


def load_daily_from_cache(
    stock_code: str,
    *,
    through_date: Optional[date] = None,
    adjust: str | None = None,
) -> Optional[pd.DataFrame]:
    """从 daily_cache[/daily_cache_qfq] 读取日线，返回含 date、time 列的 DataFrame。"""
    path = csv_path_for_code(stock_code, adjust=adjust)
    if not os.path.isfile(path):
        return None
    try:
        mtime = os.path.getmtime(path)
    except Exception:
        mtime = None
    cache_key = (str(stock_code), normalize_adjust(adjust), mtime)
    full_df = _DAILY_DF_CACHE.get(cache_key)
    if full_df is None:
        try:
            raw = pd.read_csv(path, encoding="utf-8")
        except Exception as e:
            logger.warning("[%s] 读取 daily_cache 失败: %s", stock_code, e)
            return None
        if raw is None or raw.empty:
            return None

        need_cols = ("date", "open", "high", "low", "close", "volume")
        for col in need_cols:
            if col not in raw.columns:
                logger.warning("[%s] daily_cache 缺少列 %s", stock_code, col)
                return None

        df = raw.loc[_valid_close_mask(raw)].copy()
        if df.empty:
            return None

        df["date"] = pd.to_datetime(df["date"], errors="coerce").dt.date
        df = df.dropna(subset=["date"])
        if df.empty:
            return None

        df = df.sort_values("date")
        # 回补/并发写入可能产生同日多行，读时保留最后一条
        df = df.drop_duplicates(subset=["date"], keep="last")
        # amount 为可选列（旧缓存可能没有）；有则保留数值
        if "amount" in df.columns:
            df["amount"] = pd.to_numeric(df["amount"], errors="coerce")
        dt = pd.to_datetime(df["date"])
        df["time"] = (dt.astype("int64") // 10**6)
        full_df = df.reset_index(drop=True)
        _DAILY_DF_CACHE[cache_key] = full_df
        while len(_DAILY_DF_CACHE) > _DAILY_DF_CACHE_MAX:
            try:
                _DAILY_DF_CACHE.pop(next(iter(_DAILY_DF_CACHE)))
            except Exception:
                break
    if through_date is not None:
        out = full_df[full_df["date"] <= through_date]
        if out.empty:
            return None
        return out.reset_index(drop=True)
    return full_df


def _xtdata_fallback_enabled() -> bool:
    """仅 qmt_mode=mini 时允许本机 xtquant 补日线；builtin/standalone 禁止。"""
    try:
        from strategy_generator_app.qmt_mode_config import allow_xtdata_daily_fallback

        return bool(allow_xtdata_daily_fallback())
    except Exception:
        try:
            from utils.qmt_execution_config import get_qmt_mode

            return get_qmt_mode() == "mini"
        except Exception:
            return False


def load_daily_xtdata_fallback(
    stock_code: str,
    *,
    through_date: Optional[date] = None,
    history_days: int = 1095,
) -> Optional[pd.DataFrame]:
    """xtdata 回退：本地 cache 缺失或偏短时补拉（仅 mini 模式）。"""
    if not _xtdata_fallback_enabled():
        logger.debug("[%s] xtdata 回退已关闭（qmt_mode≠mini）", stock_code)
        return None
    try:
        import xtquant.xtdata as xtdata
    except Exception as e:
        logger.warning("[%s] xtdata 不可用: %s", stock_code, e)
        return None

    try:
        xtdata.enable_hello = False
    except Exception:
        pass

    full_code = to_full_stock_code(stock_code)
    end_date = through_date or date.today()
    start_date = end_date - timedelta(days=history_days)
    # 日线接口通常要 YYYYMMDD；部分环境也接受带时分秒，两种都试
    start_day = start_date.strftime("%Y%m%d")
    end_day = end_date.strftime("%Y%m%d")
    start_candidates = (start_day, start_day + "000000")
    end_candidates = (end_day, end_day + "235959")

    downloaded = False
    for s, e in zip(start_candidates, end_candidates):
        try:
            xtdata.download_history_data(full_code, "1d", s, e)
            downloaded = True
            break
        except Exception as ex:
            logger.warning("[%s] download_history_data 失败(%s~%s): %s", stock_code, s, e, ex)

    raw = None
    last_err: Optional[Exception] = None
    for s, e in zip(start_candidates, end_candidates):
        try:
            raw = xtdata.get_market_data_ex(
                [],
                [full_code],
                period="1d",
                start_time=s,
                end_time=e,
                count=-1,
            )
            if isinstance(raw, dict) and full_code in raw and len(raw[full_code]) > 0:
                break
            raw = None
        except Exception as ex:
            last_err = ex
            raw = None
    if raw is None:
        if last_err is not None:
            logger.error("[%s] get_market_data_ex 失败: %s", stock_code, last_err)
        return None

    if not isinstance(raw, dict) or full_code not in raw or len(raw[full_code]) == 0:
        return None

    stock_data = raw[full_code]
    daily_data = pd.DataFrame(
        {
            "time": stock_data["time"],
            "open": stock_data["open"],
            "high": stock_data["high"],
            "low": stock_data["low"],
            "close": stock_data["close"],
            "volume": stock_data["volume"],
        }
    )
    if "amount" in stock_data.columns:
        daily_data["amount"] = stock_data["amount"]
    daily_data = daily_data.loc[_valid_close_mask(daily_data)].copy()
    if daily_data.empty:
        return None

    daily_data.set_index("time", inplace=True)
    time_index = pd.to_datetime(daily_data.index, unit="ms")
    if time_index.tz is None:
        time_index = time_index.tz_localize("UTC").tz_convert("Asia/Shanghai")
    else:
        time_index = time_index.tz_convert("Asia/Shanghai")
    daily_data["date"] = pd.Series(time_index, index=daily_data.index).dt.date
    if through_date is not None:
        daily_data = daily_data[daily_data["date"] <= through_date]
    if daily_data.empty:
        return None
    return daily_data.sort_values("date").reset_index(drop=True)


def merge_and_save_daily_cache(
    stock_code: str,
    extra_df: pd.DataFrame,
    *,
    keep_bars: int = 300,
) -> bool:
    """把补拉到的日线合并进 data/daily_cache（拉长本地历史，供下次直接用）。"""
    if extra_df is None or getattr(extra_df, "empty", True):
        return False
    try:
        path = csv_path_for_code(stock_code)
        old = None
        if os.path.isfile(path):
            try:
                old = pd.read_csv(path, encoding="utf-8")
            except Exception:
                old = None
        parts = []
        if old is not None and not old.empty:
            parts.append(old)
        parts.append(extra_df.reset_index(drop=True))
        merged = pd.concat(parts, ignore_index=True)
        if "date" not in merged.columns:
            return False
        merged["date"] = pd.to_datetime(merged["date"], errors="coerce").dt.strftime("%Y-%m-%d")
        merged = merged.dropna(subset=["date"])
        for col in ("open", "high", "low", "close", "volume"):
            if col in merged.columns:
                merged[col] = pd.to_numeric(merged[col], errors="coerce")
        if "amount" in merged.columns:
            merged["amount"] = pd.to_numeric(merged["amount"], errors="coerce")
        merged = merged.drop_duplicates(subset=["date"], keep="last")
        merged = merged.sort_values("date")
        if keep_bars > 0 and len(merged) > keep_bars:
            merged = merged.iloc[-keep_bars:]
        cols = [c for c in ("date", "open", "high", "low", "close", "volume", "amount") if c in merged.columns]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        merged.loc[:, cols].to_csv(path, index=False, encoding="utf-8")
        return True
    except Exception as e:
        logger.warning("[%s] 合并写入 daily_cache 失败: %s", stock_code, e)
        return False


def _code6(stock_code: str) -> str:
    return "".join(ch for ch in str(stock_code or "") if ch.isdigit())[:6].zfill(6)


def _daily_bar_from_tick_parquet(code_6: str, day: date) -> Optional[Dict[str, Any]]:
    """用本地 data/ticks/{YYYYMMDD}/{code}.parquet 合成一根日 K。"""
    try:
        from utils.tick_data_cache import tick_cache_path, read_tick_cache
    except Exception:
        return None
    c6 = _code6(code_6)
    if not c6 or c6 == "000000":
        return None
    path = ""
    try:
        path = tick_cache_path(c6, day)
    except Exception:
        path = ""
    if not path or not os.path.isfile(path):
        return None
    try:
        raw = read_tick_cache(c6, day)
    except Exception as e:
        logger.debug("[%s] 读 tick 合成日线失败 %s: %s", c6, day, e)
        return None
    if raw is None:
        return None
    try:
        if isinstance(raw, pd.DataFrame):
            df = raw
        else:
            df = pd.DataFrame(raw)
    except Exception:
        return None
    if df is None or df.empty:
        return None

    def _series(names):
        for n in names:
            if n in df.columns:
                s = pd.to_numeric(df[n], errors="coerce")
                s = s[s > 0]
                if not s.empty:
                    return s
        return None

    px = _series(("lastPrice", "last_price", "price", "close"))
    if px is None or px.empty:
        return None
    opens = _series(("open", "openPrice", "todayOpen"))
    highs = _series(("high", "highPrice", "todayHigh"))
    lows = _series(("low", "lowPrice", "todayLow"))
    vols = _series(("volume", "vol", "lastVol"))
    amts = _series(("amount",))
    bar = {
        "date": day.strftime("%Y-%m-%d"),
        "open": float(opens.iloc[0]) if opens is not None else float(px.iloc[0]),
        "high": float(highs.max()) if highs is not None else float(px.max()),
        "low": float(lows.min()) if lows is not None else float(px.min()),
        "close": float(px.iloc[-1]),
        "volume": float(vols.iloc[-1]) if vols is not None else 0.0,
        "amount": float(amts.iloc[-1]) if amts is not None else 0.0,
    }
    if bar["close"] <= 0:
        return None
    return bar


def backfill_daily_gaps_from_local_ticks(
    stock_code: str,
    *,
    through_date: Optional[date] = None,
    max_days: int = 10,
) -> bool:
    """daily_cache 落后时，用已落盘的 tick 补缺交易日（不依赖盘中 QMT 日线同步）。"""
    full = to_full_stock_code(stock_code)
    c6 = _code6(full)
    if not c6:
        return False
    end = through_date or date.today()
    try:
        from utils.data_sync_request import _expected_cache_last_date
        from utils.trading_day import is_tradeday

        expected = _expected_cache_last_date(end)
    except Exception:
        expected = end
        is_tradeday = lambda d: d.weekday() < 5  # type: ignore

    last = None
    path = csv_path_for_code(full)
    if os.path.isfile(path):
        try:
            with open(path, "rb") as f:
                size = os.path.getsize(path)
                f.seek(max(0, size - 4096))
                chunk = f.read().decode("utf-8", errors="ignore")
            for ln in reversed([x.strip() for x in chunk.splitlines() if x.strip()]):
                if ln.lower().startswith("date") or "," not in ln:
                    continue
                raw = ln.split(",", 1)[0].strip().strip('"')[:10]
                try:
                    last = datetime.strptime(raw, "%Y-%m-%d").date()
                    break
                except ValueError:
                    continue
        except Exception:
            last = None

    if last is not None and last >= expected:
        return False

    start = (last + timedelta(days=1)) if last is not None else (expected - timedelta(days=max_days))
    bars: list = []
    d = start
    scanned = 0
    while d <= expected and scanned < max_days * 2:
        scanned += 1
        if is_tradeday(d):
            bar = _daily_bar_from_tick_parquet(c6, d)
            if bar:
                bars.append(bar)
        d += timedelta(days=1)
    if not bars:
        return False
    extra = pd.DataFrame(bars)
    ok = merge_and_save_daily_cache(full, extra)
    if ok:
        # 清进程内 DF 缓存，避免继续读旧末日
        dead = [k for k in list(_DAILY_DF_CACHE.keys()) if str(k[0]).upper() == full.upper()]
        for k in dead:
            _DAILY_DF_CACHE.pop(k, None)
        logger.info("[%s] 已从本地 tick 补日线 %d 根（至 %s）", full, len(bars), expected)
    return ok


def _as_python_date(v: Any) -> Optional[date]:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    try:
        ts = pd.Timestamp(v)
        if pd.isna(ts):
            return None
        return ts.date()
    except Exception:
        return None


def _normalize_daily_dates(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["date"] = [_as_python_date(x) for x in out["date"]]
    out = out.dropna(subset=["date"])
    if out.empty:
        return out
    if "time" not in out.columns:
        dt = pd.to_datetime(out["date"])
        out["time"] = (dt.astype("int64") // 10**6)
    return out.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)


def _cache_history_insufficient(
    df: Optional[pd.DataFrame],
    through_date: Optional[date],
    *,
    min_cal_days: int = _MIN_CACHE_HISTORY_CAL_DAYS,
) -> bool:
    """rolling cache 首日太晚时，均线/涨停回溯不够。"""
    if df is None or getattr(df, "empty", True):
        return True
    if through_date is None:
        return False
    try:
        d0 = _as_python_date(df["date"].iloc[0])
        if d0 is None:
            return True
        return (through_date - d0).days < int(min_cal_days)
    except Exception:
        return True


def _should_merge_daily_full(through_date: Optional[date], cache_df: Optional[pd.DataFrame]) -> bool:
    if through_date is None:
        # 未切片：回测常要长历史，有 full 则合并
        return True
    if through_date < PREFER_DAILY_FULL_BEFORE:
        return True
    return _cache_history_insufficient(cache_df, through_date)


def load_daily_bars(
    stock_code: str,
    *,
    through_date: Optional[date] = None,
    adjust: str | None = None,
) -> Optional[pd.DataFrame]:
    """读日线：历史区间合并 daily_full + daily_cache（同日以 cache 为准）。

    adjust: none（默认，不复权）或 qfq（前复权 → daily_full_qfq + daily_cache_qfq）
    """
    cache_df = load_daily_from_cache(stock_code, through_date=None, adjust=adjust)
    if not _should_merge_daily_full(through_date, cache_df):
        if cache_df is None or getattr(cache_df, "empty", True):
            return None
        if through_date is not None:
            out = cache_df[cache_df["date"] <= through_date]
            return None if out.empty else out.reset_index(drop=True)
        return cache_df

    full_code = to_full_stock_code(stock_code)
    full_path = full_daily_csv_path(stock_code, adjust=adjust)
    cache_path = csv_path_for_code(stock_code, adjust=adjust)
    try:
        full_mtime = os.path.getmtime(full_path) if os.path.isfile(full_path) else None
    except Exception:
        full_mtime = None
    try:
        cache_mtime = os.path.getmtime(cache_path) if os.path.isfile(cache_path) else None
    except Exception:
        cache_mtime = None
    merge_key = (full_code, full_mtime, cache_mtime)
    merged = _MERGED_DAILY_CACHE.get(merge_key)

    if merged is None:
        frames: list = []
        try:
            from utils.data_sync_request import load_full_daily

            full_df = load_full_daily(stock_code, through_date=None, adjust=adjust)
            if full_df is not None and not getattr(full_df, "empty", True):
                frames.append(_normalize_daily_dates(full_df))
        except Exception as e:
            logger.debug("[%s] load_full_daily 失败: %s", stock_code, e)
        if cache_df is not None and not getattr(cache_df, "empty", True):
            frames.append(_normalize_daily_dates(cache_df))
        if not frames:
            return None
        if len(frames) == 1:
            merged = frames[0]
        else:
            merged = (
                pd.concat(frames, ignore_index=True)
                .sort_values("date")
                .drop_duplicates(subset=["date"], keep="last")
                .reset_index(drop=True)
            )
        _MERGED_DAILY_CACHE[merge_key] = merged
        while len(_MERGED_DAILY_CACHE) > _MERGED_DAILY_CACHE_MAX:
            try:
                _MERGED_DAILY_CACHE.pop(next(iter(_MERGED_DAILY_CACHE)))
            except Exception:
                break

    if merged is None or merged.empty:
        return None
    if through_date is not None:
        out = merged[merged["date"] <= through_date]
        return None if out.empty else out.reset_index(drop=True)
    return merged


def load_daily_dataframe(
    stock_code: str,
    *,
    through_date: Optional[date] = None,
    adjust: str | None = None,
    allow_xtdata_fallback: bool = True,
    allow_on_demand: bool = True,
    on_demand_timeout_sec: Optional[float] = None,
) -> Optional[pd.DataFrame]:
    """优先 daily_cache；历史日合并 daily_full。adjust=qfq 时读 *_qfq 目录。"""
    # 历史选股：rolling cache 不够长时直接用 full+cache 合并结果
    try:
        hist = load_daily_bars(stock_code, through_date=through_date, adjust=adjust)
        if hist is not None and not getattr(hist, "empty", True):
            if through_date is None or through_date < PREFER_DAILY_FULL_BEFORE:
                return hist
            if not _cache_history_insufficient(hist, through_date):
                # 合并后已够长；若末日也覆盖 through_date 则可用
                last = _as_python_date(hist["date"].iloc[-1])
                if last is not None and through_date is not None and last >= through_date:
                    return hist
    except Exception as e:
        logger.debug("[%s] load_daily_bars 异常: %s", stock_code, e)

    df = load_daily_from_cache(stock_code, through_date=through_date, adjust=adjust)
    cache_fresh = df is not None and not getattr(df, "empty", True)
    if cache_fresh and through_date is not None:
        try:
            from utils.data_sync_request import _daily_cache_ready

            full = to_full_stock_code(stock_code)
            if full and not _daily_cache_ready(full, through_date):
                cache_fresh = False
        except Exception:
            pass

    if cache_fresh and not _cache_history_insufficient(df, through_date):
        return df

    # 本地 tick 已有缺日时，先补日线，避免盘中干等 QMT 日线队列
    try:
        if backfill_daily_gaps_from_local_ticks(stock_code, through_date=through_date):
            df2 = load_daily_from_cache(stock_code, through_date=through_date)
            if df2 is not None and not getattr(df2, "empty", True):
                try:
                    from utils.data_sync_request import _daily_cache_ready

                    full = to_full_stock_code(stock_code)
                    if full and _daily_cache_ready(full, through_date or date.today()):
                        return df2
                    df = df2
                except Exception:
                    return df2
    except Exception as e:
        logger.debug("[%s] tick 补日线异常: %s", stock_code, e)

    if allow_on_demand and normalize_adjust(adjust) == "none":
        try:
            from utils.data_sync_request import ensure_daily_dataframe, use_on_demand_qmt_sync
        except ImportError:
            use_on_demand_qmt_sync = lambda: False  # type: ignore[assignment, misc]
            ensure_daily_dataframe = None  # type: ignore[assignment]
        if use_on_demand_qmt_sync() and callable(ensure_daily_dataframe):
            kw = {}
            if on_demand_timeout_sec is not None:
                kw["timeout_sec"] = float(on_demand_timeout_sec)
            synced = ensure_daily_dataframe(stock_code, through_date=through_date, **kw)
            if synced is not None and not getattr(synced, "empty", True):
                return synced
            if df is not None and not getattr(df, "empty", True):
                logger.warning(
                    "[%s] daily_cache 偏旧且同步未就绪，暂用本地末日数据",
                    stock_code,
                )
                return df
            return None

    if df is not None and not getattr(df, "empty", True):
        return df
    if not allow_xtdata_fallback:
        return None
    logger.info("[%s] daily_cache 无数据，回退 xtdata", stock_code)
    return load_daily_xtdata_fallback(stock_code, through_date=through_date)
