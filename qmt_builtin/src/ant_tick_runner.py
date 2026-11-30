# -*- coding: utf-8 -*-
"""Shadow 真突破 tick 状态机。"""

from typing import Any, Dict, List, Optional, Tuple

try:
    from ant_true_breakthrough_lite import (
        TRUE_BREAKTHROUGH_COND1_WINDOW_PRIOR_TICKS,
        evaluate_true_breakthrough_tick_with_detail,
        infer_tick_vol_to_shares_multiplier,
        is_breakthrough_break_above_trigger_tick,
        is_breakthrough_break_below_trigger_tick,
        is_breakthrough_buy_price_cross_tick,
        is_breakthrough_sell_price_cross_tick,
        normalize_true_breakthrough_cond1_mode,
        per_tick_trade_volumes_list,
        round_price_like_display,
        window_prior_ticks_from_seconds,
    )
except ImportError:
    from qmt_builtin.ant_true_breakthrough_lite import (
        TRUE_BREAKTHROUGH_COND1_WINDOW_PRIOR_TICKS,
        evaluate_true_breakthrough_tick_with_detail,
        infer_tick_vol_to_shares_multiplier,
        is_breakthrough_break_above_trigger_tick,
        is_breakthrough_break_below_trigger_tick,
        is_breakthrough_buy_price_cross_tick,
        is_breakthrough_sell_price_cross_tick,
        normalize_true_breakthrough_cond1_mode,
        per_tick_trade_volumes_list,
        round_price_like_display,
        window_prior_ticks_from_seconds,
    )

try:
    from ant_elastic_sell_lite import (
        compute_best_sell_fallback_from_rule,
        load_elastic_confirm_triple,
        resolve_limit_up_pre_close,
    )
except ImportError:
    try:
        from qmt_builtin.ant_elastic_sell_lite import (
            compute_best_sell_fallback_from_rule,
            load_elastic_confirm_triple,
            resolve_limit_up_pre_close,
        )
    except ImportError:
        compute_best_sell_fallback_from_rule = None  # type: ignore
        load_elastic_confirm_triple = None  # type: ignore
        resolve_limit_up_pre_close = None  # type: ignore

try:
    from ant_elastic_buy_lite import compute_best_buy_rebound_from_rule
except ImportError:
    try:
        from qmt_builtin.ant_elastic_buy_lite import compute_best_buy_rebound_from_rule
    except ImportError:
        compute_best_buy_rebound_from_rule = None  # type: ignore


try:
    from keep_half_utils import (
        as_float as _kh_as_float,
        classify_strength as _kh_classify_strength,
        eval_no_new_high as _kh_eval_no_new_high,
        rollover_and_update_high as _kh_rollover_and_update_high,
        tick_session_high as _kh_tick_session_high,
    )
except ImportError:
    try:
        from qmt_builtin.keep_half_utils import (  # type: ignore
            as_float as _kh_as_float,
            classify_strength as _kh_classify_strength,
            eval_no_new_high as _kh_eval_no_new_high,
            rollover_and_update_high as _kh_rollover_and_update_high,
            tick_session_high as _kh_tick_session_high,
        )
    except ImportError:
        _kh_as_float = None  # type: ignore
        _kh_classify_strength = None  # type: ignore
        _kh_eval_no_new_high = None  # type: ignore
        _kh_rollover_and_update_high = None  # type: ignore
        _kh_tick_session_high = None  # type: ignore

def _code6(stock_code: str) -> str:
    return (stock_code or "").strip().split(".")[0][:6]


