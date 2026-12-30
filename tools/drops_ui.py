#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
drops_ui.py - 本地浏览器 UI，控制 DropSentry 挂哪些掉宝游戏 / 代理 / 配置 / 启停，
并展示当前 Twitch 掉宝活动列表与奖励详情。

用法（只监听 127.0.0.1）：
    py -u tools/drops_ui.py --port 8765
然后浏览器打开 http://127.0.0.1:8765

注意：DropSentry 只在启动时读取 lists/games.txt、lists/proxies.txt 和 data/config.json，
所以修改后需要点「保存并重启挂机」才会生效。
"""
import argparse
import ctypes
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

APP = pathlib.Path(__file__).resolve().parent.parent
DATA = APP / "data"
LISTS = APP / "lists"
CONFIG = DATA / "config.json"
GAMES = LISTS / "games.txt"
PROXIES = LISTS / "proxies.txt"
INTEGRITY = APP / "integrity.json"
MINER = APP / "target" / "release" / "twitchdrops_miner.exe"
APP_LOG = APP / "app.log"
STATE_FILE = pathlib.Path(__file__).resolve().parent / "drops_ui_state.json"
MINER_OUT = pathlib.Path(__file__).resolve().parent / "miner_ui.log"
BRIDGE = pathlib.Path(__file__).resolve().parent / "ksd_gql_bridge.exe"
BRIDGE_OUT = pathlib.Path(__file__).resolve().parent / "ksd_gql_bridge.log"
BRIDGE_ADDR = "127.0.0.1:18765"
BRIDGE_URL = "http://" + BRIDGE_ADDR + "/gql"
CACHE_FILE = pathlib.Path(__file__).resolve().parent / "drops_cache.json"
CODES_FILE = APP / "rewards_codes.jsonl"
RESERVED = {"config.json", "cache.json", "cash.json", "integrity.json"}

DASH_HASH = "69750554e0a81492f2d343558f84bdf3e324767650a2dbb6e79a3c629b4548cf"
DETAIL_HASH = "039277bf98f3130929262cc7c6efd9c141ca3749cb6dca442fc8ead9a53f77c1"
CAMPAIGN_TTL = 90
DETAIL_TTL = 600
CACHE_VER = 2

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200

# 访问本机桥接器绝不走系统代理
_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_camp_lock = threading.Lock()
_camp_state = {"data": None, "err": None, "loading": True}
_wake = threading.Event()
_refresher_started = False
_detail_cache = {}


def read_lines(p):
    try:
        return [x.strip().lstrip("\ufeff") for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
    except Exception:
        return []


def write_lines(p, lines):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(x.strip() for x in lines if x.strip()) + "\n", encoding="utf-8")


def read_json(p, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(p, obj):
    tmp = pathlib.Path(str(p) + ".ui.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def pid_alive(pid):
    if not pid:
        return False
    try:
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if h:
            ctypes.windll.kernel32.CloseHandle(h)
            return True
    except Exception:
        pass
    return False


def _find_miner_pid_win():
    """用 Toolhelp32 枚举 twitchdrops_miner.exe，不依赖 tasklist/PATH 环境。"""
    try:
        TH32CS_SNAPPROCESS = 0x2
        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", ctypes.c_uint32), ("cntUsage", ctypes.c_uint32),
                ("th32ProcessID", ctypes.c_uint32), ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", ctypes.c_uint32), ("cntThreads", ctypes.c_uint32),
                ("th32ParentProcessID", ctypes.c_uint32), ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", ctypes.c_uint32), ("szExeFile", ctypes.c_wchar * 260),
            ]
        k32 = ctypes.windll.kernel32
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == ctypes.c_void_p(-1).value:
            return None
        try:
            pe = PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = k32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(pe))
            while ok:
                if (pe.szExeFile or "").lower() == "twitchdrops_miner.exe":
                    return int(pe.th32ProcessID)
                ok = k32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(pe))
        finally:
            k32.CloseHandle(ctypes.c_void_p(snap))
    except Exception:
        pass
    return None


def miner_pid():
    st = read_json(STATE_FILE, {})
    pid = st.get("pid")
    if pid_alive(pid):
        return pid
    return _find_miner_pid_win()


def bridge_ok():
    try:
        with _LOCAL.open("http://" + BRIDGE_ADDR + "/health", timeout=2) as r:
            return r.status == 200 and r.read(2) == b"OK"
    except Exception:
        return False


def ensure_bridge():
    """启动/复用本地 GQL TLS 桥接器：票绑定签发时的 TLS 指纹，reqwest 直连会被判 IntegrityCheckFailed。"""
    if bridge_ok():
        return True
    if not BRIDGE.exists():
        return False
    proxy = (read_lines(PROXIES) or ["http://127.0.0.1:7897"])[0]
    f = BRIDGE_OUT.open("ab")
    subprocess.Popen(
        [str(BRIDGE), "-addr", BRIDGE_ADDR, "-proxy", proxy],
        cwd=str(BRIDGE.parent), stdin=subprocess.DEVNULL,
        stdout=f, stderr=subprocess.STDOUT,
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)
    f.close()
    for _ in range(20):
        time.sleep(0.15)
        if bridge_ok():
            return True
    return False


def start_miner(debug=None):
    if miner_pid():
        return {"ok": False, "msg": "挂机已在运行，请先停止或重启"}
    if not MINER.exists():
        return {"ok": False, "msg": "找不到 " + str(MINER)}
    if not ensure_bridge():
        return {"ok": False, "msg": "GQL TLS 桥接器未就绪"}
    st = read_json(STATE_FILE, {})
    if debug is None:
        debug = bool(st.get("debug", True))
    cmd = [str(MINER)] + (["--debug"] if debug else [])
    env = os.environ.copy()
    env["KSD_INTEGRITY_FILE"] = str(INTEGRITY)
    env["TWITCH_GQL_URL"] = BRIDGE_URL
    tune = read_json(APP / "tuning.json", {})
    if isinstance(tune, dict):
        for env_key, cfg_key in (("MAX_ACTIVE_ACCOUNTS", "max_active_accounts"),
                                 ("REWARD_HLS_ACCOUNTS", "reward_hls_accounts")):
            v = tune.get(cfg_key)
            if v not in (None, ""):
                env[env_key] = str(v)
    f = MINER_OUT.open("ab")
    p = subprocess.Popen(
        cmd, cwd=str(APP), env=env, stdin=subprocess.DEVNULL,
        stdout=f, stderr=subprocess.STDOUT,
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)
    f.close()
    write_json(STATE_FILE, {"pid": p.pid, "debug": debug, "at": time.strftime("%Y-%m-%d %H:%M:%S")})
    time.sleep(1.2)
    rc = p.poll()
    if rc is not None:
        try:
            dbg = pathlib.Path(__file__).resolve().parent / "miner_spawn_debug.log"
            with dbg.open("a", encoding="utf-8") as df:
                df.write("%s spawn exited pid=%s rc=%s cwd=%s\n" % (time.strftime("%H:%M:%S"), p.pid, rc, str(APP)))
        except Exception:
            pass
        return {"ok": False, "msg": "矿机启动后立即退出 rc=%s" % rc}
    return {"ok": True, "msg": "已启动 PID=%d" % p.pid, "pid": p.pid}


def _terminate_pid(pid):
    """用 TerminateProcess 终止进程（不依赖 taskkill/PATH；等价 taskkill /F）。"""
    try:
        h = ctypes.windll.kernel32.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
        if h:
            ok = bool(ctypes.windll.kernel32.TerminateProcess(h, 1))
            ctypes.windll.kernel32.CloseHandle(h)
            return ok
    except Exception:
        pass
    return False


def stop_miner():
    pid = miner_pid()
    if not pid:
        return {"ok": False, "msg": "挂机未运行"}
    try:
        if not _terminate_pid(pid):
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        time.sleep(0.3)
    except Exception as e:
        return {"ok": False, "msg": "停止失败: %s" % e}
    st = read_json(STATE_FILE, {})
    st["pid"] = None
    write_json(STATE_FILE, st)
    return {"ok": True, "msg": "已停止 PID=%d" % pid}


def snapshot():
    cfg = read_json(CONFIG, {})
    files = [x for x in os.listdir(DATA) if x.endswith(".json") and x not in RESERVED] if DATA.exists() else []
    integ = read_json(INTEGRITY, {})
    failed = read_json(pathlib.Path(__file__).resolve().parent / "backfill_failed.json", {})
    pid = miner_pid()
    st = read_json(STATE_FILE, {})
    return {
        "games": read_lines(GAMES),
        "proxies": read_lines(PROXIES),
        "config": {
            "games_path": cfg.get("games_path", "./lists/games.txt"),
            "proxies_path": cfg.get("proxies_path", "./lists/proxies.txt"),
            "autostart": bool(cfg.get("autostart", False)),
            "discord_webhook_url": cfg.get("discord_webhook_url", ""),
        },
        "status": {
            "running": bool(pid),
            "pid": pid,
            "debug": bool(st.get("debug", True)),
            "started_at": st.get("at", ""),
            "active_accounts": len(files),
            "integrity_signed": len(integ) if isinstance(integ, dict) else 0,
            "failed_marked": len(failed) if isinstance(failed, dict) else 0,
            "bridge_ok": bridge_ok(),
            "codes_count": codes_count(),
        },
    }


def _load_code_rows():
    rows = []
    if not CODES_FILE.exists():
        return rows
    try:
        for line in CODES_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
                if isinstance(d, dict):
                    rows.append(d)
            except Exception:
                pass
    except Exception:
        pass
    return rows


def codes_count():
    try:
        if not CODES_FILE.exists():
            return 0
        return sum(1 for x in CODES_FILE.read_text(encoding="utf-8", errors="replace").splitlines() if x.strip())
    except Exception:
        return 0


def watch_payload():
    """矿机新版奖励活动观看进度（读 data/reward_status.json，由 reward_watch_scheduler 每 15s 落盘）。"""
    p = DATA / "reward_status.json"
    st = read_json(p, {})
    mtime = 0
    try:
        mtime = p.stat().st_mtime
    except Exception:
        pass
    try:
        running = bool(miner_pid())
    except Exception:
        running = False
    return {"ok": True, "running": running, "mtime": mtime,
            "age_s": (time.time() - mtime) if mtime else -1,
            "status": st if isinstance(st, dict) else {}}


def rewards_payload():
    """已刷到的兑换码汇总 + Minecraft 活动清单 + 最近刷取动态（纯本地读取，不查 GQL）。"""
    rows = _load_code_rows()
    items = []
    for d in rows:
        items.append({
            "at": d.get("at") or "",
            "account": d.get("account") or "",
            "user_id": str(d.get("user_id") or ""),
            "campaign": d.get("campaign_name") or d.get("reward_group") or "",
            "campaign_id": d.get("campaign_id") or "",
            "reward": d.get("reward_name") or d.get("reward_group") or "",
            "code": d.get("code_clean") or d.get("code") or "",
            "expires_at": d.get("expires_at") or "",
        })
    items.sort(key=lambda x: x["at"], reverse=True)
    by_campaign = {}
    by_reward = {}
    accounts = set()
    for it in items:
        accounts.add(it["account"])
        camp = it["campaign"] or "未知活动"
        rw = it["reward"] or "未知奖励"
        by_campaign[camp] = by_campaign.get(camp, 0) + 1
        by_reward[rw] = by_reward.get(rw, 0) + 1

    mcs = []
    try:
        cache = read_json(CACHE_FILE, {}) or {}
        for r in (cache.get("rewards") or []):
            if (r.get("game") or "").strip().lower() != "minecraft":
                continue
            name = r.get("name") or ""
            rw_names = []
            for g in (r.get("groups") or []):
                for x in (g.get("rewards") or []):
                    nm = x.get("name") or ""
                    if nm and nm not in rw_names:
                        rw_names.append(nm)
            cnt = sum(1 for it in items
                      if it["campaign"] == name or (r.get("id") and it["campaign_id"] == r.get("id")) or it["reward"] in rw_names)
            mcs.append({
                "id": r.get("id") or "",
                "name": name,
                "game": r.get("game") or "Minecraft",
                "minutes": int((r.get("unlock") or {}).get("minutes") or 0),
                "rewards": rw_names,
                "codes": cnt,
            })
    except Exception:
        pass

    events = []
    try:
        if APP_LOG.exists():
            raw = APP_LOG.read_bytes()[-300000:].decode("utf-8", errors="replace")
            keys = ("新版奖励活动观看目标", "已满足当前轮次", "已下播", "奖励组「", "写入 ", "新版奖励活动：可观看")
            for line in raw.splitlines():
                if "DEBUG" in line or not any(k in line for k in keys):
                    continue
                ts = line[11:19] if len(line) > 19 and line[4] == "-" else ""
                msg = line.split("twitchdrops_miner: ", 1)[-1] if "twitchdrops_miner: " in line else line
                events.append({"time": ts, "text": msg[:240]})
            events = events[-50:]
    except Exception as e:
        events = [{"time": "", "text": "读取日志失败: %s" % e}]

    return {
        "ok": True,
        "total": len(items),
        "accounts": len(accounts),
        "by_campaign": by_campaign,
        "by_reward": by_reward,
        "campaign_list": mcs,
        "codes": items[:800],
        "events": events,
        "updated_at": time.time(),
    }


def tail_log(n=40):
    if not APP_LOG.exists():
        return "(暂无 app.log)"
    try:
        data = APP_LOG.read_bytes()
        chunk = data[-60000:]
        return chunk.decode("utf-8", errors="replace").splitlines()[-n:]
    except Exception as e:
        return ["读取日志失败: %s" % e]


# ---------------------------------------------------------------------------
# 掉宝活动：用最近一个带 1-B 票的账号，经本地 TLS 桥接器查询 Twitch GQL
# ---------------------------------------------------------------------------

def _pick_accounts(limit=6, need_uid=False):
    """按文件新鲜度倒序，返回有 1-B 票的 (token, account, entry)。"""
    integ = read_json(INTEGRITY, {})
    if not isinstance(integ, dict) or not integ:
        return []
    try:
        names = [n for n in os.listdir(DATA) if n.endswith(".json") and n not in RESERVED]
        names.sort(key=lambda n: os.path.getmtime(DATA / n), reverse=True)
    except Exception:
        return []
    out = []
    for n in names[:240]:
        try:
            a = json.loads((DATA / n).read_text(encoding="utf-8"))
        except Exception:
            continue
        tok = a.get("access_token")
        e = integ.get(tok) if tok else None
        if not isinstance(e, dict) or not str(e.get("tl_r", "")).startswith("1-B"):
            continue
        if not e.get("integrity") or not e.get("ct"):
            continue
        if need_uid and not str(a.get("user_id") or ""):
            continue
        out.append((tok, a, e))
        if len(out) >= limit:
            break
    return out


def _gql(account, entry, op, sha, variables, timeout=30):
    body = {
        "operationName": op,
        "extensions": {"persistedQuery": {"version": 1, "sha256Hash": sha}},
        "variables": variables,
    }
    return _gql_post(account, entry, body, timeout)


def _gql_raw(account, entry, op, query, variables=None, timeout=40):
    """未持久化查询（直接发 query 文本）。官网「所有活动」页用的 NewAllCampaignsPage 走这里。"""
    body = {"operationName": op, "query": query, "variables": variables or {}}
    return _gql_post(account, entry, body, timeout)


def _gql_post(account, entry, body, timeout=30):
    headers = {
        "Accept": "application/json",
        "Accept-Language": "en-US",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Client-Id": account.get("client_id") or "",
        "Origin": "https://www.twitch.tv",
        "Referer": "https://www.twitch.tv",
        "User-Agent": account.get("user_agent") or "",
        "X-Device-Id": account.get("device_id") or "",
        "Authorization": "OAuth " + account.get("access_token", ""),
        "Content-Type": "application/json",
        "Client-Integrity": entry.get("integrity") or "",
        "x-kpsdk-ct": entry.get("ct") or "",
        "x-kpsdk-cd": entry.get("cd") or "",
        "x-kpsdk-v": entry.get("v") or "",
        "client-session-id": entry.get("sid") or "",
    }
    req = urllib.request.Request(BRIDGE_URL, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    with _LOCAL.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# 官网「所有活动」页的真实查询：dropsCampaigns(includeUpcoming) 返回平台全量活动（226 个），
# 不像 ViewerDropsDashboard.rewardCampaignsAvailableToUser 只返回当前账号可领的 9 个子集。
ALL_CAMPAIGNS_OP = "NewAllCampaignsPage"
ALL_CAMPAIGNS_QUERY = (
    "query NewAllCampaignsPage{dropsCampaigns(includeUpcoming:true){id name brandName description status startAt endAt "
    "game{id displayName boxArtURL(width:144,height:192) viewersCount} "
    "rewardGroups{id progressCriteria{categories{id displayName} requirementType requirements{minutesWatched subs}} "
    "rewards{id name thumbnailURL distributionType}}}}"
)


def _iso_now_after(s):
    try:
        return datetime.datetime.now(datetime.timezone.utc) > datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return False


def _reward_item(x):
    """把新版掉宝页的 rewardCampaignsAvailableToUser 规整成前端卡片结构。"""
    g = x.get("game") or {}
    img = (x.get("image") or {}).get("image1xURL") or ""
    start = x.get("startsAt") or ""
    end = x.get("endsAt") or ""
    status = "EXPIRED" if (end and _iso_now_after(end)) else "ACTIVE"
    ur = x.get("unlockRequirements") or {}

    def _rw(r):
        return {
            "name": r.get("name") or "",
            "image": ((r.get("thumbnailImage") or {}).get("image1xURL")
                      or (r.get("bannerImage") or {}).get("image1xURL") or ""),
            "url": r.get("redemptionURL") or "",
        }

    groups = []
    for grp in x.get("rewardGroups") or []:
        gu = grp.get("unlockRequirements") or {}
        rw = [_rw(r) for r in (grp.get("rewards") or [])]
        if rw:
            groups.append({
                "minutes": int(gu.get("minuteWatchedGoal") or 0),
                "subs": int(gu.get("subsGoal") or 0),
                "rewards": rw,
            })
    if not groups:
        rw = [_rw(r) for r in (x.get("rewards") or [])]
        if rw:
            groups.append({
                "minutes": int(ur.get("minuteWatchedGoal") or 0),
                "subs": int(ur.get("subsGoal") or 0),
                "rewards": rw,
            })
    return {
        "kind": "reward",
        "id": x.get("id") or "",
        "name": x.get("name") or "",
        "game": g.get("displayName") or "",
        "gameId": g.get("id") or "",
        "boxArt": g.get("boxArtURL") or "",
        "imageURL": img,
        "status": status,
        "startAt": start,
        "endAt": end,
        "detailsURL": x.get("aboutURL") or "",
        "externalURL": x.get("externalURL") or "",
        "owner": x.get("brand") or "",
        "isSitewide": bool(x.get("isSitewide")),
        "summary": x.get("summary") or "",
        "instructions": x.get("instructions") or "",
        "unlock": {"minutes": int(ur.get("minuteWatchedGoal") or 0),
                   "subs": int(ur.get("subsGoal") or 0)},
        "groups": groups,
    }


def _camp_is_reward(c):
    """全量 dropsCampaigns 里判断是否属于「奖励活动」：
    兑换码型奖励(CODE：Minecraft/7 个等) 或 品牌合集(Pokemon 假日系列这一类的 POOL/BADGE 合集)。"""
    brand = (c.get("brandName") or "").strip().lower()
    if brand == "pokemon":
        return True
    for g in c.get("rewardGroups") or []:
        for r in g.get("rewards") or []:
            if (r.get("distributionType") or "").upper() == "CODE":
                return True
    return False


def _reward_from_all(c):
    """从 NewAllCampaignsPage 的 dropsCampaign 构造前端奖励卡片结构（详情缺失时的兜底）。"""
    g = c.get("game") or {}
    end = c.get("endAt") or ""
    start = c.get("startAt") or ""
    groups = []
    for grp in c.get("rewardGroups") or []:
        pc = grp.get("progressCriteria") or {}
        rq = pc.get("requirements") or {}
        rw = [{"name": r.get("name") or "", "image": r.get("thumbnailURL") or "", "url": ""}
              for r in (grp.get("rewards") or [])]
        if rw:
            groups.append({"minutes": int(rq.get("minutesWatched") or 0),
                           "subs": int(rq.get("subs") or 0), "rewards": rw})
    umin = max([g["minutes"] for g in groups] or [0])
    usub = min([g["subs"] for g in groups if g["subs"]] or [0])
    return {
        "kind": "reward", "id": c.get("id") or "", "name": c.get("name") or "",
        "game": g.get("displayName") or "", "gameId": str(g.get("id") or ""),
        "boxArt": g.get("boxArtURL") or "", "imageURL": "",
        "status": "EXPIRED" if (end and _iso_now_after(end)) else "ACTIVE",
        "startAt": start, "endAt": end,
        "detailsURL": "", "externalURL": "", "owner": c.get("brandName") or "",
        "isSitewide": False, "summary": c.get("description") or "", "instructions": "",
        "unlock": {"minutes": umin, "subs": usub}, "groups": groups,
    }


def _merge_reward_campaigns(user_rewards, allc, account, entry):
    """把平台全量 dropsCampaigns 里的「奖励活动」并进 UI 奖励列表。

    ViewerDropsDashboard.rewardCampaignsAvailableToUser 只返回账号/地区可领的子集
    （我们账号只有 4 个 Minecraft）。「所有活动」页的 dropsCampaigns 是全量：
    能拿到全部 7 个 Minecraft + Fallout 76: World Pets + 宝可梦合集。
    - 账号子集已有的条目保留其完整详情（解锁时长/订阅/摘要）
    - 账号子集没有的奖励活动（Defrosting/Fox Dive/Brain Freeze/Fallout）用 DropCampaignDetails 补全
    - 同名多地区副本去重；brand=Pokemon 的子活动合并为一个合集条目
    """
    by_id = {x.get("id"): x for x in user_rewards if x.get("id")}
    picks, seen = [], set()
    for c in allc or []:
        if not _camp_is_reward(c):
            continue
        nm = (c.get("name") or "").strip().lower()
        brand = (c.get("brandName") or "").strip().lower()
        key = ("brand:" + brand) if brand == "pokemon" else ("nm:" + nm)
        if key in seen:
            continue
        seen.add(key)
        picks.append((c, key))
    if not picks:
        return user_rewards

    detail_cache = {}

    def _camp_detail(cid):
        if cid in detail_cache:
            return detail_cache[cid]
        camp = None
        try:
            jd = _gql(account, entry, "DropCampaignDetails", DETAIL_HASH,
                      {"channelLogin": str(account.get("user_id") or ""), "dropID": cid}, timeout=30)
            camp = (((jd.get("data") or {}).get("user") or {}).get("dropCampaign")) or None
        except Exception:
            camp = None
        detail_cache[cid] = camp
        return camp

    def _apply_detail(d, camp):
        gg = camp.get("game") or {}
        drops = []
        for td in camp.get("timeBasedDrops") or []:
            bw = []
            for be in td.get("benefitEdges") or []:
                b = be.get("benefit") or {}
                bw.append({"name": b.get("name") or "", "image": b.get("imageAssetURL") or "", "url": ""})
            drops.append({"minutes": int(td.get("requiredMinutesWatched") or 0),
                          "subs": int(td.get("requiredSubs") or 0), "rewards": bw})
        grps = [x for x in drops if x["rewards"]]
        end = camp.get("endAt") or d.get("endAt") or ""
        d.update({
            "name": camp.get("name") or d.get("name") or "",
            "game": gg.get("displayName") or d.get("game") or "",
            "gameId": str(gg.get("id") or d.get("gameId") or ""),
            "boxArt": gg.get("boxArtURL") or d.get("boxArt") or "",
            "imageURL": camp.get("imageURL") or d.get("imageURL") or "",
            "status": "EXPIRED" if (end and _iso_now_after(end)) else "ACTIVE",
            "startAt": camp.get("startAt") or d.get("startAt") or "",
            "endAt": end,
            "detailsURL": camp.get("detailsURL") or d.get("detailsURL") or "",
            "owner": (camp.get("owner") or {}).get("name") or d.get("owner") or "",
            "summary": camp.get("description") or d.get("summary") or "",
        })
        if grps:
            d["groups"] = grps
            d["unlock"] = {"minutes": grps[0]["minutes"], "subs": grps[0]["subs"]}
        return d

    out = []
    for c, key in picks:
        cid = c.get("id") or ""
        if key == "brand:pokemon":
            subs = [x for x in allc if (x.get("brandName") or "").strip().lower() == "pokemon"]
            base, groups = None, []
            start, end = None, None
            for s in subs:
                d0 = by_id.get(s.get("id")) or _reward_from_all(s)
                if base is None:
                    base = dict(d0)
                groups.extend(d0.get("groups") or [])
                v = d0.get("startAt")
                if v and (start is None or v < start):
                    start = v
                v = d0.get("endAt")
                if v and (end is None or v > end):
                    end = v
            if base is None:
                continue
            base.update({
                "id": "pokemon-holiday-collection",
                "name": base.get("name") or "Pokémon Holiday Collection",
                "groups": groups,
                "startAt": start or base.get("startAt") or "",
                "endAt": end or base.get("endAt") or "",
                "status": "EXPIRED" if (end and _iso_now_after(end)) else "ACTIVE",
                "unlock": {"minutes": max([(g.get("minutes") or 0) for g in groups] or [0]),
                           "subs": 0},
            })
            out.append(base)
            continue
        if cid in by_id:
            d = dict(by_id[cid])
            g = c.get("game") or {}
            if not d.get("game") and g.get("displayName"):
                d["game"] = g.get("displayName")
                d["gameId"] = str(g.get("id") or "")
                d["boxArt"] = d.get("boxArt") or g.get("boxArtURL") or ""
            out.append(d)
            continue
        d = _reward_from_all(c)
        camp = _camp_detail(cid)
        if camp:
            _apply_detail(d, camp)
        out.append(d)
    act = sorted([x for x in out if x.get("status") == "ACTIVE"], key=lambda x: x.get("endAt") or "")
    ended = sorted([x for x in out if x.get("status") != "ACTIVE"], key=lambda x: x.get("endAt") or "", reverse=True)
    return act + ended


def fetch_campaigns():
    accounts = _pick_accounts(limit=6)
    if not accounts:
        return {"ok": False, "msg": "没有可用的 1-B 签名账号（等待生产链现签）"}
    if not bridge_ok():
        ensure_bridge()
    last = ""
    for tok, a, e in accounts:
        try:
            j = _gql(a, e, "ViewerDropsDashboard", DASH_HASH, {"fetchRewardCampaigns": False})
            cu = (j.get("data") or {}).get("currentUser") or {}
            camps = cu.get("dropCampaigns")
            if not camps:
                last = "返回空活动列表 " + str(j.get("errors"))[:120]
                continue
            items = []
            for c in camps:
                g = c.get("game") or {}
                items.append({
                    "kind": "drop",
                    "id": c.get("id") or "",
                    "name": c.get("name") or "",
                    "game": g.get("displayName") or "",
                    "gameId": g.get("id") or "",
                    "boxArt": g.get("boxArtURL") or "",
                    "status": c.get("status") or "",
                    "startAt": c.get("startAt") or "",
                    "endAt": c.get("endAt") or "",
                    "detailsURL": c.get("detailsURL") or "",
                    "owner": (c.get("owner") or {}).get("name") or "",
                    "connected": bool(((c.get("self") or {}).get("isAccountConnected"))),
                })
            active = sorted([x for x in items if x["status"] == "ACTIVE"], key=lambda x: x["endAt"])
            ended = sorted([x for x in items if x["status"] != "ACTIVE"], key=lambda x: x["endAt"], reverse=True)
            ordered = active + ended
            # 新版「所有活动」里的奖励活动 / 合集（订阅奖励、宝可梦合集、Minecraft 冰雪活动等）
            rewards = []
            warn = ""
            try:
                j2 = _gql(a, e, "ViewerDropsDashboard", DASH_HASH, {"fetchRewardCampaigns": True})
                d2 = j2.get("data") or {}
                rewards = [_reward_item(x) for x in (d2.get("rewardCampaignsAvailableToUser") or []) if x.get("id")]
                if not rewards:
                    warn = "奖励活动列表为空 " + str(j2.get("errors"))[:100]
            except Exception as ex:
                warn = "奖励活动拉取失败: %s: %s" % (type(ex).__name__, str(ex)[:100])
            ra = sorted([x for x in rewards if x["status"] == "ACTIVE"], key=lambda x: x["endAt"])
            re_ = sorted([x for x in rewards if x["status"] != "ACTIVE"], key=lambda x: x["endAt"], reverse=True)
            rewards = ra + re_
            # 「所有活动」全量列表（NewAllCampaignsPage）：rewardCampaignsAvailableToUser 只是
            # 当前账号可领的子集；全量 dropsCampaigns 才有全部 7 个 Minecraft 奖励活动
            try:
                ja = _gql_raw(a, e, ALL_CAMPAIGNS_OP, ALL_CAMPAIGNS_QUERY)
                allc = (ja.get("data") or {}).get("dropsCampaigns") or []
                if allc:
                    rewards = _merge_reward_campaigns(rewards, allc, a, e)
            except Exception as ex:
                warn = (warn + "; " if warn else "") + "全量活动补全失败: %s" % str(ex)[:80]
            res = {
                "ok": True,
                "ver": CACHE_VER,
                "account": a.get("login") or "",
                "fetched_at": time.time(),
                "count": len(ordered) + len(rewards),
                "drop_count": len(ordered),
                "reward_count": len(rewards),
                "active": len(active) + len(ra),
                "campaigns": ordered,
                "rewards": rewards,
            }
            if warn:
                res["warn"] = warn
            return res
        except Exception as ex:
            last = "%s: %s" % (type(ex).__name__, str(ex)[:120])
            continue
    return {"ok": False, "msg": last or "拉取活动失败"}


def fetch_campaign_detail(cid):
    accounts = _pick_accounts(limit=6, need_uid=True)
    if not accounts:
        return {"ok": False, "msg": "没有带 user_id 的可用 1-B 账号"}
    last = ""
    for tok, a, e in accounts:
        try:
            j = _gql(a, e, "DropCampaignDetails", DETAIL_HASH,
                     {"channelLogin": str(a.get("user_id")), "dropID": cid})
            camp = ((j.get("data") or {}).get("user") or {}).get("dropCampaign")
            if not camp:
                last = "详情为空 " + str(j.get("errors"))[:100]
                continue
            drops = []
            for d in camp.get("timeBasedDrops") or []:
                benefits = []
                for be in d.get("benefitEdges") or []:
                    b = be.get("benefit") or {}
                    benefits.append({
                        "name": b.get("name") or "",
                        "image": b.get("imageAssetURL") or "",
                        "limit": be.get("entitlementLimit") or 1,
                    })
                drops.append({
                    "id": d.get("id") or "",
                    "name": d.get("name") or "",
                    "minutes": int(d.get("requiredMinutesWatched") or 0),
                    "subs": int(d.get("requiredSubs") or 0),
                    "benefits": benefits,
                })
            drops.sort(key=lambda x: (x["minutes"], x["name"]))
            g = camp.get("game") or {}
            return {
                "ok": True,
                "id": cid,
                "name": camp.get("name") or "",
                "game": g.get("displayName") or "",
                "gameSlug": g.get("slug") or "",
                "imageURL": camp.get("imageURL") or "",
                "description": camp.get("description") or "",
                "startAt": camp.get("startAt") or "",
                "endAt": camp.get("endAt") or "",
                "status": camp.get("status") or "",
                "detailsURL": camp.get("detailsURL") or "",
                "connected": bool(((camp.get("self") or {}).get("isAccountConnected"))),
                "drops": drops,
            }
        except Exception as ex:
            last = "%s: %s" % (type(ex).__name__, str(ex)[:120])
            continue
    return {"ok": False, "msg": last or "拉取活动详情失败"}


def _camp_refresher():
    cached = read_json(CACHE_FILE, None)
    if isinstance(cached, dict) and cached.get("ok") and cached.get("campaigns") and cached.get("ver") == CACHE_VER:
        with _camp_lock:
            _camp_state["data"] = cached
    while True:
        with _camp_lock:
            _camp_state["loading"] = True
        try:
            res = fetch_campaigns()
        except Exception as e:
            res = {"ok": False, "msg": "%s: %s" % (type(e).__name__, str(e)[:150])}
        ok = bool(res.get("ok"))
        with _camp_lock:
            _camp_state["loading"] = False
            if ok:
                _camp_state["data"] = res
                _camp_state["err"] = None
                try:
                    write_json(CACHE_FILE, res)
                except Exception:
                    pass
            else:
                _camp_state["err"] = res.get("msg") or "拉取活动失败"
        _wake.wait(CAMPAIGN_TTL if ok else 15)
        _wake.clear()


def ensure_refresher():
    global _refresher_started
    if _refresher_started:
        return
    _refresher_started = True
    threading.Thread(target=_camp_refresher, daemon=True).start()


def campaigns_payload(force=False):
    ensure_refresher()
    if force:
        _wake.set()
    with _camp_lock:
        data = _camp_state["data"]
        err = _camp_state["err"]
        loading = _camp_state["loading"]
    if data:
        out = {k: data.get(k) for k in ("campaigns", "rewards", "count", "drop_count", "reward_count",
                                        "active", "account", "fetched_at")}
        out["rewards"] = out.get("rewards") or []
        out["drop_count"] = out.get("drop_count") or len(out.get("campaigns") or [])
        out["ok"] = True
        out["loading"] = loading
        out["stale"] = (time.time() - float(data.get("fetched_at") or 0)) > CAMPAIGN_TTL * 3
        if err or data.get("warn"):
            out["warn"] = err or data.get("warn")
        return out
    if err:
        return {"ok": False, "loading": loading, "msg": err}
    return {"ok": True, "loading": True, "campaigns": [], "rewards": [], "count": 0, "fetched_at": 0}


def detail_payload(cid):
    now = time.time()
    with _camp_lock:
        hit = _detail_cache.get(cid)
    if hit and now - hit[0] < DETAIL_TTL:
        return hit[1]
    res = fetch_campaign_detail(cid)
    if res.get("ok"):
        with _camp_lock:
            if len(_detail_cache) > 300:
                _detail_cache.clear()
            _detail_cache[cid] = (now, res)
    return res


PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>DropSentry · 掉宝控制台</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'%3E%3Crect width='24' height='24' rx='6' fill='%238b7dff'/%3E%3Cpath d='M12 4c-.5 2.6-4.8 5.5-4.8 9.8a4.8 4.8 0 0 0 9.6 0C16.8 9.5 12.5 6.6 12 4z' fill='%23fff'/%3E%3C/svg%3E">
<style>
:root{
  --bg:#0a0c13;--card:rgba(255,255,255,.045);--card2:rgba(255,255,255,.075);
  --line:rgba(255,255,255,.085);--line2:rgba(255,255,255,.17);
  --txt:#eef1f8;--dim:#8e97ad;--mute:#626c86;
  --acc:#8b7dff;--acc2:#4cc9f0;--ok:#34d399;--bad:#fb7185;--warn:#fbbf24;
  --grad:linear-gradient(135deg,#8b7dff 0%,#5b8cff 48%,#38bdf8 100%);
}
*{box-sizing:border-box}
html{scrollbar-color:#2a3048 transparent}
html,body{margin:0}
body{background:var(--bg);color:var(--txt);font:14px/1.55 "Segoe UI",-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;min-height:100vh;overflow-x:hidden;-webkit-font-smoothing:antialiased}
body::before{content:"";position:fixed;inset:0;z-index:-2;pointer-events:none;background:
 radial-gradient(900px 520px at 6% -8%,rgba(124,92,255,.22),transparent 62%),
 radial-gradient(820px 520px at 102% -2%,rgba(56,189,248,.14),transparent 58%),
 radial-gradient(700px 500px at 50% 112%,rgba(236,72,153,.08),transparent 62%),var(--bg)}
body::after{content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;background-image:linear-gradient(rgba(255,255,255,.024) 1px,transparent 1px),linear-gradient(90deg,rgba(255,255,255,.024) 1px,transparent 1px);background-size:46px 46px;-webkit-mask-image:radial-gradient(circle at 50% 0%,#000,transparent 72%);mask-image:radial-gradient(circle at 50% 0%,#000,transparent 72%)}
::selection{background:rgba(139,125,255,.4)}

.topbar{position:sticky;top:0;z-index:30;display:flex;align-items:center;gap:16px;justify-content:space-between;flex-wrap:wrap;padding:13px 28px;background:rgba(10,12,19,.74);backdrop-filter:blur(18px) saturate(1.35);-webkit-backdrop-filter:blur(18px) saturate(1.35);border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:12px}
.logo{width:38px;height:38px;border-radius:12px;background:var(--grad);display:flex;align-items:center;justify-content:center;color:#0a0c14;box-shadow:0 8px 22px rgba(91,140,255,.35);flex:none}
.brand-name{font-size:17px;font-weight:800;letter-spacing:.3px;line-height:1.1}
.brand-sub{font-size:11.5px;color:var(--dim);margin-top:2px}
.top-actions{display:flex;align-items:center;gap:9px;flex-wrap:wrap}
.pill{display:inline-flex;align-items:center;gap:7px;height:32px;padding:0 12px;border-radius:999px;border:1px solid var(--line);background:rgba(255,255,255,.04);font-size:12.5px;font-weight:600;white-space:nowrap}
.pill .dot{width:8px;height:8px;border-radius:50%;background:var(--mute)}
.pill.on{border-color:rgba(52,211,153,.35);background:rgba(52,211,153,.1);color:#6ee7b7}
.pill.on .dot{background:var(--ok);box-shadow:0 0 0 0 rgba(52,211,153,.55);animation:pulse 1.8s infinite}
.pill.off{color:#fda4af;border-color:rgba(251,113,133,.28);background:rgba(251,113,133,.07)}
.pill.off .dot{background:var(--bad)}
.pill.bridge{color:var(--dim);font-weight:500}
.pill.bridge.ok{color:#7dd3fc;border-color:rgba(56,189,248,.28)}
.pill.bridge.bad{color:#fda4af;border-color:rgba(251,113,133,.35)}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(52,211,153,.5)}70%{box-shadow:0 0 0 7px rgba(52,211,153,0)}100%{box-shadow:0 0 0 0 rgba(52,211,153,0)}}

.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;height:34px;padding:0 14px;border-radius:10px;border:1px solid var(--line2);background:rgba(255,255,255,.05);color:var(--txt);font:600 13px inherit;cursor:pointer;transition:.18s;white-space:nowrap;text-decoration:none}
.btn:hover{background:rgba(255,255,255,.1);transform:translateY(-1px)}
.btn:active{transform:translateY(0)}
.btn:disabled{opacity:.36;cursor:not-allowed;transform:none;box-shadow:none}
.btn.primary{background:var(--grad);border-color:transparent;color:#080b14;box-shadow:0 6px 20px rgba(91,140,255,.3)}
.btn.primary:hover{filter:brightness(1.08)}
.btn.danger{color:#fecdd3;border-color:rgba(251,113,133,.32);background:rgba(251,113,133,.09)}
.btn.danger:hover{background:rgba(251,113,133,.18)}
.btn.sm{height:30px;padding:0 11px;font-size:12px;border-radius:9px}
.btn svg{width:13px;height:13px;flex:none}

.switch{position:relative;display:inline-flex;align-items:center;gap:7px;font-size:12.5px;color:var(--dim);cursor:pointer;user-select:none}
.switch input{position:absolute;opacity:0;width:0;height:0}
.switch .track{width:32px;height:18px;border-radius:999px;background:rgba(255,255,255,.12);border:1px solid var(--line);transition:.2s;position:relative;flex:none}
.switch .track::after{content:"";position:absolute;left:2px;top:2px;width:12px;height:12px;border-radius:50%;background:#a3acc2;transition:.2s}
.switch input:checked + .track{background:rgba(139,125,255,.55);border-color:rgba(139,125,255,.7)}
.switch input:checked + .track::after{left:16px;background:#fff}

.wrap{max-width:1260px;margin:0 auto;padding:22px 28px 60px}
.stats{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:12px;margin-bottom:20px}
.stat{position:relative;overflow:hidden;background:var(--card);border:1px solid var(--line);border-radius:15px;padding:13px 15px;transition:.2s}
.stat:hover{border-color:var(--line2);transform:translateY(-2px)}
.stat .glow{position:absolute;right:-24px;top:-24px;width:84px;height:84px;border-radius:50%;background:var(--grad);opacity:.12;filter:blur(8px);pointer-events:none}
.stat .lbl{display:flex;align-items:center;gap:7px;color:var(--dim);font-size:12px}
.stat .lbl svg{width:14px;height:14px;opacity:.85}
.stat .val{font-size:23px;font-weight:700;margin-top:6px;letter-spacing:.2px;font-variant-numeric:tabular-nums;white-space:nowrap}
.stat .val.small{font-size:16px;margin-top:9px;display:flex;align-items:center;gap:8px}
.stat .pid{font:500 11px ui-monospace,Consolas,monospace;color:var(--mute);background:rgba(255,255,255,.06);padding:1px 6px;border-radius:6px}
.sdot{width:9px;height:9px;border-radius:50%;flex:none;background:var(--bad)}
.sdot.on{background:var(--ok);box-shadow:0 0 10px rgba(52,211,153,.8)}
.sdot.off{background:var(--bad)}

.tabs{display:inline-flex;gap:4px;padding:4px;border-radius:13px;background:rgba(255,255,255,.038);border:1px solid var(--line);margin-bottom:18px}
.tab{display:inline-flex;align-items:center;gap:7px;height:34px;padding:0 15px;border:0;border-radius:10px;background:transparent;color:var(--dim);font:600 13px inherit;cursor:pointer;transition:.18s}
.tab:hover{color:var(--txt);background:rgba(255,255,255,.05)}
.tab.active{background:var(--grad);color:#080b14;box-shadow:0 4px 14px rgba(91,140,255,.25)}
.tab .cnt{font-size:11px;padding:1px 7px;border-radius:999px;background:rgba(255,255,255,.12);font-weight:600}
.tab.active .cnt{background:rgba(8,11,20,.18);color:#080b14}
.tab svg{width:14px;height:14px}
.panel{animation:fade .22s ease}
.hidden{display:none!important}
@keyframes fade{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}

.toolbar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:15px}
.subtabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:14px}
.subtab{display:inline-flex;align-items:center;gap:7px;height:32px;padding:0 13px;border-radius:10px;border:1px solid var(--line);background:rgba(255,255,255,.03);color:var(--dim);font:600 12.5px inherit;cursor:pointer;transition:.16s;white-space:nowrap}
.subtab:hover{color:var(--txt);border-color:var(--line2)}
.subtab.active{background:rgba(139,125,255,.16);border-color:rgba(139,125,255,.55);color:#e4e0ff}
.subtab .n{font-size:11px;color:var(--dim);font-weight:500;background:rgba(255,255,255,.07);padding:1px 7px;border-radius:999px}
.subtab.active .n{background:rgba(139,125,255,.28);color:#fff}
.subtab.reward.active{background:rgba(232,121,249,.14);border-color:rgba(232,121,249,.5);color:#f5d0fe}
.subtab.reward.active .n{background:rgba(232,121,249,.28)}
.sec{margin-bottom:22px}
.sec:last-child{margin-bottom:0}
.sec-head{display:flex;align-items:center;gap:9px;margin:2px 0 11px;font-size:13.5px;font-weight:700;letter-spacing:.2px}
.sec-head .n{font-size:12px;color:var(--dim);font-weight:500}
.sec-head .sub{font-size:11.5px;color:var(--mute);font-weight:500}
.sec-head::after{content:"";flex:1;height:1px;background:var(--line);margin-left:4px}
.sec-head .dot-mark{width:7px;height:7px;border-radius:50%;background:var(--acc);flex:none;box-shadow:0 0 8px rgba(139,125,255,.7)}
.sec-head.reward .dot-mark{background:#e879f9;box-shadow:0 0 8px rgba(232,121,249,.7)}
.ktag{font-size:10px;font-weight:700;color:#f0abfc;background:rgba(232,121,249,.12);border:1px solid rgba(232,121,249,.3);padding:0 5px;border-radius:5px;margin-left:5px;vertical-align:1px;letter-spacing:.2px}
.camp.reward{border-color:rgba(232,121,249,.16)}
.camp.reward:hover{border-color:rgba(232,121,249,.55)}
.search{position:relative;flex:1;min-width:220px;max-width:380px}
.search input{width:100%;height:38px;border-radius:11px;border:1px solid var(--line);background:rgba(255,255,255,.05);padding:0 12px 0 36px;color:var(--txt);font:inherit;outline:none;transition:.18s}
.search input::placeholder{color:var(--mute)}
.search input:focus{border-color:rgba(139,125,255,.65);box-shadow:0 0 0 3px rgba(139,125,255,.14)}
.search svg{position:absolute;left:12px;top:12px;width:14px;height:14px;color:var(--dim);pointer-events:none}
.chips{display:flex;gap:6px;flex-wrap:wrap}
.chip{display:inline-flex;align-items:center;gap:6px;height:34px;padding:0 12px;border-radius:999px;border:1px solid var(--line);background:rgba(255,255,255,.035);color:var(--dim);font:500 12.5px inherit;cursor:pointer;transition:.16s;white-space:nowrap}
.chip:hover{color:var(--txt);border-color:var(--line2)}
.chip.active{background:rgba(139,125,255,.18);border-color:rgba(139,125,255,.55);color:#ddd8ff;font-weight:600}
.chip .n{font-size:11px;padding:0 6px;border-radius:999px;background:rgba(255,255,255,.09);min-width:20px;text-align:center}
.chip.active .n{background:rgba(139,125,255,.32);color:#fff}
.tool-right{margin-left:auto;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.meta{font-size:12px;color:var(--mute)}

.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(272px,1fr));gap:12px}
.camp{display:flex;gap:12px;padding:12px;border-radius:15px;background:var(--card);border:1px solid var(--line);cursor:pointer;transition:.2s;position:relative;overflow:hidden;animation:rise .32s ease both}
.camp:hover{background:var(--card2);border-color:rgba(139,125,255,.5);transform:translateY(-3px);box-shadow:0 14px 34px rgba(0,0,0,.38)}
.camp:active{transform:translateY(-1px)}
@keyframes rise{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
.camp-art{width:66px;height:88px;border-radius:11px;overflow:hidden;flex:none;position:relative;background:linear-gradient(135deg,#262c4a,#181c30);box-shadow:0 6px 16px rgba(0,0,0,.35)}
.camp-art img{width:100%;height:100%;object-fit:cover;display:block}
.camp-art .ph{position:absolute;inset:0;display:none;align-items:center;justify-content:center;font-weight:800;font-size:22px;color:rgba(255,255,255,.55)}
.camp-body{flex:1;min-width:0;display:flex;flex-direction:column}
.camp-game{font-size:11.5px;font-weight:600;color:#a5b4fc;letter-spacing:.2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.camp-game .gtag,.m-game .gtag{cursor:pointer;border-radius:6px;padding:1px 5px;margin-left:-5px;transition:.15s;display:inline-block;max-width:100%;overflow:hidden;text-overflow:ellipsis;vertical-align:bottom}
.camp-game .gtag:hover,.m-game .gtag:hover{background:rgba(139,125,255,.24);color:#fff}
.camp-game .gtag.top,.m-game .gtag.top{color:#ffd479}
.camp-game .gtag.top::after,.m-game .gtag.top::after{content:' ★';font-size:10px}
.camp-title{font-size:14px;font-weight:650;margin:3px 0 0;line-height:1.35;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:38px}
.camp-req{font-size:11px;color:#d8b4fe;margin:2px 0 0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.camp-foot{margin-top:auto;display:flex;align-items:center;justify-content:space-between;gap:8px;padding-top:6px}
.badge{font-size:11px;padding:2px 8px;border-radius:999px;font-weight:600;white-space:nowrap;border:1px solid transparent}
.b-active{background:rgba(52,211,153,.13);color:#5eead4;border-color:rgba(52,211,153,.28)}
.b-soon{background:rgba(251,191,36,.13);color:#fcd34d;border-color:rgba(251,191,36,.3)}
.b-end{background:rgba(255,255,255,.05);color:var(--mute);border-color:var(--line)}
.camp-time{font-size:11.5px;color:var(--dim);white-space:nowrap;font-variant-numeric:tabular-nums}
.camp.ended{opacity:.62}
.camp.ended:hover{opacity:.95}
.camp.ended .camp-art img{filter:grayscale(.6)}

.skel{height:114px;border-radius:15px;border:1px solid var(--line);background:linear-gradient(100deg,rgba(255,255,255,.035) 30%,rgba(255,255,255,.085) 50%,rgba(255,255,255,.035) 70%);background-size:200% 100%;animation:shim 1.3s infinite linear}
@keyframes shim{0%{background-position:180% 0}100%{background-position:-20% 0}}
.empty{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;padding:54px 20px;border-radius:16px;border:1px dashed var(--line2);background:rgba(255,255,255,.02);color:var(--dim);text-align:center}
.empty svg{width:34px;height:34px;opacity:.4}
.empty b{color:var(--txt);font-size:15px}
.empty span{font-size:12.5px;max-width:460px}
.empty .btn{margin-top:4px}

.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px 20px;margin-bottom:14px}
.card-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;margin-bottom:12px}
.card-title{font-size:15px;font-weight:700;letter-spacing:.2px}
.card-sub{font-size:12px;color:var(--dim);margin-top:2px}
.count-badge{font-size:11.5px;font-weight:600;color:#c7d2fe;background:rgba(139,125,255,.14);border:1px solid rgba(139,125,255,.28);padding:2px 9px;border-radius:999px}
.cols{display:grid;grid-template-columns:1.15fr .85fr;gap:14px;align-items:start}
.row{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.hint{font-size:12px;color:var(--mute)}

.game-list{list-style:none;padding:0;margin:0 0 12px;display:flex;flex-direction:column;gap:6px}
.gitem{display:flex;align-items:center;gap:8px;padding:6px 8px;border-radius:11px;background:rgba(255,255,255,.03);border:1px solid transparent;transition:.15s}
.gitem:hover{background:rgba(255,255,255,.055);border-color:var(--line)}
.gitem.drag{opacity:.4}
.grip{color:var(--mute);font-size:12px;letter-spacing:-2px;width:12px;flex:none;user-select:none;cursor:grab}
.gidx{width:22px;height:22px;border-radius:7px;background:rgba(139,125,255,.16);color:#c7d2fe;font-size:11.5px;font-weight:700;display:flex;align-items:center;justify-content:center;flex:none;font-variant-numeric:tabular-nums}
.ginput{flex:1;min-width:0;height:32px;border-radius:8px;border:1px solid transparent;background:transparent;color:var(--txt);padding:0 8px;font:600 13.5px inherit;outline:none;transition:.15s}
.ginput:focus{background:rgba(0,0,0,.28);border-color:rgba(139,125,255,.55)}
.gbtn{width:27px;height:27px;border-radius:8px;border:1px solid transparent;background:transparent;color:var(--dim);cursor:pointer;display:inline-flex;align-items:center;justify-content:center;transition:.15s;flex:none;font-size:13px}
.gbtn:hover:not(:disabled){background:rgba(255,255,255,.08);color:var(--txt);border-color:var(--line)}
.gbtn:disabled{opacity:.25;cursor:default}
.gbtn.del:hover{background:rgba(251,113,133,.14);color:#fda4af;border-color:rgba(251,113,133,.3)}
.gbtn svg{width:13px;height:13px}

.field{display:flex;gap:9px;flex-wrap:wrap;align-items:center}
input[type=text],textarea{background:rgba(0,0,0,.25);color:var(--txt);border:1px solid var(--line);border-radius:10px;padding:8px 11px;font:inherit;outline:none;transition:.16s}
input[type=text]:focus,textarea:focus{border-color:rgba(139,125,255,.65);box-shadow:0 0 0 3px rgba(139,125,255,.12)}
input[type=text]::placeholder,textarea::placeholder{color:var(--mute)}
.add-row{display:flex;gap:8px;margin-bottom:12px}
.add-row input{flex:1;min-width:0;height:36px}
.code-area{width:100%;min-height:120px;resize:vertical;font:12.5px/1.55 ui-monospace,Consolas,monospace;tab-size:2}
.card-foot{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-top:12px;padding-top:12px;border-top:1px solid var(--line)}
.form-row{display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;padding:9px 0;border-bottom:1px dashed rgba(255,255,255,.06)}
.form-row:last-child{border-bottom:0;padding-bottom:0}
.form-row label.fl{font-size:12.5px;color:var(--dim);min-width:120px}
.form-row input[type=text]{flex:1;min-width:220px;height:36px}

.terminal{background:#07090f;border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin:0;max-height:430px;overflow:auto;font:12px/1.55 ui-monospace,Consolas,"Cascadia Mono",monospace;color:#93a0b8;white-space:pre-wrap;word-break:break-all}
.terminal .l.err{color:#fda4af}
.terminal .l.warn{color:#fcd34d}
.terminal .l.dbg{color:#56617a}

.modal{position:fixed;inset:0;z-index:60;display:flex;align-items:center;justify-content:center;padding:22px;background:rgba(4,5,9,.72);backdrop-filter:blur(7px);-webkit-backdrop-filter:blur(7px);opacity:0;pointer-events:none;transition:.2s}
.modal.open{opacity:1;pointer-events:auto}
.modal-card{position:relative;width:min(800px,100%);max-height:88vh;overflow:auto;background:#11141f;border:1px solid var(--line2);border-radius:20px;box-shadow:0 34px 90px rgba(0,0,0,.65);transform:translateY(12px) scale(.985);transition:.22s cubic-bezier(.2,.8,.3,1)}
.modal.open .modal-card{transform:none}
.modal-x{position:absolute;right:14px;top:14px;z-index:5;width:32px;height:32px;border-radius:50%;border:1px solid rgba(255,255,255,.18);background:rgba(10,12,20,.55);color:#e5e9f2;font-size:19px;line-height:1;cursor:pointer;display:flex;align-items:center;justify-content:center;transition:.15s;backdrop-filter:blur(6px)}
.modal-x:hover{background:rgba(255,255,255,.16);transform:rotate(90deg)}
.m-hero{position:relative;min-height:150px;padding:22px 24px 20px;display:flex;gap:16px;align-items:flex-end;overflow:hidden;border-bottom:1px solid var(--line)}
.m-hero .bg{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;filter:blur(26px) saturate(1.25);opacity:.34;transform:scale(1.25);pointer-events:none}
.m-hero .shade{position:absolute;inset:0;background:linear-gradient(180deg,rgba(17,20,31,.15),rgba(17,20,31,.94))}
.m-hero-in{position:relative;z-index:1;display:flex;gap:15px;align-items:flex-end;width:100%}
.m-art{width:82px;height:109px;border-radius:12px;object-fit:cover;flex:none;border:1px solid rgba(255,255,255,.22);box-shadow:0 12px 28px rgba(0,0,0,.55);background:#1a1e32}
.m-game{font-size:12px;font-weight:700;color:#a5b4fc;letter-spacing:.3px}
.m-title{font-size:20px;font-weight:800;margin:3px 0 7px;line-height:1.25}
.m-meta{display:flex;align-items:center;gap:9px;flex-wrap:wrap;font-size:12px;color:var(--dim)}
.m-body{padding:18px 24px 24px}
.m-desc{color:#b6c0d4;font-size:13.5px;line-height:1.75;margin:0 0 16px;white-space:pre-line}
.m-sec{display:flex;align-items:center;gap:8px;margin:0 0 10px;font-size:13px;font-weight:700;letter-spacing:.2px}
.m-sec .n{font-size:11px;color:var(--dim);font-weight:500}
.drop{display:flex;align-items:center;gap:13px;padding:10px 12px;border-radius:13px;background:rgba(255,255,255,.035);border:1px solid var(--line);margin-bottom:8px;transition:.15s}
.drop:hover{background:rgba(255,255,255,.06);border-color:var(--line2)}
.drop-thumbs{display:flex;gap:4px;flex:none}
.drop-thumb{width:52px;height:52px;border-radius:11px;object-fit:cover;background:linear-gradient(135deg,#232843,#191d30);border:1px solid var(--line);flex:none}
.drop-thumb.ph{display:flex;align-items:center;justify-content:center;color:var(--mute)}
.drop-thumb.ph svg{width:20px;height:20px}
.drop-main{flex:1;min-width:0}
.drop-name{font-weight:650;font-size:13.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.drop-ben{font-size:12px;color:var(--dim);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.drop-min{margin-left:auto;flex:none;font-size:12px;font-weight:650;color:#c7d2fe;background:rgba(139,125,255,.13);border:1px solid rgba(139,125,255,.3);padding:4px 10px;border-radius:999px;white-space:nowrap;font-variant-numeric:tabular-nums}
.m-foot{margin-top:14px;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.m-note{color:var(--mute);font-size:12px}
.m-loading{padding:26px 24px;display:flex;flex-direction:column;gap:10px}
.m-loading .skel{height:58px;border-radius:13px}

/* ---------- 奖励活动观看进度 ---------- */
.wp-head{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.wp-chip{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:10px 12px;display:flex;flex-direction:column;gap:2px;min-width:0}
.wp-chip .k{font-size:11px;color:var(--dim)}
.wp-chip .v{font-size:15px;font-weight:700;color:var(--txt);font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wp-row{display:grid;grid-template-columns:minmax(150px,1.2fr) minmax(120px,1.6fr) 92px;gap:12px;align-items:center;padding:11px 4px;border-bottom:1px solid var(--line)}
.wp-row:last-child{border-bottom:0}
.wp-name{min-width:0}
.wp-name b{display:block;font-size:13.5px;font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wp-name span{display:block;font-size:11px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wp-mid{min-width:0}
.wp-bar{height:8px;border-radius:99px;background:rgba(255,255,255,.08);overflow:hidden}
.wp-bar i{display:block;height:100%;border-radius:99px;background:var(--grad);transition:width .4s}
.wp-row.done .wp-bar i{background:var(--ok)}
.wp-time{font-size:11.5px;color:var(--dim);margin-top:4px;font-variant-numeric:tabular-nums;display:flex;justify-content:space-between;gap:8px}
.wp-pill{font-size:11px;font-weight:700;text-align:center;padding:5px 8px;border-radius:99px;border:1px solid var(--line2);color:var(--dim);white-space:nowrap}
.wp-pill.on{color:#c7f9e5;border-color:rgba(52,211,153,.5);background:rgba(52,211,153,.12)}
.wp-pill.ready{color:#ffe7a3;border-color:rgba(251,191,36,.55);background:rgba(251,191,36,.14)}
.wp-pill.done{color:var(--mute)}
.wp-pill.off{color:#cbd5e1;border-color:var(--line2);background:rgba(255,255,255,.05)}
.wp-empty{padding:26px 8px;text-align:center;color:var(--dim);font-size:13px}
.wp-empty b{display:block;color:var(--txt);font-size:14px;margin-bottom:4px}
/* ---------- Minecraft 指定主播开播状态 ---------- */
.st-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(248px,1fr));gap:10px}
.st-card{border:1px solid var(--line);background:rgba(255,255,255,.022);border-radius:13px;padding:11px 12px;display:flex;flex-direction:column;gap:7px;min-width:0;transition:border-color .2s,background .2s}
.st-card.live{border-color:rgba(52,211,153,.45);background:linear-gradient(150deg,rgba(52,211,153,.11),rgba(255,255,255,.02))}
.st-top{display:flex;align-items:center;justify-content:space-between;gap:8px}
.st-camp{font-size:13px;font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.st-who{display:flex;align-items:baseline;gap:6px;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.st-who b{font-size:12.5px;font-weight:600;color:var(--txt);overflow:hidden;text-overflow:ellipsis}
.st-who span{font-size:11.5px;color:var(--dim);flex:none}
.st-url{font-size:11.5px;color:#93c5fd;text-decoration:none;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:block}
.st-url:hover{text-decoration:underline;color:#bfdbfe}
.st-meta{font-size:11px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-height:16px}
.st-card.live .st-meta{color:#a7f3d0}

.toast{position:fixed;left:50%;bottom:26px;z-index:80;transform:translate(-50%,16px);background:#1b2033;border:1px solid var(--line2);color:var(--txt);padding:9px 16px;border-radius:11px;font-size:13px;font-weight:500;box-shadow:0 16px 40px rgba(0,0,0,.5);opacity:0;pointer-events:none;transition:.22s}
.toast.show{opacity:1;transform:translate(-50%,0)}
.toast.err{border-color:rgba(251,113,133,.5);color:#fecdd3}

@media (max-width:1060px){.stats{grid-template-columns:repeat(3,minmax(0,1fr))}.cols{grid-template-columns:1fr}}
.rw-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px}
.rw-card{padding:14px 16px}
.rw-camp{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 12px;border:1px solid var(--line);border-radius:11px;margin-bottom:8px;background:rgba(255,255,255,.02)}
.rw-camp .nm{font-size:13px;font-weight:650}
.rw-camp .sub{font-size:11.5px;color:var(--dim);margin-top:2px}
.rw-count{font-size:12px;font-weight:700;color:#86efac;white-space:nowrap}
.rw-count.zero{color:var(--mute)}
.ev-list{max-height:330px;overflow:auto;display:flex;flex-direction:column;gap:6px;padding:2px}
.ev{display:flex;gap:8px;font-size:12px;color:var(--dim);line-height:1.45}
.ev b{color:var(--mute);font-weight:500;font-variant-numeric:tabular-nums;flex:none}
.code-wrap{overflow:auto;max-height:480px}
.code-table{width:100%;border-collapse:collapse;font-size:12.5px}
.code-table th{text-align:left;color:var(--mute);font-weight:600;font-size:11.5px;padding:8px 10px;border-bottom:1px solid var(--line);white-space:nowrap;position:sticky;top:0;background:#0f1320;z-index:1}
.code-table td{padding:7px 10px;border-bottom:1px solid rgba(255,255,255,.05);vertical-align:middle}
.code-table tr:hover td{background:rgba(255,255,255,.025)}
.code-str{font-family:ui-monospace,Consolas,monospace;font-weight:700;color:#bbf7d0;letter-spacing:.3px;white-space:nowrap}
@media (max-width:760px){.code-table th:nth-child(4),.code-table td:nth-child(4){display:none}}
@media (max-width:640px){
 .topbar{padding:11px 14px}.wrap{padding:16px 14px 50px}
 .stats{grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}
 .grid{grid-template-columns:1fr}
 .tab{padding:0 11px;font-size:12.5px}
 .tool-right{width:100%;margin-left:0;justify-content:space-between}
 .m-title{font-size:17px}
}
</style></head><body>

<header class="topbar">
  <div class="brand">
    <div class="logo"><svg viewBox="0 0 24 24" width="21" height="21" fill="currentColor"><path d="M12 2.2c-.5 2.9-5.6 6.2-5.6 11.3a5.6 5.6 0 0 0 11.2 0c0-5.1-5.1-8.4-5.6-11.3z"/><path d="M9.3 14.5c0 1.6 1.2 2.7 2.7 2.9" fill="none" stroke="#fff" stroke-opacity=".55" stroke-width="1.4" stroke-linecap="round"/></svg></div>
    <div><div class="brand-name">DropSentry</div><div class="brand-sub">Twitch 掉宝控制台</div></div>
  </div>
  <div class="top-actions">
    <span class="pill" id="pillBridge"><span class="dot"></span>TLS 桥接</span>
    <span class="pill" id="pillStatus"><span class="dot"></span><span id="pillStatusTxt">检测中</span></span>
    <label class="switch" title="开启后日志输出连接细节"><input type="checkbox" id="chkDebug"><span class="track"></span><span>debug</span></label>
    <button class="btn primary" id="btnStart"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>启动挂机</button>
    <button class="btn" id="btnRestart"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/></svg>重启</button>
    <button class="btn danger" id="btnStop"><svg viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="1.5"/></svg>停止</button>
  </div>
</header>

<main class="wrap">
  <section class="stats" id="stats"></section>

  <nav class="tabs">
    <button class="tab active" data-tab="drops"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 12 20 22 4 22 4 12"/><rect x="2" y="7" width="20" height="5"/><line x1="12" y1="22" x2="12" y2="7"/><path d="M12 7H7.5a2.5 2.5 0 0 1 0-5C11 2 12 7 12 7z"/><path d="M12 7h4.5a2.5 2.5 0 0 0 0-5C13 2 12 7 12 7z"/></svg>掉宝活动<span class="cnt" id="tabDropCnt">–</span></button>
    <button class="tab" data-tab="rewards"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="8" width="18" height="4" rx="1"/><path d="M12 8v13"/><path d="M19 12v7a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2v-7"/><path d="M7.5 8a2.5 2.5 0 0 1 0-5C11 3 12 8 12 8s1-5 4.5-5a2.5 2.5 0 0 1 0 5"/></svg>兑换码<span class="cnt" id="tabRewardCnt">–</span></button>
    <button class="tab" data-tab="watch"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15.5 14"/></svg>观看进度<span class="cnt" id="tabWatchCnt">–</span></button>
    <button class="tab" data-tab="games"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="6" y1="12" x2="10" y2="12"/><line x1="8" y1="10" x2="8" y2="14"/><circle cx="15" cy="13" r="1"/><circle cx="18" cy="11" r="1"/><path d="M17.3 5H6.7a4 4 0 0 0-4 3.6L2 14a4 4 0 0 0 4 4h.5l1.5-2h8l1.5 2h.5a4 4 0 0 0 4-4l-.7-5.4A4 4 0 0 0 17.3 5z"/></svg>挂机设置</button>
    <button class="tab" data-tab="logs"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>日志与设置</button>
  </nav>

  <section class="panel" id="panel-drops">
    <div class="subtabs" id="kindTabs">
      <button class="subtab active" data-k="all">全部活动<span class="n" id="kAll">0</span></button>
      <button class="subtab" data-k="drop">时长掉宝<span class="n" id="kDrop">0</span></button>
      <button class="subtab reward" data-k="reward">奖励活动<span class="n" id="kReward">0</span></button>
    </div>
    <div class="toolbar">
      <div class="search"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><line x1="21" y1="21" x2="16.6" y2="16.6"/></svg><input type="text" id="campSearch" placeholder="搜索游戏或活动名…"></div>
      <div class="chips" id="campChips">
        <button class="chip active" data-f="all">全部<span class="n" id="nAll">0</span></button>
        <button class="chip" data-f="active">进行中<span class="n" id="nActive">0</span></button>
        <button class="chip" data-f="soon">24h 内结束<span class="n" id="nSoon">0</span></button>
        <button class="chip" data-f="ended">已结束<span class="n" id="nEnded">0</span></button>
      </div>
      <div class="tool-right"><span class="meta" id="campMeta"></span><button class="btn sm" id="btnRefreshCamp">刷新</button></div>
    </div>
    <div id="campWrap"></div>
  </section>

  <section class="panel hidden" id="panel-games">
    <div class="cols">
      <div class="card">
        <div class="card-head"><div><div class="card-title">挂机游戏优先级</div><div class="card-sub">越靠上越优先，命中后自动挂该分类直播</div></div><span class="count-badge" id="gameCount">0 个</span></div>
        <ul class="game-list" id="games"></ul>
        <div class="add-row"><input type="text" id="newGame" placeholder="输入游戏名回车添加，支持多行粘贴"><button class="btn" id="btnAdd">添加</button></div>
        <div class="card-foot"><span class="hint">DropSentry 只在启动时读取 games.txt</span><div class="row"><button class="btn" id="btnGamesOnly">仅保存</button><button class="btn primary" id="btnGamesRestart">保存并重启挂机</button></div></div>
      </div>
      <div class="card">
        <div class="card-head"><div><div class="card-title">代理列表</div><div class="card-sub">每行一个，按顺序轮换</div></div><span class="count-badge" id="proxyCount">0 条</span></div>
        <textarea id="proxies" class="code-area" spellcheck="false"></textarea>
        <div class="card-foot"><span class="hint">当前 GQL 走本地 TLS 桥接器</span><div class="row"><button class="btn" id="btnProxiesOnly">仅保存</button><button class="btn primary" id="btnProxiesRestart">保存并重启挂机</button></div></div>
      </div>
    </div>
  </section>

  <section class="panel hidden" id="panel-logs">
    <div class="card">
      <div class="card-head"><div><div class="card-title">其他设置</div><div class="card-sub">写入 data/config.json</div></div></div>
      <div class="form-row"><label class="fl">Discord Webhook</label><input type="text" id="webhook" placeholder="留空关闭通知"></div>
      <div class="form-row"><label class="switch"><input type="checkbox" id="autostart"><span class="track"></span><span>开机自启</span></label><button class="btn primary" id="btnCfg">保存设置</button></div>
    </div>
    <div class="card">
      <div class="card-head"><div><div class="card-title">运行日志</div><div class="card-sub">app.log 最新内容</div></div>
      <div class="row">
        <label class="switch"><input type="checkbox" id="chkDebugLines"><span class="track"></span><span>显示 DEBUG</span></label>
        <button class="btn sm" id="btnLog">刷新</button>
      </div></div>
      <pre class="terminal" id="log"></pre>
    </div>
  </section>

  <section class="panel hidden" id="panel-rewards">
    <div class="rw-grid" id="rwSummary"></div>
    <div class="cols" style="margin-top:14px">
      <div class="card">
        <div class="card-head"><div><div class="card-title">刷取活动</div><div class="card-sub">Minecraft 奖励活动与已获兑换码数量</div></div><span class="count-badge" id="rwCampCount">0 个</span></div>
        <div id="rwCamps"></div>
      </div>
      <div class="card">
        <div class="card-head"><div><div class="card-title">刷取动态</div><div class="card-sub">最近选台 / 达标 / 领取记录</div></div><button class="btn sm" id="btnRewards">刷新</button></div>
        <div class="ev-list" id="rwEvents"></div>
      </div>
    </div>
    <div class="card" style="margin-top:14px">
      <div class="card-head"><div><div class="card-title">已获取兑换码</div><div class="card-sub">来自 rewards_codes.jsonl · 每个码与对应账号绑定</div></div>
      <div class="row"><span class="count-badge" id="rwCodesCount">0 条</span><button class="btn sm" id="btnCopyAllCodes">复制全部兑换码</button></div></div>
      <div class="code-wrap" id="rwCodes"></div>
    </div>
  </section>

  <section class="panel hidden" id="panel-watch">
    <div class="wp-head">
      <div class="wp-chip"><span class="k">当前观看频道</span><span class="v" id="wpNow">—</span></div>
      <div class="wp-chip"><span class="k">观看账号（HLS 模拟）</span><span class="v" id="wpAccts">—</span></div>
      <div class="wp-chip"><span class="k">需继续推进</span><span class="v" id="wpNeed">—</span></div>
      <div class="wp-chip"><span class="k">待领取</span><span class="v" id="wpReady">—</span></div>
      <div class="wp-chip"><span class="k">状态更新</span><span class="v" id="wpUpd">—</span></div>
    </div>
    <div class="card" style="margin-top:14px">
      <div class="card-head">
        <div><div class="card-title">Minecraft 指定主播开播状态</div><div class="card-sub">自动探测六个主播奖励活动的指定主播频道（约 60 秒刷新）· 点击频道地址打开直播间</div></div>
        <span class="count-badge" id="stCount">探测中…</span>
      </div>
      <div class="st-grid" id="stGrid"></div>
    </div>
    <div class="card" style="margin-top:14px">
      <div class="card-head">
        <div><div class="card-title">奖励活动观看进度</div><div class="card-sub">主账号观看分钟数 · 达标（15 分钟）后自动为前 64 个账号领取并写入兑换码</div></div>
        <span class="count-badge" id="wpCount">0 个</span>
      </div>
      <div id="wpList"></div>
    </div>
  </section>
</main>

<div class="modal" id="modal"><div class="modal-card"><button class="modal-x" id="modalClose" aria-label="关闭">×</button><div id="modalContent"></div></div></div>
<div class="toast" id="toast"></div>

<script>
const $ = id => document.getElementById(id);
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const hiBox = u => (u || '').replace('-120x160.jpg', '-285x380.jpg');

let S = null;
let editorReady = false;
let rewardsData = null;
let campData = null;
const MC_STREAMERS = [
  {campaign: 'Ice Dancer', login: 'withmayx'},
  {campaign: 'Defrosting', login: 'bekyamon'},
  {campaign: 'Fox Dive', login: 'paracetamor'},
  {campaign: 'A Lot’l Warmer', login: 'vegetta777'},
  {campaign: 'Brain Freeze', login: 'philza'},
  {campaign: 'Sweater Weather', login: 'willyrex'},
];
let rewardData = [];
let kindFilter = 'all';
let campLoading = true;
let campErr = '';
let campFetchedAt = 0;
let filter = 'all';
let search = '';
let modalId = null;
let modalCamp = null;
let detailCache = {};
let logLines = [];
let busy = false;
let hashTabDone = false;
let hashCampDone = false;

const ICON = {
  shield: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/></svg>',
  users: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>',
  alert: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>',
  game: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="6" y1="12" x2="10" y2="12"/><line x1="8" y1="10" x2="8" y2="14"/><circle cx="15" cy="13" r="1"/><circle cx="18" cy="11" r="1"/><path d="M17.3 5H6.7a4 4 0 0 0-4 3.6L2 14a4 4 0 0 0 4 4h.5l1.5-2h8l1.5 2h.5a4 4 0 0 0 4-4l-.7-5.4A4 4 0 0 0 17.3 5z"/></svg>',
  globe: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>',
  box: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/></svg>',
  gift: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 12 20 22 4 22 4 12"/><rect x="2" y="7" width="20" height="5"/><line x1="12" y1="22" x2="12" y2="7"/><path d="M12 7H7.5a2.5 2.5 0 0 1 0-5C11 2 12 7 12 7z"/><path d="M12 7h4.5a2.5 2.5 0 0 0 0-5C13 2 12 7 12 7z"/></svg>',
  search: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><line x1="21" y1="21" x2="16.6" y2="16.6"/></svg>'
};

function toast(msg, err){
  const t = $('toast');
  t.textContent = msg;
  t.className = 'toast show' + (err ? ' err' : '');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { t.className = 'toast'; }, 3200);
}

async function api(path, body){
  const r = await fetch(path, body ? {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)} : {});
  const d = await r.json();
  if (!r.ok || d.ok === false) throw new Error(d.msg || d.error || '请求失败');
  return d;
}

function campaignState(c){
  const now = Date.now();
  const end = c.endAt ? Date.parse(c.endAt) : 0;
  const start = c.startAt ? Date.parse(c.startAt) : 0;
  if (c.status === 'ACTIVE' && (!end || end > now) && (!start || start <= now)) {
    const left = end - now;
    const soon = end && left < 24 * 3600 * 1000;
    return {key: soon ? 'soon' : 'active', label: soon ? '即将结束' : '进行中', left: left, end: end};
  }
  if (start && start > now && c.status === 'ACTIVE') {
    return {key: 'active', label: '即将开始', left: 0, end: end, upcoming: true};
  }
  if (!end) {
    return {key: 'active', label: '进行中', left: 0, end: 0};
  }
  return {key: 'ended', label: '已结束', left: 0, end: end};
}

function fmtLeft(ms){
  const d = Math.floor(ms / 86400000), h = Math.floor((ms % 86400000) / 3600000), m = Math.floor((ms % 3600000) / 60000);
  if (d > 0) return d + ' 天 ' + h + ' 小时';
  if (h > 0) return h + ' 小时 ' + m + ' 分';
  return Math.max(1, m) + ' 分钟';
}

function fmtDate(s){
  if (!s) return '';
  const d = new Date(s);
  if (isNaN(d.getTime())) return s;
  return d.toLocaleString('zh-CN', {month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hour12:false});
}

function fmtMinutes(m){
  m = Number(m) || 0;
  if (!m) return '—';
  const h = Math.floor(m / 60), r = m % 60;
  if (h && r) return h + ' 小时 ' + r + ' 分';
  if (h) return h + ' 小时';
  return m + ' 分钟';
}

/* ---------------- state / stats ---------------- */
function renderStats(){
  const s = S.status;
  const bridge = s.bridge_ok;
  const pb = $('pillBridge');
  pb.className = 'pill bridge ' + (bridge ? 'ok' : 'bad');
  pb.innerHTML = '<span class="dot" style="background:' + (bridge ? 'var(--acc2)' : 'var(--bad)') + '"></span>' + (bridge ? 'TLS 桥接正常' : 'TLS 桥接离线');

  const ps = $('pillStatus');
  ps.className = 'pill ' + (s.running ? 'on' : 'off');
  $('pillStatusTxt').textContent = s.running ? '挂机运行中' : '挂机已停止';

  const items = [
    ['挂机状态', '<span class="sdot ' + (s.running ? 'on' : 'off') + '"></span>' + (s.running ? '运行中' : '已停止') + (s.pid ? '<span class="pid">#' + s.pid + '</span>' : ''), 'small', ''],
    ['活跃账号', (s.active_accounts || 0).toLocaleString(), '', ICON.users],
    ['已签 integrity', (s.integrity_signed || 0).toLocaleString(), '', ICON.shield],
    ['失败标记', (s.failed_marked || 0).toLocaleString(), '', ICON.alert],
    ['已刷兑换码', (s.codes_count || 0).toLocaleString(), '', ICON.gift],
    ['游戏数', (S.games || []).length, '', ICON.game],
    ['代理数', (S.proxies || []).length, '', ICON.globe]
  ];
  $('stats').innerHTML = items.map(([k, v, cls, ic]) =>
    '<div class="stat"><div class="glow"></div><div class="lbl">' + (ic || '') + '<span>' + k + '</span></div><div class="val ' + cls + '">' + v + '</div></div>'
  ).join('');

  $('btnStart').disabled = s.running || busy;
  $('btnStop').disabled = !s.running || busy;
  $('btnRestart').disabled = !s.running || busy;
}

async function loadState(){
  const st = await api('/api/state');
  S = st;
  renderStats();
  if (!editorReady) {
    $('chkDebug').checked = st.status.debug;
    renderGames();
    $('proxies').value = st.proxies.join('\n');
    $('proxyCount').textContent = st.proxies.length + ' 条';
    $('webhook').value = st.config.discord_webhook_url || '';
    $('autostart').checked = !!st.config.autostart;
    editorReady = true;
  }
}

/* ---------------- games / proxies ---------------- */
function renderGames(){
  const gs = S.games || [];
  $('gameCount').textContent = gs.length + ' 个';
  $('games').innerHTML = gs.map((g, i) =>
    '<li class="gitem" data-i="' + i + '">' +
      '<span class="grip">⋮⋮</span><span class="gidx">' + (i + 1) + '</span>' +
      '<input class="ginput" data-g="' + i + '" value="' + esc(g) + '">' +
      '<button class="gbtn" data-up="' + i + '" title="上移"' + (i === 0 ? ' disabled' : '') + '><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="18 15 12 9 6 15"/></svg></button>' +
      '<button class="gbtn" data-down="' + i + '" title="下移"' + (i === gs.length - 1 ? ' disabled' : '') + '><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg></button>' +
      '<button class="gbtn del" data-del="' + i + '" title="删除"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>' +
    '</li>'
  ).join('') || '<li style="padding:18px;text-align:center;color:var(--mute);font-size:12.5px;border:1px dashed var(--line);border-radius:12px">（空，添加游戏后才会挂掉宝）</li>';
}

function collectGames(){
  return [...document.querySelectorAll('input[data-g]')].map(e => e.value.trim()).filter(Boolean);
}

$('games').addEventListener('click', e => {
  const t = e.target.closest('button');
  if (!t) return;
  const g = collectGames();
  if (t.dataset.up !== undefined) {
    const i = +t.dataset.up;
    [g[i - 1], g[i]] = [g[i], g[i - 1]];
    S.games = g; renderGames();
  } else if (t.dataset.down !== undefined) {
    const i = +t.dataset.down;
    [g[i + 1], g[i]] = [g[i], g[i + 1]];
    S.games = g; renderGames();
  } else if (t.dataset.del !== undefined) {
    S.games = g.filter((_, j) => j !== +t.dataset.del);
    renderGames();
  }
});

function addGame(){
  const v = $('newGame').value.trim();
  if (!v) return;
  S.games = [...collectGames(), ...v.split(/\r?\n/).map(x => x.trim()).filter(Boolean)];
  $('newGame').value = '';
  renderGames();
}

/* 点活动卡片上的游戏标签 -> 设为第一优先级（写入 games.txt 并重启挂机生效） */
let topBusy = false;
function topGameClass(game){
  const first = ((S.games || [])[0] || '').trim().toLowerCase();
  return first && first === (game || '').trim().toLowerCase() ? ' top' : '';
}
function gameTagHtml(game){
  const g = (game || '').trim();
  if (!g) return '';
  const top = topGameClass(g);
  return '<span class="gtag' + top + '" data-top-game="' + esc(g) + '" title="' + (top ? '已是第一优先级' : '点击设为第一优先级') + '">' + esc(g) + '</span>';
}
async function setTopGame(game){
  if (!game || topBusy) return;
  topBusy = true;
  try {
    const d = await api('/api/game_top', {game});
    toast(d.msg, !d.ok);
    if (d.games) S.games = d.games;
    const ae = document.activeElement;
    if (!(ae && ae.closest && ae.closest('#panel-games'))) renderGames();
    await loadState();
    renderCampaigns();
  } catch (e) {
    toast(e.message, true);
  } finally {
    topBusy = false;
  }
}

async function saveGames(restart){
  try {
    const games = collectGames();
    const d = await api('/api/games', {games, restart});
    toast(d.msg);
    await loadState();
    if (restart && !d.ok) toast(d.msg, true);
  } catch (e) { toast(e.message, true); }
}

async function saveProxies(restart){
  try {
    const proxies = $('proxies').value.split(/\r?\n/).map(x => x.trim()).filter(Boolean);
    const d = await api('/api/proxies', {proxies, restart});
    $('proxies').value = proxies.join('\n');
    $('proxyCount').textContent = proxies.length + ' 条';
    toast(d.msg);
    await loadState();
  } catch (e) { toast(e.message, true); }
}

/* ---------------- campaigns ---------------- */
function allCampaigns(){
  return [...(rewardData || []), ...(campData || [])];
}
function hasCampData(){ return campData !== null || (rewardData && rewardData.length > 0); }

function setSkeleton(n){
  $('campWrap').innerHTML = '<div class="grid">' + Array.from({length: n || 12}, () => '<div class="skel"></div>').join('') + '</div>';
}

function renderChips(){
  const list = allCampaigns();
  const counts = {all: list.length, active: 0, soon: 0, ended: 0};
  for (const c of list) {
    const k = campaignState(c).key;
    if (k === 'active' || k === 'soon') counts.active++;
    if (k === 'soon') counts.soon++;
    if (k === 'ended') counts.ended++;
  }
  $('nAll').textContent = counts.all;
  $('nActive').textContent = counts.active;
  $('nSoon').textContent = counts.soon;
  $('nEnded').textContent = counts.ended;
  $('kAll').textContent = list.length;
  $('kDrop').textContent = (campData || []).length;
  $('kReward').textContent = (rewardData || []).length;
  $('tabDropCnt').textContent = hasCampData() ? list.length : '–';
}

function updateCampMeta(){
  const bits = [];
  if (campFetchedAt) {
    const d = new Date(campFetchedAt * 1000);
    bits.push('更新于 ' + d.toLocaleTimeString('zh-CN', {hour12:false}));
  }
  if (hasCampData()) bits.push((campData || []).length + ' 时长 · ' + (rewardData || []).length + ' 奖励');
  $('campMeta').textContent = bits.join(' · ');
}

function matchCampaign(c, q){
  const st = campaignState(c).key;
  if (filter === 'active' && !(st === 'active' || st === 'soon')) return false;
  if (filter === 'soon' && st !== 'soon') return false;
  if (filter === 'ended' && st !== 'ended') return false;
  if (q && !((c.name || '') + ' ' + (c.game || '') + ' ' + (c.owner || '')).toLowerCase().includes(q)) return false;
  return true;
}

function visibleOf(list){
  const q = search.trim().toLowerCase();
  return (list || []).filter(c => matchCampaign(c, q));
}

function rewardReqText(u){
  if (!u) return '';
  const parts = [];
  if (u.minutes) parts.push('观看 ' + fmtMinutes(u.minutes));
  if (u.subs) parts.push('订阅 ' + u.subs + ' 次');
  return parts.join(' + ') || '达标解锁';
}

function campaignCard(c, idx){
  const st = campaignState(c);
  const isReward = c.kind === 'reward';
  const arts = isReward ? (hiBox(c.boxArt) || c.imageURL || '') : hiBox(c.boxArt);
  const initial = (c.game || c.name || '?').trim().charAt(0).toUpperCase();
  let timeTxt = '';
  if (st.key === 'ended') timeTxt = '已结束' + (c.endAt ? ' · ' + fmtDate(c.endAt) : '');
  else if (st.upcoming) timeTxt = fmtDate(c.startAt) + ' 开始';
  else if (st.left > 0) timeTxt = '剩余 ' + fmtLeft(st.left);
  else timeTxt = '进行中';
  const req = isReward ? rewardReqText(c.unlock) : '';
  return '<article class="camp' + (isReward ? ' reward' : '') + (st.key === 'ended' ? ' ended' : '') + '" data-id="' + esc(c.id) + '" style="animation-delay:' + Math.min(idx, 12) * 18 + 'ms">' +
    '<div class="camp-art">' +
      (arts ? '<img src="' + esc(arts) + '" alt="" loading="lazy" onerror="this.style.display=\'none\';this.nextElementSibling.style.display=\'flex\'">' : '') +
      '<div class="ph" style="display:' + (arts ? 'none' : 'flex') + '">' + esc(initial) + '</div>' +
    '</div>' +
    '<div class="camp-body">' +
      '<div class="camp-game">' + (c.game ? gameTagHtml(c.game) : esc(isReward ? '奖励合集' : '未知游戏')) + (isReward ? '<span class="ktag">奖励</span>' : '') + '</div>' +
      '<h3 class="camp-title">' + esc(c.name || '(未命名活动)') + '</h3>' +
      (req ? '<div class="camp-req">' + esc(req) + '</div>' : '') +
      '<div class="camp-foot"><span class="badge b-' + st.key + '">' + st.label + '</span><span class="camp-time">' + esc(timeTxt) + '</span></div>' +
    '</div></article>';
}

function sectionHtml(title, sub, list, isReward){
  if (!list.length) return '';
  return '<section class="sec">' +
    '<div class="sec-head' + (isReward ? ' reward' : '') + '"><span class="dot-mark"></span>' + title +
      '<span class="n">' + list.length + ' 个</span><span class="sub">' + sub + '</span></div>' +
    '<div class="grid">' + list.map((c, i) => campaignCard(c, i)).join('') + '</div></section>';
}

function renderCampaigns(){
  const wrap = $('campWrap');
  renderChips();
  updateCampMeta();
  if (campErr && !hasCampData()) {
    wrap.innerHTML = '<div class="empty">' + ICON.box + '<b>暂时拿不到掉宝活动</b><span>' + esc(campErr) + '</span><button class="btn" id="btnRetryCamp">重新拉取</button></div>';
    const b = $('btnRetryCamp');
    if (b) b.onclick = () => loadCampaigns(true);
    return;
  }
  if (!hasCampData()) {
    setSkeleton(12);
    return;
  }
  const drops = (kindFilter === 'reward') ? [] : visibleOf(campData || []);
  const rewards = (kindFilter === 'drop') ? [] : visibleOf(rewardData || []);
  let html = '';
  if (rewards.length) html += sectionHtml('奖励活动', '订阅 / 合集 / 限时奖励', rewards, true);
  if (drops.length) html += sectionHtml('时长掉宝', '按观看时长解锁', drops, false);
  if (!html) {
    const total = allCampaigns().length;
    wrap.innerHTML = '<div class="empty">' + ICON.search + '<b>' + (total ? '没有匹配的活动' : '当前没有掉宝活动') + '</b><span>' + (total ? '换个关键词、分类或筛选条件试试' : 'Twitch 暂时没有返回活动列表，稍后会自动刷新') + '</span></div>';
    return;
  }
  wrap.innerHTML = html;
}

async function loadCampaigns(force){
  try {
    const r = await fetch('/api/campaigns' + (force ? '?force=1' : ''));
    const d = await r.json();
    if (d.ok === false) {
      if (!hasCampData()) { campErr = d.msg || '拉取活动失败'; }
      campLoading = false;
      renderCampaigns();
      setTimeout(() => loadCampaigns(false), 5000);
      return;
    }
    campLoading = !!d.loading;
    const hasAny = (d.campaigns && d.campaigns.length) || (d.rewards && d.rewards.length);
    if (hasAny) {
      const changed = campData === null || d.fetched_at !== campFetchedAt;
      campData = d.campaigns || [];
      rewardData = d.rewards || [];
      campFetchedAt = d.fetched_at || 0;
      campErr = d.warn || '';
      if (changed) renderCampaigns();
      if (!hashCampDone) {
        hashCampDone = true;
        if (location.hash.indexOf('#camp=') === 0) {
          const cid = decodeURIComponent(location.hash.slice(6));
          setTimeout(() => openCampaign(cid, true), 120);
        }
      }
    } else if (d.loading) {
      if (!hasCampData()) renderCampaigns();
      setTimeout(() => loadCampaigns(false), 1200);
    } else {
      if (!hasCampData()) { campErr = d.warn || '活动列表为空'; renderCampaigns(); }
    }
  } catch (e) {
    if (!hasCampData()) { campErr = e.message; renderCampaigns(); }
    setTimeout(() => loadCampaigns(false), 5000);
  }
}

$('campWrap').addEventListener('click', e => {
  const tag = e.target.closest('[data-top-game]');
  if (tag) { e.stopPropagation(); setTopGame(tag.dataset.topGame); return; }
  const card = e.target.closest('.camp');
  if (card) openCampaign(card.dataset.id);
});
$('kindTabs').addEventListener('click', e => {
  const b = e.target.closest('.subtab');
  if (!b) return;
  kindFilter = b.dataset.k;
  [...$('kindTabs').children].forEach(x => x.classList.toggle('active', x === b));
  renderCampaigns();
});
$('campChips').addEventListener('click', e => {
  const ch = e.target.closest('.chip');
  if (!ch) return;
  filter = ch.dataset.f;
  [...$('campChips').children].forEach(x => x.classList.toggle('active', x === ch));
  renderCampaigns();
});
$('campSearch').addEventListener('input', e => { search = e.target.value; renderCampaigns(); });
$('btnRefreshCamp').onclick = () => { if (!hasCampData()) { setSkeleton(12); } loadCampaigns(true); toast('正在刷新活动列表…'); };

/* ---------------- modal ---------------- */
function benefitHtml(dr){
  const bs = dr.benefits || [];
  let thumbs = '';
  if (bs.length) {
    thumbs = bs.slice(0, 3).map(b => b.image
      ? '<img class="drop-thumb" src="' + esc(b.image) + '" alt="" loading="lazy" onerror="this.style.display=\'none\'">'
      : '').join('');
  }
  if (!thumbs) thumbs = '<div class="drop-thumb ph">' + ICON.gift + '</div>';
  const names = bs.map(b => b.name).filter(Boolean).join(' · ');
  return '<div class="drop-thumbs">' + thumbs + '</div>' +
    '<div class="drop-main"><div class="drop-name">' + esc(dr.name || '奖励') + '</div>' +
    '<div class="drop-ben">' + esc(names || '游戏内奖励') + (dr.subs ? ' · 需订阅 ' + dr.subs : '') + '</div></div>' +
    '<div class="drop-min">' + (dr.minutes ? '观看 ' + fmtMinutes(dr.minutes) : '—') + '</div>';
}

function openModalShell(c, loading){
  const st = campaignState(c);
  const art = hiBox(c.boxArt);
  const bg = (c.imageURL || art || '');
  const body = loading
    ? '<div class="m-loading"><div class="skel"></div><div class="skel"></div><div class="skel"></div></div>'
    : '<div class="m-body"><div class="m-sec">活动奖励 <span class="n"></span></div><div id="mDrops"></div></div>';
  $('modalContent').innerHTML =
    '<div class="m-hero">' +
      (bg ? '<img class="bg" src="' + esc(bg) + '" alt="">' : '') +
      '<div class="shade"></div>' +
      '<div class="m-hero-in">' +
        (art ? '<img class="m-art" src="' + esc(art) + '" alt="" onerror="this.style.visibility=\'hidden\'">' : '') +
        '<div style="min-width:0">' +
          '<div class="m-game">' + (gameTagHtml(c.game) || esc(c.game || '')) + '</div>' +
          '<div class="m-title">' + esc(c.name || '') + '</div>' +
          '<div class="m-meta"><span class="badge b-' + st.key + '">' + st.label + '</span>' +
            '<span>' + esc(fmtDate(c.startAt)) + ' → ' + esc(fmtDate(c.endAt)) + '</span>' +
            (c.owner ? '<span>· ' + esc(c.owner) + '</span>' : '') +
          '</div>' +
        '</div>' +
      '</div>' +
    '</div>' + body;
}

function renderModalDetail(c, d){
  const art = hiBox(c.boxArt);
  const bg = d.imageURL || art || '';
  const st = campaignState({...c, status: d.status || c.status, endAt: d.endAt || c.endAt, startAt: d.startAt || c.startAt});
  let timeTxt = st.key === 'ended' ? '已结束' : (st.upcoming ? fmtDate(d.startAt) + ' 开始' : '剩余 ' + fmtLeft(st.left));
  const drops = d.drops || [];
  let sec = '';
  if (drops.length) {
    sec = drops.map(dr => '<div class="drop">' + benefitHtml(dr) + '</div>').join('');
  } else {
    sec = '<div class="empty" style="padding:26px"><b style="font-size:13.5px">该活动没有按时长掉落的奖励</b><span>可能是订阅奖励或特殊活动掉落</span></div>';
  }
  const desc = d.description ? '<div class="m-desc">' + esc(d.description) + '</div>' : '';
  $('modalContent').innerHTML =
    '<div class="m-hero">' +
      (bg ? '<img class="bg" src="' + esc(bg) + '" alt="">' : '') +
      '<div class="shade"></div>' +
      '<div class="m-hero-in">' +
        (art ? '<img class="m-art" src="' + esc(art) + '" alt="" onerror="this.style.visibility=\'hidden\'">' : '') +
        '<div style="min-width:0">' +
          '<div class="m-game">' + (gameTagHtml(d.game || c.game) || esc(d.game || c.game || '')) + '</div>' +
          '<div class="m-title">' + esc(d.name || c.name || '') + '</div>' +
          '<div class="m-meta"><span class="badge b-' + st.key + '">' + st.label + '</span>' +
            '<span>' + esc(fmtDate(d.startAt || c.startAt)) + ' → ' + esc(fmtDate(d.endAt || c.endAt)) + '</span>' +
            '<span>· ' + esc(timeTxt) + '</span>' +
          '</div>' +
        '</div>' +
      '</div>' +
    '</div>' +
    '<div class="m-body">' + desc +
      '<div class="m-sec">活动奖励 <span class="n">' + (drops.length ? drops.length + ' 个 · 按观看时长解锁' : '') + '</span></div>' +
      sec +
      '<div class="m-foot"><span class="m-note">数据来自当前 1-B 账号的 Twitch 掉宝面板</span>' +
        (d.detailsURL ? '<a class="btn sm" href="' + esc(d.detailsURL) + '" target="_blank" rel="noopener">活动说明 ↗</a>' : '') +
      '</div>' +
    '</div>';
}

function renderRewardDetail(c){
  const st = campaignState(c);
  const art = hiBox(c.boxArt) || c.imageURL || '';
  const bg = c.imageURL || art || '';
  const timeTxt = st.key === 'ended' ? '已结束' : (st.upcoming ? fmtDate(c.startAt) + ' 开始' : '剩余 ' + fmtLeft(st.left));
  const rows = [];
  for (const grp of (c.groups || [])) {
    const req = rewardReqText(grp);
    for (const rw of (grp.rewards || [])) {
      const thumb = rw.image
        ? '<img class="drop-thumb" src="' + esc(rw.image) + '" alt="" loading="lazy" onerror="this.style.display=\'none\'">'
        : '<div class="drop-thumb ph">' + ICON.gift + '</div>';
      rows.push('<div class="drop"><div class="drop-thumbs">' + thumb + '</div>' +
        '<div class="drop-main"><div class="drop-name">' + esc(rw.name || c.name || '奖励') + '</div>' +
        '<div class="drop-ben">' + esc(c.name || '') + (c.isSitewide ? ' · 全站活动' : '') + '</div></div>' +
        '<div class="drop-min">' + esc(req) + '</div></div>');
    }
  }
  const totalRw = (c.groups || []).reduce((n, g) => n + ((g.rewards || []).length), 0);
  const desc = c.summary ? '<div class="m-desc">' + esc(c.summary) + '</div>' : '';
  const instr = c.instructions ? '<div class="m-desc" style="color:var(--dim);font-size:12.5px">' + esc(c.instructions) + '</div>' : '';
  const links = [];
  if (c.externalURL) links.push('<a class="btn sm" href="' + esc(c.externalURL) + '" target="_blank" rel="noopener">活动/兑换页面 ↗</a>');
  if (c.detailsURL && c.detailsURL !== c.externalURL) links.push('<a class="btn sm" href="' + esc(c.detailsURL) + '" target="_blank" rel="noopener">在 Twitch 查看 ↗</a>');
  $('modalContent').innerHTML =
    '<div class="m-hero">' +
      (bg ? '<img class="bg" src="' + esc(bg) + '" alt="">' : '') +
      '<div class="shade"></div>' +
      '<div class="m-hero-in">' +
        (art ? '<img class="m-art" src="' + esc(art) + '" alt="" onerror="this.style.visibility=\'hidden\'">' : '') +
        '<div style="min-width:0">' +
          '<div class="m-game">' + (gameTagHtml(c.game) || esc('奖励活动')) + ' <span class="ktag" style="margin-left:4px">奖励活动</span></div>' +
          '<div class="m-title">' + esc(c.name || '') + '</div>' +
          '<div class="m-meta"><span class="badge b-' + st.key + '">' + st.label + '</span>' +
            '<span>' + esc(fmtDate(c.startAt)) + ' → ' + esc(fmtDate(c.endAt)) + '</span>' +
            '<span>· ' + esc(timeTxt) + '</span>' +
          '</div>' +
        '</div>' +
      '</div>' +
    '</div>' +
    '<div class="m-body">' + desc + instr +
      '<div class="m-sec">解锁奖励 <span class="n">' + (totalRw ? totalRw + ' 个 · 订阅 / 观看达标解锁' : '') + '</span></div>' +
      (rows.join('') || '<div class="empty" style="padding:26px"><b style="font-size:13.5px">该活动暂无奖励明细</b><span>请前往 Twitch 活动页查看</span></div>') +
      '<div class="m-foot"><span class="m-note">来自 Twitch 掉宝与奖励页（rewardCampaignsAvailableToUser）</span><div class="row">' + links.join('') + '</div></div>' +
    '</div>';
}

async function openCampaign(id, fromHash){
  const c = (campData || []).find(x => x.id === id) || (rewardData || []).find(x => x.id === id);
  if (!c) return;
  modalId = id; modalCamp = c;
  if (!fromHash) { try { history.replaceState(null, '', '#camp=' + encodeURIComponent(id)); } catch (e) {} }
  document.body.style.overflow = 'hidden';
  $('modal').classList.add('open');
  if (c.kind === 'reward') { renderRewardDetail(c); return; }
  if (detailCache[id]) { renderModalDetail(c, detailCache[id]); return; }
  openModalShell(c, true);
  try {
    const d = await api('/api/campaign/' + encodeURIComponent(id));
    if (modalId !== id) return;
    detailCache[id] = d;
    renderModalDetail(c, d);
  } catch (e) {
    if (modalId !== id) return;
    $('modalContent').innerHTML = '<div class="m-body"><div class="empty">' + ICON.box + '<b>详情加载失败</b><span>' + esc(e.message) + '</span><button class="btn" id="mRetry">重试</button></div></div>';
    const b = $('mRetry');
    if (b) b.onclick = () => { delete detailCache[id]; openCampaign(id); };
  }
}

function closeModal(){
  modalId = null; modalCamp = null;
  $('modal').classList.remove('open');
  document.body.style.overflow = '';
  try { history.replaceState(null, '', location.pathname + location.search); } catch (e) {}
}
$('modalClose').onclick = closeModal;
$('modal').addEventListener('click', e => { if (e.target === $('modal')) closeModal(); });
$('modalContent').addEventListener('click', e => {
  const tag = e.target.closest('[data-top-game]');
  if (tag) { e.stopPropagation(); setTopGame(tag.dataset.topGame); }
});
document.addEventListener('keydown', e => { if (e.key === 'Escape' && modalId) closeModal(); });

/* ---------------- log ---------------- */
function renderLog(){
  const showDebug = $('chkDebugLines').checked;
  const arr = logLines.filter(l => showDebug || !l.includes('DEBUG'));
  const shown = arr.slice(-120);
  $('log').innerHTML = shown.map(l => {
    let cls = 'l';
    if (l.includes(' ERROR ')) cls += ' err';
    else if (l.includes(' WARN ')) cls += ' warn';
    else if (l.includes('DEBUG')) cls += ' dbg';
    return '<span class="' + cls + '">' + esc(l) + '</span>';
  }).join('\n');
  const pre = $('log');
  pre.scrollTop = pre.scrollHeight;
}

async function refreshLog(){
  try {
    const lines = await api('/api/log?lines=160');
    logLines = Array.isArray(lines) ? lines : [String(lines)];
    renderLog();
  } catch (e) {}
}
$('btnLog').onclick = refreshLog;
$('chkDebugLines').onchange = renderLog;

/* ---------------- rewards / codes ---------------- */
function fallbackCopy(txt, done){
  try {
    const ta = document.createElement('textarea');
    ta.value = txt; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select(); document.execCommand('copy'); document.body.removeChild(ta); done();
  } catch (e) { toast('复制失败，请手动选择', true); }
}
function copyText(txt){
  txt = String(txt || '');
  const done = () => toast('已复制：' + txt);
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(txt).then(done).catch(() => fallbackCopy(txt, done));
  } else fallbackCopy(txt, done);
}
function fmtCodeDate(s){
  if (!s) return '—';
  try { return new Date(s).toLocaleString('zh-CN', {hour12:false}); } catch (e) { return s; }
}
async function refreshRewards(){
  try {
    const d = await api('/api/rewards');
    rewardsData = d;
    renderRewards();
  } catch (e) {
    if (!rewardsData) $('rwSummary').innerHTML = '<div class="card rw-card">加载失败：' + esc(e.message) + '</div>';
  }
}
function renderRewards(){
  const d = rewardsData; if (!d) return;
  const n = d.total || 0;
  $('tabRewardCnt').textContent = n;
  const cards = [
    ['已刷兑换码', n + ' 条'],
    ['覆盖账号', (d.accounts || 0) + ' 个'],
    ['奖励种类', Object.keys(d.by_reward || {}).length + ' 种'],
    ['活动种类', Object.keys(d.by_campaign || {}).length + ' 个'],
  ];
  $('rwSummary').innerHTML = cards.map(([k, v]) =>
    '<div class="card rw-card"><div style="font-size:12px;color:var(--mute);margin-bottom:6px">' + k + '</div><div style="font-size:24px;font-weight:800">' + esc(v) + '</div></div>'
  ).join('');
  const camps = d.campaign_list || [];
  $('rwCampCount').textContent = camps.length + ' 个';
  $('rwCamps').innerHTML = camps.length ? camps.map(c =>
    '<div class="rw-camp"><div style="min-width:0"><div class="nm">' + esc(c.name) + '</div>' +
    '<div class="sub">' + esc((c.rewards || []).join(' / ') || '奖励') + (c.minutes ? ' · 观看 ' + c.minutes + ' 分钟' : '') + '</div></div>' +
    '<div class="rw-count' + (c.codes ? '' : ' zero') + '">' + (c.codes ? '已刷到 ' + c.codes + ' 个码' : '待刷') + '</div></div>'
  ).join('') : '<div class="empty" style="padding:20px">暂无 Minecraft 活动数据（等待活动列表刷新）</div>';
  const evs = (d.events || []).slice().reverse();
  $('rwEvents').innerHTML = evs.length ? evs.map(e =>
    '<div class="ev"><b>' + esc(e.time || '') + '</b><span>' + esc(e.text || '') + '</span></div>'
  ).join('') : '<div class="empty" style="padding:20px">暂无刷取记录</div>';
  const codes = d.codes || [];
  $('rwCodesCount').textContent = n + ' 条';
  if (!codes.length) {
    $('rwCodes').innerHTML = '<div class="empty" style="padding:24px">还没有收集到兑换码</div>';
    return;
  }
  $('rwCodes').innerHTML = '<table class="code-table"><thead><tr><th>账号</th><th>奖励</th><th>兑换码</th><th>过期时间</th><th></th></tr></thead><tbody>' +
    codes.map(c =>
      '<tr><td>' + esc(c.account || '') + '</td><td>' + esc(c.reward || c.campaign || '') + '</td>' +
      '<td><span class="code-str">' + esc(c.code || '') + '</span></td><td>' + esc(fmtCodeDate(c.expires_at)) + '</td>' +
      '<td><button class="btn sm" data-copy="' + esc(c.code || '') + '">复制</button></td></tr>'
    ).join('') + '</tbody></table>';
}
$('rwCodes').addEventListener('click', e => {
  const b = e.target.closest('[data-copy]');
  if (b) copyText(b.dataset.copy);
});
$('btnCopyAllCodes').onclick = () => {
  const codes = ((rewardsData && rewardsData.codes) || []).map(c => c.code).filter(Boolean);
  if (!codes.length) { toast('还没有兑换码', true); return; }
  copyText(codes.join('\n'));
};
$('btnRewards').onclick = () => { refreshRewards(); toast('已刷新刷取/兑换码数据'); };

/* ---------------- 奖励活动观看进度 ---------------- */
let watchData = null;
async function refreshWatch(){
  try { watchData = await (await fetch('/api/watch')).json(); } catch (e) { watchData = null; }
  renderWatch();
}
function renderWatch(){
  const d = watchData || {};
  const st = d.status || {};
  const groups = st.groups || [];
  const map = new Map();
  for (const g of groups) {
    const key = g.id || g.name;
    let e = map.get(key);
    if (!e) { e = { id: key, name: g.name || '', game: g.game || '', need: 0, cur: 0, status: '', grants: 0, repeat: 1, done: false, summary: '', hasLive: false }; map.set(key, e); }
    e.need = Math.max(e.need, g.need || 0);
    e.cur = Math.max(e.cur, g.cur || 0);
    e.grants = Math.max(e.grants, g.grants || 0);
    e.repeat = Math.max(e.repeat, g.repeat || 1);
    if (g.summary) e.summary = g.summary;
    e.hasLive = e.hasLive || !!g.has_live;
    const s = String(g.status || '').toUpperCase();
    if (s) e.status = s;
    if (s === 'CLAIMED' || s === 'FULFILLED' || s === 'COMPLETED') e.done = true;
  }
  const list = [...map.values()].sort((a, b) => (b.game === 'Minecraft') - (a.game === 'Minecraft') || (a.game ? 0 : 1) - (b.game ? 0 : 1));
  $('wpNow').textContent = st.watching || (st.needing ? '等主播开播…' : '—');
  $('wpAccts').textContent = (st.accounts != null ? st.accounts : '—') + (d.running ? '' : '（未运行）');
  $('wpNeed').textContent = st.needing != null ? st.needing : '—';
  $('wpReady').textContent = st.ready != null ? st.ready : '—';
  $('wpUpd').textContent = d.mtime ? new Date(d.mtime * 1000).toLocaleTimeString() : '—';
  $('tabWatchCnt').textContent = st.needing != null ? String(st.needing) : '–';
  renderStreamers(st);
  $('wpCount').textContent = list.length + ' 个';
  const el = $('wpList');
  if (!list.length) {
    el.innerHTML = '<div class="wp-empty"><b>暂无观看进度数据</b>' +
      (d.running ? '等待矿机完成一轮奖励进度查询（约 15 秒）…' : '挂机未运行；启动后这里会显示每个奖励活动的观看分钟数') + '</div>';
    return;
  }
  el.innerHTML = list.map(e => {
    const need = e.need || 0, cur = e.cur || 0;
    const pct = need > 0 ? Math.min(100, Math.round(cur * 100 / need)) : 0;
    const done = e.done || (need > 0 && cur >= need);
    let pill = '观看中', cls = 'on';
    if (e.done) { pill = '已领取'; cls = 'done'; }
    else if (need > 0 && cur >= need) { pill = '待领取'; cls = 'ready'; }
    else if (e.hasLive === false) { pill = '等主播开播'; cls = 'off'; }
    const req = (e.summary || '').trim().replace(/^While supplies last!\s*/i, '');
    const sub = [e.game || '奖励活动', e.repeat > 1 ? ('可重复 ' + e.repeat + ' 次') : '', req].filter(Boolean).join(' · ');
    return '<div class="wp-row' + (e.done ? ' done' : '') + '">' +
      '<div class="wp-name" title="' + esc(req) + '"><b>' + esc(e.name) + '</b><span>' + esc(sub) + '</span></div>' +
      '<div class="wp-mid"><div class="wp-bar"><i style="width:' + pct + '%"></i></div>' +
      '<div class="wp-time"><span>' + esc(cur + ' / ' + need + ' 分钟') + '</span><span>' + (e.grants ? ('已领 ' + e.grants + ' 次') : '') + '</span></div></div>' +
      '<div><div class="wp-pill ' + cls + '">' + pill + '</div></div>' +
    '</div>';
  }).join('');
}

function renderStreamers(st){
  const grid = $('stGrid');
  if (!grid) return;
  const hasData = Array.isArray(st.streamers) && st.streamers.length > 0;
  const arr = hasData ? st.streamers : MC_STREAMERS.map(x => ({
    campaign: x.campaign, login: x.login, display_name: x.login,
    live: false, in_minecraft: false, viewers: 0, title: '', game: '',
    url: 'https://www.twitch.tv/' + x.login, ok: null,
  }));
  let liveCnt = 0, mcCnt = 0;
  grid.innerHTML = arr.map(x => {
    const live = !!x.live;
    const ok = x.ok !== false;
    if (live) liveCnt++;
    if (live && x.in_minecraft) mcCnt++;
    const login = x.login || '';
    const url = x.url || ('https://www.twitch.tv/' + login);
    let pill = '<span class="wp-pill off">未开播</span>';
    if (!ok) pill = '<span class="wp-pill off">探测失败</span>';
    else if (live) pill = '<span class="wp-pill on">直播中</span>';
    let meta = '暂未开播';
    if (!ok) meta = '暂时无法查询直播状态，稍后自动重试';
    else if (live) {
      const parts = [];
      if (x.game) parts.push(x.game + (x.in_minecraft ? '' : '（非 Minecraft 分类）'));
      if (x.viewers) parts.push(Number(x.viewers).toLocaleString() + ' 人观看');
      meta = parts.join(' · ') || '直播中';
    }
    const title = (live && ok && x.title) ? x.title : '';
    return '<div class="st-card' + (live && ok ? ' live' : '') + '">' +
      '<div class="st-top"><div class="st-camp" title="' + esc(x.campaign || '') + '">' + esc(x.campaign || '') + '</div>' + pill + '</div>' +
      '<div class="st-who"><b>' + esc(x.display_name || login) + '</b><span>@' + esc(login) + '</span></div>' +
      '<a class="st-url" href="' + esc(url) + '" target="_blank" rel="noopener">' + esc(url) + '</a>' +
      '<div class="st-meta" title="' + esc(meta + (title ? ' · ' + title : '')) + '">' + esc(meta) + (title ? ' · ' + esc(title) : '') + '</div>' +
    '</div>';
  }).join('');
  const cnt = $('stCount');
  if (cnt) {
    if (!hasData) {
      cnt.textContent = '等待探测…';
    } else {
      const t = st.streamers_updated_at ? (' · ' + String(st.streamers_updated_at).slice(11, 19) + ' 更新') : '';
      cnt.textContent = liveCnt + ' / ' + arr.length + ' 在播' + (mcCnt ? '（Minecraft ' + mcCnt + '）' : '') + t;
    }
  }
}

/* ---------------- tabs ---------------- */
function switchTab(name){
  document.querySelectorAll('.tab').forEach(x => x.classList.toggle('active', x.dataset.tab === name));
  ['drops', 'rewards', 'watch', 'games', 'logs'].forEach(n => $('panel-' + n).classList.toggle('hidden', n !== name));
  if (name === 'logs') refreshLog();
  if (name === 'rewards') refreshRewards();
  if (name === 'watch') refreshWatch();
}
document.querySelectorAll('.tab').forEach(tb => { tb.onclick = () => switchTab(tb.dataset.tab); });

/* ---------------- miner control ---------------- */
async function act(a){
  if (busy) return;
  busy = true; renderStats();
  try {
    const d = await api('/api/miner', {action: a, debug: $('chkDebug').checked});
    toast(d.msg);
  } catch (e) {
    toast(e.message, true);
  } finally {
    busy = false;
    try { await loadState(); } catch (e) {}
  }
}
$('btnStart').onclick = () => act('start');
$('btnStop').onclick = () => act('stop');
$('btnRestart').onclick = () => act('restart');
$('btnAdd').onclick = addGame;
$('newGame').addEventListener('keydown', e => { if (e.key === 'Enter') addGame(); });
$('btnGamesOnly').onclick = () => saveGames(false);
$('btnGamesRestart').onclick = () => saveGames(true);
$('btnProxiesOnly').onclick = () => saveProxies(false);
$('btnProxiesRestart').onclick = () => saveProxies(true);
$('btnCfg').onclick = async () => {
  try {
    const d = await api('/api/config', {autostart: $('autostart').checked, discord_webhook_url: $('webhook').value.trim()});
    toast(d.msg);
    await loadState();
  } catch (e) { toast(e.message, true); }
};

/* ---------------- boot ---------------- */
async function boot(){
  setSkeleton(12);
  try {
    await loadState();
    const h0 = location.hash.replace(/^#/, '');
    if (h0 === 'games' || h0 === 'logs' || h0 === 'rewards' || h0 === 'watch') { switchTab(h0); hashTabDone = true; }
  } catch (e) {
    toast('连接本地服务失败: ' + e.message, true);
  }
  loadCampaigns(false);
  refreshRewards();
  refreshWatch();
  refreshLog();

  let tick = 0;
  setInterval(async () => {
    tick++;
    if (document.hidden) return;
    try { await loadState(); } catch (e) {}
    const onLogs = !$('panel-logs').classList.contains('hidden');
    if (onLogs) refreshLog();
    if (tick % 2 === 0) refreshRewards();
    refreshWatch();
    if (tick % 6 === 0) loadCampaigns(false);
  }, 15000);
}
boot();
</script>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, data, ctype="application/json; charset=utf-8"):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        if u.path == "/api/state":
            return self._send(200, snapshot())
        if u.path == "/api/log":
            n = int((parse_qs(u.query).get("lines") or ["40"])[0])
            return self._send(200, tail_log(max(5, min(n, 200))))
        if u.path == "/api/campaigns":
            force = (parse_qs(u.query).get("force") or ["0"])[0] in ("1", "true")
            return self._send(200, campaigns_payload(force))
        if u.path == "/api/rewards":
            return self._send(200, rewards_payload())
        if u.path == "/api/watch":
            return self._send(200, watch_payload())
        m = re.match(r"^/api/campaign/([A-Za-z0-9\-]{1,64})$", u.path)
        if m:
            return self._send(200, detail_payload(m.group(1)))
        return self._send(404, {"ok": False, "msg": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 1_000_000:
                return self._send(413, {"ok": False, "msg": "body too large"})
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            if u.path == "/api/games":
                games = [str(x).strip() for x in (body.get("games") or []) if str(x).strip()]
                write_lines(GAMES, games)
                msg = "已保存 %d 个游戏" % len(games)
                if body.get("restart"):
                    r = restart_miner()
                    msg += "；" + r["msg"]
                return self._send(200, {"ok": True, "msg": msg})
            if u.path == "/api/game_top":
                game = str(body.get("game") or "").strip()
                if not game:
                    return self._send(400, {"ok": False, "msg": "缺少游戏名"})
                games = read_lines(GAMES)
                games = [g for g in games if g.strip().lower() != game.lower()]
                games.insert(0, game)
                write_lines(GAMES, games)
                msg = "已将「%s」设为第一优先级" % game
                restarted = False
                if miner_pid():
                    r = restart_miner()
                    restarted = bool(r.get("ok"))
                    msg += "；" + r.get("msg", "")
                else:
                    msg += "（保存成功，启动挂机后生效）"
                return self._send(200, {"ok": True, "msg": msg, "games": games, "restarted": restarted})
            if u.path == "/api/proxies":
                prox = body.get("proxies")
                prox = prox.splitlines() if isinstance(prox, str) else (prox or [])
                prox = [str(x).strip() for x in prox if str(x).strip()]
                write_lines(PROXIES, prox)
                msg = "已保存 %d 条代理" % len(prox)
                if body.get("restart"):
                    r = restart_miner()
                    msg += "；" + r["msg"]
                return self._send(200, {"ok": True, "msg": msg})
            if u.path == "/api/config":
                cfg = read_json(CONFIG, {})
                cfg["discord_webhook_url"] = str(body.get("discord_webhook_url", cfg.get("discord_webhook_url", ""))).strip()
                cfg["autostart"] = bool(body.get("autostart", cfg.get("autostart", False)))
                cfg.setdefault("games_path", "./lists/games.txt")
                cfg.setdefault("proxies_path", "./lists/proxies.txt")
                write_json(CONFIG, cfg)
                return self._send(200, {"ok": True, "msg": "设置已保存"})
            if u.path == "/api/miner":
                action = body.get("action")
                if "debug" in body:
                    st = read_json(STATE_FILE, {})
                    st["debug"] = bool(body["debug"])
                    write_json(STATE_FILE, st)
                if action == "start":
                    return self._send(200, start_miner(body.get("debug")))
                if action == "stop":
                    return self._send(200, stop_miner())
                if action == "restart":
                    return self._send(200, restart_miner(body.get("debug")))
                return self._send(400, {"ok": False, "msg": "unknown action"})
            return self._send(404, {"ok": False, "msg": "not found"})
        except Exception as e:
            return self._send(500, {"ok": False, "msg": "%s: %s" % (type(e).__name__, str(e)[:200])})


def restart_miner(debug=None):
    r = stop_miner()
    if r["ok"] or not miner_pid():
        # 等旧进程真正退出（taskkill 返回后到进程表刷新可能差几百毫秒）
        for _ in range(30):
            if not miner_pid():
                break
            time.sleep(0.3)
        return start_miner(debug)
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    ensure_refresher()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print("DropSentry UI: http://127.0.0.1:%d" % a.port, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    sys.exit(main())
