# -*- coding: utf-8 -*-
"""持有第 1 日清仓：到点若当天已有其他卖出腿成交，则不卖。"""
from __future__ import annotations

from typing import Any, Iterable, Optional

_SELL_LEG_TYPES = ("single_sell", "breakthrough_sell", "best_sell")
_NOT_A_FILL = (
    "order_failed",
    "no_cash",
    "skipped",
    "order_below_min",
    "buy_block_window",
)


def other_sell_leg_executed(rules: Optional[Iterable[Any]], this_rule: Optional[dict]) -> bool:
    """同一任务里，除本条之外已有卖出腿真实成交。"""
    this_rule = this_rule if isinstance(this_rule, dict) else {}
    this_id = str(this_rule.get("id") or "")
    this_name = str(this_rule.get("name") or "")
    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        rid = str(rule.get("id") or "")
        if this_id and rid == this_id:
            continue
        if (not this_id) and this_name and str(rule.get("name") or "") == this_name:
            continue
        rtype = str(rule.get("type") or rule.get("rule_type") or "").strip()
        if rtype not in _SELL_LEG_TYPES:
            continue
        if not rule.get("executed"):
            continue
        reason = str(rule.get("executed_reason") or "").strip().lower()
        if reason in _NOT_A_FILL:
            continue
        vol = rule.get("executed_volume")
        if vol is not None and str(vol).strip() != "":
            try:
                if int(vol) <= 0:
                    continue
            except (TypeError, ValueError):
                pass
        return True
    return False
