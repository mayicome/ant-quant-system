# -*- coding: utf-8 -*-
"""盘后批跑 GUI。

手动（默认，直接运行本文件）：
  - 不因「今天非交易日」跳过；目标日 = 最近一个交易日
  - 先展示各数据是否齐全，再选「全部重新获取」或勾选单项重跑

定时（计划任务 bat 传 --scheduled）：
  - 非交易日则提示跳过并挂起至次日 09:00
  - 交易日自动顺序跑全流程

未手动关闭时，次日 09:00 自动退出。
"""
from __future__ import annotations

import argparse
import os
import sys
import traceback
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Set

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.chdir(ROOT)

# 券商/办公网常黑洞 IPv6；进程级强制 IPv4（子进程另由 pipeline 注入）
try:
    from utils.http_ipv4 import install_prefer_ipv4

    install_prefer_ipv4()
except Exception:
    pass

# 须在 PyQt / 打日志前关闭 Quick Edit，否则误点黑窗会冻住整批跑
try:
    from utils.win_console import disable_quick_edit

    disable_quick_edit()
except Exception:
    pass

from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QFont
from PyQt5.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStatusBar,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from utils.post_market_completeness import check_all  # noqa: E402
from utils.post_market_pipeline import (  # noqa: E402
    PipelineStep,
    build_step_catalog,
    project_root,
    resolve_asof_day,
    run_step,
)


STATUS_PENDING = "等待"
STATUS_RUNNING = "进行中"
STATUS_OK = "成功"
STATUS_FAIL = "失败"
STATUS_SKIP = "跳过"
STATUS_RETRY = "重试中"

COL_CHECK, COL_NAME, COL_READY, COL_FINISHED, COL_STATUS, COL_DETAIL = range(6)

_DEFAULT_POST_MARKET_BAT = r"D:\run_all_if_trading_day.bat"


def _launcher_settings_path() -> str:
    return os.path.join(ROOT, "data", "launcher_settings.json")


def _load_launcher_settings() -> dict:
    path = _launcher_settings_path()
    data = {
        "post_market_bat": _DEFAULT_POST_MARKET_BAT,
        "post_market_watch_date": "",
        "auto_update_check_on_start": True,
        "update_mirrors": [],
    }
    if not os.path.isfile(path):
        return data
    try:
        import json

        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return data
    if isinstance(raw, dict):
        bat = str(raw.get("post_market_bat") or "").strip()
        if bat:
            data["post_market_bat"] = bat
        data["post_market_watch_date"] = str(raw.get("post_market_watch_date") or "").strip()
        if "auto_update_check_on_start" in raw:
            data["auto_update_check_on_start"] = bool(raw.get("auto_update_check_on_start"))
        mirrors = raw.get("update_mirrors")
        if isinstance(mirrors, list):
            data["update_mirrors"] = [str(x).strip() for x in mirrors if str(x).strip()]
        # 保留其它未知键，保存时合并回去
        data["_raw"] = raw
    return data


def _save_post_market_bat(bat_path: str, prev: Optional[dict] = None) -> None:
    import json

    path = _launcher_settings_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {}
    if isinstance(prev, dict):
        raw = prev.get("_raw") if isinstance(prev.get("_raw"), dict) else prev
        if isinstance(raw, dict):
            payload.update(raw)
    for k in ("post_market_bat", "post_market_watch_date", "auto_update_check_on_start", "update_mirrors"):
        if k in (prev or {}) and k not in payload:
            payload[k] = prev[k]
    if not payload and os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                old = json.load(f)
            if isinstance(old, dict):
                payload.update(old)
        except Exception:
            pass
    payload["post_market_bat"] = str(bat_path or "").strip()
    payload.pop("_raw", None)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


