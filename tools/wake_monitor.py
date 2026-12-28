#!/usr/bin/env python
"""Wake-up monitor: sleep N seconds, then check reward codes / miner state.

Run in background; when it exits, the completion notification wakes the agent.
Writes a concise report to tools/wake_report.txt and stdout.
"""
import argparse
import json
import os
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(BASE, "tools")
CODES = os.path.join(BASE, "rewards_codes.jsonl")
REPORT = os.path.join(TOOLS, "wake_report.txt")
PY = sys.executable


def read_codes():
    rows = []
    if not os.path.exists(CODES):
        return rows
    with open(CODES, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sleep", type=int, default=900)
    ap.add_argument("--scan-limit", type=int, default=200)
    a = ap.parse_args()
    time.sleep(a.sleep)

    before = len(read_codes())
    out = []
    # 1) collect newly claimed codes from recent accounts (last ~3h, fresh-ish tickets)
    try:
        r = subprocess.run(
            [PY, "-u", os.path.join(TOOLS, "collect_reward_codes.py"),
             "--after", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 3 * 3600)),
             "--limit", str(a.scan_limit), "--min-left-min", "120", "--workers", "6"],
            cwd=BASE, capture_output=True, text=True, timeout=240)
        out.append("[collect] rc=%s" % r.returncode)
        out.append((r.stdout or "")[-3000:])
        if r.stderr:
            out.append("[collect stderr] " + r.stderr[-1000:])
    except Exception as e:
        out.append("[collect EXC] %s: %s" % (type(e).__name__, e))

    rows = read_codes()
    after = len(rows)
    by_campaign = {}
    accounts = set()
    for d in rows:
        by_campaign[d.get("campaign_name") or d.get("reward_group") or "?"] = by_campaign.get(d.get("campaign_name") or d.get("reward_group") or "?", 0) + 1
        accounts.add(d.get("account"))
    out.append("=== SUMMARY ===")
    out.append("codes_before=%d codes_after=%d new=%d accounts=%d campaigns=%s" % (before, after, after - before, len(accounts), json.dumps(by_campaign, ensure_ascii=False)))
    if rows:
        out.append("latest_row=%s" % json.dumps(rows[-1], ensure_ascii=False)[:500])

    # 2) miner / services / recent reward logs
    try:
        import urllib.request
        s = json.loads(urllib.request.urlopen("http://127.0.0.1:8765/api/state", timeout=5).read())
        out.append("miner_running=%s pid=%s games=%s" % (s["status"]["running"], s["status"]["pid"], s["games"]))
    except Exception as e:
        out.append("ui_state_err=%s" % e)
    try:
        out.append("bridge_health=" + urllib.request.urlopen("http://127.0.0.1:18765/health", timeout=5).read().decode().strip())
    except Exception as e:
        out.append("bridge_err=%s" % e)
    logp = os.path.join(BASE, "app.log")
    if os.path.exists(logp):
        try:
            with open(logp, encoding="utf-8", errors="replace") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 400000))
                lines = f.read().splitlines()
            keys = [l for l in lines if any(k in l for k in ("奖励组", "兑换码", "新版奖励活动观看目标", "已满足", "已下播", " HLS 观看模拟失败"))]
            out.append("=== recent key logs (last 400KB) ===")
            out.extend(keys[-20:])
        except Exception as e:
            out.append("log_err=%s" % e)

    text = "\n".join(out)
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print(text, flush=True)


if __name__ == "__main__":
    main()