def _light_row(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    out: Dict[str, Any] = {}
    cols = (
        "lastPrice", "last_price", "tradePrice", "matchPrice", "price", "last",
        "open", "openPrice", "open_price", "todayOpen",
        "high", "highPrice", "todayHigh",
        "low", "lowPrice", "todayLow",
        "amount", "volume", "lastVol", "tradeVol", "tradeVolume", "tickVol",
        "singleVol", "matchQty", "qty", "volume_delta", "cumVol", "totalVol", "dealVol",
        "askPrice", "askVol", "bidPrice", "bidVol", "timetag",
        "time", "stime", "timeStamp", "timestamp",
        "highLimit", "upperLimit", "limitUp", "lastClose", "preClose", "pre_close",
    )
    for c in cols:
        v = None
        if hasattr(raw, "get"):
            try:
                v = raw.get(c)
            except Exception:
                v = None
        if v is None:
            try:
                v = getattr(raw, c, None)
            except Exception:
                v = None
        if v is not None:
            out[c] = v
    return out


class _PrefixState:
    __slots__ = (
        "prev_row",
        "prev_last_price",
        "recent_rows",
        "recent_vols",
        "prefix_sum",
        "prefix_cnt",
        "vol_mul",
        "vol_mul_ready",
        "tick_buf",
        "break_below_done",
        "break_above_done",
        "done_task_ids",
    )

    def __init__(self, break_below_preset: bool = False, break_above_preset: bool = False) -> None:
        self.prev_row: Optional[Dict[str, Any]] = None
        self.prev_last_price: Optional[float] = None
        self.recent_rows: List[Dict[str, Any]] = []
        self.recent_vols: List[Optional[float]] = []
        self.prefix_sum = 0.0
        self.prefix_cnt = 0
        self.vol_mul = 100.0
        self.vol_mul_ready = False
        self.tick_buf: List[Dict[str, Any]] = []
        self.break_below_done = bool(break_below_preset)
        self.break_above_done = bool(break_above_preset)
        self.done_task_ids: set = set()


class ShadowTickRunner:
#  armed tasks +  dict shadow 

    def __init__(self, rules: Dict[str, Any], mode: str = "shadow") -> None:
        self.mode = str(mode or "shadow")
        self.trade_date = str(rules.get("trade_date") or "")
        self.tasks: List[Dict[str, Any]] = list(rules.get("tasks") or [])
        self._states: Dict[str, _PrefixState] = {}
        self._tasks_by_code: Dict[str, List[Dict[str, Any]]] = {}
        self._best_sell: Dict[str, Dict[str, Any]] = {}
        self._best_buy: Dict[str, Dict[str, Any]] = {}
        self._cage: Dict[str, Dict[str, Any]] = {}
        self._early: Dict[str, Dict[str, Any]] = {}
        self._keep_half: Dict[str, Dict[str, Any]] = {}
        # code -> (limit_up, pre_close)，供近板缩小弹性；tick 缺字段时沿用
        self._limit_cache: Dict[str, Tuple[float, float]] = {}
        self.early_order_enabled = bool(rules.get("early_order_enabled"))
        for t in self.tasks:
            code = str(t.get("stock_code") or "").strip().upper()
            if not code:
                continue
            self._tasks_by_code.setdefault(code, []).append(t)
            if code not in self._states:
                preset = bool(t.get("break_below_trigger_done"))
                preset_above = bool(t.get("break_above_trigger_done"))
                self._states[code] = _PrefixState(
                    break_below_preset=preset, break_above_preset=preset_above
                )

    def stock_codes(self) -> List[str]:
        return sorted(self._tasks_by_code.keys())

    def reload_rules(self, rules: Dict[str, Any]) -> Tuple[bool, bool]:
# docstring removed for QMT gbk loader
# docstring removed for QMT gbk loader
        old_codes = set(self.stock_codes())
        old_sig = self._tasks_signature()

        self.trade_date = str(rules.get("trade_date") or self.trade_date)
        self.tasks = list(rules.get("tasks") or [])
        self.early_order_enabled = bool(rules.get("early_order_enabled"))
        new_by_code: Dict[str, List[Dict[str, Any]]] = {}
        for t in self.tasks:
            code = str(t.get("stock_code") or "").strip().upper()
            if not code:
                continue
            new_by_code.setdefault(code, []).append(t)

        for code, task_list in new_by_code.items():
            preset = any(bool(x.get("break_below_trigger_done")) for x in task_list)
            preset_above = any(bool(x.get("break_above_trigger_done")) for x in task_list)
            st = self._states.get(code)
            if st is None:
                self._states[code] = _PrefixState(
                    break_below_preset=preset, break_above_preset=preset_above
                )
            else:
                if preset:
                    st.break_below_done = True
                if preset_above:
                    st.break_above_done = True

        for code in list(self._states.keys()):
            if code not in new_by_code:
                del self._states[code]

        self._tasks_by_code = new_by_code
        new_codes = set(self.stock_codes())
        new_sig = self._tasks_signature()
        tasks_changed = new_sig != old_sig
        codes_changed = old_codes != new_codes
        # 弹性状态：同票其它未成交腿在姐妹腿成交/sync 后必须保留峰值。
        # 仅当该 tid 已不在武装列表，且其股票也已完全离开订阅时才丢弃
        # （整票暂停/卸武装仍可按现有语义清空）。
        live_ids = {str(t.get("task_id") or "") for t in self.tasks}
        for tid in list(self._best_sell.keys()):
            if not tid or tid in live_ids:
                continue
            code = str((self._best_sell.get(tid) or {}).get("stock_code") or "").strip().upper()
            if code and code in new_codes:
                continue
            self._best_sell.pop(tid, None)
        for tid in list(self._best_buy.keys()):
            if not tid or tid in live_ids:
                continue
            code = str((self._best_buy.get(tid) or {}).get("stock_code") or "").strip().upper()
            if code and code in new_codes:
                continue
            self._best_buy.pop(tid, None)
        for tid in list(self._cage.keys()):
            if tid and tid not in live_ids:
                self._cage.pop(tid, None)
        for ekey in list(self._early.keys()):
            base = str(ekey).split("@g")[0]
            if base and base not in live_ids:
                self._early.pop(ekey, None)
        for k in list(self._keep_half.keys()):
            code = str((self._keep_half.get(k) or {}).get("stock_code") or "").strip().upper()
            if code and code in new_codes:
                continue
            self._keep_half.pop(k, None)
        # 从武装任务回填 cage_entered，并合并导出的弹性运行态（不降峰值、不清已触发）
        for t in self.tasks:
            tid = str(t.get("task_id") or "")
            if not tid:
                continue
            rtype = str(t.get("rule_type") or "")
            if rtype in ("cage_buy", "cage_sell") and bool(t.get("cage_entered")):
                st = self._cage_state(tid)
                st["entered"] = True
                st["kind"] = rtype
            if rtype == "best_sell":
                self._merge_best_sell_from_task(tid, t)
            elif rtype == "best_buy":
                self._merge_best_buy_from_task(tid, t)
            if t.get("keep_half_id") or t.get("scheduled_clear_mode") or t.get("holding_period_high"):
                self._seed_keep_half_from_task(t)
        return tasks_changed, codes_changed

    def hydrate_elastic_states(self, states: Optional[Dict[str, Any]]) -> None:
        if not isinstance(states, dict):
            return
        for tid, st in states.items():
            if not tid or not isinstance(st, dict):
                continue
            kind = str(st.get("kind") or "").strip()
            if not kind:
                if st.get("lowest_price") is not None and st.get("highest_price") is None:
                    kind = "best_buy"
                else:
                    kind = "best_sell"
            if kind == "keep_half" or str(tid).startswith("KH:"):
                self._merge_keep_half_state(str(tid), st)
            elif kind == "best_buy":
                self._merge_best_buy_state(str(tid), st)
            else:
                self._merge_best_sell_state(str(tid), st)

    def dump_elastic_states(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for tid, st in (self._best_sell or {}).items():
            if not tid or not isinstance(st, dict):
                continue
            row = dict(st)
            row["kind"] = "best_sell"
            out[str(tid)] = row
        for tid, st in (self._best_buy or {}).items():
            if not tid or not isinstance(st, dict):
                continue
            row = dict(st)
            row["kind"] = "best_buy"
            out[str(tid)] = row
        for kid, st in (self._keep_half or {}).items():
            if not kid or not isinstance(st, dict):
                continue
            row = dict(st)
            row["kind"] = "keep_half"
            out[str(kid)] = row
        return out

    def dump_done_task_ids(self) -> List[str]:
        ids = set()
        for st in (self._states or {}).values():
            try:
                ids.update(str(x) for x in (st.done_task_ids or set()))
            except Exception:
                pass
        return sorted(ids)

    def hydrate_done_task_ids(self, ids: Optional[List[Any]]) -> None:
        if not ids:
            return
        for tid in ids:
            t = str(tid or "").strip()
            if not t:
                continue
            for st in (self._states or {}).values():
                try:
                    st.done_task_ids.add(t)
                except Exception:
                    pass

    @staticmethod
    def _as_float_or_none(val: Any) -> Optional[float]:
        if val is None:
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    def _merge_best_sell_state(self, tid: str, incoming: Dict[str, Any], stock_code: str = "") -> None:
        """合并弹性卖状态：已触发不回退，最高价只升不降。"""
        if not tid or not isinstance(incoming, dict):
            return
        cur = self._best_sell.get(tid)
        if cur is None:
            cur = {
                "kind": "best_sell",
                "triggered": False,
                "highest_price": None,
                "tick_idx": 0,
                "highest_tick_idx": 0,
                "pullback_hit_count": 0,
            }
            self._best_sell[tid] = cur
        code = str(stock_code or incoming.get("stock_code") or cur.get("stock_code") or "").strip().upper()
        if code:
            cur["stock_code"] = code
        if bool(incoming.get("triggered")) or bool(cur.get("triggered")):
            cur["triggered"] = True
        in_high = self._as_float_or_none(incoming.get("highest_price"))
        cur_high = self._as_float_or_none(cur.get("highest_price"))
        if in_high is not None and (cur_high is None or in_high > cur_high):
            cur["highest_price"] = in_high
            try:
                cur["highest_tick_idx"] = int(incoming.get("highest_tick_idx") or cur.get("highest_tick_idx") or 0)
            except (TypeError, ValueError):
                pass
        try:
            in_tick = int(incoming.get("tick_idx") or 0)
            if in_tick > int(cur.get("tick_idx") or 0):
                cur["tick_idx"] = in_tick
        except (TypeError, ValueError):
            pass
        try:
            in_pb = int(incoming.get("pullback_hit_count") or 0)
            if in_pb > int(cur.get("pullback_hit_count") or 0):
                cur["pullback_hit_count"] = in_pb
        except (TypeError, ValueError):
            pass

    def _merge_best_buy_state(self, tid: str, incoming: Dict[str, Any], stock_code: str = "") -> None:
        """合并弹性买状态：已触发不回退，最低价只降不升。"""
        if not tid or not isinstance(incoming, dict):
            return
        cur = self._best_buy.get(tid)
        if cur is None:
            cur = {
                "kind": "best_buy",
                "triggered": False,
                "lowest_price": None,
                "tick_idx": 0,
                "lowest_tick_idx": 0,
                "rebound_hit_count": 0,
            }
            self._best_buy[tid] = cur
        code = str(stock_code or incoming.get("stock_code") or cur.get("stock_code") or "").strip().upper()
        if code:
            cur["stock_code"] = code
        if bool(incoming.get("triggered")) or bool(cur.get("triggered")):
            cur["triggered"] = True
        in_low = self._as_float_or_none(incoming.get("lowest_price"))
        cur_low = self._as_float_or_none(cur.get("lowest_price"))
        if in_low is not None and (cur_low is None or in_low < cur_low):
            cur["lowest_price"] = in_low
            try:
                cur["lowest_tick_idx"] = int(incoming.get("lowest_tick_idx") or cur.get("lowest_tick_idx") or 0)
            except (TypeError, ValueError):
                pass
        try:
            in_tick = int(incoming.get("tick_idx") or 0)
            if in_tick > int(cur.get("tick_idx") or 0):
                cur["tick_idx"] = in_tick
        except (TypeError, ValueError):
            pass
        try:
            in_rb = int(incoming.get("rebound_hit_count") or 0)
            if in_rb > int(cur.get("rebound_hit_count") or 0):
                cur["rebound_hit_count"] = in_rb
        except (TypeError, ValueError):
            pass

    def _merge_best_sell_from_task(self, tid: str, task: Dict[str, Any]) -> None:
        if not isinstance(task, dict):
            return
        self._merge_best_sell_state(
            tid,
            {
                "triggered": bool(task.get("triggered")),
                "highest_price": task.get("highest_price"),
                "highest_tick_idx": task.get("highest_tick_idx"),
                "tick_idx": task.get("tick_idx"),
                "pullback_hit_count": task.get("pullback_hit_count"),
                "stock_code": task.get("stock_code"),
            },
            stock_code=str(task.get("stock_code") or ""),
        )

    def _merge_best_buy_from_task(self, tid: str, task: Dict[str, Any]) -> None:
        if not isinstance(task, dict):
            return
        self._merge_best_buy_state(
            tid,
            {
                "triggered": bool(task.get("triggered")),
                "lowest_price": task.get("lowest_price"),
                "lowest_tick_idx": task.get("lowest_tick_idx"),
                "tick_idx": task.get("tick_idx"),
                "rebound_hit_count": task.get("rebound_hit_count"),
                "stock_code": task.get("stock_code"),
            },
            stock_code=str(task.get("stock_code") or ""),
        )

    def _best_buy_state(self, tid: str) -> Dict[str, Any]:
        st = self._best_buy.get(tid)
        if st is None:
            st = {
                "kind": "best_buy",
                "triggered": False,
                "lowest_price": None,
                "tick_idx": 0,
                "lowest_tick_idx": 0,
                "rebound_hit_count": 0,
            }
            self._best_buy[tid] = st
        return st

    def _best_sell_state(self, tid: str) -> Dict[str, Any]:
        st = self._best_sell.get(tid)
        if st is None:
            st = {
                "kind": "best_sell",
                "triggered": False,
                "highest_price": None,
                "tick_idx": 0,
                "highest_tick_idx": 0,
                "pullback_hit_count": 0,
            }
            self._best_sell[tid] = st
        return st

    @staticmethod
    def _keep_half_key(task: Dict[str, Any]) -> str:
        kid = str((task or {}).get("keep_half_id") or "").strip()
        if kid:
            return kid if kid.startswith("KH:") else ("KH:" + kid)
        code = str((task or {}).get("stock_code") or "").strip().upper()
        return "KH:%s" % (code or "unknown")

    def _merge_keep_half_state(self, key: str, incoming: Dict[str, Any]) -> None:
        if not key or not isinstance(incoming, dict):
            return
        cur = self._keep_half.get(key)
        if cur is None:
            cur = {
                "kind": "keep_half",
                "period_high": None,
                "period_high_prev": None,
                "no_new_high_streak": 0,
                "last_eval_date": "",
                "high_date": "",
                "keep_half_id": str(incoming.get("keep_half_id") or key),
                "stock_code": str(incoming.get("stock_code") or "").strip().upper(),
            }
            self._keep_half[key] = cur
        for fld in ("keep_half_id", "stock_code"):
            val = str(incoming.get(fld) or "").strip()
            if val and not cur.get(fld):
                cur[fld] = val
        try:
            inc_hp = float(incoming["period_high"]) if incoming.get("period_high") not in (None, "") else 0.0
        except (TypeError, ValueError):
            inc_hp = 0.0
        try:
            cur_hp = float(cur["period_high"]) if cur.get("period_high") not in (None, "") else 0.0
        except (TypeError, ValueError):
            cur_hp = 0.0
        if inc_hp > cur_hp:
            cur["period_high"] = inc_hp
        try:
            inc_prev = float(incoming["period_high_prev"]) if incoming.get("period_high_prev") not in (None, "") else 0.0
        except (TypeError, ValueError):
            inc_prev = 0.0
        try:
            cur_prev = float(cur["period_high_prev"]) if cur.get("period_high_prev") not in (None, "") else 0.0
        except (TypeError, ValueError):
            cur_prev = 0.0
        if inc_prev > cur_prev:
            cur["period_high_prev"] = inc_prev
        try:
            inc_st = int(incoming.get("no_new_high_streak") or 0)
            if inc_st > int(cur.get("no_new_high_streak") or 0):
                cur["no_new_high_streak"] = inc_st
        except (TypeError, ValueError):
            pass
        inc_date = str(incoming.get("high_date") or "").strip()
        if inc_date and (not cur.get("high_date") or inc_date > str(cur.get("high_date") or "")):
            cur["high_date"] = inc_date
        inc_eval = str(incoming.get("last_eval_date") or "").strip()
        if inc_eval and (not cur.get("last_eval_date") or inc_eval > str(cur.get("last_eval_date") or "")):
            cur["last_eval_date"] = inc_eval
        cur["kind"] = "keep_half"

    def _seed_keep_half_from_task(self, task: Dict[str, Any]) -> None:
        if not isinstance(task, dict):
            return
        key = self._keep_half_key(task)
        incoming = {
            "kind": "keep_half",
            "keep_half_id": str(task.get("keep_half_id") or key),
            "stock_code": str(task.get("stock_code") or "").strip().upper(),
            "period_high": task.get("holding_period_high") or task.get("highest_price"),
            "period_high_prev": task.get("holding_period_high") or task.get("highest_price"),
        }
        self._merge_keep_half_state(key, incoming)

    def _update_keep_half_high(self, task: Dict[str, Any], row: Dict[str, Any], last_price: float, today: str) -> Dict[str, Any]:
        key = self._keep_half_key(task)
        self._seed_keep_half_from_task(task)
        st = self._keep_half.get(key) or {}
        seed = 0.0
        if _kh_as_float is not None:
            seed = _kh_as_float(task.get("holding_period_high") or task.get("highest_price"))
            sess = _kh_tick_session_high(row, last_price) if _kh_tick_session_high is not None else last_price
            nxt = _kh_rollover_and_update_high(st, today=today, session_high=sess, seed_high=seed)
        else:
            nxt = dict(st)
        nxt["stock_code"] = str(task.get("stock_code") or nxt.get("stock_code") or "").strip().upper()
        nxt["keep_half_id"] = str(task.get("keep_half_id") or nxt.get("keep_half_id") or key)
        nxt["kind"] = "keep_half"
        self._keep_half[key] = nxt
        return nxt

    def _cage_state(self, tid: str) -> Dict[str, Any]:
        st = self._cage.get(tid)
        if st is None:
            st = {"kind": "", "entered": False}
            self._cage[tid] = st
        return st

    @staticmethod
    def _cage_inner_bounds(task: Dict[str, Any]):
        price_low = float(task.get("price_low") or 0)
        price_high = float(task.get("price_high") or 0)
        wt = float(task.get("wall_thickness") or 0)
        if wt <= 0:
            return price_low, price_high
        inner_low = price_low + wt
        inner_high = price_high - wt
        if inner_low > inner_high:
            mid = (price_low + price_high) / 2.0
            return mid, mid
        return inner_low, inner_high

    def dump_cage_states(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for tid, st in (self._cage or {}).items():
            if not tid or not isinstance(st, dict):
                continue
            if not bool(st.get("entered")):
                continue
            out[str(tid)] = {
                "kind": str(st.get("kind") or ""),
                "entered": True,
            }
        return out

    def hydrate_cage_states(self, states: Optional[Dict[str, Any]]) -> None:
        if not isinstance(states, dict):
            return
        for tid, st in states.items():
            if not tid or not isinstance(st, dict):
                continue
            if not bool(st.get("entered")):
                continue
            cst = self._cage_state(str(tid))
            cst["entered"] = True
            if st.get("kind"):
                cst["kind"] = str(st.get("kind") or "")

    def dump_early_states(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for ekey, st in (self._early or {}).items():
            if not ekey or not isinstance(st, dict):
                continue
            if not bool(st.get("active")):
                continue
            out[str(ekey)] = {
                "active": True,
                "task_id": str(st.get("task_id") or ""),
                "kind": str(st.get("kind") or ""),
                "price": float(st.get("price") or 0),
                "volume": int(st.get("volume") or 0),
                "grid_index": st.get("grid_index"),
                "user_order_id": str(st.get("user_order_id") or ""),
            }
        return out

    def hydrate_early_states(self, states: Optional[Dict[str, Any]]) -> None:
        if not isinstance(states, dict):
            return
        for ekey, st in states.items():
            if not ekey or not isinstance(st, dict):
                continue
            if not bool(st.get("active")):
                continue
            self._early[str(ekey)] = {
                "active": True,
                "task_id": str(st.get("task_id") or ""),
                "kind": str(st.get("kind") or ""),
                "price": float(st.get("price") or 0),
                "volume": int(st.get("volume") or 0),
                "grid_index": st.get("grid_index"),
                "user_order_id": str(st.get("user_order_id") or ""),
            }

    def clear_early_state(self, ekey: str) -> None:
        self._early.pop(str(ekey or ""), None)

    @staticmethod
    def _early_key(tid: str, grid_index: Optional[int] = None) -> str:
        if grid_index is not None:
            try:
                return "%s@g%d" % (tid, int(grid_index))
            except (TypeError, ValueError):
                pass
        return str(tid)

    def _early_eval(
        self,
        *,
        code: str,
        tid: str,
        rule_type: str,
        lp: float,
        target: float,
        vol: int,
        tick_time: str,
        grid_index: Optional[int] = None,
        early_enabled: Optional[bool] = None,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """提前挂单 FSM。返回 (events, skip_normal_hit)。"""
        events: List[Dict[str, Any]] = []
        use_early = (
            self.early_order_enabled if early_enabled is None else bool(early_enabled)
        )
        if not tid or target <= 0 or vol <= 0 or lp <= 0:
            return events, False
        ekey = self._early_key(tid, grid_index)
        est = self._early.get(ekey) or {}
        active = bool(est.get("active"))
        # 未开提前且无挂单：跳过；若已挂（active）仍处理撤/确认
        if not use_early and not active:
            return events, False
        is_buy = rule_type in ("single_buy", "grid_buy")
        diff_pct = abs((lp - target) / target) * 100.0
        direction_ok = (target < lp) if is_buy else (target > lp)

        if active:
            # 价差过大：撤单
            if diff_pct > 1.0:
                events.append(
                    self._event(
                        code,
                        "early_cancel",
                        tick_time,
                        target,
                        msg="\u63d0\u524d\u4e0b\u5355\u64a4\u5355",
                        task_id=tid,
                        last_price=lp,
                        max_volume=vol,
                        grid_index=grid_index,
                        detail="early_key=%s diff=%.3f%%" % (ekey, diff_pct),
                    )
                )
                self.clear_early_state(ekey)
                return events, True
            # 价格到达：确认（不再发追价单）
            reached = (lp <= target) if is_buy else (lp >= target)
            if reached:
                events.append(
                    self._event(
                        code,
                        "early_confirm",
                        tick_time,
                        target,
                        msg="\u63d0\u524d\u4e0b\u5355\u786e\u8ba4",
                        task_id=tid,
                        last_price=lp,
                        max_volume=vol,
                        grid_index=grid_index,
                        detail="early_key=%s" % ekey,
                    )
                )
                self.clear_early_state(ekey)
                return events, True
            # 挂单中，跳过常规触发
            return events, True

        # 未挂单：靠近且方向正确则提前挂（仅当前任务允许提前时）
        if use_early and diff_pct < 0.5 and direction_ok:
            uid = tid.replace(":", "_")
            if grid_index is not None:
                try:
                    uid = "%s_early_g%d" % (uid, int(grid_index))
                except (TypeError, ValueError):
                    uid = "%s_early" % uid
            else:
                uid = "%s_early" % uid
            self._early[ekey] = {
                "active": True,
                "task_id": tid,
                "kind": rule_type,
                "price": float(target),
                "volume": int(vol),
                "grid_index": grid_index,
                "user_order_id": uid,
            }
            events.append(
                self._event(
                    code,
                    "early_place",
                    tick_time,
                    target,
                    msg="\u63d0\u524d\u4e0b\u5355",
                    task_id=tid,
                    last_price=lp,
                    max_volume=vol,
                    grid_index=grid_index,
                    detail="early_key=%s uid=%s diff=%.3f%%" % (ekey, uid, diff_pct),
                )
            )
            return events, True
        return events, False

    def _tasks_signature(self) -> str:
        parts: List[str] = []
        for t in sorted(self.tasks, key=lambda x: str(x.get("task_id") or "")):
            parts.append(
                "|".join(
                    [
                        str(t.get("task_id") or ""),
                        str(t.get("stock_code") or ""),
                        str(t.get("rule_type") or ""),
                        str(t.get("trigger_price") or ""),
                        str(t.get("price_low") or ""),
                        str(t.get("price_high") or ""),
                        str(t.get("wall_thickness") or ""),
                        "1" if t.get("cage_entered") else "0",
                        str(t.get("start_price") or ""),
                        str(t.get("end_price") or ""),
                        str(t.get("num_grids") or ""),
                        str(t.get("volume_per_grid") or ""),
                        ",".join(str(x) for x in (t.get("executed_grids") or [])),
                        "1" if t.get("enabled") else "0",
                        "1" if t.get("require_break_below") else "0",
                        "1" if t.get("break_below_trigger_done") else "0",
                        "1" if t.get("require_break_above") else "0",
                        "1" if t.get("break_above_trigger_done") else "0",
                        str(t.get("true_breakthrough_cond1_mode") or ""),
                        str(t.get("max_volume") or ""),
                        "1" if t.get("early_order_enabled") else "0",
                        "1" if t.get("require_true_breakthrough") else "0",
                        "1" if t.get("require_break_below") else "0",
                    ]
                )
            )
        return ";".join(parts)

    def on_quote_dict(self, quote: Any) -> List[Dict[str, Any]]:
        if not isinstance(quote, dict):
            return []
        events: List[Dict[str, Any]] = []
        for stock_code, stock_data in quote.items():
            code = self._lookup_task_code(stock_code)
            if not code:
                continue
            row = _light_row(stock_data)
            if not row:
                continue
            events.extend(self._process_row(code, row))
        return events

    def on_row(self, stock_code: str, row: Dict[str, Any]) -> List[Dict[str, Any]]:
        code = self._lookup_task_code(stock_code)
        if not code:
            return []
        return self._process_row(code, _light_row(row))

    def _lookup_task_code(self, stock_code: str) -> str:
        code = str(stock_code or "").strip().upper()
        if not code:
            return ""
        if code in self._tasks_by_code:
            return code
        prefix = code.split(".")[0]
        if prefix in self._tasks_by_code:
            return prefix
        for k in self._tasks_by_code:
            if str(k).split(".")[0] == prefix:
                return str(k)
        return ""

    def evaluate_price_map(self, stocks: Any) -> List[Dict[str, Any]]:
        """用 results.stocks 快照判触发（tick 回调停掉时的兜底）。"""
        events: List[Dict[str, Any]] = []
        if not isinstance(stocks, dict):
            return events
        for raw_code, bucket in stocks.items():
            code = self._lookup_task_code(raw_code)
            if not code:
                continue
            if not isinstance(bucket, dict):
                continue
            try:
                lp = float(bucket.get("last_price") or 0)
            except (TypeError, ValueError):
                lp = 0.0
            if lp <= 0:
                continue
            row = {
                "lastPrice": lp,
                "last_price": lp,
                "open": float(bucket.get("today_open") or 0),
                "high": float(bucket.get("today_high") or 0),
                "low": float(bucket.get("today_low") or 0),
                "timetag": str(bucket.get("last_tick_time") or ""),
            }
            events.extend(self._process_row(code, row))
        return events

    def snapshot_results(self) -> Dict[str, Any]:
        try:
            from ant_rules_io import empty_results
        except ImportError:
            from qmt_builtin.ant_rules_io import empty_results

        out = empty_results(mode=self.mode, trade_date=self.trade_date)
        for code, st in self._states.items():
            out["stocks"][code] = {
                "last_price": float(st.prev_last_price or 0),
                "break_below_done": st.break_below_done,
                "done": bool(st.done_task_ids),
                "done_task_ids": sorted(st.done_task_ids),
                "events": [],
            }
        return out

    def _ensure_vol_mul(self, code: str, st: _PrefixState, row: Dict[str, Any]) -> None:
        if st.vol_mul_ready:
            return
        st.tick_buf.append(dict(row))
        if len(st.tick_buf) < 8:
            return
        try:
            import pandas as pd

            df = pd.DataFrame(st.tick_buf)
            st.vol_mul = float(infer_tick_vol_to_shares_multiplier(df))
        except Exception:
            vols = per_tick_trade_volumes_list(st.tick_buf, 100.0)
            st.vol_mul = 100.0 if any(v and v > 0 for v in vols) else 100.0
        st.vol_mul_ready = True

    def _advance_prefix(
        self,
        code: str,
        st: _PrefixState,
        row: Dict[str, Any],
        v_break: Optional[float],
    ) -> None:
        st.prev_row = dict(row)
        st.recent_rows = (st.recent_rows + [dict(row)])[-5:]
        if v_break is not None:
            keep = max(5, TRUE_BREAKTHROUGH_COND1_WINDOW_PRIOR_TICKS)
            st.recent_vols = (st.recent_vols + [float(v_break)])[-keep:]
        if v_break is not None and float(v_break) > 0:
            st.prefix_sum += float(v_break)
            st.prefix_cnt += 1

    def _single_tick_volume(
        self, st: _PrefixState, row: Dict[str, Any]
    ) -> Optional[float]:
        vols = per_tick_trade_volumes_list([row], st.vol_mul)
        if not vols:
            return None
        v = vols[0]
        return float(v) if v is not None else None

    @staticmethod
    def _grid_point_price(rule_type: str, start_price: float, end_price: float, num_grids: int, index: int) -> float:
        """与图表一致的网格点价格。"""
        n = int(num_grids or 0)
        i = int(index or 0)
        if n < 1:
            return float(start_price or 0)
        if i <= 0:
            return float(start_price or 0)
        if i >= n:
            return float(end_price or 0)
        # 中间点线性插值；精度由调用方再 round
        try:
            px = float(start_price) + (float(end_price) - float(start_price)) * float(i) / float(n)
        except Exception:
            px = float(start_price or 0)
        return px

    def _other_sell_leg_done(self, code: str, st: _PrefixState, exclude_tid: str) -> bool:
        """同代码已有单点/突破/弹性卖出任务结束，视为当天有腿成交。"""
        for task in self._tasks_by_code.get(code, []):
            tid = str(task.get("task_id") or "")
            if not tid or tid == str(exclude_tid or ""):
                continue
            if tid not in st.done_task_ids:
                continue
            if str(task.get("rule_type") or "") in (
                "single_sell",
                "breakthrough_sell",
                "best_sell",
            ):
                return True
        return False

    def _process_row(self, code: str, row: Dict[str, Any]) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        st = self._states[code]
        tasks = self._tasks_by_code.get(code, [])
        if not tasks:
            return events
        active = [
            t
            for t in tasks
            if t.get("enabled", True)
            and str(t.get("task_id") or "") not in st.done_task_ids
        ]
        if not active:
            return events

        self._ensure_vol_mul(code, st, row)
        lp = float(row.get("lastPrice") or row.get("last_price") or 0)
        if lp <= 0:
            return events

        v_break = self._single_tick_volume(st, row)
        tick_time = self._format_tick_time(self._tick_row_timetag(row))

        for task in active:
            tid = str(task.get("task_id") or "")
            rule_type = str(task.get("rule_type") or "breakthrough_buy").strip()

            # 定时清仓：到点后首笔有效 tick 一次性判定（现价 < 触发价则卖，否则跳过）
            if rule_type == "scheduled_clear":
                if not tid:
                    continue
                trigger = float(task.get("trigger_price") or 0)
                vol = int(task.get("max_volume") or 0)
                want_mkt = self._task_wants_market_clear(task)
                mode = str(task.get("scheduled_clear_mode") or "").strip()
                from datetime import datetime as _dt
                from datetime import time as _dt_time

                now = getattr(self, "_now_override", None) or _dt.now()
                today = str(self.trade_date or now.strftime("%Y-%m-%d"))[:10]
                if mode in ("strength_half_or_full", "no_new_high"):
                    self._update_keep_half_high(task, row, lp, today)
                if trigger <= 0 or vol <= 0:
                    continue
                eff = str(task.get("scheduled_clear_effective_date") or "").strip()
                if eff and eff != now.strftime("%Y-%m-%d"):
                    continue
                time_str = str(task.get("scheduled_clear_time") or "14:56:00").strip()
                try:
                    parts = [int(x) for x in time_str.split(":")]
                    while len(parts) < 3:
                        parts.append(0)
                    rule_time = _dt_time(parts[0], parts[1], parts[2])
                except Exception:
                    rule_time = _dt_time(14, 56, 0)
                cur = now.time()
                if cur < rule_time:
                    continue
                if task.get("clear_if_no_leg_filled") and self._other_sell_leg_done(
                    code, st, tid
                ):
                    events.append(
                        self._event(
                            code,
                            "scheduled_clear_skip",
                            tick_time,
                            trigger,
                            msg="day1 clear skipped: leg filled",
                            task_id=tid,
                            last_price=lp,
                            max_volume=vol,
                            use_market_order=want_mkt,
                            detail="clear_if_no_leg_filled",
                        )
                    )
                    st.done_task_ids.add(tid)
                    continue
                elapsed = (
                    cur.hour * 3600
                    + cur.minute * 60
                    + cur.second
                    - (rule_time.hour * 3600 + rule_time.minute * 60 + rule_time.second)
                )
                if elapsed > 300:
                    events.append(
                        self._event(
                            code,
                            "scheduled_clear_skip",
                            tick_time,
                            trigger,
                            msg="定时清仓超时",
                            task_id=tid,
                            last_price=lp,
                            max_volume=vol,
                            use_market_order=want_mkt,
                            detail="overdue elapsed=%ds" % int(elapsed),
                        )
                    )
                    st.done_task_ids.add(tid)
                    continue
                if mode in ("strength_half_or_full", "no_new_high"):
                    kh = self._keep_half.get(self._keep_half_key(task)) or {}
                    ev_extra = {
                        "keep_half_id": str(task.get("keep_half_id") or ""),
                        "period_high": kh.get("period_high"),
                        "period_high_prev": kh.get("period_high_prev"),
                        "cost_price": task.get("cost_price"),
                    }
                    try:
                        ev_extra["min_order_amount"] = float(task.get("min_order_amount") or 5000)
                    except (TypeError, ValueError):
                        ev_extra["min_order_amount"] = 5000.0
                    if mode == "strength_half_or_full":
                        cost = 0.0
                        try:
                            cost = float(task.get("cost_price") or 0)
                        except (TypeError, ValueError):
                            cost = 0.0
                        try:
                            profit_keep = float(task.get("profit_keep_pct") or 6)
                        except (TypeError, ValueError):
                            profit_keep = 6.0
                        try:
                            trail_pct = float(task.get("trail_pullback_pct") or 5)
                        except (TypeError, ValueError):
                            trail_pct = 5.0
                        if _kh_classify_strength is None:
                            cls = {
                                "strong": False,
                                "reason": "utils_missing",
                                "clear_volume_mode": "remaining",
                                "profit_pct": 0.0,
                                "pullback_pct": 0.0,
                                "period_high": kh.get("period_high"),
                            }
                        else:
                            cls = _kh_classify_strength(
                                lp, cost, kh.get("period_high"), profit_keep, trail_pct
                            )
                        if lp < trigger:
                            ev = self._event(
                                code,
                                "scheduled_clear_hit",
                                tick_time,
                                trigger,
                                msg="到期强弱留半或清仓",
                                task_id=tid,
                                last_price=lp,
                                max_volume=vol,
                                use_market_order=want_mkt,
                                detail="mode=strength strong=%s reason=%s lp=%.4f hp=%s" % (
                                    cls.get("strong"),
                                    cls.get("reason"),
                                    lp,
                                    cls.get("period_high"),
                                ),
                            )
                            ev["clear_volume_mode"] = cls.get("clear_volume_mode") or "remaining"
                            ev.update({k: v for k, v in ev_extra.items() if v is not None and v != ""})
                            ev["profit_pct"] = cls.get("profit_pct")
                            ev["pullback_pct"] = cls.get("pullback_pct")
                            ev["strength_reason"] = cls.get("reason")
                            events.append(ev)
                        else:
                            events.append(
                                self._event(
                                    code,
                                    "scheduled_clear_skip",
                                    tick_time,
                                    trigger,
                                    msg="定时清仓价不满足",
                                    task_id=tid,
                                    last_price=lp,
                                    max_volume=vol,
                                    use_market_order=want_mkt,
                                    detail="price_not_met lp=%.4f >= trig=%.4f" % (lp, trigger),
                                )
                            )
                        st.done_task_ids.add(tid)
                        continue
                    # no_new_high
                    try:
                        need_days = int(task.get("no_new_high_days") or 3)
                    except (TypeError, ValueError):
                        need_days = 3
                    already = str(kh.get("last_eval_date") or "") == today
                    if already:
                        evr = {
                            "streak": int(kh.get("no_new_high_streak") or 0),
                            "is_new_high": False,
                            "should_clear": False,
                            "reason": "already_eval_today",
                            "need_days": need_days,
                        }
                    elif _kh_eval_no_new_high is None:
                        evr = {
                            "streak": int(kh.get("no_new_high_streak") or 0),
                            "is_new_high": False,
                            "should_clear": False,
                            "reason": "utils_missing",
                            "need_days": need_days,
                        }
                    else:
                        evr = _kh_eval_no_new_high(
                            kh.get("period_high"),
                            kh.get("period_high_prev"),
                            kh.get("no_new_high_streak") or 0,
                            need_days,
                        )
                        kh["no_new_high_streak"] = evr.get("streak") or 0
                        kh["last_eval_date"] = today
                        self._keep_half[self._keep_half_key(task)] = kh
                    ev_extra["no_new_high_streak"] = evr.get("streak")
                    ev_extra["no_new_high_reason"] = evr.get("reason")
                    if evr.get("should_clear") and lp < trigger:
                        ev = self._event(
                            code,
                            "scheduled_clear_hit",
                            tick_time,
                            trigger,
                            msg="连续不创新高清仓",
                            task_id=tid,
                            last_price=lp,
                            max_volume=vol,
                            use_market_order=want_mkt,
                            detail="mode=no_new_high streak=%s need=%s" % (
                                evr.get("streak"), evr.get("need_days")
                            ),
                        )
                        ev["clear_volume_mode"] = "remaining"
                        ev.update({k: v for k, v in ev_extra.items() if v is not None and v != ""})
                        events.append(ev)
                    else:
                        ev = self._event(
                            code,
                            "scheduled_clear_skip",
                            tick_time,
                            trigger,
                            msg="连续不创新高未达天数" if not evr.get("should_clear") else "定时清仓价不满足",
                            task_id=tid,
                            last_price=lp,
                            max_volume=vol,
                            use_market_order=want_mkt,
                            detail="mode=no_new_high reason=%s streak=%s lp=%.4f" % (
                                evr.get("reason"), evr.get("streak"), lp
                            ),
                        )
                        ev.update({k: v for k, v in ev_extra.items() if v is not None and v != ""})
                        events.append(ev)
                    st.done_task_ids.add(tid)
                    continue
                if lp < trigger:
                    events.append(
                        self._event(
                            code,
                            "scheduled_clear_hit",
                            tick_time,
                            trigger,
                            msg="定时清仓触发",
                            task_id=tid,
                            last_price=lp,
                            max_volume=vol,
                            use_market_order=want_mkt,
                            detail="lp=%.4f < trig=%.4f" % (lp, trigger),
                        )
                    )
                else:
                    events.append(
                        self._event(
                            code,
                            "scheduled_clear_skip",
                            tick_time,
                            trigger,
                            msg="定时清仓价不满足",
                            task_id=tid,
                            last_price=lp,
                            max_volume=vol,
                            use_market_order=want_mkt,
                            detail="price_not_met lp=%.4f >= trig=%.4f" % (lp, trigger),
                        )
                    )
                st.done_task_ids.add(tid)
                continue

            # 网格：每 tick 最多触发一个未执行点位（与图表一致）
            if rule_type in ("grid_buy", "grid_sell"):
                if not tid:
                    continue
                start_price = float(task.get("start_price") or 0)
                end_price = float(task.get("end_price") or 0)
                num_grids = int(task.get("num_grids") or 2)
                vol = int(task.get("volume_per_grid") or task.get("max_volume") or 0)
                if start_price <= 0 or end_price <= 0 or num_grids < 1 or vol <= 0:
                    continue
                executed = set()
                for x in task.get("executed_grids") or []:
                    try:
                        executed.add(int(x))
                    except (TypeError, ValueError):
                        pass
                # 内存里已触发的点位也排除
                for i in range(num_grids + 1):
                    if ("%s@g%d" % (tid, i)) in st.done_task_ids:
                        executed.add(i)
                for i in range(num_grids + 1):
                    if i in executed:
                        continue
                    gp = self._grid_point_price(rule_type, start_price, end_price, num_grids, i)
                    try:
                        gp = round_price_like_display(_code6(code), gp)
                    except Exception:
                        gp = float(gp)
                    early_ev, skip_hit = self._early_eval(
                        code=code,
                        tid=tid,
                        rule_type=rule_type,
                        lp=lp,
                        target=float(gp),
                        vol=vol,
                        tick_time=tick_time,
                        grid_index=i,
                        early_enabled=task.get(
                            "early_order_enabled", self.early_order_enabled
                        ),
                    )
                    events.extend(early_ev)
                    if skip_hit:
                        if any(e.get("type") == "early_confirm" for e in early_ev):
                            st.done_task_ids.add("%s@g%d" % (tid, i))
                            if len(executed) + 1 >= num_grids + 1:
                                st.done_task_ids.add(tid)
                        break
                    hit = (lp <= gp) if rule_type == "grid_buy" else (lp >= gp)
                    if not hit:
                        continue
                    ev_type = "grid_buy_hit" if rule_type == "grid_buy" else "grid_sell_hit"
                    msg = (
                        "\u7f51\u683c\u4e70\u5165\u89e6\u53d1"
                        if rule_type == "grid_buy"
                        else "\u7f51\u683c\u5356\u51fa\u89e6\u53d1"
                    )
                    events.append(
                        self._event(
                            code,
                            ev_type,
                            tick_time,
                            gp,
                            msg=msg,
                            task_id=tid,
                            last_price=lp,
                            max_volume=vol,
                            grid_index=i,
                            detail="grid_index=%d px=%.4f" % (i, gp),
                        )
                    )
                    st.done_task_ids.add("%s@g%d" % (tid, i))
                    if len(executed) + 1 >= num_grids + 1:
                        st.done_task_ids.add(tid)
                    break
                continue

            # 笼子：先进内区间，再破端点触发（与图表一致）
            if rule_type in ("cage_buy", "cage_sell"):
                if not tid:
                    continue
                price_low = float(task.get("price_low") or 0)
                price_high = float(task.get("price_high") or 0)
                if price_low <= 0 or price_high <= price_low:
                    continue
                vol = int(task.get("max_volume") or 0)
                if vol <= 0:
                    continue
                inner_low, inner_high = self._cage_inner_bounds(task)
                cst = self._cage_state(tid)
                cst["kind"] = rule_type
                entered = bool(cst.get("entered")) or bool(task.get("cage_entered"))

                # 开盘价在内区间内：视为已进入（与回测一致）
                if not entered:
                    open_px = float(
                        row.get("open")
                        or row.get("openPrice")
                        or row.get("open_price")
                        or row.get("todayOpen")
                        or 0
                    )
                    if open_px > 0 and inner_low < open_px < inner_high:
                        entered = True
                        cst["entered"] = True

                if inner_low < lp < inner_high:
                    if not entered:
                        cst["entered"] = True
                        events.append(
                            self._event(
                                code,
                                "cage_entered",
                                tick_time,
                                inner_low,
                                msg="\u7b3c\u5b50\uff1a\u8fdb\u5165\u5185\u533a\u95f4",
                                task_id=tid,
                                last_price=lp,
                                detail="low=%.4f high=%.4f" % (inner_low, inner_high),
                            )
                        )
                    continue

                if not (entered or bool(cst.get("entered"))):
                    continue
                cst["entered"] = True

                if rule_type == "cage_buy":
                    if lp <= inner_low or lp >= price_high:
                        endpoint = "low" if lp <= inner_low else "high"
                        endpoint_px = inner_low if endpoint == "low" else price_high
                        events.append(
                            self._event(
                                code,
                                "cage_buy_hit",
                                tick_time,
                                endpoint_px,
                                msg="\u7b3c\u5b50\u4e70\u5165\u89e6\u53d1",
                                task_id=tid,
                                last_price=lp,
                                max_volume=vol,
                                executed_endpoint=endpoint,
                                detail="endpoint=%s px=%.4f" % (endpoint, endpoint_px),
                            )
                        )
                        st.done_task_ids.add(tid)
                        self._cage.pop(tid, None)
                else:
                    if lp <= price_low or lp >= inner_high:
                        endpoint = "low" if lp <= price_low else "high"
                        endpoint_px = price_low if endpoint == "low" else inner_high
                        events.append(
                            self._event(
                                code,
                                "cage_sell_hit",
                                tick_time,
                                endpoint_px,
                                msg="\u7b3c\u5b50\u5356\u51fa\u89e6\u53d1",
                                task_id=tid,
                                last_price=lp,
                                max_volume=vol,
                                executed_endpoint=endpoint,
                                detail="endpoint=%s px=%.4f" % (endpoint, endpoint_px),
                            )
                        )
                        st.done_task_ids.add(tid)
                        self._cage.pop(tid, None)
                continue

            trig = float(task.get("trigger_price") or 0)
            if trig <= 0:
                continue

            # 单点买入：现价 <= 触发价（与主程序图表一致）
            # 开盘买入扩展：wait_unseal=涨停开盘等开板后触发
            if rule_type == "single_buy":
                vol = int(task.get("max_volume") or 0)
                wait_unseal = bool(task.get("wait_unseal"))
                if wait_unseal:
                    try:
                        from core.rule_activation import (
                            first_ask_volume,
                            is_limit_up_sealed,
                        )
                    except Exception:
                        first_ask_volume = None  # type: ignore
                        is_limit_up_sealed = None  # type: ignore
                    lu = float(task.get("limit_up") or trig or 0)
                    if first_ask_volume is not None:
                        ask_vol = int(first_ask_volume(row) or 0)
                    else:
                        raw_av = row.get("askVol") or row.get("askVolume")
                        if isinstance(raw_av, (list, tuple)) and raw_av:
                            try:
                                ask_vol = int(raw_av[0] or 0)
                            except (TypeError, ValueError):
                                ask_vol = 0
                        else:
                            try:
                                ask_vol = int(raw_av or 0)
                            except (TypeError, ValueError):
                                ask_vol = 0
                    if is_limit_up_sealed is not None:
                        sealed = bool(is_limit_up_sealed(lp, lu, ask_vol))
                    else:
                        sealed = lu > 0 and lp + 1e-9 >= lu - 0.011 and ask_vol <= 0
                    if sealed:
                        continue
                    order_px = lu if lu > 0 else trig
                    if order_px <= 0 or lp > order_px + 1e-9:
                        continue
                    events.append(
                        self._event(
                            code,
                            "single_buy_hit",
                            tick_time,
                            order_px,
                            msg="开盘买入-涨停等开板",
                            task_id=tid,
                            last_price=lp,
                            max_volume=vol,
                        )
                    )
                    if tid:
                        st.done_task_ids.add(tid)
                    continue

                early_ev, skip_hit = self._early_eval(
                    code=code,
                    tid=tid,
                    rule_type=rule_type,
                    lp=lp,
                    target=trig,
                    vol=vol,
                    tick_time=tick_time,
                    early_enabled=task.get(
                        "early_order_enabled", self.early_order_enabled
                    ),
                )
                events.extend(early_ev)
                if skip_hit:
                    if any(e.get("type") == "early_confirm" for e in early_ev) and tid:
                        st.done_task_ids.add(tid)
                    continue
                if lp <= trig:
                    msg = (
                        "开盘买入-卖一"
                        if task.get("open_buy_ask")
                        else "\u5355\u70b9\u4e70\u5165\u89e6\u53d1"
                    )
                    events.append(
                        self._event(
                            code,
                            "single_buy_hit",
                            tick_time,
                            trig,
                            msg=msg,
                            task_id=tid,
                            last_price=lp,
                            max_volume=vol,
                        )
                    )
                    if tid:
                        st.done_task_ids.add(tid)
                continue

            # 单点卖出：现价 >= 触发价（与主程序图表一致）
            if rule_type == "single_sell":
                vol = int(task.get("max_volume") or 0)
                want_mkt = self._task_wants_market_clear(task)
                early_ev, skip_hit = self._early_eval(
                    code=code,
                    tid=tid,
                    rule_type=rule_type,
                    lp=lp,
                    target=trig,
                    vol=vol,
                    tick_time=tick_time,
                    early_enabled=task.get(
                        "early_order_enabled", self.early_order_enabled
                    ),
                )
                events.extend(early_ev)
                if skip_hit:
                    if any(e.get("type") == "early_confirm" for e in early_ev) and tid:
                        st.done_task_ids.add(tid)
                    continue
                if lp >= trig:
                    events.append(
                        self._event(
                            code,
                            "single_sell_hit",
                            tick_time,
                            trig,
                            msg="\u5355\u70b9\u5356\u51fa\u89e6\u53d1",
                            task_id=tid,
                            last_price=lp,
                            max_volume=vol,
                            use_market_order=want_mkt,
                        )
                    )
                    if tid:
                        st.done_task_ids.add(tid)
                continue

            # 突破卖出：现价 < 触发价即卖（不要求先上破）。
            if rule_type == "breakthrough_sell":
                r_lp = round_price_like_display(_code6(code), lp)
                r_trig = round_price_like_display(_code6(code), trig)
                if r_lp < r_trig:
                    events.append(
                        self._event(
                            code,
                            "breakthrough_sell_hit",
                            tick_time,
                            trig,
                            msg="\u7a81\u7834\u5356\u51fa\u89e6\u53d1",
                            task_id=tid,
                            last_price=lp,
                            max_volume=int(task.get("max_volume") or 0),
                        )
                    )
                    if tid:
                        st.done_task_ids.add(tid)
                continue

            # 弹性买入：跌破触发价 → 跟踪最低价 → 反弹确认买入
            if rule_type == "best_buy":
                if compute_best_buy_rebound_from_rule is None:
                    continue
                if not tid:
                    continue
                if load_elastic_confirm_triple is None:
                    continue
                bbt = self._best_buy_state(tid)
                bbt["tick_idx"] = int(bbt.get("tick_idx") or 0) + 1
                try:
                    cfg_confirm, cfg_cooldown, cfg_dyn = load_elastic_confirm_triple()
                except Exception:
                    cfg_confirm, cfg_cooldown, cfg_dyn = 4, 2, 1
                _r_confirm = task.get("confirm_ticks")
                _r_cool = task.get("cooldown_after_extreme_ticks")
                confirm_ticks = int(cfg_confirm) if _r_confirm is None else int(_r_confirm)
                cooldown_ticks = int(cfg_cooldown) if _r_cool is None else int(_r_cool)
                if confirm_ticks < 0:
                    confirm_ticks = 2
                if confirm_ticks == 0:
                    confirm_ticks = 1
                if cooldown_ticks < 0:
                    cooldown_ticks = 0
                _r_dyn = task.get("dynamic_thresholds")
                if _r_dyn is not None:
                    try:
                        cfg_dyn = int(_r_dyn)
                    except (TypeError, ValueError):
                        pass

                triggered = bool(bbt.get("triggered"))
                lowest_price = bbt.get("lowest_price")
                try:
                    lowest_price = float(lowest_price) if lowest_price is not None else None
                except (TypeError, ValueError):
                    lowest_price = None

                # 图表：严格 < 触发价开始追踪
                if lp < trig:
                    bbt["stock_code"] = code
                    if not triggered:
                        seed = lp
                        for cand in (bbt.get("lowest_price"), task.get("lowest_price")):
                            fv = self._as_float_or_none(cand)
                            if fv is not None and fv > 0 and (seed is None or fv < seed):
                                seed = fv
                        bbt["triggered"] = True
                        bbt["lowest_price"] = seed
                        bbt["lowest_tick_idx"] = int(bbt["tick_idx"])
                        bbt["rebound_hit_count"] = 0
                        events.append(
                            self._event(
                                code,
                                "best_buy_arm",
                                tick_time,
                                trig,
                                msg="\u5f39\u6027\u4e70\u5165\uff1a\u5f00\u59cb\u8ffd\u8e2a\u6700\u4f4e\u4ef7",
                                task_id=tid,
                                last_price=lp,
                            )
                        )
                        continue
                    if lowest_price is None or lp < lowest_price:
                        bbt["lowest_price"] = lp
                        bbt["lowest_tick_idx"] = int(bbt["tick_idx"])
                        bbt["rebound_hit_count"] = 0
                        continue

                if triggered and lowest_price is not None and lowest_price > 0:
                    rule_like = {
                        "trigger_price": trig,
                        "rise_percent": (float(task.get("rise_percent")) if task.get("rise_percent") is not None and task.get("rise_percent") != "" else 0.3),
                        "rise_scale": task.get("rise_scale"),
                        "max_rise_percent": task.get("max_rise_percent"),
                        "dynamic_thresholds": cfg_dyn,
                    }
                    _eff, target_price = compute_best_buy_rebound_from_rule(
                        float(lowest_price),
                        rule_like,
                        cfg_dyn=int(cfg_dyn),
                    )
                    lowest_idx = int(bbt.get("lowest_tick_idx") or 0)
                    if lowest_idx > 0 and (int(bbt["tick_idx"]) - lowest_idx) <= cooldown_ticks:
                        continue
                    hit = lp >= float(target_price) and lp > float(lowest_price)
                    if hit:
                        cnt = int(bbt.get("rebound_hit_count") or 0) + 1
                        bbt["rebound_hit_count"] = cnt
                        if cnt < confirm_ticks:
                            continue
                        events.append(
                            self._event(
                                code,
                                "best_buy_hit",
                                tick_time,
                                trig,
                                msg="\u5f39\u6027\u4e70\u5165\u89e6\u53d1",
                                task_id=tid,
                                last_price=lp,
                                max_volume=int(task.get("max_volume") or 0),
                                detail="low=%.4f target=%.4f" % (lowest_price, target_price),
                            )
                        )
                        if tid:
                            st.done_task_ids.add(tid)
                        # 命中后只记 done，保留最低价。门闩或下单失败解锁后带着原峰值重试。
                    else:
                        if bbt.get("rebound_hit_count"):
                            bbt["rebound_hit_count"] = 0
                continue

            # 弹性卖出：上破触发价 → 跟踪最高价 → 回落确认卖出
            if rule_type == "best_sell":
                if compute_best_sell_fallback_from_rule is None:
                    continue
                if not tid:
                    continue
                bst = self._best_sell_state(tid)
                bst["tick_idx"] = int(bst.get("tick_idx") or 0) + 1
                try:
                    cfg_confirm, cfg_cooldown, _cfg_dyn = load_elastic_confirm_triple()
                except Exception:
                    cfg_confirm, cfg_cooldown = 4, 2
                _r_confirm = task.get("confirm_ticks")
                _r_cool = task.get("cooldown_after_extreme_ticks")
                confirm_ticks = int(cfg_confirm) if _r_confirm is None else int(_r_confirm)
                cooldown_ticks = int(cfg_cooldown) if _r_cool is None else int(_r_cool)
                if confirm_ticks < 0:
                    confirm_ticks = 2
                if confirm_ticks == 0:
                    confirm_ticks = 1
                if cooldown_ticks < 0:
                    cooldown_ticks = 0

                triggered = bool(bst.get("triggered"))
                highest_price = bst.get("highest_price")
                try:
                    highest_price = float(highest_price) if highest_price is not None else None
                except (TypeError, ValueError):
                    highest_price = None

                if lp > trig:
                    bst["stock_code"] = code
                    if not triggered:
                        # 假重装时保留已跟踪峰值（姐妹腿成交 sync 后常见）
                        seed = lp
                        for cand in (highest_price, task.get("highest_price"), bst.get("highest_price")):
                            fv = self._as_float_or_none(cand)
                            if fv is not None and fv > seed:
                                seed = fv
                        bst["triggered"] = True
                        bst["highest_price"] = seed
                        bst["highest_tick_idx"] = int(bst["tick_idx"])
                        bst["pullback_hit_count"] = 0
                        events.append(
                            self._event(
                                code,
                                "best_sell_arm",
                                tick_time,
                                trig,
                                msg="\u5f39\u6027\u5356\u51fa\uff1a\u5f00\u59cb\u8ffd\u8e2a\u6700\u9ad8\u4ef7",
                                task_id=tid,
                                last_price=lp,
                            )
                        )
                        continue
                    if highest_price is None or lp > highest_price:
                        bst["highest_price"] = lp
                        bst["highest_tick_idx"] = int(bst["tick_idx"])
                        bst["pullback_hit_count"] = 0
                        continue

                if triggered and highest_price is not None and highest_price > 0:
                    meta = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
                    stock_name = str(
                        task.get("stock_name")
                        or meta.get("stock_name")
                        or meta.get("rule_name")
                        or ""
                    )
                    if resolve_limit_up_pre_close is not None:
                        limit_up, pre_close = resolve_limit_up_pre_close(
                            code,
                            row,
                            stock_name=stock_name,
                            cache=self._limit_cache,
                        )
                    else:
                        limit_up = float(
                            row.get("highLimit")
                            or row.get("upperLimit")
                            or row.get("limitUp")
                            or 0
                        )
                        pre_close = float(
                            row.get("lastClose")
                            or row.get("preClose")
                            or row.get("pre_close")
                            or 0
                        )
                    rule_like = {
                        "trigger_price": trig,
                        "drop_percent": float(task.get("drop_percent") or 2.5),
                        "room_blend_start": task.get("room_blend_start"),
                        "pullback_price": task.get("pullback_price"),
                        "dynamic_thresholds": task.get("dynamic_thresholds"),
                    }
                    eff_drop, target_price = compute_best_sell_fallback_from_rule(
                        float(highest_price),
                        rule_like,
                        limit_up=limit_up,
                        pre_close=pre_close,
                    )
                    highest_idx = int(bst.get("highest_tick_idx") or 0)
                    if highest_idx > 0 and (int(bst["tick_idx"]) - highest_idx) <= cooldown_ticks:
                        continue
                    hit = lp <= float(target_price) and lp < float(highest_price)
                    if hit:
                        cnt = int(bst.get("pullback_hit_count") or 0) + 1
                        bst["pullback_hit_count"] = cnt
                        if cnt < confirm_ticks:
                            continue
                        events.append(
                            self._event(
                                code,
                                "best_sell_hit",
                                tick_time,
                                trig,
                                msg="\u5f39\u6027\u5356\u51fa\u89e6\u53d1",
                                task_id=tid,
                                last_price=lp,
                                max_volume=int(task.get("max_volume") or 0),
                                detail=(
                                    "high=%.4f target=%.4f eff_drop=%.3f%% lu=%.2f pc=%.2f"
                                    % (
                                        highest_price,
                                        target_price,
                                        float(eff_drop or 0),
                                        float(limit_up or 0),
                                        float(pre_close or 0),
                                    )
                                ),
                            )
                        )
                        if tid:
                            st.done_task_ids.add(tid)
                        # 命中后只记 done，保留最高价。门闩或下单失败解锁后带着原峰值重试。
                    else:
                        if bst.get("pullback_hit_count"):
                            bst["pullback_hit_count"] = 0
                continue

            # 突破买入（默认）：跌破 → 上穿 → 真突破
            if rule_type not in ("breakthrough_buy", ""):
                continue

            # 价格带硬pass：监控带内真突破；深位或买入参考价>MA5作废（不改普通突破路径）
            try:
                band_lo = float(task.get("band_low") or 0)
                band_hi = float(task.get("band_high") or 0)
            except (TypeError, ValueError):
                band_lo, band_hi = 0.0, 0.0
            if band_lo > 0 and band_hi >= band_lo:
                if not (band_lo <= float(lp) <= band_hi):
                    continue
                cond1_mode = normalize_true_breakthrough_cond1_mode(
                    task.get("true_breakthrough_cond1_mode") or "window"
                )
                lookback_prior = None
                try:
                    if task.get("true_breakthrough_window_sec") is not None:
                        lookback_prior = window_prior_ticks_from_seconds(
                            task.get("true_breakthrough_window_sec")
                        )
                except Exception:
                    lookback_prior = None
                avg_before = (
                    (st.prefix_sum / st.prefix_cnt) if st.prefix_cnt > 0 else None
                )
                ok, msg, detail, metrics = evaluate_true_breakthrough_tick_with_detail(
                    code,
                    row,
                    st.prev_row,
                    st.vol_mul,
                    avg_before,
                    v_break,
                    (st.recent_rows + [row])[-5:],
                    recent_vols=st.recent_vols,
                    cond1_mode=cond1_mode,
                    lookback_prior=lookback_prior,
                )
                if not ok:
                    # 带内未过真突破：继续盯
                    continue
                try:
                    accept_lo = task.get("band_accept_low")
                    if accept_lo is None or str(accept_lo).strip() == "":
                        accept_lo = task.get("accept_band_low")
                    accept_lo = float(accept_lo) if accept_lo is not None and str(accept_lo).strip() != "" else None
                except (TypeError, ValueError):
                    accept_lo = None
                # 买入参考价：卖一(+1跳)，与回测成交预估一致；死卡硬上沿=band_high(MA5)
                buy_ref = float(lp)
                try:
                    ask_raw = row.get("askPrice") if isinstance(row, dict) else None
                    if isinstance(ask_raw, (list, tuple)) and ask_raw:
                        ask0 = float(ask_raw[0] or 0)
                    else:
                        ask0 = float(ask_raw or 0) if ask_raw is not None else 0.0
                    if ask0 > 0:
                        code6 = _code6(code)
                        slip = 0.001 if str(code6).startswith("688") else 0.01
                        prec = 3 if str(code6).startswith("688") else 2
                        buy_ref = round(ask0 + slip, prec)
                except (TypeError, ValueError):
                    buy_ref = float(lp)
                hp_detail = None
                if accept_lo is not None and float(lp) + 1e-12 < float(accept_lo):
                    hp_detail = (
                        f"首次真突破放弃: 现价={float(lp):.2f}<有效下沿={float(accept_lo):.2f}"
                        f"（监控带[{band_lo:.2f},{band_hi:.2f}]）; {detail}"
                    )
                elif band_hi > 0 and float(buy_ref) > float(band_hi) + 1e-12:
                    hp_detail = (
                        f"首次真突破放弃: 买入参考价={float(buy_ref):.2f}>硬上沿MA5={float(band_hi):.2f}"
                        f"（现价={float(lp):.2f}，监控带[{band_lo:.2f},{band_hi:.2f}]）; {detail}"
                    )
                if hp_detail:
                    events.append(
                        self._event(
                            code,
                            "tb_fail",
                            tick_time,
                            trig,
                            msg="band_hard_pass",
                            detail=hp_detail,
                            metrics=metrics,
                            task_id=tid,
                            last_price=lp,
                            max_volume=int(task.get("max_volume") or task.get("volume") or 0),
                        )
                    )
                    if tid:
                        st.done_task_ids.add(tid)
                    continue
                events.append(
                    self._event(
                        code,
                        "tb_pass",
                        tick_time,
                        trig,
                        msg=msg,
                        detail=(
                            f"价格带量价买入: 现价={float(lp):.2f} "
                            f"带=[{band_lo:.2f},{band_hi:.2f}]; {detail}"
                        ),
                        metrics=metrics,
                        task_id=tid,
                        last_price=lp,
                        max_volume=int(task.get("max_volume") or task.get("volume") or 0),
                    )
                )
                if tid:
                    st.done_task_ids.add(tid)
                continue

            if bool(task.get("require_break_below")) and not st.break_below_done:
                if bool(task.get("break_below_trigger_done")):
                    st.break_below_done = True
                elif is_breakthrough_break_below_trigger_tick(
                    code, lp, trig, st.prev_last_price
                ):
                    st.break_below_done = True
                    events.append(
                        self._event(
                            code,
                            "break_below",
                            tick_time,
                            trig,
                            msg="\u8dcc\u7834\u89e6\u53d1\u4ef7",
                            task_id=tid,
                        )
                    )

            # 须先跌破=True：前价<=触发且最新>触发；False：有前价且最新>触发
            crossed = is_breakthrough_buy_price_cross_tick(
                code,
                lp,
                trig,
                st.prev_last_price,
                require_upward_cross=bool(task.get("require_break_below")),
            )
            if crossed:
                # 未要求真突破：上穿/站上即买（与图表 require_tb=False 一致）
                require_tb = True
                if "require_true_breakthrough" in task:
                    require_tb = bool(task.get("require_true_breakthrough"))
                if not require_tb:
                    events.append(
                        self._event(
                            code,
                            "tb_pass",
                            tick_time,
                            trig,
                            msg="\u7a81\u7834\u4e70\u5165",
                            detail="no_true_breakthrough_required",
                            task_id=tid,
                            last_price=lp,
                            max_volume=int(task.get("max_volume") or 0),
                        )
                    )
                    if tid:
                        st.done_task_ids.add(tid)
                else:
                    cond1_mode = normalize_true_breakthrough_cond1_mode(
                        task.get("true_breakthrough_cond1_mode")
                    )
                    avg_before = (
                        (st.prefix_sum / st.prefix_cnt) if st.prefix_cnt > 0 else None
                    )
                    ok, msg, detail, metrics = evaluate_true_breakthrough_tick_with_detail(
                        code,
                        row,
                        st.prev_row,
                        st.vol_mul,
                        avg_before,
                        v_break,
                        (st.recent_rows + [row])[-5:],
                        recent_vols=st.recent_vols,
                        cond1_mode=cond1_mode,
                    )
                    events.append(
                        self._event(
                            code,
                            "tb_pass" if ok else "tb_fail",
                            tick_time,
                            trig,
                            msg=msg,
                            detail=detail,
                            metrics=metrics,
                            task_id=tid,
                            last_price=lp,
                            max_volume=int(task.get("max_volume") or 0),
                        )
                    )
                    if tid:
                        st.done_task_ids.add(tid)

        self._advance_prefix(code, st, row, v_break)
        st.prev_last_price = lp
        return events

    @staticmethod
    def _format_tick_time(raw: Any) -> str:
        """格式化 tick 时间 → HH:MM:SS。

        支持：
        - '20240620 14:13:30' / '2024-06-20 14:13:30' / ISO
        - '14:13:30'
        - '20240620141330' / '20240620 141330'（无冒号）
        - unix 秒(10位) / 毫秒(13位)（部分 QMT 全推只给 time 不给 timetag）
        """
        if raw is None:
            return ""
        s = str(raw).strip()
        if not s:
            return ""
        digits_only = s.isdigit() or (
            s[0] in "+-" and s[1:].replace(".", "", 1).isdigit()
        )
        if digits_only:
            try:
                n = float(s)
                abs_n = abs(n)
                # 10 位秒 / 13 位毫秒；14+ 位是 YYYYMMDDHHMMSS，走下面
                nd = "".join(c for c in s if c.isdigit())
                if len(nd) in (10, 13) or (1e9 < abs_n < 2e10) or (1e12 < abs_n < 2e13):
                    if abs_n > 1e12:
                        n = n / 1000.0
                    if 1e9 < abs(n) < 2e10:
                        from datetime import datetime as _dt

                        return _dt.fromtimestamp(n).strftime("%H:%M:%S")
            except Exception:
                pass
        # "20240620 14:13:30" / "2024-06-20 14:13:30" / "2024-06-20T14:13:30"
        if " " in s or "T" in s:
            try:
                part = s.replace("T", " ").split()[-1]
                if len(part) >= 8 and part[2] == ":":
                    return part[:8]
                # "141330" / "141330000"
                digits = "".join(c for c in part if c.isdigit())
                if len(digits) >= 6:
                    return "%s:%s:%s" % (digits[0:2], digits[2:4], digits[4:6])
            except Exception:
                pass
        if len(s) >= 8 and s[2] == ":":
            return s[:8]
        # "20240620141330" / 纯数字时分秒
        digits = "".join(c for c in s if c.isdigit())
        if len(digits) >= 14:
            return "%s:%s:%s" % (digits[8:10], digits[10:12], digits[12:14])
        if len(digits) == 6:
            return "%s:%s:%s" % (digits[0:2], digits[2:4], digits[4:6])
        return ""

    @staticmethod
    def _tick_row_timetag(row: Dict[str, Any]) -> Any:
        """优先官方 timetag；直播回调常只有 time/stime，缺则兜底以免 last_tick_time 冻住。"""
        if not isinstance(row, dict):
            return None
        for key in ("timetag", "time", "stime", "timeStamp", "timestamp"):
            v = row.get(key)
            if v is None or str(v).strip() == "":
                continue
            return v
        return None

    @staticmethod
    def _event(
        code: str,
        kind: str,
        tick_time: str,
        trigger_price: float,
        *,
        msg: str = "",
        detail: str = "",
        metrics: Optional[Dict[str, Any]] = None,
        task_id: str = "",
        last_price: float = 0.0,
        max_volume: int = 0,
        executed_endpoint: str = "",
        grid_index: Optional[int] = None,
        use_market_order: bool = False,
    ) -> Dict[str, Any]:
        ev: Dict[str, Any] = {
            "stock_code": code,
            "type": kind,
            "tick_time": tick_time,
            "trigger_price": float(trigger_price),
            "msg": msg,
        }
        if task_id:
            ev["task_id"] = task_id
        if last_price > 0:
            ev["last_price"] = float(last_price)
        if max_volume > 0:
            ev["max_volume"] = int(max_volume)
        if executed_endpoint:
            ev["executed_endpoint"] = str(executed_endpoint)
        if grid_index is not None:
            try:
                ev["grid_index"] = int(grid_index)
            except (TypeError, ValueError):
                pass
        if detail:
            ev["detail"] = detail
        if metrics:
            ev["metrics"] = {
                k: metrics.get(k)
                for k in (
                    "cond1",
                    "cond2",
                    "cond3",
                    "passed",
                    "ratio_cond1",
                    "ask_bid_ratio_cond2",
                    "ratio_cond3",
                )
            }
        if use_market_order:
            ev["use_market_order"] = True
        return ev

    @staticmethod
    def _task_wants_market_clear(task: Any) -> bool:
        """武装任务是否要求涨停即清仓/定时清仓走市价。开板突破卖除外。"""
        if not isinstance(task, dict):
            return False
        if not task.get("use_market_order"):
            return False
        rtype = str(task.get("rule_type") or "")
        if rtype not in ("single_sell", "scheduled_clear"):
            return False
        meta = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
        names = "%s %s" % (task.get("strategy_name") or "", meta.get("rule_name") or "")
        if "开板突破卖" in names:
            return False
        return True
