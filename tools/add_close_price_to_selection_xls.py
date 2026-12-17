# -*- coding: utf-8 -*-
"""给 history_data 下的「选股结果_*_盘后_YYYY-MM-DD.xls」追加一列「收盘价」。

收盘价取自本地日线库 data/daily_cache/<代码>.<市场>.csv 中**选股当日**的 close。
- 幂等：已有「收盘价」列则原地刷新其值，不重复追加
- 先备份原表到 history_data/_bak_选股加收盘价_<时间戳>/（可用 --no-backup 关闭）
- 写临时文件再 os.replace，避免写坏原表

用法：
  py -3.11 tools/add_close_price_to_selection_xls.py                # 处理 增强选股逻辑
  py -3.11 tools/add_close_price_to_selection_xls.py --all-logic    # 全选/增强 全处理
  py -3.11 tools/add_close_price_to_selection_xls.py --dry-run      # 只体检，不改文件
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import xlrd
import xlwt

ROOT = Path(__file__).resolve().parents[1]
DAILY_DIR = ROOT / "data" / "daily_cache"
HIST_DIR = ROOT / "history_data"

NAME_RE = re.compile(r"^选股结果_(?P<logic>.+?)[-_]盘后_(?P<date>\d{4}-\d{2}-\d{2})\.xls$")
CLOSE_HEADER = "收盘价"

# 代码 -> 日线文件路径（只建一次索引）
_code_path: Dict[str, Path] = {}
# 代码 -> {日期: 收盘价}
_close_cache: Dict[str, Dict[str, float]] = {}


def build_code_index() -> None:
    if _code_path:
        return
    for p in DAILY_DIR.glob("*.csv"):
        stem = p.stem  # 000001.SZ
        code = stem.split(".")[0]
        if len(code) == 6 and code not in _code_path:
            _code_path[code] = p


def closes_of(code: str) -> Dict[str, float]:
    hit = _close_cache.get(code)
    if hit is not None:
        return hit
    out: Dict[str, float] = {}
    path = _code_path.get(code)
    if path is not None:
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    d = str(row.get("date") or "")[:10]
                    try:
                        out[d] = float(row.get("close"))
                    except (TypeError, ValueError):
                        continue
        except OSError:
            out = {}
    _close_cache[code] = out
    return out


def cell_text(sh: xlrd.sheet.Sheet, r: int, c: int) -> str:
    v = sh.cell_value(r, c)
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v).strip()


def find_col(header: List[str], name: str) -> Optional[int]:
    for i, h in enumerate(header):
        if str(h).strip() == name:
            return i
    return None


def read_rows(sh: xlrd.sheet.Sheet) -> Tuple[List[List[object]], int]:
    """返回 (rows[含表头], 表头行号)。表头=第一行非空行。"""
    hdr_row = 0
    for r in range(sh.nrows):
        if any(str(sh.cell_value(r, c)).strip() for c in range(sh.ncols)):
            hdr_row = r
            break
    rows: List[List[object]] = []
    for r in range(hdr_row, sh.nrows):
        vals: List[object] = []
        for c in range(sh.ncols):
            ctype = sh.cell_type(r, c)
            val = sh.cell_value(r, c)
            if ctype == xlrd.XL_CELL_DATE:
                try:
                    vals.append(
                        xlrd.xldate.xldate_as_datetime(val, sh.book.datemode).strftime("%Y-%m-%d")
                    )
                except Exception:
                    vals.append(str(val))
            elif ctype == xlrd.XL_CELL_BOOLEAN:
                # 满足条件 / 条件_* 是 Excel 逻辑值 TRUE/FALSE，必须原样保真
                vals.append(bool(val))
            elif ctype == xlrd.XL_CELL_EMPTY or ctype == xlrd.XL_CELL_BLANK:
                vals.append("")
            else:
                vals.append(val)
        rows.append(vals)
    return rows, hdr_row


def write_xls(path: Path, sheet_name: str, rows: List[List[object]]) -> None:
    wb = xlwt.Workbook(encoding="utf-8")
    ws = wb.add_sheet(sheet_name or "Sheet1")
    hdr_style = xlwt.easyxf("font: bold on; pattern: pattern solid, fore_colour light_yellow;")
    num_style = xlwt.easyxf(num_format_str="0.00")
    for r, row in enumerate(rows):
        for c, val in enumerate(row):
            if r == 0:
                ws.write(r, c, "" if val is None else str(val), hdr_style)
            elif isinstance(val, bool):
                ws.write(r, c, bool(val))
            elif isinstance(val, float):
                ws.write(r, c, val, num_style)
            elif isinstance(val, int):
                ws.write(r, c, val)
            else:
                ws.write(r, c, "" if val is None else str(val))
    # 常用列宽（股票代码/名称/板块/选股日），其余默认
    for c, w in ((0, 10), (1, 12), (2, 30), (3, 12)):
        if c < len(rows[0]):
            ws.col(c).width = 256 * w
    if len(rows[0]) > 0:
        ws.col(len(rows[0]) - 1).width = 256 * 10  # 收盘价列
    ws.set_panes_frozen(True)
    ws.set_horz_split_pos(1)
    tmp = path.with_suffix(".xls.tmp")
    wb.save(str(tmp))
    os.replace(str(tmp), str(path))


def process_one(path: Path, backup_dir: Optional[Path], dry_run: bool) -> dict:
    m = NAME_RE.match(path.name)
    file_date = m.group("date") if m else ""
    wb = xlrd.open_workbook(str(path))
    sh = wb.sheet_by_index(0)
    rows, _hdr = read_rows(sh)
    header = [str(x).strip() for x in rows[0]]
    c_code = find_col(header, "股票代码")
    c_sel = find_col(header, "选股日")
    if c_code is None:
        return {"file": path.name, "error": "表头缺少 股票代码 列"}

    # 已有收盘价列 → 复用；否则追加到末尾
    c_close = find_col(header, CLOSE_HEADER)
    if c_close is None:
        c_close = len(header)
        rows[0].append(CLOSE_HEADER)
        for r in range(1, len(rows)):
            rows[r].append("")
        header.append(CLOSE_HEADER)

    filled = 0
    missing: List[str] = []
    for r in range(1, len(rows)):
        code = ""
        try:
            code = cell_text(sh, r, c_code) if c_code < sh.ncols else str(rows[r][c_code])
        except Exception:
            code = str(rows[r][c_code]).strip()
        code = re.sub(r"\D", "", code)[:6]
        if not code:
            continue
        day = file_date
        if c_sel is not None:
            cand = str(rows[r][c_sel]).strip()[:10]
            if re.match(r"^\d{4}-\d{2}-\d{2}$", cand):
                day = cand
        px = closes_of(code).get(day)
        if px is None:
            missing.append("%s@%s" % (code, day))
            continue
        rows[r][c_close] = float(px)
        filled += 1

    result = {
        "file": path.name,
        "date": file_date,
        "rows": len(rows) - 1,
        "filled": filled,
        "missing": missing,
        "close_col": c_close,
    }
    if dry_run:
        return result
    if backup_dir is not None:
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(path), str(backup_dir / path.name))
    write_xls(path, sh.name, rows)
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(HIST_DIR))
    ap.add_argument("--logic", default="增强选股逻辑", help="文件名里的逻辑名，如 增强选股逻辑")
    ap.add_argument("--all-logic", action="store_true", help="不区分逻辑名，全部 *_盘后_*.xls")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-backup", action="store_true")
    args = ap.parse_args()

    build_code_index()
    src_dir = Path(args.dir)
    files = sorted(src_dir.glob("*盘后_*.xls"), key=lambda p: p.name)
    picked = [p for p in files if args.all_logic or (args.logic and args.logic in p.name)]
    if not picked:
        print("未找到匹配的 xls：%s" % src_dir)
        return 1

    backup_dir = None
    if not args.dry_run and not args.no_backup:
        backup_dir = src_dir / ("_bak_选股加收盘价_%s" % datetime.now().strftime("%Y%m%d_%H%M%S"))

    total_rows = total_filled = 0
    bad: List[dict] = []
    print("待处理 %d 个文件；日线索引 %d 只；%s" % (
        len(picked), len(_code_path), "预览模式(不写文件)" if args.dry_run else "写回原文件"))
    for p in picked:
        res = process_one(p, backup_dir, args.dry_run)
        if res.get("error"):
            print("  [跳过] %s -> %s" % (res["file"], res["error"]))
            bad.append(res)
            continue
        total_rows += res["rows"]
        total_filled += res["filled"]
        flag = "" if not res["missing"] else "  缺%d" % len(res["missing"])
        print("  %-46s 行=%-4d 收盘价=%-4d%s" % (res["file"], res["rows"], res["filled"], flag))
        if res["missing"]:
            bad.append(res)

    print("-" * 60)
    print("合计 %d 行，写入收盘价 %d 行，缺 %d 行" % (total_rows, total_filled, total_rows - total_filled))
    if backup_dir is not None:
        print("原表备份：%s" % backup_dir)
    if bad:
        print("缺失明细（代码@日期）：")
        for res in bad:
            if res.get("error"):
                continue
            print("  %s: %s" % (res["file"], ", ".join(res["missing"][:20])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
