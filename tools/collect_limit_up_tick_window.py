# -*- coding: utf-8 -*-
"""涨停 tick 窗口采集（N=10 交易日，幂等补缺）——经大QMT内置探针下载。

背景：外部 xtquant.xtdata（MiniQMT/58610）已被项目禁用，实测连不上服务。
真正的 tick 下载必须走大 QMT 内置 ContextInfo.download_history_data，
由 QMT 模型交易里的「探针」策略热加载 userdata watch 目录的 current.py 执行。
本脚本复用现有 qmt_daily_watch 探针通道（路径 B，不改探针本体）：

  1. 求 E = QMT 能下载的最早交易日（--earliest / 环境变量 / 兜底约一个月）。
  2. 扫描涨停区间 [E-N, today]，按涨停日 d 为锚点，展开其后 N 交易日窗口。
  3. 对每只涨停股、每个窗口日：只要 datadir 下 .dat 存在且非空就跳过（幂等）。
  4. 把待补的 (代码, 日期) 列表内嵌进 JOB，原子覆盖 qmt_daily_watch/current.py；
     探针用内置 download_history_data 下载，把 PROGRESS/SUMMARY print 到 FormulaOutput。
  5. 轮询 FormulaOutput，解析本 run_tag 的 SUMMARY，再读 datadir 复核真实落盘数。

设计约束：
  - 只补不删，绝不删除任何已有 .dat；不写 data/ticks parquet。
  - 用专用前缀 ANT_TICKCOL|，不碰日线探针 ANT_DAILY| 的数据。
  - 任何失败（投递/等待/落盘缺失）都计失败并返回非 0（不再假成功）。
  - --dry-run 只扫描打印，不投递、不写文件。

用法：
  python tools/collect_limit_up_tick_window.py --date 2026-12-17
  python tools/collect_limit_up_tick_window.py --date 2026-12-17 --dry-run
  python tools/collect_limit_up_tick_window.py --date 2026-12-17 --earliest 2026-11-17
  python tools/collect_limit_up_tick_window.py --date 2026-12-17 --probe-one 000001.SZ@20261216  # 小任务实测
"""
from __future__ import annotations

import argparse
import csv
import json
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
DEFAULT_PROBE = "000001.SZ"    # （保留兼容；E 探测已改走内置探针/不再用 xtdata）
PROBE_BACK_DAYS = 22           # （保留兼容）
DOWNLOAD_SLEEP_SEC = 0.05      # 探针内每次下载后的间隔
EMIT_BATCH = 100               # 探针每 N 个任务打印一次进度
DEFAULT_WAIT_TIMEOUT = 0       # 等 SUMMARY 秒数；0=一直等（批跑无人值守）

RESULT_PREFIX = "ANT_TICKCOL|"
TEMPLATE_NAME = "qmt_tick_collect_job_template.py"


def _safe_print(msg: str) -> None:
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        try:
            print(msg.encode("gbk", errors="replace").decode("gbk"), flush=True)
        except Exception:
            pass


# ---- 复用项目 QMT 探针工具 ---------------------------------------------------
def _probe_mod():
    try:
        import utils.qmt_daily_probe as m
        return m
    except Exception as e:
        _safe_print(f"[失败] 无法导入 utils.qmt_daily_probe：{e}")
        return None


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
            _safe_print(f"[警告] 项目交易日历不可用（{e}），临时按工作日近似（后续不再重复提示）")
            _calendar_warned = True
    out: List[date] = []
    d = start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _trading_days_around(base: date, back: int, fwd: int = 0) -> List[date]:
    span = max(back, fwd) * 2 + 40
    tds = _trading_days_in_range(base - timedelta(days=span), base + timedelta(days=span))
    if not tds:
        return [base]
    idx = tds.index(base) if base in tds else sum(1 for d in tds if d < base)
    lo = max(0, idx - back)
    hi = min(len(tds), idx + fwd + 1)
    return tds[lo:hi] or [base]


def _shift_trading_days(base: date, back: int) -> date:
    window = _trading_days_around(base, back=back, fwd=0)
    anchor_idx = None
    for i, d in enumerate(window):
        if d >= base:
            anchor_idx = i
            break
    if anchor_idx is None:
        return base - timedelta(days=back * 2)
    target = anchor_idx - back
    return window[target] if target >= 0 else window[0]


# ---- 涨停清单 ---------------------------------------------------------------
def _limitup_csv_path(project_root: str, d: date) -> Optional[str]:
    name = f"涨停板数据_{d.strftime('%Y-%m-%d')}.csv"
    for p in (
        os.path.join(project_root, "history_data", name),
        os.path.join(project_root, "history_data", "存档", name),
    ):
        if os.path.isfile(p):
            return p
    return None


