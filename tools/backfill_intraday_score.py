# -*- coding: utf-8 -*-
"""给历史盘中候选落盘 CSV 补「买入评分」等 12 列（与 12/03 之后的新档同口径）。

背景
----
12/03 起落盘表新增 12 列：买入评分/评分_合格/买入序位/买入建议/评分_位置/
评分_板块/评分_形态/评分_市值/距当日最高回落%/今日最高价/涨停价/涨停幅度%。
12/03 之前的档只有 39 列，勾「只买打分」时会被跳过。

「今日最高价」用新浪 1 分钟线聚合到该落盘时点（含该分钟），已用 12/03 的 1440 档
逐笔验证 18/18 吻合（差 ≤0.01，四舍五入）。涨停价/阈值复刻
`tools/_rule_src_ma_zong_logic2._limit_up_price / _limit_up_pct`。

用法
----
    python tools/backfill_intraday_score.py --verify 2026-12-03   # 只比对，不写
    python tools/backfill_intraday_score.py --dates 2026-12-01,2026-12-02
    python tools/backfill_intraday_score.py --dates 2026-12-01 --dry-run
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import shutil
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils.ma_zong_buy_score import compute_score, load_config  # noqa: E402
from utils.ma_zong_candidate_dump import CSV_COLUMNS  # noqa: E402
from utils.http_ipv4 import prefer_ipv4  # noqa: E402

CAND_DIR = ROOT / "data" / "ma_zong_intraday_candidates"
CACHE_DIR = ROOT / "data" / "_sina_minute"
DAILY_DIR = ROOT / "data" / "daily_cache"

SINA_URL = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
HEADERS = {"User-Agent": "Mozilla/5.0"}

NEW_COLS = [
    "买入评分", "评分_合格", "买入序位", "买入建议",
    "评分_位置", "评分_板块", "评分_形态", "评分_市值",
    "距当日最高回落%", "今日最高价", "涨停价", "涨停幅度%",
]

_session: Optional[requests.Session] = None
_minute_cache: Dict[str, List[Dict[str, Any]]] = {}


def _sess() -> requests.Session:
    global _session
    if _session is None:
        s = requests.Session()
        s.trust_env = False
        _session = s
    return _session


def _sym(code6: str) -> str:
    c = str(code6).strip()
    if c[:1] in ("6", "9"):
        return "sh" + c
    if c[:1] in ("4", "8") or c.startswith("920"):
        return "bj" + c
    return "sz" + c


def _fetch_minute(code6: str) -> List[Dict[str, Any]]:
    """新浪 1 分钟线，最近约 4 个交易日；带磁盘缓存。"""
    if code6 in _minute_cache:
        return _minute_cache[code6]
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cp = CACHE_DIR / ("%s.json" % code6)
    if cp.exists():
        try:
            data = json.loads(cp.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                _minute_cache[code6] = data
                return data
        except Exception:
            pass
    data: List[Dict[str, Any]] = []
    for attempt in range(3):
        try:
            with prefer_ipv4():
                r = _sess().get(
                    SINA_URL,
                    params={"symbol": _sym(code6), "scale": "1", "ma": "no", "datalen": "1023"},
                    timeout=15,
                    headers=HEADERS,
                )
            txt = (r.text or "").strip()
            if txt.startswith("["):
                data = json.loads(txt)
                break
        except Exception:
            time.sleep(0.6 * (attempt + 1))
    if data:
        try:
            cp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    _minute_cache[code6] = data
    time.sleep(0.12)
    return data


def _parse_ymd(s: Any) -> Optional[str]:
    """兼容 2026-12-01 / 2026/12/3 / 20261201 → 20261201。"""
    t = str(s or "").strip().replace("/", "-")
    if len(t) == 8 and t.isdigit():
        return t
    parts = t.split("-")
    if len(parts) != 3:
        return None
    try:
        return "%04d%02d%02d" % (int(parts[0]), int(parts[1]), int(parts[2]))
    except (TypeError, ValueError):
        return None


def _high_upto(code6: str, ymd: str, clock: str) -> Optional[float]:
    """该日截至 clock（含）的分钟最高价。"""
    bars = _fetch_minute(code6)
    d10 = "%s-%s-%s" % (ymd[:4], ymd[4:6], ymd[6:8])
    hi = None
    for b in bars:
        day = str(b.get("day") or "")
        if not day.startswith(d10):
            continue
        if day[11:16] > clock:
            continue
        try:
            v = float(b.get("high"))
        except (TypeError, ValueError):
            continue
        if hi is None or v > hi:
            hi = v
    return hi


def _pre_close(code6: str, ymd: str) -> Optional[float]:
    """前一交易日收盘：优先 daily_cache，其次分钟线。"""
    suffix = "SH" if code6[:1] in ("6", "9") else ("BJ" if (code6[:1] in ("4", "8") or code6.startswith("920")) else "SZ")
    p = DAILY_DIR / ("%s.%s.csv" % (code6, suffix))
    if p.exists():
        try:
            rows = list(csv.DictReader(io.StringIO(p.read_text(encoding="utf-8-sig"))))
            prev = None
            for r in rows:
                d = str(r.get("date") or "")[:10]
                if not d or d >= "%s-%s-%s" % (ymd[:4], ymd[4:6], ymd[6:8]):
                    continue
                prev = r
            if prev:
                return float(prev["close"])
        except Exception:
            pass
    # 兜底：分钟线里该日之前最后一根 close
    bars = _fetch_minute(code6)
    last = None
    for b in bars:
        day = str(b.get("day") or "")
        if day[:10] < "%s-%s-%s" % (ymd[:4], ymd[4:6], ymd[6:8]):
            last = b
    if last:
        try:
            return float(last["close"])
        except (TypeError, ValueError):
            return None
    return None


def _limit_pct(code6: str, name: str) -> float:
    c = str(code6).strip()
    if c.startswith(("300", "301", "688", "689")):
        return 20.0
    if c.startswith(("8", "4")) or c.startswith("920"):
        return 30.0
    # 2026-07-06 起 ST 也按 10%（与 _limit_up_pct 一致）
    return 10.0


def _fmt_int(v: Any) -> str:
    if v is None or v == "":
        return ""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    return str(int(f)) if f.is_integer() else str(f)


def _fmt_num(v: Any, nd: int) -> str:
    if v is None or v == "":
        return ""
    try:
        return str(round(float(v), nd))
    except (TypeError, ValueError):
        return ""


def score_rows(rows: List[Dict[str, str]], cfg: Dict[str, Any]) -> List[Dict[str, str]]:
    """原地补 12 列并排序，返回新列表。"""
    for r in rows:
        code6 = str(r.get("股票代码") or "").strip()
        name = str(r.get("股票名称") or "")
        clock = str(r.get("落盘时钟") or "").strip()
        ymd = _parse_ymd(r.get("选股日")) or ""
        try:
            price = float(r.get("当时最新价") or "")
        except (TypeError, ValueError):
            price = None
        try:
            pct = float(r.get("硬_当时涨跌幅%") or "")
        except (TypeError, ValueError):
            pct = None

        high = _high_upto(code6, ymd, clock) if (code6 and ymd) else None
        pre = _pre_close(code6, ymd) if (code6 and ymd) else None
        lim = _limit_pct(code6, name) if code6 else None
        lu = round(pre * (1.0 + lim / 100.0), 2) if (pre and lim) else None

        untouched = None
        if lu is not None:
            touched = False
            if pct is not None and lim is not None and pct >= lim * 0.99:
                touched = True
            if price is not None and price + 1e-6 >= lu:
                touched = True
            if high is not None and high + 1e-6 >= lu - 0.01:
                touched = True
            untouched = not touched

        extra = {
            "当时最新价": price,
            "今日最高价": high,
            "涨停幅度阈值": lim,
            "条件_当天未涨停过": untouched,
            "所属行业最高排名名次": r.get("所属行业最高排名名次"),
            "所属概念最高排名名次": r.get("所属概念最高排名名次"),
            "流通市值_亿": r.get("流通市值_亿"),
        }
        sc = compute_score(extra, {"price": price, "high": high}, cfg)

        r["买入评分"] = _fmt_int(sc.get("total"))
        r["评分_合格"] = "是" if sc.get("passed") else "否"
        r["评分_位置"] = _fmt_int(sc.get("part_position"))
        r["评分_板块"] = _fmt_int(sc.get("part_sector"))
        r["评分_形态"] = _fmt_int(sc.get("part_shape"))
        r["评分_市值"] = _fmt_int(sc.get("part_cap"))
        r["距当日最高回落%"] = _fmt_num(sc.get("pullback"), 3)
        r["今日最高价"] = _fmt_num(high, 2)
        r["涨停价"] = _fmt_num(lu, 2)
        r["涨停幅度%"] = _fmt_int(lim)

    rows.sort(
        key=lambda r: (
            -float(r.get("买入评分") or 0),
            0 if r.get("满足全部软门槛") == "是" else 1,
            str(r.get("股票代码") or ""),
        )
    )
    top_n = int(cfg.get("daily_max_buy") or 2)
    rank = 0
    for r in rows:
        r["买入序位"] = ""
        r["买入建议"] = "否"
        if r.get("评分_合格") != "是":
            continue
        rank += 1
        r["买入序位"] = str(rank)
        if rank <= top_n:
            r["买入建议"] = "是"
    return rows


def read_csv(path: Path) -> List[Dict[str, str]]:
    raw = path.read_bytes()
    txt = None
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            txt = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if txt is None:
        raise RuntimeError("decode failed: %s" % path)
    return list(csv.DictReader(io.StringIO(txt)))


def write_csv(path: Path, rows: List[Dict[str, str]]) -> None:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(CSV_COLUMNS), extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: r.get(k, "") for k in CSV_COLUMNS})
    path.write_text(buf.getvalue(), encoding="utf-8-sig", newline="")


def list_clocks(day: str) -> List[str]:
    out = []
    for p in sorted(CAND_DIR.glob("%s_*.csv" % day)):
        if p.stem.endswith("_meta"):
            continue
        out.append(p)
    return out


def verify(day: str) -> None:
    cfg = load_config(reload=True)
    paths = list_clocks(day)
    print("验证 %s：%d 个时点" % (day, len(paths)))
    total = ok = 0
    for p in paths:
        rows = read_csv(p)
        before = [dict(r) for r in rows]
        after = score_rows(rows, cfg)
        key = lambda r: str(r.get("股票代码") or "")
        bmap = {key(r): r for r in before}

        def same(a: Any, b: Any) -> bool:
            if str(a or "").strip() == str(b or "").strip():
                return True
            try:
                return abs(float(a) - float(b)) < 1e-6
            except (TypeError, ValueError):
                return False

        for r in after:
            b = bmap.get(key(r))
            if not b:
                continue
            total += 1
            fields = ["买入评分", "评分_合格", "评分_位置", "评分_板块", "评分_形态", "评分_市值",
                      "今日最高价", "涨停价", "涨停幅度%", "距当日最高回落%"]
            if all(same(b.get(f), r.get(f)) for f in fields):
                ok += 1
            else:
                print("  差异 %s %s: 原=%s 新=%s" % (
                    p.name, key(r),
                    [b.get(f) for f in fields], [r.get(f) for f in fields]))
    print("结果：%d/%d 行完全一致" % (ok, total))


def backfill(dates: List[str], dry_run: bool) -> None:
    cfg = load_config(reload=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = CAND_DIR / ("_bak_before_score_%s" % stamp)
    if not dry_run:
        bak.mkdir(parents=True, exist_ok=True)
    for day in dates:
        paths = list_clocks(day)
        print("== %s：%d 个时点" % (day, len(paths)))
        for p in paths:
            rows = read_csv(p)
            if not rows:
                print("  跳过空文件 %s" % p.name)
                continue
            n = len(rows)
            rows = score_rows(rows, cfg)
            passed = sum(1 for r in rows if r.get("评分_合格") == "是")
            picks = [r for r in rows if r.get("买入建议") == "是"]
            top = "、".join(
                "%s %s %s分" % (r.get("股票代码"), str(r.get("股票名称"))[:4], r.get("买入评分"))
                for r in picks
            ) or "空仓"
            print("  %s n=%d 合格=%d 建议=%s" % (p.name, n, passed, top))
            if dry_run:
                continue
            if not (bak / p.name).exists():
                shutil.copy2(p, bak / p.name)
            write_csv(p, rows)
            mp = p.with_name(p.stem + "_meta.json")
            if mp.exists():
                try:
                    meta = json.loads(mp.read_text(encoding="utf-8"))
                except Exception:
                    meta = {}
                meta["score_backfill"] = {
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "high_source": "sina_1min_upto_clock",
                    "score_pass": passed,
                    "buy_picks": len(picks),
                    "max_score": max((float(r.get("买入评分") or 0) for r in rows), default=0),
                }
                mp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    if not dry_run:
        print("备份目录：%s" % bak)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dates", default="", help="逗号分隔，如 2026-12-01,2026-12-02")
    ap.add_argument("--verify", default="", help="只比对该日（已带打分列的档）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.verify:
        verify(a.verify)
        return 0
    dates = [x.strip() for x in a.dates.split(",") if x.strip()]
    if not dates:
        ap.error("需要 --dates 或 --verify")
    backfill(dates, a.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
