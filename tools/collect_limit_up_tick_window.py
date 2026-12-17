# -*- coding: utf-8 -*-
"""涨停 tick 窗口采集（N=10 交易日，幂等补缺）。

每个交易日盘后批跑**全部完成、终局通知发出之后**运行（由 run_all_if_trading_day.py
挂接，仅全量机执行）。逻辑：

  1. 求 E = QMT 当前能下载的最早交易日（动态探测 / --earliest 指定 / 兜底约一个月）。
  2. 扫描涨停股清单的交易日区间 [E-N, today]，按涨停日 d 为锚点。
  3. 对每只涨停股，补其涨停后 N 日内、且 >= E 的每一天 tick：
     只要 datadir/{市场}/0/{6位码}/{日}.dat 存在且非空就跳过（幂等）。
  4. 只下载缺失的 .dat；清单来自东财涨停池、天然可信，按条数整日跳过已取消，
     仅当清单文件缺失时跳过该日。

设计约束：
  - 只补不删，绝不删除任何已有 .dat。
  - 不写项目内 data/ticks parquet。
  - 失败不影响主流程退出码；失败项下次运行因 .dat 仍缺失会自动重试。

用法：
  python tools/collect_limit_up_tick_window.py --date 2026-12-17
  python tools/collect_limit_up_tick_window.py --date 2026-12-17 --dry-run   # 只扫描不下载
  python tools/collect_limit_up_tick_window.py --earliest 2026-11-17        # 手工指定 E
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Sequence, Set, Tuple

# 批跑以 cwd=项目根、sys.path 已插入项目根运行；独立运行时这里兜底。
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(_SCRIPT_DIR)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)


# ---- 可调参数 ----------------------------------------------------------------
DEFAULT_N = 10                 # 涨停后窗口（交易日）
DEFAULT_DATADIR = r"D:\国金证券QMT交易端2\datadir"
DEFAULT_PROBE = "000001.SZ"    # 探测最早可下载日用的高流动性探针票
PROBE_BACK_DAYS = 22           # 探测时向前回溯的交易日数
DOWNLOAD_SLEEP_SEC = 0.03      # 每次下载后的间隔，避免过密

# xtquant 延迟导入：当前 bash 环境无此模块，批跑 python.exe 环境才有。
_xtdata = None
_xtdata_tried = False


def _safe_print(msg: str) -> None:
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        try:
            print(msg.encode("gbk", errors="replace").decode("gbk"), flush=True)
        except Exception:
            pass


def _get_xtdata():
    """延迟导入 xtquant.xtdata；失败返回 None（由调用方决定如何降级）。"""
    global _xtdata, _xtdata_tried
    if _xtdata_tried:
        return _xtdata
    _xtdata_tried = True
    try:
        import xtquant.xtdata as xtdata  # type: ignore

        _xtdata = xtdata
    except Exception as e:
        _safe_print(f"[警告] 无法导入 xtquant.xtdata：{e}")
        _xtdata = None
    return _xtdata


# ---- 代码 / 市场（尽量复用项目工具，缺失时纯标准库兜底）-----------------------
def _norm6(raw) -> str:
    try:
        from utils.stock_code import norm_code6

        return norm_code6(raw)
    except Exception:
        s = str(raw or "").strip().upper()
        m = re.search(r"(\d{6})", s)
        if m:
            return m.group(1)
        digits = "".join(ch for ch in s if ch.isdigit())
        return digits[-6:].zfill(6) if digits else ""


def _market_of(c6: str) -> str:
    try:
        from utils.stock_code import market_of

        return str(market_of(c6)).upper()
    except Exception:
        if c6.startswith(("4", "8", "920")):
            return "BJ"
        if c6.startswith(("5", "6", "9")):
            return "SH"
        return "SZ"


def _to_full(c6: str) -> str:
    try:
        from utils.stock_code import to_full_code

        return to_full_code(c6)
    except Exception:
        return f"{c6}.{_market_of(c6)}"


# ---- 交易日历（复用项目工具，失败按工作日兜底）--------------------------------
_calendar_warned = False


def _trading_days_in_range(start: date, end: date) -> List[date]:
    global _calendar_warned
    if start > end:
        start, end = end, start
    try:
        from utils.trading_day import get_trading_dates_in_range_sorted

        got = get_trading_dates_in_range_sorted(start, end)
        if got:
            return sorted(got)
    except Exception as e:
        if not _calendar_warned:
            _safe_print(
                f"[警告] 项目交易日历不可用（{e}），临时按工作日近似（后续不再重复提示）"
            )
            _calendar_warned = True
    out: List[date] = []
    d = start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _trading_days_around(base: date, back: int, fwd: int = 0) -> List[date]:
    """返回以 base 为锚点、往前 back 个、往后 fwd 个交易日的升序列表（含 base 邻近）。"""
    span = max(back, fwd) * 2 + 40
    tds = _trading_days_in_range(base - timedelta(days=span), base + timedelta(days=span))
    if not tds:
        return [base]
    if base in tds:
        idx = tds.index(base)
    else:
        idx = sum(1 for d in tds if d < base)
    lo = max(0, idx - back)
    hi = min(len(tds), idx + fwd + 1)
    out = tds[lo:hi]
    return out or [base]


def _shift_trading_days(base: date, back: int) -> date:
    """base 往前 back 个交易日（back>=1）。"""
    window = _trading_days_around(base, back=back, fwd=0)
    anchor_idx = None
    for i, d in enumerate(window):
        if d >= base:
            anchor_idx = i
            break
    if anchor_idx is None:
        return base - timedelta(days=back * 2)
    target = anchor_idx - back
    if target < 0:
        return window[0]
    return window[target]


# ---- 涨停清单 ---------------------------------------------------------------
def _limitup_csv_path(project_root: str, d: date) -> Optional[str]:
    name = f"涨停板数据_{d.strftime('%Y-%m-%d')}.csv"
    cands = [
        os.path.join(project_root, "history_data", name),
        os.path.join(project_root, "history_data", "存档", name),
    ]
    for p in cands:
        if os.path.isfile(p):
            return p
    return None


def _read_limitup_codes(project_root: str, d: date) -> Tuple[List[str], str]:
    """返回 (6位代码列表, 来源说明)。读不到返回 ([], 原因)。"""
    path = _limitup_csv_path(project_root, d)
    if not path:
        return [], "清单缺失"
    codes: List[str] = []
    seen: Set[str] = set()
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            code_col = 0
            if header:
                for i, h in enumerate(header):
                    if "代码" in str(h):
                        code_col = i
                        break
            for row in reader:
                if not row or code_col >= len(row):
                    continue
                c6 = _norm6(row[code_col])
                if len(c6) == 6 and c6.isdigit() and c6 not in seen:
                    seen.add(c6)
                    codes.append(c6)
    except Exception as e:
        return [], f"读取失败:{e}"
    return codes, os.path.basename(os.path.dirname(path)) + "/" + os.path.basename(path)


# ---- datadir 判缺 / 下载 ----------------------------------------------------
def _dat_path(datadir: str, c6: str, day: date) -> str:
    return os.path.join(
        datadir, _market_of(c6), "0", c6, day.strftime("%Y%m%d") + ".dat"
    )


def _dat_ok(path: str) -> bool:
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def _ensure_probe_day(xtdata, probe_full: str, probe6: str, datadir: str, day: date) -> bool:
    """探测某交易日能否下载：本地已有即算可下；否则试下载并检查落盘。"""
    p = _dat_path(datadir, probe6, day)
    if _dat_ok(p):
        return True
    if xtdata is None:
        return False
    ds = day.strftime("%Y%m%d")
    try:
        xtdata.download_history_data(probe_full, "tick", ds + "000000", ds + "235959")
    except Exception:
        return False
    return _dat_ok(p)


def _determine_earliest(
    args, today: date, datadir: str, xtdata
) -> Tuple[date, str]:
    """求 E = QMT 能下载的最早交易日。返回 (E, 来源说明)。"""
    if args.earliest:
        return _parse_ymd(args.earliest), "--earliest 指定"
    env = str(os.environ.get("QMT_TICK_EARLIEST_DATE") or "").strip()
    if env:
        try:
            return _parse_ymd(env), "环境变量 QMT_TICK_EARLIEST_DATE"
        except Exception:
            _safe_print(f"[警告] 环境变量 QMT_TICK_EARLIEST_DATE={env!r} 解析失败，忽略")

    # 兜底 E：约一个月自然日前的最近交易日
    def _fallback() -> date:
        target = today - timedelta(days=29)
        days = [d for d in _trading_days_in_range(target - timedelta(days=7), today) if d >= target]
        return days[0] if days else target

    if args.dry_run:
        return _fallback(), "dry-run 近似（约一个月前，未实际探测）"

    probe6 = _norm6(args.probe_code)
    probe_full = _to_full(probe6)
    recent = _trading_days_around(today, back=PROBE_BACK_DAYS, fwd=0)
    if not recent:
        return _fallback(), "交易日历不可用，兜底约一个月前"
    latest = recent[-1]
    if not _ensure_probe_day(xtdata, probe_full, probe6, datadir, latest):
        _safe_print(
            f"[警告] 探针票 {probe_full} 在最近交易日 {latest} 无法下载"
            f"（QMT 未启动/当天数据未就绪？），E 回退为约一个月前"
        )
        return _fallback(), "探测失败回退（约一个月前）"
    # 从最早候选往晚找第一个能下的 = 最早可下载日；downloaded 会落探针票 .dat（无害）
    found = latest
    for d in recent[:-1]:
        if _ensure_probe_day(xtdata, probe_full, probe6, datadir, d):
            found = d
            break
    return found, f"动态探测（探针 {probe_full}，回溯 {PROBE_BACK_DAYS} 交易日）"


def _parse_ymd(s: str) -> date:
    s = str(s).strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"无法解析日期：{s!r}（应为 YYYY-MM-DD）")


# ---- 主流程 -----------------------------------------------------------------
def run(args) -> int:
    today = _parse_ymd(args.date) if args.date else (_trading_days_in_range(
        date.today() - timedelta(days=10), date.today()
    ) or [date.today()])[-1]
    N = max(1, int(args.window))
    datadir = args.datadir

    xtdata = None if args.dry_run else _get_xtdata()
    if not args.dry_run and xtdata is None:
        _safe_print("[失败] 无 xtdata，无法下载；可用 --dry-run 只扫描，或检查 xtquant 环境。")
        return 2

    E, e_src = _determine_earliest(args, today, datadir, xtdata)
    if E > today:
        E = today
    start = _shift_trading_days(E, N)
    scan_days = [d for d in _trading_days_in_range(start, today) if d >= start and d <= today]
    if not scan_days:
        scan_days = [today]

    _safe_print(
        f"[采集] today={today} E={E}（{e_src}） N={N} 扫描区间={scan_days[0]}~{scan_days[-1]} "
        f"（{len(scan_days)} 个交易日）"
    )
    _safe_print(f"[采集] datadir={datadir} 模式={'DRY-RUN' if args.dry_run else '实际下载'}（清单不设条数上限）")

    total_codes = 0
    total_targets = 0
    total_already = 0
    total_download = 0
    total_fail: List[str] = []
    skipped_days: List[str] = []

    preview: List[str] = []
    handled: Set[Tuple[str, str]] = set()  # (6位码, YYYYMMDD) 全局去重：一只票多日涨停只补一次
    for d in scan_days:
        codes, src = _read_limitup_codes(_PROJECT_ROOT, d)
        if not codes:
            skipped_days.append(f"{d}:无清单({src})")
            continue
        total_codes += len(codes)
        # 该股需要补的日期：涨停日 d .. min(d+N-1, today)，且 >= E
        day_end = min(d + timedelta(days=N * 2), today)
        window = [x for x in _trading_days_in_range(d, day_end) if x >= E and x <= today]
        window = window[:N]
        for c6 in codes:
            for td in window:
                ds = td.strftime("%Y%m%d")
                key = (c6, ds)
                if key in handled:
                    continue
                handled.add(key)
                total_targets += 1
                p = _dat_path(datadir, c6, td)
                if _dat_ok(p):
                    total_already += 1
                    continue
                if args.dry_run:
                    total_download += 1
                    if len(preview) < 30:
                        preview.append(f"  {c6} {td.strftime('%Y%m%d')} ({_market_of(c6)})")
                    continue
                ds = td.strftime("%Y%m%d")
                ok = False
                for attempt in range(1, 3):  # 单票最多重试 1 次
                    try:
                        xtdata.download_history_data(
                            _to_full(c6), "tick", ds + "000000", ds + "235959"
                        )
                    except Exception as e:
                        if attempt == 2:
                            total_fail.append(f"{c6} {ds} 下载异常:{e}")
                        break
                    if _dat_ok(p):
                        ok = True
                        break
                    if attempt == 2:
                        total_fail.append(f"{c6} {ds} 落盘缺失")
                if ok:
                    total_download += 1
                time.sleep(DOWNLOAD_SLEEP_SEC)

    _safe_print(
        f"[汇总] 涨停股 {total_codes} 只次｜目标 {total_targets} 个股×日｜"
        f"已有 {total_already}｜{'待下载' if args.dry_run else '已补'} {total_download}｜"
        f"失败 {len(total_fail)}｜跳过日期 {len(skipped_days)}"
    )
    if preview:
        _safe_print("[预览] 待补样本（前30条）：")
        for line in preview:
            _safe_print(line)
    if skipped_days:
        _safe_print("[跳过日期] " + "; ".join(skipped_days[:20]))
    if total_fail:
        _safe_print("[失败明细] " + "; ".join(total_fail[:30]))
        if len(total_fail) > 30:
            _safe_print(f"  …另有 {len(total_fail) - 30} 条")
    if args.dry_run:
        _safe_print("[完成] DRY-RUN 结束，未下载任何数据、未改动任何文件。")
        return 0
    if total_fail:
        _safe_print(f"[完成] 采集结束，存在 {len(total_fail)} 个失败项（下次自动重试）。")
        return 1
    _safe_print("[完成] 采集结束，全部成功。")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="涨停 tick 窗口采集（N=10 交易日，幂等补缺）")
    ap.add_argument("--date", help="目标交易日 YYYY-MM-DD；默认最近交易日")
    ap.add_argument("--earliest", help="手工指定 QMT 最早可下载交易日 YYYY-MM-DD（跳过探测）")
    ap.add_argument("--window", type=int, default=DEFAULT_N, help=f"涨停后窗口交易日数（默认 {DEFAULT_N}）")
    ap.add_argument("--datadir", default=DEFAULT_DATADIR, help="QMT datadir 路径")
    ap.add_argument("--probe-code", default=DEFAULT_PROBE, help="探测最早可下载日用的探针票")
    ap.add_argument("--dry-run", action="store_true", help="只扫描、只打印将补什么，不下载也不写文件")
    return ap


if __name__ == "__main__":
    raise SystemExit(run(build_arg_parser().parse_args()))
