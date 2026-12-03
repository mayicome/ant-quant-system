# -*- coding: utf-8 -*-
"""东财 push2 现价，只给界面显示。下单仍用 QMT 行情。"""
from __future__ import annotations

from typing import Dict, Iterable, List

import requests

from utils.daily_cache_reader import to_full_stock_code

_URLS = (
    "https://push2.eastmoney.com/api/qt/ulist.np/get",
    "https://82.push2.eastmoney.com/api/qt/ulist.np/get",
    "https://7.push2.eastmoney.com/api/qt/ulist.np/get",
    "https://94.push2.eastmoney.com/api/qt/ulist.np/get",
)
_UT = "b2884a393a59ad64002292a3e90d46a5"
_FIELDS = "f2,f12,f13,f14,f15,f16,f17,f18"


def _session(trust_env: bool = False) -> requests.Session:
    """trust_env=False 直连；True 走系统代理（本机代理转发时更稳）。"""
    sess = requests.Session()
    sess.trust_env = bool(trust_env)
    sess.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
            ),
            "Referer": "https://quote.eastmoney.com/",
        }
    )
    return sess


def _secid(code: str) -> str:
    full = to_full_stock_code(code)
    num, _, market = full.partition(".")
    # 东财 secid：沪 1.代码，深/北 0.代码
    return ("1." if market == "SH" else "0.") + num


def _num(raw) -> float:
    try:
        if raw in (None, "", "-"):
            return 0.0
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def _tencent_symbol(full: str) -> str:
    num, _, market = full.partition(".")
    return {"SH": "sh", "SZ": "sz", "BJ": "bj"}.get(market, "sh") + num


def _fetch_tencent(fulls: List[str], timeout: float = 5.0) -> Dict[str, Dict[str, float]]:
    """腾讯 qt.gtimg.cn 兜底：直连稳定，且北交所 bj920xxx 可用。

    东财 push2 的 IPv4 直连常被掐、系统代理又会偶发 ProxyError，两条都断时
    这张网兜住，否则界面「9 字头」会整片空白。
    """
    out: Dict[str, Dict[str, float]] = {}
    if not fulls:
        return out
    sess = requests.Session()
    sess.trust_env = False
    sess.headers.update({"User-Agent": "Mozilla/5.0"})
    for i in range(0, len(fulls), 40):
        chunk = fulls[i : i + 40]
        url = "https://qt.gtimg.cn/q=" + ",".join(_tencent_symbol(c) for c in chunk)
        try:
            resp = sess.get(url, timeout=(2.0, max(float(timeout), 2.0)))
            resp.raise_for_status()
            text = resp.content.decode("gbk", errors="replace")
        except (OSError, ValueError, requests.RequestException):
            continue
        by_num = {c.split(".")[0]: c for c in chunk}
        for line in text.split(";"):
            if "~" not in line or "=" not in line:
                continue
            parts = line.split("=", 1)[1].strip().strip('"').split("~")
            if len(parts) < 35:
                continue
            num = str(parts[2] or "").zfill(6)
            full = by_num.get(num)
            if not full:
                continue
            price = _num(parts[3])
            if price <= 0:
                continue
            out[full] = {
                "price": price,
                "pre_close": _num(parts[4]),
                "open": _num(parts[5]),
                "high": _num(parts[33]),
                "low": _num(parts[34]),
                "name": str(parts[1] or "").strip(),
            }
    return out


def fetch_spot_quotes(codes: Iterable[str], timeout: float = 3.0) -> Dict[str, Dict[str, float]]:
    """返回 {完整代码: price/open/high/low/pre_close/name}。失败返回空字典。"""
    wanted: List[str] = []
    seen = set()
    secids = []
    for raw in codes:
        full = to_full_stock_code(str(raw or ""))
        num = full.split(".")[0]
        if not num.isdigit() or len(num) != 6 or full in seen:
            continue
        seen.add(full)
        wanted.append(full)
        secids.append(_secid(full))
    if not secids:
        return {}
    params = {
        "fltt": "2",
        "invt": "2",
        "fields": _FIELDS,
        "secids": ",".join(secids[:80]),
        "ut": _UT,
    }
    payload = None
    from contextlib import nullcontext

    from utils.http_ipv4 import as_timeout, prefer_ipv4

    to = as_timeout(timeout)
    # 直连（强制 IPv4）→ 走系统代理。东财 IPv4 直连时常 RemoteDisconnected，
    # 只靠直连会让整个界面取不到价；北交所票又没有 QMT 行情兜底，表现为「9 字头空白」。
    for trust_env in (False, True):
        sess = _session(trust_env)
        ctx = nullcontext() if trust_env else prefer_ipv4()
        with ctx:
            for url in _URLS:
                try:
                    resp = sess.get(url, params=params, timeout=to)
                    resp.raise_for_status()
                    body = resp.json()
                except (OSError, ValueError, requests.RequestException):
                    continue
                data = body.get("data") if isinstance(body, dict) else None
                if isinstance(data, dict) and isinstance(data.get("diff"), list) and data["diff"]:
                    payload = body
                    break
        if payload is not None:
            break
    # 东财全挂（payload 为空）时不能直接 return：下面还要用腾讯兜底，
    # 否则被掐网时界面整片没有现价、9 字头也补不上。
    data = payload.get("data") if isinstance(payload, dict) else None
    diff = data.get("diff") if isinstance(data, dict) else None
    by_num = {code.split(".")[0]: code for code in wanted}
    out: Dict[str, Dict[str, float]] = {}
    for row in diff if isinstance(diff, list) else []:
        if not isinstance(row, dict):
            continue
        num = str(row.get("f12") or "").zfill(6)
        full = by_num.get(num)
        if not full:
            continue
        price = _num(row.get("f2"))
        if price <= 0:
            continue
        out[full] = {
            "price": price,
            "high": _num(row.get("f15")),
            "low": _num(row.get("f16")),
            "open": _num(row.get("f17")),
            "pre_close": _num(row.get("f18")),
            "name": str(row.get("f14") or "").strip(),
        }
    # 东财一条都没拿到、或只拿到一部分时，腾讯补齐（东财全挂时这里就是全量再请求一次）
    missing = [c for c in wanted if c not in out]
    if missing:
        try:
            out.update(_fetch_tencent(missing, timeout=max(float(timeout), 3.0)))
        except Exception:
            pass
    return out
