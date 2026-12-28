#!/usr/bin/env python
"""Collect redemption codes for completed Twitch reward campaigns (Minecraft etc.).

Uses the same GQL query the Twitch web UI uses for the reward-code popup:
Inventory(fetchRewardCampaigns: true) -> completedRewardCampaigns,
then RewardCodeModal(rewardCampaignID, rewardID) -> rewardValue { value, expiresAt }.

Appends results to <project>/rewards_codes.jsonl (dedup by account+campaign+reward+code).
"""
import argparse
import concurrent.futures
import datetime
import json
import os
import sys
import time
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INTEGRITY = os.path.join(BASE, "integrity.json")
DATA = os.path.join(BASE, "data")
OUT = os.path.join(BASE, "rewards_codes.jsonl")
BRIDGE = os.environ.get("TWITCH_GQL_URL") or "http://127.0.0.1:18765/gql"
INV_HASH = "d86775d0ef16a63a33ad52e80eaff963b2d5b72fada7c991504a57496e1d8e4b"
RESERVED = {"config.json", "cache.json", "cash.json", "integrity.json"}
CODE_Q = (
    "query RewardCodeModal($rewardCampaignID: ID!, $rewardID: ID!) {"
    " currentUser { id inventory { rewardValue(rewardCampaignID: $rewardCampaignID, rewardID: $rewardID)"
    " { value rewardID rewardCampaignID expiresAt } } } }"
)


def gql_raw(acc, entry, op, variables, query=None, sha=None, timeout=25):
    headers = {
        "Accept": "application/json",
        "Accept-Language": "en-US",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Client-Id": acc.get("client_id") or "",
        "Origin": "https://www.twitch.tv",
        "Referer": "https://www.twitch.tv",
        "User-Agent": acc.get("user_agent") or "",
        "X-Device-Id": acc.get("device_id") or "",
        "Authorization": "OAuth " + acc.get("access_token", ""),
        "Content-Type": "application/json",
        "Client-Integrity": entry.get("integrity") or "",
        "x-kpsdk-ct": entry.get("ct") or "",
        "x-kpsdk-cd": entry.get("cd") or "",
        "x-kpsdk-v": entry.get("v") or "",
        "client-session-id": entry.get("sid") or "",
    }
    body = {"operationName": op, "variables": variables}
    if query:
        body["query"] = query
    else:
        body["extensions"] = {"persistedQuery": {"version": 1, "sha256Hash": sha}}
    req = urllib.request.Request(BRIDGE, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def load_seen(path):
    seen = set()
    if not os.path.exists(path):
        return seen
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                seen.add((d.get("account") or "", d.get("campaign_id") or "", d.get("reward_id") or "", d.get("code") or ""))
    except Exception:
        pass
    return seen


def collect_one(item):
    acc, entry = item
    login = acc.get("login") or ""
    uid = str(acc.get("user_id") or "")
    lines = []
    try:
        j = gql_raw(acc, entry, "Inventory", {"fetchRewardCampaigns": True}, sha=INV_HASH, timeout=25)
    except Exception as e:
        return login, lines, "inv_err:%s" % type(e).__name__
    if j.get("errors"):
        return login, lines, "inv_gql:%s" % str(j["errors"])[:80]
    cu = (j.get("data") or {}).get("currentUser") or {}
    inv = (cu.get("inventory") or {})
    comp = inv.get("completedRewardCampaigns") or []
    if not comp:
        return login, lines, "no_completed"
    for c in comp:
        camp_id = c.get("id") or ""
        camp_name = c.get("name") or ""
        rewards = c.get("rewards") or []
        for rw in rewards:
            rid = rw.get("id") or ""
            if not rid:
                continue
            try:
                rj = gql_raw(acc, entry, "RewardCodeModal", {"rewardCampaignID": camp_id, "rewardID": rid}, query=CODE_Q, timeout=20)
            except Exception:
                continue
            rv = (((rj.get("data") or {}).get("currentUser") or {}).get("inventory") or {}).get("rewardValue") or {}
            val = (rv.get("value") or "").strip()
            if not val:
                continue
            clean = val.rstrip(",").strip()
            lines.append({
                "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "account": login,
                "user_id": uid,
                "campaign_id": camp_id,
                "campaign_name": camp_name,
                "reward_group_id": "",
                "reward_group": camp_name,
                "reward_id": rid,
                "reward_name": rw.get("name") or "",
                "code": val,
                "code_clean": clean,
                "expires_at": rv.get("expiresAt"),
            })
    return login, lines, "ok"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--before", default="", help="only accounts with mtime <= 'YYYY-MM-DD HH:MM:SS'")
    ap.add_argument("--after", default="", help="only accounts with mtime >= 'YYYY-MM-DD HH:MM:SS'")
    ap.add_argument("--limit", type=int, default=80)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--min-left-min", type=int, default=-30, help="ticket workTime age upper bound (minutes)")
    a = ap.parse_args()
    before = datetime.datetime.strptime(a.before, "%Y-%m-%d %H:%M:%S").timestamp() if a.before else None
    after = datetime.datetime.strptime(a.after, "%Y-%m-%d %H:%M:%S").timestamp() if a.after else None

    integ = json.load(open(INTEGRITY, encoding="utf-8"))
    files = []
    for n in os.listdir(DATA):
        if not n.endswith(".json") or n in RESERVED:
            continue
        p = os.path.join(DATA, n)
        mt = os.path.getmtime(p)
        if before and mt > before:
            continue
        if after and mt < after:
            continue
        files.append((mt, n))
    files.sort(reverse=True)
    items = []
    now_ms = time.time() * 1000
    for mt, n in files:
        if len(items) >= a.limit:
            break
        try:
            acc = json.load(open(os.path.join(DATA, n), encoding="utf-8"))
        except Exception:
            continue
        entry = integ.get(acc.get("access_token"))
        if not entry:
            continue
        try:
            wt = json.loads(entry.get("cd") or "{}").get("workTime") or 0
        except Exception:
            wt = 0
        if wt and (now_ms - wt) / 60000 > a.min_left_min:
            continue
        items.append((acc, entry))
    print("scanning accounts:", len(items), flush=True)

    seen = load_seen(OUT)
    new_lines = []
    stats = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers) as ex:
        for login, lines, status in ex.map(collect_one, items):
            stats[status.split(":")[0]] = stats.get(status.split(":")[0], 0) + 1
            for d in lines:
                key = (d.get("account"), d.get("campaign_id"), d.get("reward_id"), d.get("code"))
                if key in seen:
                    continue
                seen.add(key)
                new_lines.append(json.dumps(d, ensure_ascii=False))
            if lines:
                print("  %s -> %d code(s)" % (login, len(lines)), flush=True)
    if new_lines:
        with open(OUT, "a", encoding="utf-8") as f:
            f.write("\n".join(new_lines) + "\n")
    print("done: accounts=%d stats=%s new_codes=%d total_file=%d path=%s" % (
        len(items), stats, len(new_lines),
        sum(1 for _ in open(OUT, encoding="utf-8")) if os.path.exists(OUT) else 0, OUT), flush=True)


if __name__ == "__main__":
    main()
