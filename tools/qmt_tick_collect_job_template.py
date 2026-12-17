#coding:utf-8
"""QMT 探针热加载的 tick 采集脚本（写入 userdata/qmt_daily_watch/current.py）。

由 tools/collect_limit_up_tick_window.py 原子覆盖本文件（内嵌 JOB）。
探针按 iter_backtest() 分段驱动；run_backtest() 是一次性跑完入口。

约束（与日线探针模板一致）：
- Python 3.6.8；禁止 xtquant.xtdata（58610）
- 只用大 QMT 内置 ContextInfo.download_history_data（builtins 兜底）
- QMT 策略内禁止 FileIO（open 读写均 Forbidden）→ 不读 job.json、不写任何文件
- 结果经 FormulaOutput：ANT_TICKCOL|PROGRESS / SUMMARY，不依赖落盘文件
- SUMMARY 里 ok=调用无异常数，miss=异常数；真正落盘与否由外部脚本读 datadir 复核
"""
from __future__ import print_function

import json
import time
import gc
import traceback
from datetime import datetime

RESULT_PREFIX = "ANT_TICKCOL|"

# 由投递脚本在投递时替换为真实 JSON 字符串字面量（复用 qmt_daily_probe.render_watch_script 的占位符）。
JOB = json.loads(__ANT_DAILY_JOB_JSON__)


def _plog(msg):
    line = "[qmt-tickcol] %s" % msg
    try:
        print(line, flush=True)
    except TypeError:
        try:
            print(line)
        except Exception:
            pass
    except Exception:
        pass


def _emit(kind, payload):
    if isinstance(payload, dict) or isinstance(payload, list):
        try:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            body = str(payload)
    else:
        body = str(payload)
    line = "%s%s|%s" % (RESULT_PREFIX, kind, body)
    try:
        print(line, flush=True)
    except TypeError:
        try:
            print(line)
        except Exception:
            pass
    except Exception:
        pass


def _load_job():
    job = JOB
    if not isinstance(job, dict) or not job:
        raise RuntimeError("embedded JOB missing or empty")
    return job


def _resolve_fn(name):
    """只解析大 QMT 内置 API（ContextInfo / builtins / __main__），绝不加载 xtdata。"""
    try:
        import builtins
        fn = getattr(builtins, name, None)
        if callable(fn):
            return fn
    except Exception:
        pass
    try:
        import __main__ as main_mod
        fn = getattr(main_mod, name, None)
        if callable(fn):
            return fn
    except Exception:
        pass
    return None


def _call_download(ContextInfo, full_code, ymd):
    """内置 download_history_data(code, 'tick', start, end) 下载一票一日 tick。"""
    fn = None
    if ContextInfo is not None:
        fn = getattr(ContextInfo, "download_history_data", None)
    if not callable(fn):
        fn = _resolve_fn("download_history_data")
    if not callable(fn):
        return "no_download_history_data"
    start_s = ymd + "000000"
    end_s = ymd + "235959"
    try:
        fn(full_code, "tick", start_s, end_s)
        return ""
    except TypeError:
        try:
            fn(full_code, "tick", start_s, end_s, None)
            return ""
        except Exception as e:
            return str(e)[:200]
    except Exception as e:
        return str(e)[:200]


def iter_backtest(ContextInfo):
    """探针分段入口：逐个 (代码, 日期) 调内置下载，yield 处交还主线程。"""
    t0 = time.time()
    run_tag = ""
    ok = 0
    miss = 0
    total = 0
    err_samples = []
    try:
        job = _load_job()
        run_tag = str(job.get("run_tag") or datetime.now().strftime("%Y%m%d_%H%M%S"))
        tasks = job.get("tasks") or []
        sleep_sec = float(job.get("sleep_sec", 0.05))
        emit_batch = max(1, int(job.get("emit_batch", 100)))
        total = len(tasks)
        if total == 0:
            raise RuntimeError("empty tasks in embedded JOB")

        _emit("START", {
            "run_tag": run_tag,
            "total": total,
            "sleep_sec": sleep_sec,
            "emit_batch": emit_batch,
            "source": "qmt_tickcol_formula",
        })
        _plog("start run_tag=%s tasks=%d (builtin download, no FileIO)" % (run_tag, total))

        done = 0
        for task in tasks:
            yield
            try:
                code = str(task[0]).strip().upper()
                ymd = str(task[1]).strip()[:8]
            except Exception:
                miss += 1
                continue
            if not code or len(ymd) != 8:
                miss += 1
                if len(err_samples) < 8:
                    err_samples.append("bad_task:%s" % str(task)[:80])
                continue
            err = _call_download(ContextInfo, code, ymd)
            if err:
                miss += 1
                if len(err_samples) < 8:
                    err_samples.append("%s %s %s" % (code, ymd, err[:80]))
            else:
                ok += 1
            done += 1
            if done % emit_batch == 0 or done == total:
                _emit("PROGRESS", {
                    "run_tag": run_tag,
                    "done": done,
                    "total": total,
                    "ok": ok,
                    "miss": miss,
                })
                _plog("progress %d/%d ok=%d miss=%d" % (done, total, ok, miss))
                try:
                    gc.collect()
                except Exception:
                    pass
                time.sleep(0.05)
            time.sleep(sleep_sec)

        summary = {
            "run_tag": run_tag,
            "ok": ok,
            "miss": miss,
            "total": total,
            "elapsed_sec": int(time.time() - t0),
            "error": "",
            "err_samples": err_samples[:5],
            "source": "qmt_tickcol_formula",
        }
        _emit("SUMMARY", summary)
        _plog("done ok=%d miss=%d (external verifies datadir落盘)" % (ok, miss))
        return summary
    except Exception:
        tb = traceback.format_exc()
        short = tb[-1200:].replace("\n", " | ")
        _emit("ERROR", {"run_tag": run_tag, "error": short})
        _emit("SUMMARY", {
            "run_tag": run_tag or "unknown",
            "ok": ok,
            "miss": miss,
            "total": total,
            "elapsed_sec": int(time.time() - t0),
            "error": short,
            "err_samples": err_samples[:5],
            "source": "qmt_tickcol_formula",
        })
        _plog("error %s" % short)
        return None


def run_backtest(ContextInfo):
    """一次性入口。探针驱动 iter_backtest() 并在 yield 间分片。"""
    gen = iter_backtest(ContextInfo)
    try:
        while True:
            next(gen)
    except StopIteration as stop:
        return getattr(stop, "value", None)


def init(ContextInfo):
    return run_backtest(ContextInfo)