class Worker(QThread):
    step_started = pyqtSignal(str)
    step_finished = pyqtSignal(str, bool, int, str)  # id, ok, code, detail
    log_line = pyqtSignal(str)
    all_done = pyqtSignal()

    def __init__(
        self,
        step_ids: List[str],
        *,
        asof: date,
        live_only: bool,
        use_asof_freeze: bool,
        stop_on_gate_fail: bool = True,
        capital_flow_selenium_fallback: bool = False,
        capital_flow_auto_retry: bool = True,
        parent=None,
    ):
        super().__init__(parent)
        self.step_ids = list(step_ids)
        self.asof = asof
        self.live_only = live_only
        self.use_asof_freeze = use_asof_freeze
        self.stop_on_gate_fail = stop_on_gate_fail
        self.capital_flow_selenium_fallback = bool(capital_flow_selenium_fallback)
        self.capital_flow_auto_retry = bool(capital_flow_auto_retry)
        self._stop_wechat = False
        self._stop_capital_flow = False
        self._abort = False

    def request_stop_wechat_retry(self) -> None:
        self._stop_wechat = True

    def request_stop_capital_flow_retry(self) -> None:
        self._stop_capital_flow = True

    def request_abort(self) -> None:
        self._abort = True

    def run(self) -> None:
        root = project_root()
        gate_ids = {"daily_cache", "capital_flow"}
        for sid in self.step_ids:
            if self._abort:
                break
            self.step_started.emit(sid)
            self.log_line.emit(f">>> 开始 {sid}")
            try:
                result = run_step(
                    sid,
                    script_dir=root,
                    asof=self.asof,
                    live_only=self.live_only,
                    use_asof_freeze=self.use_asof_freeze,
                    wechat_auto_retry=True,
                    stop_wechat_retry=lambda: self._stop_wechat,
                    capital_flow_auto_retry=self.capital_flow_auto_retry,
                    stop_capital_flow_retry=lambda: self._stop_capital_flow,
                    capital_flow_selenium_fallback=self.capital_flow_selenium_fallback,
                    sleep_between=1.0,
                )
                self.step_finished.emit(
                    sid, result.ok, result.exit_code, result.detail or ""
                )
                self.log_line.emit(
                    f"<<< 结束 {sid} ok={result.ok} code={result.exit_code} {result.detail}"
                )
                if (
                    self.stop_on_gate_fail
                    and sid in gate_ids
                    and not result.ok
                    and not result.skipped
                ):
                    self.log_line.emit("[中止] 门禁失败（日线或主力净流入），后续自动步骤不再执行")
                    break
            except Exception as e:
                self.step_finished.emit(sid, False, 1, str(e))
                self.log_line.emit(f"<<< 异常 {sid}: {e}\n{traceback.format_exc()}")
        self.all_done.emit()



