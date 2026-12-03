# -*- coding: utf-8 -*-
"""策略身份：优先读 JSON 的 engine / profile，不用策略名里的「马总」「卖」来猜。

engine 为空时，只对下面这些固定 id 回退。不在表里的策略保持未识别，
不会因为名字像某一只就被带上。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

ENGINE_MZ1_BUY = "mz1_buy"
ENGINE_MZ1_SELL = "mz1_sell"
ENGINE_INTRADAY_NEXT_DAY_SELL = "intraday_next_day_sell"
ENGINE_INTRADAY_SURGE_SELL = "intraday_surge_sell"
ENGINE_INTRADAY_FIXED_CLEAR_SELL = "intraday_fixed_clear_sell"

PROFILE_MA_ELASTIC = "ma_elastic"
PROFILE_MA_SINGLE = "ma_single"
PROFILE_OPEN_ELASTIC = "open_elastic"
PROFILE_OPEN_SINGLE = "open_single"
PROFILE_STRENGTH_KEEP = "strength_keep"

# 固定 id。文件里写了 engine 时以文件为准，这张表只在字段空着时用。
_ID_FALLBACK = {
    "strategy_mz1_ma1020_half": (ENGINE_MZ1_BUY, PROFILE_MA_ELASTIC),
    "strategy_dacdcef1": (ENGINE_MZ1_BUY, PROFILE_MA_SINGLE),
    "strategy_79d8e0e3": (ENGINE_MZ1_BUY, PROFILE_OPEN_ELASTIC),
    "strategy_861152da": (ENGINE_MZ1_BUY, PROFILE_OPEN_SINGLE),
    "strategy_c4e8a17d": (ENGINE_MZ1_SELL, ""),
    "strategy_e7c2a91b": (ENGINE_MZ1_SELL, ""),
    "strategy_fd561fb3": (ENGINE_MZ1_SELL, ""),
    "strategy_5a1fa73f": (ENGINE_MZ1_SELL, ""),
    "strategy_a3ba2d4c": (ENGINE_MZ1_SELL, ""),
    "strategy_c28a378b": (ENGINE_INTRADAY_NEXT_DAY_SELL, ""),
    "strategy_33aa1c88": (ENGINE_INTRADAY_SURGE_SELL, ""),
    "strategy_9b4d2e71": (ENGINE_INTRADAY_FIXED_CLEAR_SELL, ""),
}

_FILE_CACHE: Dict[str, Tuple[float, str, str]] = {}


def _strategies_dir() -> Path:
    return (
        Path(__file__).resolve().parents[1]
        / "strategy_generator_app"
        / "config"
        / "strategies"
    )


def _read_file(strategy_id: str) -> Tuple[str, str]:
    sid = str(strategy_id or "").strip()
    if not sid:
        return "", ""
    path = _strategies_dir() / ("%s.json" % sid)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return "", ""
    cached = _FILE_CACHE.get(sid)
    if cached and cached[0] == mtime:
        return cached[1], cached[2]
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    eng = str(data.get("engine") or "").strip()
    prof = str(data.get("profile") or "").strip()
    _FILE_CACHE[sid] = (mtime, eng, prof)
    return eng, prof


def resolve_engine(
    *,
    strategy_id: Any = "",
    engine: Any = None,
    profile: Any = None,
) -> Tuple[str, str]:
    """返回 (engine, profile)。

    调用方已经拿到非空 engine 时直接用它（内存里未保存的修改优先）。
    否则读策略 JSON；字段仍空则只查固定 id。
    """
    if engine is not None and str(engine).strip():
        return str(engine).strip(), str(profile or "").strip()
    sid = str(strategy_id or "").strip()
    file_eng, file_prof = _read_file(sid)
    if file_eng:
        return file_eng, file_prof
    return _ID_FALLBACK.get(sid, ("", ""))


def uses_strength_keep(
    *,
    strategy_id: Any = "",
    engine: Any = None,
    profile: Any = None,
) -> bool:
    """强势留半只在 profile 写明时打开。代码里残留的常量不算。"""
    eng, prof = resolve_engine(
        strategy_id=strategy_id, engine=engine, profile=profile
    )
    return eng == ENGINE_MZ1_SELL and prof == PROFILE_STRENGTH_KEEP
