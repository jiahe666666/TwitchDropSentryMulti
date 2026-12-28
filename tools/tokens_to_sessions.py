#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tokens_to_sessions.py — 把裸 access_token 转成 DropSentry 可加载的完整会话 JSON。

背景：
  Twitch-Account-Gen 输出 output/raw_tucans.txt、output/tucans.txt，
  twitch-account-creator 输出 results/tokens.txt / results.txt / results/users.txt，
  都是"裸 token 行"；而 TwitchDropSentryMulti 启动时扫描 data/*.json，
  按 vendor/twitch-gql-rs/src/lib.rs::TwitchClient 反序列化 7 个字段：
      client_id, user_agent, client_url, device_id, user_id, login, access_token

字段来源：
  - client_id / login / user_id : 调 https://id.twitch.tv/oauth2/validate 反查（权威）
  - device_id                   : 优先取 integrity.json[token].dev（Kasada 票据与
                                  device_id / client-session-id 绑定，不能随意换），
                                  其次沿用已有同名账号文件，最后生成 UUID4
  - user_agent                  : --ua > 已有账号文件 > pack_kasada/config.json 的 ua
  - client_url                  : 固定 https://www.twitch.tv

用法：
  python tools/tokens_to_sessions.py ../twitch-account-creator/results/tokens.txt
  python tools/tokens_to_sessions.py ../Twitch-Account-Gen/output/tucans.txt --dry-run
  python tools/tokens_to_sessions.py --token <ACCESS_TOKEN>
  python tools/tokens_to_sessions.py tokens.txt --force --concurrency 8

生成后还需签 Kasada 票据（每个 token 单独签）：
  python D:/1/twitchdrop/pack_kasada/integrity.py --accounts data/*.json --out integrity.json
  KSD_INTEGRITY_FILE=integrity.json ./target/release/twitchdrops_miner.exe --debug
"""

import argparse
import concurrent.futures
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.request
import uuid

HERE = pathlib.Path(__file__).resolve().parent
APP_DIR = HERE.parent                              # .../TwitchDropSentryMulti
DEFAULT_DATA = APP_DIR / "data"
DEFAULT_INTEGRITY = APP_DIR / "integrity.json"
DEFAULT_KSD_CONFIG = pathlib.Path("D:/1/twitchdrop/pack_kasada/config.json")
DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:151.0) "
              "Gecko/20100101 Firefox/151.0")
DEFAULT_CID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
CLIENT_URL = "https://www.twitch.tv"
VALIDATE_URL = "https://id.twitch.tv/oauth2/validate"
RESERVED_NAMES = {"config.json", "cache.json", "cash.json", "integrity.json"}
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,512}$")


def log(msg):
    print(msg, flush=True)


def mask(tok):
    return f"{tok[:4]}…({len(tok)}字符)" if tok else "<空>"


# ---------------------------------------------------------------- 输入解析

def parse_line(line):
    """从一行文本里抽出 access_token，兼容四个项目的输出格式。返回 (token, hint_login)。"""
    s = line.strip().lstrip("\ufeff")
    if not s or s.startswith("#"):
        return None, None

    # JSON 行（如 accounts.jsonl）
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            tok = obj.get("access_token") or obj.get("token") or ""
            if tok:
                return tok.strip(), str(obj.get("login") or obj.get("username") or "")
        except Exception:
            pass

    # results.txt: "username password email userid token"（空格分隔，5 段）
    parts = s.split()
    if len(parts) == 5 and TOKEN_RE.match(parts[4]):
        return parts[4], parts[0]

    # results/users.txt: "username token"
    if len(parts) == 2 and TOKEN_RE.match(parts[1]):
        return parts[1], parts[0]

    # tucans.txt: "username:password:token"
    if ":" in s:
        c = s.split(":")
        if len(c) >= 3 and TOKEN_RE.match(c[-1].strip()):
            return c[-1].strip(), c[0]

    # 纯 token（tokens.txt / raw_tucans.txt）
    if TOKEN_RE.match(s):
        return s, None

    return None, None


def read_tokens(paths, cli_tokens):
    found = []
    seen = set()
    for raw in cli_tokens:
        tok, hint = raw.strip(), None
        if tok and tok not in seen:
            seen.add(tok)
            found.append((tok, hint))
    for p in paths:
        path = pathlib.Path(p)
        if not path.exists():
            log(f"[警告] 输入文件不存在，跳过: {path}")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        n = 0
        for line in text.splitlines():
            tok, hint = parse_line(line)
            if not tok:
                continue
            n += 1
            if tok not in seen:
                seen.add(tok)
                found.append((tok, hint))
        log(f"读取 {path.name}: 识别 {n} 行 token")
    return found


# ---------------------------------------------------------------- 反查字段

def oauth_validate(token, proxy, timeout=20):
    """反查 token 归属，返回 dict 或 None；失败时抛出的异常由调用方记录。"""
    last_err = None
    for scheme in ("OAuth", "Bearer"):
        req = urllib.request.Request(
            VALIDATE_URL,
            headers={"Authorization": f"{scheme} {token}", "Accept": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}"
            if e.code == 401:
                continue
            raise RuntimeError(last_err)
        except Exception as e:
            last_err = str(e)
            raise RuntimeError(last_err)
    raise RuntimeError(last_err or "校验失败")


def build_opener(proxy):
    if proxy:
        if proxy.startswith("socks"):
            raise RuntimeError("urllib 不支持 socks5 代理，请改用 http 代理或安装 PySocks")
        return urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------------------------------------------------------- 主流程

def convert_one(item, ctx):
    tok, hint_login = item
    try:
        info = oauth_validate(tok, ctx["proxy"], ctx["timeout"])
    except Exception as e:
        return ("FAIL", mask(tok), f"oauth2/validate 失败: {e}")

    client_id = info.get("client_id") or DEFAULT_CID
    login = info.get("login") or hint_login or ""
    user_id = info.get("user_id") or ""
    if not login or not user_id:
        return ("FAIL", mask(tok), "validate 返回缺少 login/user_id")
    if login.lower() in RESERVED_NAMES or "/" in login or "\\" in login:
        return ("FAIL", mask(tok), f"非法登录名: {login!r}")

    out_path = ctx["data_dir"] / f"{login}.json"
    existing = {}
    if out_path.exists():
        try:
            existing = json.loads(out_path.read_text(encoding="utf-8")) or {}
        except Exception:
            existing = {}

    # device_id 必须与 integrity.json 中该 token 的 dev 一致，否则已签票据不被接受
    integ_entry = ctx["integrity"].get(tok) or {}
    dev = (ctx["device_id"] or integ_entry.get("dev")
           or existing.get("device_id") or str(uuid.uuid4()))
    ua = ctx["ua"] or existing.get("user_agent") or ctx["default_ua"]

    record = {
        "client_id": client_id,
        "user_agent": ua,
        "client_url": CLIENT_URL,
        "device_id": dev,
        "user_id": str(user_id),
        "login": login,
        "access_token": tok,
    }

    if out_path.exists() and not ctx["force"]:
        return ("SKIP", login, f"已存在 {out_path.name}（加 --force 覆盖）")

    if not ctx["dry_run"]:
        ctx["data_dir"].mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, out_path)

    src = "integrity.dev" if integ_entry.get("dev") else ("已有文件" if existing else "新生成")
    tag = "DRY" if ctx["dry_run"] else ("OVERWRITE" if existing else "OK")
    return (tag, login, f"uid={user_id} cid={client_id[:8]}… dev={src}")


def main():
    ap = argparse.ArgumentParser(description="裸 access_token -> DropSentry 完整会话 JSON")
    ap.add_argument("inputs", nargs="*", help="token 文件，可多个（自动识别各项目输出格式）")
    ap.add_argument("--token", action="append", default=[], help="直接传单个 access_token，可重复")
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA), help=f"账号输出目录（默认 {DEFAULT_DATA}）")
    ap.add_argument("--integrity", default=str(DEFAULT_INTEGRITY), help="integrity.json 路径（用于对齐 device_id）")
    ap.add_argument("--ksd-config", default=str(DEFAULT_KSD_CONFIG), help="pack_kasada/config.json 路径（读 UA/代理）")
    ap.add_argument("--ua", default="", help="覆盖 user_agent")
    ap.add_argument("--device-id", default="", help="强制所有账号使用同一 device_id（一般不推荐）")
    ap.add_argument("--proxy", default=None, help="HTTP 代理，如 http://127.0.0.1:7897；--no-proxy 禁用")
    ap.add_argument("--no-proxy", action="store_true", help="不走代理")
    ap.add_argument("--timeout", type=int, default=20, help="单请求超时秒")
    ap.add_argument("--concurrency", type=int, default=4, help="并发校验数")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的账号文件")
    ap.add_argument("--dry-run", action="store_true", help="只校验并打印，不写文件")
    a = ap.parse_args()

    if not a.inputs and not a.token:
        ap.error("请至少提供一个 token 文件或 --token")

    ksd = {}
    ksd_path = pathlib.Path(a.ksd_config)
    if ksd_path.exists():
        try:
            ksd = json.loads(ksd_path.read_text(encoding="utf-8")) or {}
        except Exception:
            pass

    proxy = a.proxy
    if a.no_proxy:
        proxy = None
    elif proxy is None:
        proxy = ksd.get("proxy") or None

    integ = {}
    integ_path = pathlib.Path(a.integrity)
    if integ_path.exists():
        try:
            integ = json.loads(integ_path.read_text(encoding="utf-8")) or {}
        except Exception as e:
            log(f"[警告] 无法读取 {integ_path.name}: {e}")

    try:
        opener = build_opener(proxy)
    except Exception as e:
        log(f"[错误] {e}")
        return 2
    urllib.request.install_opener(opener)

    items = read_tokens(a.inputs, a.token)
    if not items:
        log("没有识别到任何 token")
        return 2

    ctx = {
        "data_dir": pathlib.Path(a.data_dir),
        "integrity": integ,
        "force": a.force,
        "dry_run": a.dry_run,
        "ua": a.ua,
        "device_id": a.device_id,
        "default_ua": ksd.get("ua") or DEFAULT_UA,
        "proxy": proxy,
        "timeout": a.timeout,
    }

    log(f"共 {len(items)} 个唯一 token | 代理={proxy or '直连'} | 输出={ctx['data_dir']} | "
        f"integrity 表={len(integ)} 条")

    stats = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, a.concurrency)) as ex:
        futs = [ex.submit(convert_one, it, ctx) for it in items]
        for f in concurrent.futures.as_completed(futs):
            tag, name, detail = f.result()
            stats[tag] = stats.get(tag, 0) + 1
            log(f"[{tag:9s}] {name:24s} {detail}")

    log("汇总: " + ", ".join(f"{k}={v}" for k, v in sorted(stats.items())))
    if not a.dry_run and stats.get("OK", 0) + stats.get("OVERWRITE", 0) > 0:
        log("下一步: 签名 Kasada 票据 -> "
            f"python D:/1/twitchdrop/pack_kasada/integrity.py --accounts "
            f"{ctx['data_dir']}/*.json --out {integ_path}")
    return 0 if stats.get("FAIL", 0) == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
