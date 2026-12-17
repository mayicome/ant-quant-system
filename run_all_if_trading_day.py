# -*- coding: utf-8 -*-
"""交易日盘后自动批跑入口。

推荐：
  - 定时任务：D:\\run_all_if_trading_day.bat → run_all_if_trading_day_gui.py --scheduled
  - 手动补跑：直接运行 run_all_if_trading_day_gui.py（最近交易日 + 齐全度面板）

本文件保留无界面 CLI 批跑（兼容旧调用）。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime
from typing import Callable, List, Optional, Sequence, Tuple

from utils.history_data_archive import archive_history_before


# (脚本名, 额外参数, 步骤名)
JobStep = Tuple[str, Sequence[str], str]

# 公众号 IP 白名单专用退出码（与 tools/upload_cos_wechat_draft.py 一致）
EXIT_WECHAT_IP_WHITELIST = 64
WECHAT_RETRY_SEC = 60
CAPITAL_FLOW_RETRY_SEC = 60
CAPITAL_FLOW_WAIT_POLL_SEC = 30
CAPITAL_FLOW_WAIT_TIMEOUT_SEC = 7200

# 实盘机需要：资金流 / 东财板块 / 选股 / F10 标签（涨停抓取在 main 里单独跑，两边都保留）
LIVE_JOBS: List[JobStep] = [
    # 主力资金流改由 _run_capital_flow_with_retry 在 jobs 循环前单独阻塞执行
    ("tools/snapshot_eastmoney_board_rank.py", ("--with-fund-flow",), "东财板块日快照"),
    ("sector_stock_filter.py", ("--auto-run",), "选股"),
    (
        "tools/build_stock_info_from_em_boards.py",
        ("--mode", "f10", "--no-resume", "--preview", "0"),
        "全A股票信息F10",
    ),
]

# 全量盘后：在 LIVE 之后追加研究/复盘 GUI
FULL_EXTRA_JOBS: List[JobStep] = [
    ("profit_index_gui.py", ("--auto-run",), "盈亏指数"),
    ("main_line_group_gui.py", ("--auto-run",), "主线分组"),
    ("limit_up_structure_analysis_gui.py", ("--auto-run",), "涨停结构"),
    ("tools/seal_rating_daily_verify.py", ("--auto-run",), "封单评级验证"),
    ("limit_up_gene_analysis_gui.py", ("--auto-run",), "涨停基因"),
    ("main_force_net_inflow_gui.py", ("--auto-run",), "主力净流入分析"),
]


def _env_truthy(name: str) -> bool:
    v = str(os.environ.get(name) or "").strip().lower()
    return v in ("1", "true", "yes", "y", "on")


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="交易日盘后自动批跑入口")
    p.add_argument(
        "--live-only",
        action="store_true",
        help="仅实盘相关步骤（跳过研究 GUI / COS / 公众号 / 行情描绘；归档时不挪选股结果）；"
        "也可放 data/qmt_live_only.flag 或环境变量 ANT_LIVE_ONLY / ANT_QMT_LIVE_ONLY=1",
    )
    args = p.parse_args(list(argv) if argv is not None else None)
    if not args.live_only:
        try:
            from utils.live_only import is_live_only_machine

            if is_live_only_machine():
                args.live_only = True
        except Exception:
            if _env_truthy("ANT_LIVE_ONLY"):
                args.live_only = True
    return args


def _mode_tag(live_only: bool) -> str:
    return "仅实盘" if live_only else "全量"


def _mode_title_prefix(live_only: bool) -> str:
    return f"[{_mode_tag(live_only)}]"


def _mode_body_line(live_only: bool) -> str:
    if live_only:
        return "**模式**：仅实盘（--live-only）"
    return "**模式**：全量盘后批跑"


def is_tradeday(day=None):
    """判断某天是否为交易日；默认今天。统一走 utils.trading_day（含节假日）。"""
    if day is None:
        day = datetime.now().date()
    if isinstance(day, datetime):
        day = day.date()
    try:
        from utils.trading_day import is_tradeday as _is_tradeday

        return bool(_is_tradeday(day))
    except Exception as e:
        print(f"[交易日检查] utils.trading_day 失败，回退到工作日判断: {e}")
        return day.weekday() < 5


def _job_label(script_name: str, extra_args: Sequence[str] = ()) -> str:
    extra = " ".join(str(a) for a in extra_args).strip()
    return f"{script_name} {extra}".rstrip() if extra else script_name


def _run_job(script_dir: str, script_name: str, extra_args: Sequence[str] = ()) -> int:
    """遗留入口：与 post_market_pipeline 一样，子进程先装 prefer_ipv4。"""
    try:
        from utils.post_market_pipeline import _run_plain

        return _run_plain(script_dir, script_name, extra_args)
    except Exception:
        pass
    target = os.path.join(script_dir, script_name)
    if not os.path.exists(target):
        print(f"[失败] 未找到脚本: {target}")
        return 1
    code = "\n".join(
        [
            "import os, runpy, sys",
            f"sys.path.insert(0, {script_dir!r})",
            f"os.chdir({script_dir!r})",
            "try:",
            "    from utils.http_ipv4 import install_prefer_ipv4",
            "    install_prefer_ipv4()",
            "except Exception:",
            "    pass",
            f"sys.argv = [{target!r}] + {list(extra_args)!r}",
            f"runpy.run_path({target!r}, run_name='__main__')",
        ]
    )
    print(f"[开始] {script_name} {' '.join(extra_args)}".rstrip())
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code], cwd=script_dir
    )
    print(f"[结束] {script_name} 退出码: {result.returncode}")
    return int(result.returncode or 0)


def _archive_old_history(script_dir: str, keep_day) -> None:
    """批跑结束后归档：只处理 history_data 根目录，子目录不动。

    文件名以「选股结果」开头的文件不归档（全量、仅实盘都跳过）。
    """
    history_dir = os.path.join(script_dir, "history_data")
    print(f"[归档] 将根目录中 {keep_day} 之前的文件移到存档（跳过选股结果，子目录不归档）…")
    moved, skipped, errors = archive_history_before(
        history_dir, keep_day, exclude_prefixes=("选股结果",)
    )
    print(f"[归档] 已移动 {moved} 个，保留/跳过 {skipped} 个。")
    if errors:
        print(f"[归档] 有 {len(errors)} 个失败：")
        for msg in errors[:20]:
            print(f"  - {msg}")
        if len(errors) > 20:
            print(f"  …另有 {len(errors) - 20} 条")


def _send_server_chan(title: str, content: str) -> None:
    try:
        from utils.server_chan_notify import send_server_chan
    except Exception as e:
        print(f"[Server酱] 导入失败: {e}")
        return
    r = send_server_chan(title, content)
    if r.get("success"):
        print(f"[Server酱] 已推送 ({r.get('source')})")
    else:
        print(f"[Server酱] 推送失败: {r.get('message')}")


def _alert_step_fail(
    day,
    *,
    step: str,
    detail: str = "",
    alert_key: str = "",
    live_only: bool = False,
) -> None:
    """主流程关键步骤失败时即时报警（与终局汇总分开）。"""
    day_s = day.strftime("%Y-%m-%d") if hasattr(day, "strftime") else str(day)
    title = f"{_mode_title_prefix(live_only)} 盘后批跑失败 {day_s} · {step}"
    lines = [
        _mode_body_line(live_only),
        f"**日期**：{day_s}",
        f"**步骤**：{step}",
        f"**时间**：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
    ]
    if detail:
        lines.append(f"**详情**：{detail}")
    lines.append("")
    lines.append("批跑将继续后续步骤（除非为入口门禁中止）。")
    try:
        from utils.server_chan_notify import notify_alert

        r = notify_alert(
            title,
            "\n".join(lines),
            alert_key=alert_key or ("batch_fail_%s_%s" % (day_s, step))[:120],
            cooldown_sec=0,
        )
        if r.get("skipped"):
            print(f"[Server酱] 跳过（冷却）: {step}")
        elif r.get("success"):
            print(f"[Server酱] 步骤报警已推送: {step}")
        else:
            print(f"[Server酱] 步骤报警失败: {r.get('message')}")
    except Exception as e:
        print(f"[Server酱] 步骤报警异常: {e}")


def _notify_daily_batch(
    day,
    *,
    status: str,
    failed: Sequence[str],
    cos_status: Optional[str] = None,
    note: str = "",
    wechat_draft_status: Optional[str] = None,
    live_only: bool = False,
) -> None:
    """盘后批跑结束推送 Server酱（收件人见 data/notify_server_chan.json）。"""
    day_s = day.strftime("%Y-%m-%d") if hasattr(day, "strftime") else str(day)
    ok = status == "ok" and not failed
    title = (
        f"{_mode_title_prefix(live_only)} 盘后批跑"
        f"{'成功' if ok else '异常'} {day_s}"
    )
    lines = [
        _mode_body_line(live_only),
        f"**日期**：{day_s}",
        f"**状态**：{status}",
        f"**结束时间**：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
    ]
    if note:
        lines.append(f"**说明**：{note}")
    if live_only:
        lines.append("**COS**：已跳过（仅实盘模式）")
    else:
        if cos_status is not None:
            lines.append(f"**COS 上传**：{cos_status}")
        if wechat_draft_status is not None:
            lines.append(f"**公众号草稿**：{wechat_draft_status}")
    if failed:
        lines.append(f"**失败项（{len(failed)}）**：")
        for name in failed[:30]:
            lines.append(f"- {name}")
        if len(failed) > 30:
            lines.append(f"- …另有 {len(failed) - 30} 项")
    else:
        lines.append("**失败项**：无")
    if not live_only:
        lines.append("")
        lines.append(
            "COS 树：https://ant-quant-data-1428892855.cos.ap-guangzhou.myqcloud.com/cos/"
        )
        lines.append(
            "离线包：https://ant-quant-data-1428892855.cos.ap-guangzhou.myqcloud.com/ant-quant-data.zip"
        )
    _send_server_chan(title, "\n".join(lines))


def _record_fail(
    failed: List[str],
    day,
    *,
    label: str,
    step: str,
    detail: str = "",
    alert: bool = True,
    live_only: bool = False,
) -> None:
    failed.append(label)
    if alert:
        _alert_step_fail(
            day, step=step, detail=detail or label, live_only=live_only
        )



def _run_capital_flow_with_retry(
    script_dir: str,
    today,
    *,
    live_only: bool = False,
    stop_retry: Optional[Callable[[], bool]] = None,
) -> Tuple[int, str]:
    """东财主力资金流：先抓一次；未合格则轮询本地产物直至合格/超时（不反复打东财）。"""
    d8 = today.strftime("%Y%m%d") if hasattr(today, "strftime") else str(today).replace("-", "")[:8]
    today_str = today.strftime("%Y-%m-%d") if hasattr(today, "strftime") else str(today)
    args = (f"--save-date={d8}", "--min-amount=3000")
    label = _job_label("get_capital_flow_selenium.py", args)

    def _cf_ok() -> Tuple[bool, str]:
        try:
            from utils.post_market_completeness import check_capital_flow

            return check_capital_flow(today)
        except Exception as e:
            return False, str(e)

    ok0, det0 = _cf_ok()
    if ok0:
        print(f"[资金流] 本地已合格，跳过抓取：{det0}")
        return 0, f"本地已合格：{det0}"

    print("[步骤] 主力资金流（仅东财 push2，尝试 1 次）…")
    rc = _run_job(script_dir, "get_capital_flow_selenium.py", args)
    ok_cf, det_cf = _cf_ok()
    if rc == 0 and ok_cf:
        return 0, "成功"

    detail = det_cf if not ok_cf else f"exit={rc}"
    if stop_retry and stop_retry():
        _alert_step_fail(
            today,
            step="主力资金流·已停止",
            detail=f"{label} 未合格（{detail}）；用户停止，后续步骤未跑。",
            alert_key=f"capital_flow_stop_{d8}",
            live_only=live_only,
        )
        return rc or 1, f"已停止 exit={rc}"

    _alert_step_fail(
        today,
        step="主力资金流·等待本地合格",
        detail=(
            f"{label} 未合格（{detail}）。"
            f"批跑进入等待：每 {CAPITAL_FLOW_WAIT_POLL_SEC}s 检查本地 CSV，"
            f"最长 {CAPITAL_FLOW_WAIT_TIMEOUT_SEC}s；等待期间不自动反复抓取。"
            f"请手动补跑主力净流入，合格后将自动继续选股。"
        ),
        alert_key=f"capital_flow_wait_{d8}",
        live_only=live_only,
    )

    t0 = time.time()
    attempt = 0
    while True:
        attempt += 1
        if stop_retry and stop_retry():
            _alert_step_fail(
                today,
                step="主力资金流·已停止等待",
                detail="用户停止等待主力净流入合格，后续步骤未跑。",
                alert_key=f"capital_flow_stop_{d8}",
                live_only=live_only,
            )
            return 1, "已停止等待"
        ok_cf, det_cf = _cf_ok()
        elapsed = int(time.time() - t0)
        if ok_cf:
            _send_server_chan(
                f"{_mode_title_prefix(live_only)} 主力净流入已合格 {today_str}",
                (
                    f"{_mode_body_line(live_only)}\n"
                    f"**日期**：{today_str}\n"
                    f"**结果**：等待后合格（{det_cf}）\n"
                    f"**已等**：{elapsed}s\n"
                    f"**时间**：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                ),
            )
            print(f"[资金流] 本地已合格，继续后续：{det_cf}")
            return 0, f"等待后合格：{det_cf}"
        if elapsed >= CAPITAL_FLOW_WAIT_TIMEOUT_SEC:
            _alert_step_fail(
                today,
                step="主力资金流·等待超时",
                detail=(
                    f"等待 {CAPITAL_FLOW_WAIT_TIMEOUT_SEC}s 仍未合格（{det_cf}）。"
                    f"批跑中止，选股未执行。"
                ),
                alert_key=f"capital_flow_wait_timeout_{d8}",
                live_only=live_only,
            )
            print(f"[资金流] 等待超时仍未合格：{det_cf}")
            return 1, f"等待超时：{det_cf}"
        if attempt % 10 == 0:
            _alert_step_fail(
                today,
                step="主力资金流·仍在等待",
                detail=f"已等待约 {elapsed}s 仍未合格（{det_cf}），继续轮询本地产物。",
                alert_key=f"capital_flow_wait_remind_{d8}",
                live_only=live_only,
            )
        remain = max(0, CAPITAL_FLOW_WAIT_TIMEOUT_SEC - elapsed)
        print(
            f"[资金流] 等待主力净流入合格… #{attempt} "
            f"已等 {elapsed}s 剩余约 {remain}s（{det_cf}）"
        )
        time.sleep(CAPITAL_FLOW_WAIT_POLL_SEC)


def _upload_wechat_draft_with_retry(
    script_dir: str,
    today,
    today_str: str,
    *,
    live_only: bool = False,
) -> Tuple[int, str]:
    """上传公众号草稿；遇 IP 白名单错误先报警，再每分钟重试直至成功。"""
    wx_args = ("--date", today_str)
    label = _job_label("tools/upload_cos_wechat_draft.py", wx_args)
    attempt = 0
    whitelist_alerted = False

    while True:
        attempt += 1
        print(f"[步骤] 微信公众号草稿（第 {attempt} 次）…")
        rc = _run_job(script_dir, "tools/upload_cos_wechat_draft.py", wx_args)
        if rc == 0:
            status = "成功" if attempt == 1 else f"成功（重试 {attempt} 次后）"
            if attempt > 1:
                _send_server_chan(
                    f"{_mode_title_prefix(live_only)} 公众号草稿已恢复 {today_str}",
                    f"{_mode_body_line(live_only)}\n"
                    f"**日期**：{today_str}\n**结果**：{status}\n"
                    f"**时间**：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                )
            return 0, status

        if rc == EXIT_WECHAT_IP_WHITELIST:
            if not whitelist_alerted:
                whitelist_alerted = True
                _alert_step_fail(
                    today,
                    step="公众号草稿·IP白名单",
                    detail=(
                        "当前公网 IP 不在微信公众号 IP 白名单（40164）。"
                        "请到公众平台加入白名单；脚本将每 %d 秒自动重试。"
                        % WECHAT_RETRY_SEC
                    ),
                    alert_key=f"wechat_ip_whitelist_{today_str}",
                    live_only=live_only,
                )
            else:
                # 每 10 次提醒一次，避免刷屏
                if attempt % 10 == 0:
                    _alert_step_fail(
                        today,
                        step="公众号草稿·IP白名单仍未恢复",
                        detail=f"已重试 {attempt} 次，仍为白名单错误，继续每分钟重试。",
                        alert_key=f"wechat_ip_whitelist_remind_{today_str}",
                        live_only=live_only,
                    )
            print(
                f"[微信草稿] IP 白名单错误，{WECHAT_RETRY_SEC} 秒后重试 "
                f"（已尝试 {attempt} 次）…"
            )
            time.sleep(WECHAT_RETRY_SEC)
            continue

        # 非白名单失败：报警一次后返回，不无限重试
        _alert_step_fail(
            today,
            step="公众号草稿",
            detail=f"{label} exit={rc}",
            alert_key=f"wechat_draft_fail_{today_str}",
            live_only=live_only,
        )
        return rc, f"失败 exit={rc}"


def _select_jobs(live_only: bool) -> List[JobStep]:
    """后续程序列表：实盘精简 = LIVE；全量 = LIVE头 + 研究GUI + F10 + 机构榜 + 龙虎榜。

    实盘：东财 → 选股 → F10。
    全量：东财 → 选股 → 研究GUI… → F10 → 机构榜 → 龙虎榜分析 → 龙虎榜溢价复盘。
    龙虎榜源数据常偏晚，放在 F10、机构榜之后。
    """
    if live_only:
        return list(LIVE_JOBS)
    head = LIVE_JOBS[:-1]
    f10 = LIVE_JOBS[-1]
    inst = ("inst_net_rank_gui.py", ("--auto-run",), "机构榜")
    lhb = ("lhb_analysis_gui.py", ("--auto-run",), "龙虎榜分析")
    lhb_premium = ("tools/lhb_premium_daily_verify.py", ("--auto-run",), "龙虎榜溢价复盘")
    return list(head) + list(FULL_EXTRA_JOBS) + [f10, inst, lhb, lhb_premium]


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        from utils.http_ipv4 import install_prefer_ipv4

        install_prefer_ipv4()
    except Exception:
        pass
    args = _parse_args(argv)
    live_only = bool(args.live_only)

    today = datetime.now().date()
    if not is_tradeday(today):
        print(f"[跳过] {today} 不是交易日，不执行盘后批跑。")
        return 0

    script_dir = os.path.dirname(os.path.abspath(__file__))
    mode_s = _mode_tag(live_only)
    print(f"[执行] {today} 是交易日，开始盘后批跑。模式={mode_s}")
    if live_only:
        print("[模式] 仅实盘：跳过研究 GUI / 盘后量能 / COS / 公众号 / 行情描绘；归档时保留选股结果")
    failed: List[str] = []
    cos_status: Optional[str] = None
    wechat_draft_status: Optional[str] = None
    today_str = today.strftime("%Y-%m-%d")

    # 1) 先等日线；失败则整批跳过
    print("[步骤] 等待 daily_cache 今日同步完成…")
    wait_rc = _run_job(script_dir, "wait_daily_cache_ready.py")
    if wait_rc != 0:
        print("[中止] daily_cache 未就绪，跳过全部后续程序。")
        _notify_daily_batch(
            today,
            status="aborted",
            failed=["wait_daily_cache_ready.py"],
            note="daily_cache 未就绪，后续全部未跑",
            live_only=live_only,
        )
        return 1

    # 2) 涨停日抓取；成功后再导出当日涨停家数行业/概念排名 CSV（失败只记错，不阻断）
    time.sleep(2)
    lu_rc = _run_job(script_dir, "limit_up_sector_monitor_web.py", ("--once",))
    if lu_rc != 0:
        _record_fail(
            failed,
            today,
            label=_job_label("limit_up_sector_monitor_web.py", ("--once",)),
            step="涨停日抓取",
            live_only=live_only,
        )
    else:
        time.sleep(2)
        export_args = ("--date", today_str, "--force")
        export_rc = _run_job(script_dir, "tools/export_limit_up_board_rank.py", export_args)
        if export_rc != 0:
            _record_fail(
                failed,
                today,
                label=_job_label("tools/export_limit_up_board_rank.py", export_args),
                step="涨停家数排名导出",
                live_only=live_only,
            )

    # 3) 主力资金流（仅东财）：失败则暂停批跑并重试，成功后再跑后续
    print("[步骤] 主力资金流（仅东财 push2；失败将暂停并重试）…")
    cf_rc, cf_status = _run_capital_flow_with_retry(
        script_dir, today, live_only=live_only
    )
    if cf_rc != 0:
        print(f"[中止] 主力资金流未完成：{cf_status}")
        _notify_daily_batch(
            today,
            status="aborted",
            failed=["get_capital_flow_selenium.py"],
            note=f"主力资金流中止：{cf_status}；后续全部未跑",
            live_only=live_only,
        )
        return 1

    # 4) 其余程序（顺序）— 失败步骤名用于报警标题
    jobs = _select_jobs(live_only)
    print(
        f"[执行] 共 {len(jobs)} 个后续程序（涨停抓取/LU/资金流已单独执行；模式={mode_s}）。"
    )
    for script_name, extra_args, step_name in jobs:
        time.sleep(2)
        rc = _run_job(script_dir, script_name, extra_args)
        if rc != 0:
            _record_fail(
                failed,
                today,
                label=_job_label(script_name, extra_args),
                step=step_name,
                detail=f"exit={rc}",
                live_only=live_only,
            )

    # 5) 批跑结束后归档旧文件（无论中间是否有失败，都执行；选股结果不归档）
    try:
        _archive_old_history(script_dir, today)
    except Exception as e:
        print(f"[归档] 失败: {e}")
        _record_fail(
            failed,
            today,
            label=f"history_archive: {e}",
            step="历史归档",
            detail=str(e),
            live_only=live_only,
        )

    if not live_only:
        # 4.5) 等今日盘后量能 top10（避免批跑早于 QMT 量能导致 COS 缺当日）
        print("[步骤] 等待 after_hours_rank 今日 top10 就绪…")
        ah_wait_rc = _run_job(script_dir, "wait_after_hours_rank_ready.py")
        if ah_wait_rc != 0:
            _record_fail(
                failed,
                today,
                label=_job_label("wait_after_hours_rank_ready.py"),
                step="等待盘后量能",
                detail=f"exit={ah_wait_rc}",
                live_only=live_only,
            )
            print("[警告] 盘后量能未就绪，仍将导出当前已有 top10 并继续上传 COS。")

        # 4.6) COS 导出兜底
        print("[步骤] 导出 after_hours → data/cos …")
        ah_rc = _run_job(script_dir, "tools/export_after_hours_top_to_jsonl.py")
        if ah_rc != 0:
            _record_fail(
                failed,
                today,
                label=_job_label("tools/export_after_hours_top_to_jsonl.py"),
                step="after_hours导出",
                detail=f"exit={ah_rc}",
                live_only=live_only,
            )

        # 5) 上传 COS
        print("[步骤] 上传 data/cos 到腾讯云 COS…")
        cos_args = ("--with-zip",)
        cos_rc = _run_job(script_dir, "tools/upload_cos_data.py", cos_args)
        if cos_rc == 0:
            cos_status = "成功（树 + zip）"
        else:
            cos_status = f"失败 exit={cos_rc}"
            _record_fail(
                failed,
                today,
                label=_job_label("tools/upload_cos_data.py", cos_args),
                step="COS上传",
                detail=cos_status,
                live_only=live_only,
            )

        # 5.5) 微信公众号草稿：已停发，批跑不再执行
        wechat_draft_status = None

        # 6) 市场行情日度描绘增量（本地 CSV，不进 COS）
        print("[步骤] 市场行情日度描绘增量…")
        regime_args = ("--incremental",)
        regime_rc = _run_job(
            script_dir, "tools/export_market_regime_to_csv.py", regime_args
        )
        if regime_rc != 0:
            _record_fail(
                failed,
                today,
                label=_job_label("tools/export_market_regime_to_csv.py", regime_args),
                step="行情描绘增量",
                detail=f"exit={regime_rc}",
                live_only=live_only,
            )
    else:
        print("[跳过] 仅实盘模式：盘后量能 / COS / 行情描绘 均未执行")

    # 7) Server酱终局摘要（保留）
    status = "ok" if not failed else "partial_fail"
    _notify_daily_batch(
        today,
        status=status,
        failed=failed,
        cos_status=cos_status,
        wechat_draft_status=wechat_draft_status,
        live_only=live_only,
    )

    # 8) 涨停 tick 窗口采集（N=10，幂等补缺）
    #    放在所有任务完成、终局通知发出之后；仅全量机跑，实盘机跳过。
    #    成败不进终局摘要、不改退出码（附加研究任务，不阻断主流程）。
    if not live_only:
        try:
            tick_rc = _run_job(
                script_dir,
                "tools/collect_limit_up_tick_window.py",
                ("--date", today_str),
            )
            print(f"[涨停tick采集] 完成 exit={tick_rc}")
        except Exception as e:
            print(f"[涨停tick采集] 异常: {e}")

    if failed:
        print(f"[完成] 盘后批跑结束（{mode_s}），存在失败项 {len(failed)} 个。")
        return 1

    print(f"[完成] 盘后批跑结束（{mode_s}），全部成功。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
