#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sign_backfill.py — 多线程给 2333 存量账号补签 Client-Integrity（断点续签 + 失败重试 + 标记）。

与 2333 注册链里的「注册后即时签」并行运行，只处理 results.txt 里尚未进
integrity.json 的账号；每次写盘前现读现合并，避免覆盖即时签写入的新条目。

输出全 ASCII，避免 Windows GBK 查看器乱码。每 5 分钟一行汇总。
失败先重试 --retries 次；仍失败则记入 tools/backfill_failed.json 并
冷却 --cooldown 秒后再重试。

用法：
  py -u tools/sign_backfill.py --workers 16 --retries 3
"""
import argparse
import collections
import json
import os
import pathlib
import queue
import random
import sys
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

HERE = pathlib.Path(__file__).resolve().parent
APP_DIR = HERE.parent
sys.path.insert(0, str(HERE))
import sign_integrity_fast as S  # noqa: E402

DEFAULT_RESULTS = APP_DIR.parent / "2333" / "results" / "results.txt"
DEFAULT_POOL = APP_DIR.parent / "2333" / "profiles_pool.json"
DEFAULT_INTEGRITY = APP_DIR / "integrity.json"
DEFAULT_DATA = APP_DIR / "data"
STATE = HERE / "backfill_state.json"
FAILED = HERE / "backfill_failed.json"
RESERVED = {"config.json", "cache.json", "cash.json", "integrity.json"}

write_lock = threading.Lock()
pause_lock = threading.Lock()
pause_until = 0.0
pause_sec = 60.0
backoff_s = 0.0


def stamp():
    return "[" + datetime.now().strftime("%H:%M:%S") + "]"


def _thread_excepthook(args):
    tb = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_tb))
    print("%s WORKER_FATAL %s: %s" % (stamp(), args.thread.name, tb.strip()[:600]), flush=True)


threading.excepthook = _thread_excepthook


def load_json(p, default):
    path = pathlib.Path(p)
    if not path.exists():
        return default
    for attempt in range(8):
        try:
            return json.loads(path.read_text(encoding="utf-8")) or default
        except Exception:
            time.sleep(0.25 * (attempt + 1))
    # 绝不静默返回空表：否则随后合并写回会清空 2333 即时签写入的整张签名表
    raise RuntimeError("read failed: %s" % p)


def atomic_json(path, obj, indent=1):
    # 2333 的 Go commitKSD 也写 <path>.tmp；用独立临时名避免 Windows 文件锁撞名
    tmp = pathlib.Path("%s.bf_%d_%d.tmp" % (path, os.getpid(), threading.get_ident()))
    data = json.dumps(obj, ensure_ascii=False, indent=indent)
    for attempt in range(8):
        try:
            tmp.write_text(data, encoding="utf-8")
            os.replace(tmp, path)
            return
        except (PermissionError, OSError):
            time.sleep(0.25 * (attempt + 1))
    raise RuntimeError("atomic_json failed: %s" % path)


def current_pool():
    """并行端频繁 ROTATE 画像族，每轮现读，写死必撞 unknown profile。"""
    try:
        d = load_json(DEFAULT_POOL, {})
        profs = [x["id"] for x in d.get("profiles", [])]
        arms = d.get("ua_versions", ["162", "163"])
        return profs, arms
    except Exception:
        return [], ["162", "163"]


def ua_for(arms):
    v = random.choice(arms)
    return "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:%s.0) Gecko/20100101 Firefox/%s.0" % (v, v)


def reason_of(msg):
    m = msg or ""
    if "fp_status=429" in m or "FP_429" in m:
        return "429"
    if "18080" in m or "Failed to connect" in m:
        return "NO18080"
    if "unknown profile" in m:
        return "NOPROF"
    if "tl_r=" in m and not m.startswith("tl_r=1-B"):
        return "NO1B"
    if "EXC:" in m:
        return "NETERR"
    return "OTHER"


def wait_pause():
    global pause_until
    while True:
        left = pause_until - time.time()
        if left <= 0:
            return
        time.sleep(min(left, 5))


def set_pause(sec=None):
    # 只在没有生效中的暂停时设定一次，避免 16 线程不断 429 把暂停无限续期；
    # 连续 429 时指数延长（60->90->135->...->300s），成功一个即复位。
    global pause_until, pause_sec
    with pause_lock:
        if pause_until <= time.time():
            pause_until = time.time() + (sec if sec is not None else pause_sec)
            pause_sec = min(pause_sec * 1.5, 300.0)


def reset_pause():
    global pause_sec
    with pause_lock:
        pause_sec = 60.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default=str(DEFAULT_RESULTS))
    ap.add_argument("--integrity", default=str(DEFAULT_INTEGRITY))
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA))
    ap.add_argument("--serve", default=S.SERVE)
    ap.add_argument("--proxy", default=S.PROXY)
    ap.add_argument("--impersonate", default="firefox155")
    ap.add_argument("--workers", type=int, default=16, help="concurrent signing threads")
    ap.add_argument("--retries", type=int, default=3, help="attempts per account before marking")
    ap.add_argument("--cooldown", type=int, default=1800, help="seconds before retrying a marked account")
    ap.add_argument("--gap", type=float, default=0.0, help="delay before submitting each account")
    ap.add_argument("--limit", type=int, default=0, help="max accounts submitted this run (0=forever)")
    ap.add_argument("--start-line", type=int, default=0, help="start from line N (overrides state)")
    a = ap.parse_args()

    src = pathlib.Path(a.results)
    if not src.exists():
        print("missing", src, file=sys.stderr)
        return 2
    integ_path = pathlib.Path(a.integrity)
    data_dir = pathlib.Path(a.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    lines = src.read_text(encoding="utf-8", errors="replace").splitlines()
    state = load_json(STATE, {})
    start = a.start_line or int(state.get("last_line", 0))
    failed = load_json(FAILED, {})
    signed_set = set(load_json(integ_path, {}))
    print("%s BF_START total=%d from=%d workers=%d retries=%d cooldown=%ds" % (
        stamp(), len(lines), start, a.workers, a.retries, a.cooldown), flush=True)

    stats = collections.Counter()
    reasons = collections.Counter()
    last_reasons = collections.Counter()
    t0 = time.time()
    last_report = t0
    round_no = 0
    submitted = 0
    work = queue.Queue(maxsize=max(4, a.workers))

    def unsigned_count():
        return sum(1 for l in lines
                   if len((c := l.split())) == 5 and c[3].isdigit() and c[4] not in signed_set)

    def report(force=False):
        nonlocal last_report, last_reasons
        now = time.time()
        if not force and now - last_report < 300:
            return
        delta = reasons - last_reasons
        parts = " ".join("%s=%d" % (k, v) for k, v in delta.most_common())
        ok, fail = stats["ok"], stats["fail"]
        rate = ok * 3600.0 / max(1.0, now - t0)
        with write_lock:
            marked = len(failed)
            integ_n = len(signed_set)
        with pool_lock:
            alive = sum(1 for t in pool if t.is_alive())
        print("%s BF SUB=%d/%d OK=%d FAIL=%d(%s) RETRY=%d MARKED=%d "
              "UNSIGNED=%d HIT=%d%% RATE=%.0f/h SLEEP=%.0fm INTEG=%d WORKERS=%d/%d" % (
                  stamp(), submitted, len(lines), ok, fail, parts or "0",
                  stats["retry"], marked, unsigned_count(),
                  ok * 100 // max(1, ok + fail), rate, backoff_s / 60.0, integ_n,
                  alive, a.workers), flush=True)
        last_report = now
        last_reasons = reasons.copy()

    def worker():
        global backoff_s
        while True:
            item = work.get()
            if item is None:
                print("%s WORKER_STOP %s" % (stamp(), threading.current_thread().name), flush=True)
                work.task_done()
                return
            idx, login, uid, tok = item
            try:
                with write_lock:
                    if tok in signed_set:
                        stats["skip"] += 1
                        continue
                    m = failed.get(tok)
                    if m and time.time() - m.get("last_at", 0) < a.cooldown:
                        stats["cooldown"] += 1
                        continue
                last_r = "OTHER"
                for attempt in range(1, a.retries + 1):
                    wait_pause()
                    profs, arms = current_pool()
                    if not profs:
                        last_r = "NOPROF"
                        set_pause(10)
                        backoff_s += 10
                        if attempt < a.retries:
                            time.sleep(1)
                        continue
                    profile = random.choice(profs)
                    time.sleep(random.uniform(0, 1.0))  # 错开 /fp，避免 16 线程同时打爆
                    rec = {
                        "client_id": S.CID,
                        "user_agent": ua_for(arms),
                        "client_url": "https://www.twitch.tv",
                        "device_id": uuid.uuid4().hex,
                        "user_id": uid,
                        "login": login,
                        "access_token": tok,
                    }
                    try:
                        got, msg = S.sign_one(rec, profile, a.serve, a.proxy,
                                              a.impersonate, "BF_" + login[:8],
                                              mint_timeout=20, timeout=10)
                    except Exception as e:
                        got, msg = None, "EXC:%s" % str(e)[:100]
                    if got and got.get("tl_r", "").startswith("1-B") and got.get("ct_refreshed"):
                        with write_lock:
                            table = load_json(integ_path, {})
                            if tok in table:
                                stats["skip"] += 1
                                continue
                            table[tok] = got
                            atomic_json(integ_path, table)
                            signed_set.add(tok)
                            failed.pop(tok, None)
                        rec["device_id"] = got["dev"]
                        apath = data_dir / (login + ".json")
                        if apath.name not in RESERVED:
                            atomic_json(apath, rec, indent=2)
                        stats["ok"] += 1
                        reset_pause()
                        continue
                    last_r = reason_of(msg)
                    if attempt < a.retries:
                        stats["retry"] += 1
                        if last_r == "429":
                            set_pause()
                            with pause_lock:
                                backoff_s += pause_sec / 1.5
                        elif last_r in ("NO18080", "NOPROF"):
                            time.sleep(10)
                            backoff_s += 10
                        else:
                            time.sleep(0.5)
                # 重试耗尽 -> 标记
                with write_lock:
                    prev = failed.get(tok, {})
                    failed[tok] = {
                        "login": login, "uid": uid, "reason": last_r,
                        "attempts": a.retries, "fails": prev.get("fails", 0) + 1,
                        "last_at": time.time(),
                        "at": datetime.now().isoformat(timespec="seconds"),
                    }
                    atomic_json(FAILED, failed)
                stats["fail"] += 1
                reasons[last_r] += 1
            except Exception as e:
                print("%s WORKER_ERR %s %s" % (stamp(), login, str(e)[:120]), flush=True)
                stats["fail"] += 1
                reasons["WORKERERR"] += 1
            except BaseException as e:
                print("%s WORKER_BASE %s: %s" % (
                    stamp(), type(e).__name__,
                    "".join(traceback.format_exc()).strip()[:600]), flush=True)
                raise
            finally:
                work.task_done()

    pool = []
    pool_lock = threading.Lock()

    def ensure_workers():
        # 工作线程意外消失（例如底层 C 扩展杀线程）时自动补回，避免主线程卡死在 work.put()
        with pool_lock:
            dead = [t for t in pool if not t.is_alive()]
            if not dead:
                return
            print("%s BF_WATCH dead=%d/%d respawn" % (
                stamp(), len(dead), a.workers), flush=True)
            pool[:] = [t for t in pool if t.is_alive()]
            for _ in dead:
                t = threading.Thread(target=worker, daemon=True, name="bfw")
                pool.append(t)
                t.start()

    def reporter():
        while True:
            time.sleep(30)
            try:
                ensure_workers()
                report()
            except Exception as e:
                print("%s REPORT_ERR %s" % (stamp(), str(e)[:100]), flush=True)

    for _ in range(a.workers):
        t = threading.Thread(target=worker, daemon=True, name="bfw")
        pool.append(t)
        t.start()
    threading.Thread(target=reporter, daemon=True).start()

    try:
        while True:
            round_no += 1
            s = a.start_line if (a.start_line and round_no == 1) else (
                int(load_json(STATE, {}).get("last_line", 0)) if round_no == 1 else 0)
            for idx in range(s, len(lines)):
                p = lines[idx].strip().lstrip("\ufeff")
                if not p or p.startswith("#"):
                    continue
                cols = p.split()
                if len(cols) != 5 or not cols[3].isdigit():
                    stats["skip"] += 1
                    continue
                login, password, email, uid, tok = cols
                with write_lock:
                    if tok in signed_set:
                        stats["skip"] += 1
                        atomic_json(STATE, {"last_line": idx + 1, "round": round_no,
                                            "at": datetime.now().isoformat(timespec="seconds")})
                        continue
                while True:
                    try:
                        work.put((idx, login, uid, tok), timeout=5)
                        break
                    except queue.Full:
                        ensure_workers()
                submitted += 1
                atomic_json(STATE, {"last_line": idx + 1, "round": round_no,
                                    "at": datetime.now().isoformat(timespec="seconds")})
                if a.limit and submitted >= a.limit:
                    break
                if a.gap:
                    time.sleep(a.gap)
                report()
            work.join()
            report(force=True)
            if a.limit and submitted >= a.limit:
                break
            print("%s BF_ROUND %d done OK=%d FAIL=%d MARKED=%d UNSIGNED=%d" % (
                stamp(), round_no, stats["ok"], stats["fail"],
                len(failed), unsigned_count()), flush=True)
            time.sleep(10)
    finally:
        for _ in pool:
            work.put(None)
        work.join()
    print("%s BF_DONE OK=%d FAIL=%d UNSIGNED=%d INTEG=%d" % (
        stamp(), stats["ok"], stats["fail"], unsigned_count(), len(signed_set)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
