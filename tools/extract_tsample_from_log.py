# -*- coding: utf-8 -*-
"""从 QMT FormulaOutput 日志提取卖出回测的「时点采样」，转成表供外部复算。

背景
----
QMT 侧不允许把 tick 落盘，但回测模板可以把各时点成交价通过日志带出来：
    ANT_MZ1_SELL_BT|TSAMPLE|{"c":..,"d":..,"pre":..,"cost":..,"hi":..,"lo":..,"px":{..},"mx":{..}}
本脚本只读日志、只在项目目录写 csv，不碰 QMT 数据目录。

用法
----
    python tools/extract_tsample_from_log.py                 # 今天的日志
    python tools/extract_tsample_from_log.py --date 20261205
    python tools/extract_tsample_from_log.py --all           # 全部历史
    python tools/extract_tsample_from_log.py --drop-dup      # 同 (代码,日期) 只留最后一条

输出
----
    data/tsample/tsample_YYYYMMDD.csv   （--all 时为 tsample_all.csv）
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "ANT_MZ1_SELL_BT|TSAMPLE|"
DEFAULT_QMT_ROOT = Path(r"D:\国金证券QMT交易端2")


def qmt_log_dir() -> Path:
    """优先读 data/config.ini 的 qmt_python_dir，退回默认交易端目录。"""
    cfg = ROOT / "data" / "config.ini"
    try:
        import configparser

        cp = configparser.ConfigParser()
        cp.read(str(cfg), encoding="utf-8")
        py_dir = (cp.get("qmt_builtin", "qmt_python_dir", fallback="") or "").strip()
        if py_dir:
            return Path(py_dir).parent / "userdata" / "log"
    except Exception:
        pass
    return DEFAULT_QMT_ROOT / "userdata" / "log"


def iter_sample_lines(path: Path):
    """逐行产出 (行号, payload dict)。"""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for no, line in enumerate(fh, 1):
                idx = line.find(PREFIX)
                if idx < 0:
                    continue
                body = line[idx + len(PREFIX):].strip()
                if not body:
                    continue
                try:
                    payload = json.loads(body)
                except Exception:
                    continue
                if isinstance(payload, dict):
                    yield no, payload
    except OSError:
        return


def flatten(payload: Dict[str, Any], line_no: int, log_name: str) -> Dict[str, Any]:
    px = payload.get("px") or {}
    mx = payload.get("mx") or {}
    row = {
        "代码": str(payload.get("c") or "").zfill(6),
        "日期": str(payload.get("d") or ""),
        "昨收": payload.get("pre"),
        "成本": payload.get("cost"),
        "当日最高": payload.get("hi"),
        "当日最低": payload.get("lo"),
        "涨停价": payload.get("lu"),
        "持仓量": payload.get("vol"),
    }
    for hm in sorted(px.keys()):
        row["价_" + hm] = px.get(hm)
        row["高_" + hm] = mx.get(hm)
    row["_日志"] = log_name
    row["_行号"] = line_no
    return row


def collect(paths: List[Path], drop_dup: bool = False) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for p in paths:
        for no, payload in iter_sample_lines(p):
            rows.append(flatten(payload, no, p.name))
    if drop_dup and rows:
        latest: Dict[Any, Dict[str, Any]] = {}
        order: List[Any] = []
        for r in rows:
            key = (r["代码"], r["日期"])
            if key not in latest:
                order.append(key)
            latest[key] = r
        rows = [latest[k] for k in order]
    return rows


def write_csv(rows: List[Dict[str, Any]], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    headers: List[str] = []
    for r in rows:
        for k in r.keys():
            if k not in headers:
                headers.append(k)
    with out.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=headers)
        w.writeheader()
        for r in rows:
            w.writerow(r)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="提取 QMT 日志里的回测时点采样")
    ap.add_argument("--date", help="YYYYMMDD，默认今天")
    ap.add_argument("--all", action="store_true", help="扫全部历史日志")
    ap.add_argument("--drop-dup", action="store_true", help="同代码同日只保留最后一条")
    ap.add_argument("--log-dir", help="覆盖日志目录")
    args = ap.parse_args(argv)

    log_dir = Path(args.log_dir) if args.log_dir else qmt_log_dir()
    if not log_dir.is_dir():
        print("日志目录不存在: %s" % log_dir)
        return 2

    if args.all:
        paths = sorted(log_dir.glob("XtClient_FormulaOutput_*.log"))
        out = ROOT / "data" / "tsample" / "tsample_all.csv"
    else:
        day = args.date or datetime.now().strftime("%Y%m%d")
        paths = [log_dir / ("XtClient_FormulaOutput_%s.log" % day)]
        paths = [p for p in paths if p.is_file()]
        out = ROOT / "data" / "tsample" / ("tsample_%s.csv" % day)

    if not paths:
        print("没有匹配的日志文件")
        return 2

    rows = collect(paths, drop_dup=args.drop_dup)
    if not rows:
        print("这些日志里没有 %s 记录（回测可能还没跑，或模板未启用采样）" % PREFIX.strip("|"))
        print("已检查 %d 个文件：%s" % (len(paths), ", ".join(p.name for p in paths[:3])))
        return 1

    write_csv(rows, out)

    dates = sorted({r["日期"] for r in rows})
    codes = {r["代码"] for r in rows}
    px_cols = [k for k in rows[0].keys() if k.startswith("价_")]
    print("提取 %d 条采样 | 代码 %d 只 | 日期 %d 个 (%s ~ %s)" % (
        len(rows), len(codes), len(dates), dates[0], dates[-1]))
    print("时点列 %d 个: %s" % (len(px_cols), ", ".join(c[2:] for c in px_cols)))
    print("写出: %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