def _read_limitup_codes(project_root: str, d: date) -> Tuple[List[str], str]:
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


# ---- datadir 判缺 ------------------------------------------------------------
def _dat_path(datadir: str, c6: str, day: date) -> str:
    return os.path.join(datadir, _market_of(c6), "0", c6, day.strftime("%Y%m%d") + ".dat")


def _dat_ok(path: str) -> bool:
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def _parse_ymd(s: str) -> date:
    s = str(s).strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"无法解析日期：{s!r}（应为 YYYY-MM-DD）")


def _determine_earliest(args, today: date) -> Tuple[date, str]:
    """求 E。xtdata 探测已废弃（通道禁用），仅保留手工/环境变量/兜底。"""
    if args.earliest:
        return _parse_ymd(args.earliest), "--earliest 指定"
    env = str(os.environ.get("QMT_TICK_EARLIEST_DATE") or "").strip()
    if env:
        try:
            return _parse_ymd(env), "环境变量 QMT_TICK_EARLIEST_DATE"
        except Exception:
            _safe_print(f"[警告] 环境变量 QMT_TICK_EARLIEST_DATE={env!r} 解析失败，忽略")
    target = today - timedelta(days=29)
    days = [d for d in _trading_days_in_range(target - timedelta(days=7), today) if d >= target]
    return (days[0] if days else target), "兜底约一个月前（xtdata 探测已禁用，可 --earliest 指定）"


# ---- 汇总待补任务 ------------------------------------------------------------
def _collect_tasks(args, today: date, E: date, N: int, datadir: str):
    """返回 (tasks, stats)。tasks = [(full_code, YYYYMMDD, c6, day), ...]。"""
    start = _shift_trading_days(E, N)
    scan_days = [d for d in _trading_days_in_range(start, today) if start <= d <= today]
    if not scan_days:
        scan_days = [today]

    _safe_print(
        f"[采集] today={today} E={E} N={N} 扫描区间={scan_days[0]}~{scan_days[-1]} "
        f"（{len(scan_days)} 个交易日）"
    )

    tasks: List[Tuple[str, str, str, date]] = []
    handled: Set[Tuple[str, str]] = set()
    stats: Dict[str, object] = {
        "codes": 0, "targets": 0, "already": 0, "skipped_days": [],
        "scan_days": len(scan_days),
    }
    preview: List[str] = []
    for d in scan_days:
        codes, src = _read_limitup_codes(_PROJECT_ROOT, d)
        if not codes:
            stats["skipped_days"].append(f"{d}:无清单({src})")
            continue
        stats["codes"] += len(codes)
        day_end = min(d + timedelta(days=N * 2), today)
        window = [x for x in _trading_days_in_range(d, day_end) if E <= x <= today][:N]
        for c6 in codes:
            for td in window:
                ds = td.strftime("%Y%m%d")
                key = (c6, ds)
                if key in handled:
                    continue
                handled.add(key)
                stats["targets"] += 1
                if _dat_ok(_dat_path(datadir, c6, td)):
                    stats["already"] += 1
                    continue
                tasks.append((_to_full(c6), ds, c6, td))
                if len(preview) < 30:
                    preview.append(f"  {c6} {ds} ({_market_of(c6)})")
    stats["preview"] = preview
    return tasks, stats


# ---- 投递 / 等待 / 回收 ------------------------------------------------------
def _find_tickcol_summary(mod, text: str, run_tag: str) -> Optional[dict]:
    """从 FormulaOutput 文本里找本 run_tag 的最后一条 ANT_TICKCOL|SUMMARY|。"""
    found = None
    for line in text.splitlines():
        idx = line.find("ANT_TICKCOL|SUMMARY|")
        if idx < 0:
            continue
        body = line[idx + len("ANT_TICKCOL|SUMMARY|"):]
        try:
            obj = json.loads(body)
        except Exception:
            continue
        if str(obj.get("run_tag") or "") == run_tag:
            found = obj
    return found


def _read_formula_text(mod, path, offset: int):
    """读 FormulaOutput 从 offset 起的增量文本，返回 (text, new_offset)。"""
    try:
        return mod.read_log_tail_text(path, from_offset=offset)
    except Exception:
        # 回退：直接读全文尾部
        try:
            raw = path.read_bytes()
            tail = raw[-2_000_000:] if len(raw) > 2_000_000 else raw
            for enc in ("utf-8", "gbk", "latin-1"):
                try:
                    return tail.decode(enc), len(raw)
                except Exception:
                    continue
        except Exception:
            pass
    return "", offset


