# -*- coding: utf-8 -*-
"""A 股代码 -> 市场后缀的唯一入口（零依赖，项目内 / 探针脚本均可安全导入）。

规则与 data/daily_cache 实际文件名一致（BJ 必须先判）：
  BJ：4/8/920 开头（北交所；920 是 2025 新代码段、9 开头，须先于 SH 判断）
  SH：5/6/9 开头（沪市 A 股 / ETF·基金 / 900 开头沪市 B 股）
  SZ：0/1/2/3 开头（深市）
  其余：默认 SZ（与历史 to_full_stock_code 行为一致）

注意：qmt_builtin/src 运行在大 QMT 的独立 python 环境，不能 import 本模块，
其内部同规则实现就地维护（见 ant_passorder / ant_rec_request / ant_seal_request）。
"""
from __future__ import annotations

import re

_SUFFIXES = ("SH", "SZ", "BJ")


def norm_code6(raw) -> str:
    """任意输入（6 位 / 920505.SZ / SH600000 前缀）-> 6 位数字代码。"""
    s = str(raw or "").strip().upper()
    if not s:
        return ""
    m = re.search(r"(\d{6})", s)
    if m:
        return m.group(1)
    digits = "".join(ch for ch in s if ch.isdigit())
    return digits[-6:].zfill(6) if digits else ""


def market_of(raw) -> str:
    """返回 SH / SZ / BJ；无法解析时返回空串。"""
    c6 = norm_code6(raw)
    if not c6:
        return ""
    if c6.startswith(("4", "8", "920")):
        return "BJ"
    # 9 开头里只有 920 是北交所（上面已拦），900 开头是沪市 B 股，仍归 SH
    if c6.startswith(("5", "6", "9")):
        return "SH"
    return "SZ"


def is_bse(raw) -> bool:
    """是否北交所（含 920 新代码段）。"""
    return market_of(raw) == "BJ"


def to_full_code(raw, *, canonical: bool = False) -> str:
    """转为带后缀的全代码，如 920505 -> 920505.BJ。

    canonical=False（默认）：输入已带合法后缀时原样返回，兼容旧调用。
    canonical=True：忽略输入后缀，一律按 6 位代码重算，用于纠正上游写错的
                    920xxx.SZ / 920xxx.SH（今早 9:30 前图形空白的根因）。
    """
    s = str(raw or "").strip().upper()
    if not s:
        return ""
    c6 = norm_code6(s)
    if not c6:
        return s
    if not canonical and "." in s:
        suf = s.rsplit(".", 1)[-1]
        if suf in _SUFFIXES:
            return "%s.%s" % (c6, suf)
    return "%s.%s" % (c6, market_of(c6))
