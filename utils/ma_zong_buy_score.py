# -*- coding: utf-8 -*-
"""马总盘中买入打分（100 分制）。

把原来「硬门槛 + 软门槛一刀切」改成「统一打分 + 按分排序取前 N 只」。

实证依据（2026-10-27 ~ 11-23，284 笔资金加权，次日 10:30 卖，扣费 0.112%）：
  - 距当日最高 ≤1% 是断崖：≤0.5% +2.22%、0.5~1% +1.69%、1~1.5% -0.67%
  - 行业名次单调递减，断点在 20 名；概念名次不单调，只能做小幅加分/排除
  - 已涨停 -0.50%（未涨停 +0.75%）；20% 板 +0.77%（主板 -0.35%）
  - 流通市值 30~50 亿是最差区间（-1.59%），200~500 亿最好（+1.36%）
  - 前10日无大涨、价>MA5且MA20 两条方向与直觉相反，故不参与打分

实测：60 分线 + 每日 Top2 = +2.73%（剔除最好日 +2.35%，8/10 天正），
      现行规则 +1.71%；权重 ±30% 随机扰动 2000 次 100% 正收益。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_ROOT = Path(__file__).resolve().parents[1]
_CONFIG_PATH = _ROOT / "data" / "buy_score_config.json"

DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": True,
    # 合格线与每日买入上限
    "min_score": 60,
    "daily_max_buy": 2,
    # 四个维度满分
    "weights": {"position": 40, "sector": 30, "shape": 15, "cap": 15},
    # 位置分：距当日最高回落%（上限, 得分），按顺序命中即止，最后一项用 null 兜底
    "position_bands": [[0.5, 40], [1.0, 34], [2.0, 14], [3.0, 12], [5.0, 20], [None, 6]],
    # 板块分：行业名次（上限, 得分）
    "industry_bands": [[5, 30], [10, 24], [15, 19], [20, 15], [32, 8], [50, 3], [None, 0]],
    # 概念只做小幅加分（上限, 加分）
    "concept_bonus": [[30, 5], [50, 2]],
    # 形态分
    "shape": {"untouched_limit_up": 8, "board20": 7, "main": 2, "board20_threshold": 15.0},
    # 市值分：流通市值（亿，上限, 得分）
    "cap_bands": [[30, 8], [50, 0], [100, 6], [200, 9], [500, 15], [None, 11]],
}

_CFG_CACHE: Optional[Dict[str, Any]] = None


def _num(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # 过滤 NaN


def load_config(reload: bool = False) -> Dict[str, Any]:
    """读 data/buy_score_config.json，缺项用内置默认值补齐。"""
    global _CFG_CACHE
    if _CFG_CACHE is not None and not reload:
        return _CFG_CACHE
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # 深拷贝
    if _CONFIG_PATH.exists():
        try:
            disk = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(disk, dict):
                for k, v in disk.items():
                    if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                        cfg[k].update(v)
                    else:
                        cfg[k] = v
        except Exception:
            pass
    _CFG_CACHE = cfg
    return cfg


def _band_score(x: Optional[float], bands: Sequence[Sequence[Any]], default: float = 0.0) -> float:
    if x is None:
        return default
    for item in bands:
        cap, sc = item[0], item[1]
        if cap is None or x <= float(cap):
            return float(sc)
    return default


def extract_inputs(extra: Dict[str, Any], quote: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """从 scan 的 extra / quote 抽出打分所需原始量。"""
    extra = extra if isinstance(extra, dict) else {}
    quote = quote if isinstance(quote, dict) else {}

    price = _num(extra.get("当时最新价"))
    if price is None:
        price = _num(quote.get("price"))
    high = _num(extra.get("今日最高价"))
    if high is None:
        high = _num(quote.get("high"))

    pullback: Optional[float] = None
    if price is not None and high is not None and high > 0 and price > 0:
        pullback = max(0.0, (high - price) / high * 100.0)

    limit_pct = _num(extra.get("涨停幅度阈值"))
    if limit_pct is None:
        limit_pct = _num(extra.get("涨停幅度%"))

    untouched = extra.get("条件_当天未涨停过")
    if untouched is None:
        untouched = extra.get("未涨停")

    return {
        "pullback": pullback,
        "price": price,
        "high": high,
        "limit_pct": limit_pct,
        "untouched_limit_up": bool(untouched) if untouched is not None else None,
        "industry_rank": _num(extra.get("所属行业最高排名名次")),
        "concept_rank": _num(extra.get("所属概念最高排名名次")),
        "float_mv": _num(extra.get("流通市值_亿") if extra.get("流通市值_亿") not in (None, "") else quote.get("float_mv_yi")),
    }


def compute_score(extra: Dict[str, Any], quote: Optional[Dict[str, Any]] = None,
                  cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """返回总分与分项明细。任一项数据缺失时该项给保守分，不抛异常。"""
    cfg = cfg or load_config()
    w = cfg.get("weights") or {}
    inp = extract_inputs(extra, quote)

    s_pos = _band_score(inp["pullback"], cfg.get("position_bands") or [], default=0.0)

    ind = inp["industry_rank"]
    if ind is None:
        s_ind = 0.0
    else:
        s_ind = _band_score(ind, cfg.get("industry_bands") or [], default=0.0)
    s_con = 0.0
    if inp["concept_rank"] is not None:
        for cap, bonus in (cfg.get("concept_bonus") or []):
            if cap is None or inp["concept_rank"] <= float(cap):
                s_con = float(bonus)
                break
    s_sector = min(s_ind + s_con, float(w.get("sector") or 30))

    sh = cfg.get("shape") or {}
    s_shape = 0.0
    if inp["untouched_limit_up"]:
        s_shape += float(sh.get("untouched_limit_up") or 0)
    lim = inp["limit_pct"]
    if lim is not None:
        thr = float(sh.get("board20_threshold") or 15.0)
        s_shape += float(sh.get("board20") if lim > thr else sh.get("main") or 0)

    s_cap = _band_score(inp["float_mv"], cfg.get("cap_bands") or [], default=6.0)

    total = round(s_pos + s_sector + s_shape + s_cap, 1)
    return {
        "total": total,
        "part_position": round(s_pos, 1),
        "part_sector": round(s_sector, 1),
        "part_shape": round(s_shape, 1),
        "part_cap": round(s_cap, 1),
        "pullback": None if inp["pullback"] is None else round(inp["pullback"], 3),
        "industry_rank": None if inp["industry_rank"] is None else int(inp["industry_rank"]),
        "concept_rank": None if inp["concept_rank"] is None else int(inp["concept_rank"]),
        "float_mv": None if inp["float_mv"] is None else round(inp["float_mv"], 2),
        "limit_pct": None if inp["limit_pct"] is None else round(inp["limit_pct"], 2),
        "untouched_limit_up": inp["untouched_limit_up"],
        "min_score": float(cfg.get("min_score") or 60),
        "passed": total >= float(cfg.get("min_score") or 60),
    }


def rank_and_mark(rows: List[Dict[str, Any]], cfg: Optional[Dict[str, Any]] = None,
                  score_key: str = "buy_score") -> List[Dict[str, Any]]:
    """按总分降序排名；标记「买入序位」与「买入建议」。

    规则：只有 passed=True 的行参与排序；前 daily_max_buy 名标记为买入建议。
    不足 N 只时只标记实际合格数；一只都没有则全部不买（空仓）。
    """
    cfg = cfg or load_config()
    top_n = int(cfg.get("daily_max_buy") or 2)
    ranked = sorted(rows, key=lambda r: (-float(r.get(score_key) or 0), str(r.get("股票代码") or r.get("code") or "")))
    rank = 0
    for r in ranked:
        r["买入序位"] = ""
        r["买入建议"] = "否"
        if not r.get("buy_passed"):
            continue
        rank += 1
        r["买入序位"] = rank
        if rank <= top_n:
            r["买入建议"] = "是"
    return ranked


def format_decision(rows: List[Dict[str, Any]], cfg: Optional[Dict[str, Any]] = None) -> str:
    """生成一行可读的当日买入结论，供日志/界面展示。内部会先完成排名标记。"""
    cfg = cfg or load_config()
    top_n = int(cfg.get("daily_max_buy") or 2)
    if rows and not any(r.get("买入序位") for r in rows):
        rank_and_mark(rows, cfg)
    passed = [r for r in rows if r.get("buy_passed")]
    picks = [r for r in rows if r.get("买入建议") == "是"]
    head = "[买入打分] 候选=%d 合格(>=%.0f分)=%d 上限=%d → 建议买入 %d 只" % (
        len(rows), float(cfg.get("min_score") or 60), len(passed), top_n, len(picks))
    if not picks:
        hi = max((float(r.get("buy_score") or 0) for r in rows), default=0.0)
        return head + "（今日最高分 %.0f，未达合格线，空仓）" % hi
    parts = []
    for r in picks:
        parts.append("%s %s %.0f分[位%.0f 板%.0f 形%.0f 值%.0f]" % (
            str(r.get("股票代码") or r.get("code") or ""),
            str(r.get("股票名称") or r.get("name") or "")[:6],
            float(r.get("buy_score") or 0),
            float(r.get("buy_score_position") or 0),
            float(r.get("buy_score_sector") or 0),
            float(r.get("buy_score_shape") or 0),
            float(r.get("buy_score_cap") or 0),
        ))
    return head + "：" + " | ".join(parts)