def _restore_watch(mod, watch_path: str, original_watch: Optional[str]) -> None:
    """把投递前的原 current.py（通常是日线探针脚本）恢复回去。"""
    if original_watch is None:
        return
    try:
        mod.atomic_write_text(watch_path, original_watch, encoding="utf-8")
        _safe_print("[采集] 已恢复原 watch 脚本（日线探针）")
    except Exception as e:
        _safe_print(f"[警告] 恢复原 watch 脚本失败：{e}（请手工从 data/qmt_daily_watch_backup 恢复）")


def _wait_summary(mod, run_tag: str, start_offset: int, timeout_sec: int, poll_sec: float = 2.0) -> dict:
    started = time.time()
    last_report = started
    buf = ""
    offset = max(0, int(start_offset or 0))
    path = None
    while True:
        p, _ = mod.resolve_today_formula_output()
        if p is not None:
            path = p
        if path is not None and os.path.isfile(path):
            try:
                chunk, offset = _read_formula_text(mod, path, offset)
                if chunk:
                    buf += chunk
                    hit = _find_tickcol_summary(mod, buf, run_tag)
                    if hit is None:
                        hit = _find_tickcol_summary(mod, buf[-400000:], run_tag)
                    if hit is not None:
                        return hit
            except Exception as e:
                _safe_print(f"[警告] 读 FormulaOutput 异常：{e}")
        now = time.time()
        if timeout_sec > 0 and (now - started) >= timeout_sec:
            raise TimeoutError(f"等待探针 SUMMARY 超时 run_tag={run_tag}（已等 {int(now-started)}s）")
        if (now - last_report) >= 15.0:
            last_report = now
            _safe_print(f"[采集] 等待探针 SUMMARY run_tag={run_tag} 已等 {int(now-started)}s（请确认 QMT 模型交易里探针在跑）")
        time.sleep(max(0.5, poll_sec))


def _deliver_and_wait(tasks, stats, args) -> Tuple[int, int, List[str]]:
    """投递探针任务；返回 (已补数, 探针报失败数, 本地复核失败明细)。"""
    mod = _probe_mod()
    if mod is None:
        return 0, 0, ["无法导入 utils.qmt_daily_probe"]
    template_path = os.path.join(_SCRIPT_DIR, TEMPLATE_NAME)
    if not os.path.isfile(template_path):
        return 0, 0, [f"缺少探针模板：{template_path}"]
    source = open(template_path, "r", encoding="utf-8").read()
    watch_path = mod.watch_path()
    formula_path, _ = mod.resolve_today_formula_output()
    start_offset = 0
    if formula_path is not None and os.path.isfile(formula_path):
        try:
            start_offset = os.path.getsize(formula_path)
        except OSError:
            start_offset = 0

    run_tag = datetime.now().strftime("%Y%m%d_%H%M%S") + "_tickcol"
    job = {
        "run_tag": run_tag,
        "tasks": [[full, ymd] for (full, ymd, _c6, _td) in tasks],
        "sleep_sec": DOWNLOAD_SLEEP_SEC,
        "emit_batch": EMIT_BATCH,
        "created_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
    }
    # 路径 B 副作用防护：投递前备份原 current.py（通常是日线探针脚本），
    # 采集结束后恢复，避免 tick 脚本长期占用 qmt_daily_watch 通道。
    try:
        if os.path.isfile(watch_path):
            with open(watch_path, "r", encoding="utf-8") as _fh:
                original_watch = _fh.read()
        else:
            original_watch = None
    except Exception as e:
        _safe_print(f"[警告] 备份原 current.py 失败（将继续投递）：{e}")
        original_watch = None

    try:
        rendered = mod.render_watch_script(source, job)
        if "json.loads(" not in rendered or "__ANT_DAILY_JOB_JSON__" in rendered:
            raise RuntimeError("内嵌 JOB 失败：占位符未替换")
        os.makedirs(os.path.dirname(watch_path), exist_ok=True)
        mod.atomic_write_text(watch_path, rendered, encoding="utf-8")
    except Exception as e:
        return 0, 0, [f"投递 current.py 失败：{e}"]
    _safe_print(f"[采集] 已投递探针任务 tasks={len(tasks)} run_tag={run_tag} watch={watch_path}")

    try:
        summary = _wait_summary(mod, run_tag, start_offset, int(args.wait_timeout))
    except Exception as e:
        _restore_watch(mod, watch_path, original_watch)
        return 0, 0, [f"等待探针 SUMMARY 失败：{e}"]
    _safe_print(
        f"[采集] 探针 SUMMARY ok={summary.get('ok')} miss={summary.get('miss')} "
        f"total={summary.get('total')} elapsed={summary.get('elapsed_sec')}s"
    )

    # 采集执行完毕，恢复原 watch 脚本（日线探针）；失败只告警不影响采集结果。
    _restore_watch(mod, watch_path, original_watch)

    # 外部读 datadir 复核真实落盘（探针内禁 FileIO，落盘与否必须外部确认）
    landed = 0
    missing: List[str] = []
    for full, ymd, c6, td in tasks:
        p = _dat_path(args.datadir, c6, td)
        if _dat_ok(p):
            landed += 1
        else:
            missing.append(f"{c6} {ymd}")
    return landed, int(summary.get("miss") or 0), missing