class AsofResolveWorker(QThread):
    """后台解析手动模式目标交易日，避免卡在日历网络请求上。"""

    done = pyqtSignal(object)  # date
    failed = pyqtSignal(str)

    def run(self) -> None:
        try:
            self.done.emit(resolve_asof_day())
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class PostMarketWindow(QMainWindow):
    def __init__(self, *, scheduled: bool = False, live_only: bool = False):
        super().__init__()
        self.scheduled = scheduled
        self.live_only = live_only
        self.today = date.today()
        # 手动模式先出窗，目标日在后台解析（避免卡在交易日历网络）
        self.asof = self.today
        self._asof_ready = bool(scheduled)
        self._asof_worker: Optional[AsofResolveWorker] = None
        self.steps: List[PipelineStep] = build_step_catalog(live_only=live_only)
        self.step_by_id: Dict[str, PipelineStep] = {s.id: s for s in self.steps}
        self.row_by_id: Dict[str, int] = {}
        self.status_by_id: Dict[str, str] = {}
        self.worker: Optional[Worker] = None
        self._pipeline_busy = False
        # 定时模式：主力资金流定时口径失败后，自动按手动口径（Selenium 兜底）补跑一次
        self._auto_cf_fallback_done = False
        self._auto_cf_fallback_recovered = False
        self._auto_cf_continue_done = False
        self._close_at = datetime.combine(
            self.today + timedelta(days=1), datetime.strptime("09:00", "%H:%M").time()
        )

        mode = "定时" if scheduled else "手动"
        tag = "仅实盘" if live_only else "全量"
        asof_title = str(self.asof) if self._asof_ready else "解析中…"
        self.setWindowTitle(f"盘后批跑 · {mode} · {tag} · 目标日 {asof_title}")
        self.resize(980, 720)
        self._build_ui()

        self._close_timer = QTimer(self)
        self._close_timer.setInterval(30_000)
        self._close_timer.timeout.connect(self._tick_auto_close)
        self._close_timer.start()
        self._tick_auto_close()

        if scheduled:
            self._refresh_completeness()
            QTimer.singleShot(400, self._start_scheduled)
        else:
            self._set_phase_waiting_asof()
            QTimer.singleShot(0, self._start_asof_resolve)

    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)

        self.hdr = QLabel()
        self.hdr.setWordWrap(True)
        font = QFont()
        font.setPointSize(10)
        self.hdr.setFont(font)
        layout.addWidget(self.hdr)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["重跑", "步骤", "数据齐全", "最近完成", "运行状态", "说明"]
        )
        self.table.horizontalHeader().setSectionResizeMode(COL_NAME, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(COL_DETAIL, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        layout.addWidget(self.table, 1)

        btn_row = QHBoxLayout()
        self.btn_rerun_all = QPushButton("全部重新获取")
        self.btn_rerun_all.clicked.connect(self._on_rerun_all)
        self.btn_rerun_sel = QPushButton("仅重新获取勾选项")
        self.btn_rerun_sel.clicked.connect(self._on_rerun_selected)
        self.btn_clear_checks = QPushButton("清空勾选")
        self.btn_clear_checks.setToolTip("取消表格中所有步骤勾选，便于逐项勾选测试")
        self.btn_clear_checks.clicked.connect(self._on_clear_checks)
        self.btn_clear_checks.setEnabled(False)
        self.btn_refresh = QPushButton("刷新齐全状态")
        self.btn_refresh.clicked.connect(self._refresh_completeness)
        self.btn_continue = QPushButton("从失败门禁后继续")
        self.btn_continue.clicked.connect(self._on_continue_after_gate)
        self.btn_continue.setEnabled(False)
        self.btn_stop_wechat = QPushButton("停止公众号自动重试")
        self.btn_stop_wechat.clicked.connect(self._on_stop_wechat)
        self.btn_stop_wechat.setEnabled(False)
        self.btn_stop_capital = QPushButton("停止资金流自动重试")
        self.btn_stop_capital.clicked.connect(self._on_stop_capital_flow)
        self.btn_stop_capital.setEnabled(False)
        self.btn_retry_fail = QPushButton("重跑当前失败行")
        self.btn_retry_fail.clicked.connect(self._on_retry_failed_row)
        btn_row.addWidget(self.btn_rerun_all)
        btn_row.addWidget(self.btn_rerun_sel)
        btn_row.addWidget(self.btn_clear_checks)
        btn_row.addWidget(self.btn_refresh)
        btn_row.addWidget(self.btn_continue)
        btn_row.addWidget(self.btn_retry_fail)
        # 已从盘后批跑去掉公众号草稿，按钮保留但默认隐藏
        self.btn_stop_wechat.setVisible(False)
        # btn_row.addWidget(self.btn_stop_wechat)
        btn_row.addWidget(self.btn_stop_capital)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        # 启动器 17:31 补启动用的 bat 路径（写到 data/launcher_settings.json）
        bat_box = QVBoxLayout()
        bat_title = QLabel("启动器盘后补启动（bat）")
        bat_title.setStyleSheet("font-weight: bold; color: #333;")
        bat_box.addWidget(bat_title)
        bat_row = QHBoxLayout()
        bat_row.setSpacing(8)
        bat_lbl = QLabel("盘后bat")
        self.bat_path_edit = QLineEdit()
        self._launcher_settings = _load_launcher_settings()
        self.bat_path_edit.setText(
            str(self._launcher_settings.get("post_market_bat") or "")
        )
        self.bat_path_edit.setPlaceholderText(r"例如 D:\run_all_if_trading_day.bat")
        self.bat_path_edit.setToolTip(
            "启动器每天 17:31 若这个 bat 还没在跑，就启动它。\n"
            "路径保存在 data/launcher_settings.json，各台电脑可以不同。"
        )
        self.bat_path_edit.editingFinished.connect(self._on_bat_path_edited)
        bat_browse = QPushButton("浏览")
        bat_browse.setFixedWidth(64)
        bat_browse.clicked.connect(self._browse_post_market_bat)
        bat_row.addWidget(bat_lbl)
        bat_row.addWidget(self.bat_path_edit, 1)
        bat_row.addWidget(bat_browse)
        bat_box.addLayout(bat_row)
        self.bat_hint = QLabel(
            "说明：启动器开着时才会在 17:31 按此路径补启动；关掉启动器则不会。"
        )
        self.bat_hint.setStyleSheet("color: #666666;")
        self.bat_hint.setWordWrap(True)
        bat_box.addWidget(self.bat_hint)
        layout.addLayout(bat_box)

        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(180)
        layout.addWidget(self.log)

        self.setStatusBar(QStatusBar())
        self._fill_table_rows()
        self._update_header()

    def _on_bat_path_edited(self) -> None:
        path = str(self.bat_path_edit.text() or "").strip()
        cur = str(self._launcher_settings.get("post_market_bat") or "")
        if path == cur:
            return
        try:
            _save_post_market_bat(path, self._launcher_settings)
            self._launcher_settings = _load_launcher_settings()
            self.bat_hint.setText(f"已保存盘后 bat：{path or '（空）'}")
            self._append_log(f"已保存启动器盘后 bat：{path or '（空）'}")
        except Exception as e:
            QMessageBox.warning(self, "盘后bat", f"保存失败：{e}")

    def _browse_post_market_bat(self) -> None:
        current = str(self.bat_path_edit.text() or "").strip()
        start_dir = os.path.dirname(current) if current else "D:\\"
        picked, _ = QFileDialog.getOpenFileName(
            self,
            "选择盘后批跑 bat",
            start_dir,
            "批处理 (*.bat);;所有文件 (*.*)",
        )
        if not picked:
            return
        self.bat_path_edit.setText(picked)
        self._on_bat_path_edited()

    def _update_header(self) -> None:
        mode = "定时自动" if self.scheduled else "手动补跑"
        asof_hint = ""
        if not self.scheduled:
            asof_hint = (
                "（非交易日或交易日 15:00 前 → 上一交易日；"
                "交易日 15:00 后 → 当天）"
            )
        live_src = ""
        if self.live_only:
            live_src = " · 已检测到实盘标记（data/qmt_live_only.flag / 环境变量）"
        asof_show = str(self.asof) if self._asof_ready else f"{self.asof}（解析中…）"
        self.hdr.setText(
            f"<b>{mode}</b>　今天 {self.today}　"
            f"<b>目标交易日 {asof_show}</b>{asof_hint}　"
            f"<b>{'仅实盘' if self.live_only else '全量'}</b>{live_src}<br>"
            f"未手动关闭时将于 <b>{self._close_at.strftime('%Y-%m-%d %H:%M')}</b> 自动退出。"
        )

    def _fill_table_rows(self) -> None:
        if self.scheduled:
            show = [s for s in self.steps if s.id != "final_notify"]
        else:
            show = [s for s in self.steps if s.selectable]
        self.table.setRowCount(len(show))
        self.row_by_id.clear()
        for i, step in enumerate(show):
            self.row_by_id[step.id] = i
            self.status_by_id[step.id] = STATUS_PENDING

            chk = QTableWidgetItem()
            flags = Qt.ItemIsSelectable | Qt.ItemIsEnabled
            if not self.scheduled and step.selectable:
                flags |= Qt.ItemIsUserCheckable
                chk.setFlags(flags)
                chk.setCheckState(Qt.Unchecked)
            else:
                chk.setFlags(flags)
            self.table.setItem(i, COL_CHECK, chk)

            self.table.setItem(i, COL_NAME, QTableWidgetItem(step.name))
            self.table.setItem(i, COL_READY, QTableWidgetItem("-"))
            self.table.setItem(i, COL_FINISHED, QTableWidgetItem("-"))
            self.table.setItem(i, COL_STATUS, QTableWidgetItem(STATUS_PENDING))
            self.table.setItem(i, COL_DETAIL, QTableWidgetItem(""))


    def _set_phase_waiting_asof(self) -> None:
        self.btn_rerun_all.setEnabled(False)
        self.btn_rerun_sel.setEnabled(False)
        self.btn_clear_checks.setEnabled(False)
        self.btn_refresh.setEnabled(False)
        self.btn_retry_fail.setEnabled(False)
        self._update_header()
        self._append_log("正在解析目标交易日（优先本地日历，新浪短超时）…")
        self.statusBar().showMessage("正在解析目标交易日…")

    def _start_asof_resolve(self) -> None:
        if self._asof_ready or self.scheduled:
            return
        if self._asof_worker is not None and self._asof_worker.isRunning():
            return
        worker = AsofResolveWorker(parent=self)
        self._asof_worker = worker
        worker.done.connect(self._on_asof_resolved)
        worker.failed.connect(self._on_asof_resolve_failed)
        worker.start()

    def _on_asof_resolved(self, day) -> None:
        self._asof_worker = None
        try:
            self.asof = day if isinstance(day, date) else date.fromisoformat(str(day))
        except Exception:
            self.asof = self.today
        self._asof_ready = True
        mode = "定时" if self.scheduled else "手动"
        tag = "仅实盘" if self.live_only else "全量"
        self.setWindowTitle(f"盘后批跑 · {mode} · {tag} · 目标日 {self.asof}")
        self._update_header()
        self._refresh_completeness()
        self._set_phase_manual_select()
        self.statusBar().showMessage(f"目标交易日已确定：{self.asof}", 5000)

    def _on_asof_resolve_failed(self, err: str) -> None:
        self._asof_worker = None
        # 失败时仍用今天作占位，并开放手动操作
        self._asof_ready = True
        self._append_log(f"目标交易日解析失败，暂用 {self.asof}：{err}")
        mode = "定时" if self.scheduled else "手动"
        tag = "仅实盘" if self.live_only else "全量"
        self.setWindowTitle(f"盘后批跑 · {mode} · {tag} · 目标日 {self.asof}")
        self._update_header()
        self._refresh_completeness()
        self._set_phase_manual_select()
        self.statusBar().showMessage("目标交易日解析失败，已用占位日期", 8000)

    def _set_phase_manual_select(self) -> None:
        self.btn_rerun_all.setEnabled(True)
        self.btn_rerun_sel.setEnabled(True)
        self.btn_clear_checks.setEnabled(True)
        self.btn_refresh.setEnabled(True)
        self._append_log(
            f"手动模式：目标日={self.asof}（最近交易日）。"
            "请查看齐全状态后选择「全部重新获取」或勾选后「仅重新获取勾选项」。"
        )

    def _refresh_completeness(self) -> None:
        ids = list(self.row_by_id.keys())
        results = {r["id"]: r for r in check_all(self.asof, ids)}
        for sid, row in self.row_by_id.items():
            r = results.get(sid) or {"ok": False, "detail": "无结果", "finished_at": ""}
            ok = bool(r.get("ok"))
            ready_item = QTableWidgetItem("齐全" if ok else "缺")
            ready_item.setForeground(QColor("#1b5e20" if ok else "#b71c1c"))
            self.table.setItem(row, COL_READY, ready_item)
            finished = str(r.get("finished_at") or "").strip() or "-"
            self.table.setItem(row, COL_FINISHED, QTableWidgetItem(finished))
            self.table.setItem(row, COL_DETAIL, QTableWidgetItem(str(r.get("detail") or "")))
            chk = self.table.item(row, COL_CHECK)
            step = self.step_by_id.get(sid)
            if chk and step and step.selectable and not self.scheduled:
                # 缺的默认勾上，齐全的默认不勾
                chk.setCheckState(Qt.Unchecked if ok else Qt.Checked)

    def _append_log(self, text: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.log.append(f"[{ts}] {text}")

    def _set_status(self, sid: str, status: str, detail: str = "") -> None:
        self.status_by_id[sid] = status
        row = self.row_by_id.get(sid)
        if row is None:
            return
        item = QTableWidgetItem(status)
        color = {
            STATUS_OK: "#1b5e20",
            STATUS_FAIL: "#b71c1c",
            STATUS_RUNNING: "#0d47a1",
            STATUS_RETRY: "#e65100",
            STATUS_SKIP: "#616161",
        }.get(status)
        if color:
            item.setForeground(QColor(color))
        self.table.setItem(row, COL_STATUS, item)
        if detail:
            self.table.setItem(row, COL_DETAIL, QTableWidgetItem(detail))

    def _set_controls_busy(self, busy: bool) -> None:
        self._pipeline_busy = busy
        self.btn_rerun_all.setEnabled(not busy and not self.scheduled)
        self.btn_rerun_sel.setEnabled(not busy and not self.scheduled)
        self.btn_clear_checks.setEnabled(not busy and not self.scheduled)
        self.btn_refresh.setEnabled(not busy)
        self.btn_retry_fail.setEnabled(not busy)
        self.btn_stop_wechat.setEnabled(busy)
        self.btn_stop_capital.setEnabled(busy)

    def _start_worker(
        self,
        step_ids: List[str],
        *,
        use_asof_freeze: bool,
        stop_on_gate_fail: bool,
        capital_flow_selenium_fallback: Optional[bool] = None,
        capital_flow_auto_retry: bool = True,
    ) -> None:
        if not self._asof_ready:
            QMessageBox.information(self, "批跑", "目标交易日仍在解析，请稍候。")
            return
        if self._pipeline_busy:
            QMessageBox.information(self, "批跑", "已有任务在执行。")
            return
        if not step_ids:
            QMessageBox.information(self, "批跑", "没有要执行的步骤。")
            return
        self._set_controls_busy(True)
        for sid in step_ids:
            self._set_status(sid, STATUS_PENDING)
        self.worker = Worker(
            step_ids,
            asof=self.asof,
            live_only=self.live_only,
            use_asof_freeze=use_asof_freeze,
            stop_on_gate_fail=stop_on_gate_fail,
            capital_flow_selenium_fallback=(
                not self.scheduled
                if capital_flow_selenium_fallback is None
                else bool(capital_flow_selenium_fallback)
            ),
            capital_flow_auto_retry=capital_flow_auto_retry,
            parent=self,
        )
        # 新一轮任务重置停止标志
        self.worker._stop_wechat = False
        self.worker._stop_capital_flow = False
        self.worker.step_started.connect(self._on_step_started)
        self.worker.step_finished.connect(self._on_step_finished)
        self.worker.log_line.connect(self._append_log)
        self.worker.all_done.connect(self._on_all_done)
        self.worker.start()

    def _on_step_started(self, sid: str) -> None:
        if sid == "wechat_draft":
            self._set_status(sid, STATUS_RETRY, "执行中（白名单失败会自动重试）")
        elif sid == "capital_flow":
            if self.scheduled:
                tip = "执行中（push2 失败即改用网页Selenium补跑；仍失败才等本地产物）"
            else:
                tip = "执行中（东财失败后改用网页Selenium；仍未合格则等待本地产物）"
            self._set_status(sid, STATUS_RETRY, tip)
        else:
            self._set_status(sid, STATUS_RUNNING)

    def _on_step_finished(self, sid: str, ok: bool, code: int, detail: str) -> None:
        self._set_status(
            sid,
            STATUS_OK if ok else STATUS_FAIL,
            detail or f"exit={code}",
        )
        if sid in ("daily_cache", "capital_flow") and not ok:
            self.btn_continue.setEnabled(True)

    def _pending_after_gate(self) -> List[str]:
        """日线门禁之后状态未成功、且仍在表格里的步骤 id。"""
        past_gate = False
        out: List[str] = []
        for s in self.steps:
            if s.id == "daily_cache":
                past_gate = True
                continue
            if not past_gate or s.id not in self.row_by_id:
                continue
            if self.status_by_id.get(s.id) != STATUS_OK:
                out.append(s.id)
        return out

    def _on_all_done(self) -> None:
        self._set_controls_busy(False)
        self._append_log("本批执行结束。")
        self._refresh_completeness()
        if not self.scheduled:
            return

        cf_status = self.status_by_id.get("capital_flow")

        # 1) 定时口径首次失败 → 自己再跑一遍「手动模式」的第5项：
        #    push2 失败后打开东财资金流页、改走 --selenium 网页翻页（>=3000 早停）。
        #    与手动「仅重新获取勾选项」口径一致；不再进 2 小时本地等待，失败立即通知。
        if cf_status == STATUS_FAIL and not self._auto_cf_fallback_done:
            self._auto_cf_fallback_done = True
            self._append_log(
                "[自动补跑] 主力资金流定时口径失败，改按手动口径"
                "（push2 失败后打开东财页 + --selenium 网页翻页）再跑一次…"
            )
            self._start_worker(
                ["capital_flow"],
                use_asof_freeze=True,
                stop_on_gate_fail=False,
                capital_flow_selenium_fallback=True,
                capital_flow_auto_retry=False,
            )
            return

        # 2) 补跑成功 → 把门禁之后没跑的步骤继续跑完，省得再手工点「从失败门禁后继续」
        if (
            self._auto_cf_fallback_done
            and cf_status == STATUS_OK
            and not self._auto_cf_continue_done
        ):
            self._auto_cf_fallback_recovered = True
            pending = self._pending_after_gate()
            if pending:
                self._auto_cf_continue_done = True
                self._append_log(
                    "[自动补跑] 主力资金流已恢复，继续执行后续 %d 个步骤…" % len(pending)
                )
                self._on_continue_after_gate()
                return

        # 3) 终局 Server酱（定时模式）；补跑失败才提示需要手工操作
        note = ""
        if self._auto_cf_fallback_done:
            if self._auto_cf_fallback_recovered:
                note = "主力资金流定时口径失败后已由自动补跑（手动口径 Selenium 兜底）恢复，无需手工处理。"
            else:
                note = (
                    "主力资金流自动补跑（手动口径 Selenium 兜底）仍失败；"
                    "请手工打开盘后批跑，清空勾选后仅勾选第5项，点「仅重新获取勾选项」。"
                )
        try:
            from run_all_if_trading_day import _notify_daily_batch

            failed = [
                self.step_by_id[sid].name
                for sid, st in self.status_by_id.items()
                if st == STATUS_FAIL and sid in self.step_by_id
            ]
            _notify_daily_batch(
                self.asof,
                status="ok" if not failed else "partial_fail",
                failed=failed,
                note=note,
                live_only=self.live_only,
            )
        except Exception as e:
            self._append_log(f"终局通知失败: {e}")

        # 涨停 tick 窗口采集（N=10 幂等补缺）：位置在所有批次任务完成、终局通知发出之后。
        # 仅全量机、仅定时模式，与终局通知同一时点；成败不影响通知与主流程。
        if not self.live_only:
            try:
                from utils.post_market_pipeline import _run_plain, project_root

                d8 = self.asof.strftime("%Y-%m-%d")
                self._append_log("[涨停tick采集] 开始（全量机，终局通知后）…")
                tick_rc = _run_plain(
                    project_root(),
                    "tools/collect_limit_up_tick_window.py",
                    ("--date", d8),
                )
                self._append_log(f"[涨停tick采集] 完成 exit={tick_rc}")
            except Exception as e:
                self._append_log(f"[涨停tick采集] 异常: {e}")

    def _ordered_ids(self, wanted: Set[str]) -> List[str]:
        return [s.id for s in self.steps if s.id in wanted and s.id in self.row_by_id]

    def _on_clear_checks(self) -> None:
        """手动模式：清空表格步骤勾选，方便逐项勾选测试。"""
        if self.scheduled:
            return
        n = 0
        for sid, row in self.row_by_id.items():
            item = self.table.item(row, COL_CHECK)
            step = self.step_by_id.get(sid)
            if not item or not step or not step.selectable:
                continue
            if item.checkState() == Qt.Checked:
                n += 1
            item.setCheckState(Qt.Unchecked)
        self._append_log(f"已清空勾选（此前已勾 {n} 项）")
        self.statusBar().showMessage("已清空勾选", 3000)

    def _on_rerun_all(self) -> None:
        ids = self._ordered_ids(set(self.row_by_id.keys()))
        # 手动：日线只检查不长时间等；仍放入列表
        self._start_worker(ids, use_asof_freeze=True, stop_on_gate_fail=True)

    def _on_rerun_selected(self) -> None:
        wanted: Set[str] = set()
        for sid, row in self.row_by_id.items():
            item = self.table.item(row, COL_CHECK)
            if item and item.checkState() == Qt.Checked:
                wanted.add(sid)
        self._start_worker(
            self._ordered_ids(wanted),
            use_asof_freeze=True,
            stop_on_gate_fail=False,
        )

    def _on_continue_after_gate(self) -> None:
        # 从门禁之后继续剩余未成功步骤
        self.btn_continue.setEnabled(False)
        self._start_worker(
            self._pending_after_gate(),
            use_asof_freeze=not self.scheduled,
            stop_on_gate_fail=True,
        )

    def _on_retry_failed_row(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            # 所有失败项
            wanted = {
                sid for sid, st in self.status_by_id.items() if st == STATUS_FAIL
            }
        else:
            wanted = set()
            for idx in rows:
                for sid, row in self.row_by_id.items():
                    if row == idx.row():
                        wanted.add(sid)
        self._start_worker(
            self._ordered_ids(wanted),
            use_asof_freeze=not self.scheduled,
            stop_on_gate_fail=False,
        )

    def _on_stop_wechat(self) -> None:
        if self.worker:
            self.worker.request_stop_wechat_retry()
            self._append_log("已请求停止公众号自动重试。")

    def _on_stop_capital_flow(self) -> None:
        if self.worker:
            self.worker.request_stop_capital_flow_retry()
            self._append_log("已请求停止资金流自动重试。")

    def _start_scheduled(self) -> None:
        from utils.trading_day import is_tradeday

        if not is_tradeday(self.today):
            for sid in self.row_by_id:
                self._set_status(sid, STATUS_SKIP, "非交易日")
            self._append_log(f"{self.today} 非交易日，跳过批跑。窗口保留至次日 09:00。")
            self.btn_rerun_all.setEnabled(False)
            self.btn_rerun_sel.setEnabled(False)
            return
        self.asof = self.today
        self._update_header()
        self._refresh_completeness()
        ids = [s.id for s in self.steps if s.id in self.row_by_id]
        self._append_log("定时模式：开始自动顺序执行…")
        # 2026-12-16：把资金流补跑提前到「push2 失败当场」。
        # 原定时口径首轮 capital_flow_selenium_fallback=False，push2 失败后
        # 直接进 _wait_capital_flow_qualified 等 2 小时本地 CSV，批次永远不结束，
        # 挂在 _on_all_done 的自动补跑因此永不触发。这里让首轮就允许 Selenium
        # 网页翻页兜底（手动口径），成功即继续后续步骤，不再干等；Selenium 仍
        # 失败才退回原来的本地等待作为最后兜底。
        self._start_worker(
            ids,
            use_asof_freeze=False,
            stop_on_gate_fail=True,
            capital_flow_selenium_fallback=True,
        )

    def _tick_auto_close(self) -> None:
        now = datetime.now()
        remain = self._close_at - now
        if remain.total_seconds() <= 0:
            self._append_log("已到次日 09:00，自动退出。")
            QApplication.instance().quit()
            return
        hrs = int(remain.total_seconds() // 3600)
        mins = int((remain.total_seconds() % 3600) // 60)
        self.statusBar().showMessage(
            f"自动关闭倒计时 {hrs}小时{mins}分（{self._close_at.strftime('%m-%d %H:%M')}）"
            + (" · 执行中…" if self._pipeline_busy else "")
        )


def _parse_args(argv=None):
    p = argparse.ArgumentParser(description="盘后批跑 GUI")
    p.add_argument(
        "--scheduled",
        action="store_true",
        help="定时任务模式：交易日检查 + 自动全流程（由 bat 传入）",
    )
    p.add_argument(
        "--live-only",
        action="store_true",
        help="仅实盘步骤",
    )
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    from utils.live_only import is_live_only_machine

    live_only = bool(args.live_only) or is_live_only_machine()
    app = QApplication(sys.argv)
    win = PostMarketWindow(scheduled=bool(args.scheduled), live_only=live_only)
    win.show()
    # 定时启动时前置到前台
    win.raise_()
    win.activateWindow()
    return app.exec_()


if __name__ == "__main__":
    raise SystemExit(main())
