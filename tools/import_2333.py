#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
import_2333.py — 把 2333 注册器产出的 results/results.txt 批量导入 DropSentry 的 data/*.json。

results.txt 每行 5 段：username password email userid token
因此无需逐个调 /oauth2/validate 反查（35k 账号可秒级导入）：

  client_id   : kimne78kx3ncx6brgo4mv6wki5h1ko（2333 main.go 的 clientID）
  user_agent  : 注册时同池 UA（rv160..rv164 之一），可用 --ua 统一覆盖
  client_url  : https://www.twitch.tv
  device_id   : 优先沿用 integrity.json[token].dev，其次已有同名账号文件，最后 UUID4
  user_id     : results.txt 第 4 段
  login       : results.txt 第 1 段
  access_token: results.txt 第 5 段

用法：
  python tools/import_2333.py ../2333/results/results.txt --limit 20
  python tools/import_2333.py ../2333/results/results.txt --all
  python tools/import_2333.py ../2333/results/results.txt --all --dry-run
"""
import argparse
import json
import os
import pathlib
import random
import re
import sys
import uuid

HERE = pathlib.Path(__file__).resolve().parent
APP_DIR = HERE.parent
DEFAULT_DATA = APP_DIR / "data"
DEFAULT_INTEGRITY = APP_DIR / "integrity.json"
CID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
CLIENT_URL = "https://www.twitch.tv"
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,512}$")
LOGIN_RE = re.compile(r"^[A-Za-z0-9_]{3,25}$")
RESERVED = {"config.json", "cache.json", "cash.json", "integrity.json"}
UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:%s.0) Gecko/20100101 Firefox/%s.0" % (v, v)
    for v in ("160", "161", "162", "163", "164")
]


def parse_line(line):
    s = line.strip().lstrip("\ufeff")
    if not s or s.startswith("#"):
        return None
    p = s.split()
    if len(p) == 5 and LOGIN_RE.match(p[0]) and p[3].isdigit() and TOKEN_RE.match(p[4]):
        return p[0], p[3], p[4]
    # 兼容 users.txt 两列（缺 user_id）
    if len(p) == 2 and LOGIN_RE.match(p[0]) and TOKEN_RE.match(p[1]):
        return p[0], "", p[1]
    return None


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8")) or default
    except Exception:
        return default


def main():
    ap = argparse.ArgumentParser(description="2333 results.txt -> DropSentry data/*.json")
    ap.add_argument("input", help="results.txt（或 users.txt / tokens.txt，但只有 results.txt 带 user_id）")
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA))
    ap.add_argument("--integrity", default=str(DEFAULT_INTEGRITY))
    ap.add_argument("--ua", default="", help="统一 user_agent（默认按注册 UA 池随机）")
    ap.add_argument("--limit", type=int, default=0, help="只导入前 N 个（0=不限）")
    ap.add_argument("--all", action="store_true", help="显式导入全部（防止误操作）")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的同名账号文件")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    src = pathlib.Path(a.input)
    if not src.exists():
        print("输入不存在:", src, file=sys.stderr)
        return 2

    data_dir = pathlib.Path(a.data_dir)
    integ = load_json(pathlib.Path(a.integrity), {})
    seen = set()
    items = []
    skipped = 0
    for line in src.read_text(encoding="utf-8", errors="replace").splitlines():
        r = parse_line(line)
        if not r:
            skipped += 1
            continue
        login, uid, tok = r
        if tok in seen:
            skipped += 1
            continue
        seen.add(tok)
        items.append((login, uid, tok))
    if a.limit > 0:
        items = items[:a.limit]
    if not a.limit and not a.all and not a.dry_run:
        print("共 %d 个账号；导入全量请加 --all（或 --limit N 先试）" % len(items))
        return 2

    stats = {"OK": 0, "SKIP": 0, "OVERWRITE": 0, "DRY": 0, "NO_UID": 0}
    if not a.dry_run:
        data_dir.mkdir(parents=True, exist_ok=True)
    for login, uid, tok in items:
        out = data_dir / (login + ".json")
        if out.name in RESERVED:
            continue
        if out.exists() and not a.force:
            stats["SKIP"] += 1
            continue
        existing = load_json(out, {}) if out.exists() else {}
        dev = (integ.get(tok, {}).get("dev")
               or existing.get("device_id")
               or uuid.uuid4().hex)
        ua = a.ua or existing.get("user_agent") or random.choice(UAS)
        rec = {
            "client_id": CID,
            "user_agent": ua,
            "client_url": CLIENT_URL,
            "device_id": dev,
            "user_id": uid,
            "login": login,
            "access_token": tok,
        }
        if not uid:
            stats["NO_UID"] += 1
        if not a.dry_run:
            tmp = out.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, out)
        stats["DRY" if a.dry_run else ("OVERWRITE" if existing else "OK")] += 1

    print("解析 %d 条（忽略 %d 行重复/异常）| %s" % (
        len(items), skipped, ", ".join("%s=%d" % (k, v) for k, v in sorted(stats.items()))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