# ---- 主流程 -----------------------------------------------------------------
def run(args) -> int:
    today = _parse_ymd(args.date) if args.date else (
        _trading_days_in_range(date.today() - timedelta(days=10), date.today()) or [date.today()]
    )[-1]
    N = max(1, int(args.window))
    datadir = args.datadir

    E, e_src = _determine_earliest(args, today)
    if E > today:
        E = today
    _safe_print(f"[采集] E={E}（{e_src}） datadir={datadir}")
    tasks, stats = _collect_tasks(args, today, E, N, datadir)

    n_task = len(tasks)
    _safe_print(
        f"[汇总] 涨停股 {stats['codes']} 只次｜目标 {stats['targets']} 个股×日｜"
        f"已有 {stats['already']}｜待补 {n_task}｜跳过日期 {len(stats['skipped_days'])}"
    )
    if stats["preview"]:
        _safe_print("[预览] 待补样本（前30条）：")
        for line in stats["preview"]:
            _safe_print(line)
    if stats["skipped_days"]:
        _safe_print("[跳过日期] " + "; ".join(stats["skipped_days"][:20]))

    if args.dry_run:
        _safe_print("[完成] DRY-RUN 结束，未投递探针、未改动任何文件。")
        return 0

    # --probe-one：小任务实测，覆盖 tasks
    if args.probe_one:
        parts = args.probe_one.strip().split("@")
        if len(parts) == 2:
            full = parts[0].strip().upper()
            ymd = re.sub(r"\D", "", parts[1])[:8]
            c6 = _norm6(full)
            tasks = [(full, ymd, c6, _parse_ymd(ymd))]
            n_task = 1
            _safe_print(f"[采集] --probe-one 覆盖为单任务：{full} {ymd}")
        else:
            _safe_print("[失败] --probe-one 格式应为 代码@YYYYMMDD")
            return 2

    if n_task == 0:
        _safe_print("[完成] 无待补任务，无需投递探针。")
        return 0

    landed, probe_miss, missing = _deliver_and_wait(tasks, stats, args)
    _safe_print(
        f"[汇总] 探针回报失败 {probe_miss}｜datadir 复核已落盘 {landed}/{n_task}｜"
        f"复核缺失 {len(missing)}"
    )
    if missing:
        _safe_print("[失败明细] " + "; ".join(missing[:30]))
        if len(missing) > 30:
            _safe_print(f"  …另有 {len(missing) - 30} 条")
        _safe_print(f"[完成] 采集结束，存在 {len(missing)} 个未落盘项（下次自动重试）。")
        return 1
    _safe_print("[完成] 采集结束，全部落盘成功。")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="涨停 tick 窗口采集（N=10，经大QMT内置探针下载）")
    ap.add_argument("--date", help="目标交易日 YYYY-MM-DD；默认最近交易日")
    ap.add_argument("--earliest", help="手工指定 QMT 最早可下载交易日 YYYY-MM-DD（跳过兜底）")
    ap.add_argument("--window", type=int, default=DEFAULT_N, help=f"涨停后窗口交易日数（默认 {DEFAULT_N}）")
    ap.add_argument("--datadir", default=DEFAULT_DATADIR, help="QMT datadir 路径（判缺/复核用）")
    ap.add_argument("--probe-code", default=DEFAULT_PROBE, help="（兼容保留，已不用于 xtdata 探测）")
    ap.add_argument("--probe-one", default="", help="小任务实测：代码@YYYYMMDD，覆盖待补列表仅下这一个")
    ap.add_argument("--wait-timeout", type=int, default=DEFAULT_WAIT_TIMEOUT, help="等探针 SUMMARY 秒数；0=一直等")
    ap.add_argument("--dry-run", action="store_true", help="只扫描、只打印将补什么，不投递、不写文件")
    return ap


if __name__ == "__main__":
    raise SystemExit(run(build_arg_parser().parse_args()))
