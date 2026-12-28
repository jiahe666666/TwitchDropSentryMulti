#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sign_integrity_fast.py — 用 2333 的纯算 18080 链给 DropSentry 账号签 Kasada integrity。

链路（与 2333/main.go prepareTicket 一致）：
  GET  /fp -> ips.js -> POST 127.0.0.1:18080/mint -> POST /tl
  -> 取 x-kpsdk-ct / x-kpsdk-st 算 cd -> POST gql.twitch.tv/integrity (Authorization: OAuth <token>)
  -> 写 integrity.json[access_token] = {integrity, ct, cd, v, sid, dev}

用法：
  python tools/sign_integrity_fast.py --limit 5
  python tools/sign_integrity_fast.py --accounts data/regxxx.json data/regyyy.json
"""
import argparse
import base64
import hashlib
import json
import math
import os
import pathlib
import random
import re
import sys
import tempfile
import time
import uuid

from curl_cffi import requests as creq

HERE = pathlib.Path(__file__).resolve().parent
APP_DIR = HERE.parent
DEFAULT_DATA = APP_DIR / "data"
DEFAULT_INTEGRITY = APP_DIR / "integrity.json"
SERVE = "http://127.0.0.1:18080"
PROXY = "http://127.0.0.1:7897"
APP_GUID = "149e9513-01fa-4fb0-aad4-566afd725d1b"
APP_GUID2 = "2d206a39-8ed7-437e-a3be-862e0f06eea3"
VER = "j-1.2.1124"
K64 = "7ae9906d03439b1173e98ddb9342a718a535ab115a7f27138cd183737d7f7afe"
CID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
CLIENT_VERSION = "1d07ccf0-d129-491c-b15a-d76f4a7f4fb9"
RE_IPS = re.compile(r'src="([^"]*ips\.js[^"]*)"')


def sha_hex(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def answers_for(ct16, wt, ident):
    h = sha_hex("tp-v2-input%s, %d, %s, %s" % (ct16, wt, ident, K64))
    out = []
    for _ in range(2):
        j = 1
        while True:
            h2 = sha_hex("%d, %s" % (j, h))
            x = int(h2[:13], 16)
            if (2 ** 52) / float(x + 1) >= 5:
                out.append(j)
                h = h2
                break
            j += 1
    return out


def make_cd(ct, duration=25, d=450, st_off=-19):
    """与 pack_kasada/vendor/account.py::mk_cd 完全一致（真机抓包对齐）。"""
    ct16 = ct[:16]
    wt = int(time.time() * 1000)
    ident = uuid.uuid4().hex
    ans = answers_for(ct16, wt, ident)
    st = wt + st_off
    return json.dumps({"workTime": wt, "id": ident, "answers": ans,
                       "duration": duration, "d": d, "st": st, "rst": st + d},
                      separators=(",", ":"))


BRIDGE = os.environ.get("KSD_GQL_BRIDGE", "http://127.0.0.1:18765")
NO_BRIDGE = os.environ.get("KSD_NO_BRIDGE", "") == "1"


class BridgeSession:
    """走本地 Go TLS 桥接器（profiles.Firefox_147），与 2333 即时签及 DropSentry 挂机同 TLS 指纹。
    Kasada Client-Integrity 票绑定签发时的 TLS 指纹，curl_cffi 与 tls-client 互不通用。
    """
    def __init__(self, timeout=40):
        import requests
        from urllib.parse import urlparse
        self._urlparse = urlparse
        self._s = requests.Session()
        self._timeout = timeout

    def _call(self, method, url, **kw):
        u = self._urlparse(url)
        h = dict(kw.get("headers") or {})
        h["X-Bridge-Host"] = u.netloc
        path = u.path + ("?" + u.query if u.query else "")
        return self._s.request(method, BRIDGE + path, headers=h,
                               data=kw.get("data"), timeout=self._timeout)

    def get(self, url, **kw):
        return self._call("GET", url, **kw)

    def post(self, url, **kw):
        return self._call("POST", url, **kw)

    def close(self):
        self._s.close()


def bridge_alive():
    if NO_BRIDGE:
        return False
    try:
        import requests
        r = requests.get(BRIDGE + "/health", timeout=1.5)
        return r.status_code == 200 and r.text.startswith("OK")
    except Exception:
        return False


def session(impersonate="firefox155", proxy=PROXY, timeout=40):
    if bridge_alive():
        return BridgeSession(timeout)
    px = {"http": proxy, "https": proxy} if proxy else None
    return creq.Session(impersonate=impersonate, timeout=timeout, proxies=px)


def sign_one(rec, profile, serve=SERVE, proxy=PROXY, impersonate="firefox155", tag="KSD",
             mint_timeout=180, timeout=40):
    ua = rec.get("user_agent") or "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:162.0) Gecko/20100101 Firefox/162.0"
    al = rec.get("al") or "en-US,en;q=0.5"
    tok = rec["access_token"]
    dev = (rec.get("device_id") or uuid.uuid4().hex).replace("-", "")
    sid = uuid.uuid4().hex[:16]
    s = session(impersonate, proxy, timeout)
    with tempfile.TemporaryDirectory(prefix="ksd_mint_") as W:
        try:
            fp_url = "https://k.twitchcdn.net/%s/%s/fp?x-kpsdk-v=%s" % (APP_GUID, APP_GUID2, VER)
            r = s.get(fp_url, headers={"User-Agent": ua, "Accept-Language": al, "Accept": "text/html"})
            if r.status_code != 200 or "ips.js" not in r.text:
                return None, "fp_status=%d len=%d" % (r.status_code, len(r.content))
            m = RE_IPS.search(r.text)
            if not m:
                return None, "fp_noips"
            rel = m.group(1).replace("&amp;", "&")
            ips_url = rel if rel.startswith("http") else "https://k.twitchcdn.net" + rel
            ri = s.get(ips_url, headers={"User-Agent": ua, "Accept-Language": al})
            if len(ri.content) < 1000 or not ri.content.rstrip().endswith(b"})();"):
                return None, "ips_bad len=%d" % len(ri.content)
            pathlib.Path(W, "ips.js").write_bytes(ri.content)
            pathlib.Path(W, "fp_raw.html").write_bytes(r.content)

            mr = creq.post(serve.rstrip("/") + "/mint",
                           json={"tag": tag, "work": W, "profile": profile},
                           timeout=mint_timeout, impersonate=impersonate)
            mj = mr.json()
            if not mj.get("ok"):
                return None, "mint:%s" % mj.get("err")
            body = base64.b64decode(mj["body_b64"])
            mh = mj.get("headers") or {}
            pathlib.Path(W, "body.bin").write_bytes(body)

            tl_url = "https://k.twitchcdn.net/%s/%s/tl" % (APP_GUID, APP_GUID2)
            h = {
                "Content-Type": "application/octet-stream", "Accept": "*/*",
                "Origin": "https://k.twitchcdn.net",
                "Referer": fp_url, "User-Agent": ua, "Accept-Language": al,
            }
            for k in ("x-kpsdk-v", "x-kpsdk-ct", "x-kpsdk-im", "x-kpsdk-dt"):
                if mh.get(k):
                    h[k] = mh[k]
            rt = s.post(tl_url, data=body, headers=h)
            ct = rt.headers.get("x-kpsdk-ct") or ""
            st = rt.headers.get("x-kpsdk-st") or ""
            r_header = rt.headers.get("x-kpsdk-r") or ""
            if not ct or not st:
                return None, "tl_nost status=%d r=%s" % (rt.status_code, r_header)
            cd = make_cd(ct)
        finally:
            s.close()

    h2 = {
        "User-Agent": ua, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "identity", "Content-Length": "0",
        "Origin": "https://www.twitch.tv", "Referer": "https://www.twitch.tv/",
        "Client-ID": CID, "Client-Version": CLIENT_VERSION,
        "x-device-id": dev, "client-session-id": sid,
        "client-request-id": uuid.uuid4().hex,
        "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-site",
        "x-kpsdk-v": VER, "x-kpsdk-ct": ct, "x-kpsdk-cd": cd,
        "Authorization": "OAuth " + tok,
    }
    s2 = session(impersonate, proxy, timeout)
    try:
        r2 = s2.post("https://gql.twitch.tv/integrity", headers=h2, data=b"")
        try:
            integ = (r2.json() or {}).get("token") or ""
        except Exception:
            integ = ""
        if not integ:
            return None, "/integrity %s: %s" % (r2.status_code, (r2.text or "")[:120])
        new_ct = r2.headers.get("x-kpsdk-ct") or ct
        new_cd = make_cd(new_ct) if new_ct != ct else cd
        return {
            "integrity": integ, "ct": new_ct, "cd": new_cd, "v": VER,
            "sid": sid, "dev": dev, "tl_r": r_header,
            "ct_refreshed": new_ct != ct,
        }, "tl_r=%s integ_len=%d ct_refreshed=%s" % (r_header, len(integ), new_ct != ct)
    finally:
        s2.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--accounts", nargs="*", default=[])
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA))
    ap.add_argument("--out", default=str(DEFAULT_INTEGRITY))
    ap.add_argument("--profile", default="", help="18080 画像名；留空自动读 ../2333/profiles_pool.json 第一个")
    ap.add_argument("--serve", default=SERVE)
    ap.add_argument("--proxy", default=PROXY)
    ap.add_argument("--impersonate", default="firefox155")
    ap.add_argument("--workers", type=int, default=4, help="并发签名数（/fp 高频会 429，建议 <=6）")
    ap.add_argument("--activate", action="store_true", help="签成功后把账号 JSON 复制到 data/ 供 miner 加载")
    ap.add_argument("--active-dir", default=str(DEFAULT_DATA))
    ap.add_argument("--verify-gql", action="store_true", help="签完后立即用同一 TLS 指纹调 ViewerDropsDashboard 验证")
    a = ap.parse_args()
    profile = a.profile
    if not profile:
        pp = APP_DIR.parent / "2333" / "profiles_pool.json"
        try:
            profile = json.loads(pp.read_text(encoding="utf-8"))["profiles"][0]["id"]
        except Exception as e:
            print("无法读取当前 profile: %s" % e, file=sys.stderr)
            return 2
    print("使用 profile=%s workers=%d serve=%s proxy=%s" % (profile, a.workers, a.serve, a.proxy), flush=True)

    if a.accounts:
        paths = [pathlib.Path(p) for p in a.accounts]
    else:
        paths = sorted(p for p in pathlib.Path(a.data_dir).glob("*.json")
                       if p.name not in ("config.json", "cache.json", "cash.json", "integrity.json"))
        if a.limit > 0:
            paths = paths[:a.limit]
    out = pathlib.Path(a.out)
    table = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    paths = [p for p in paths if p.exists() and p.stem not in ("config", "cache", "cash", "integrity")]
    paths = [p for p in paths if not (json.loads(p.read_text(encoding="utf-8") or "{}").get("access_token") in table)]

    import concurrent.futures
    ok = fail = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, a.workers)) as ex:
        futs = {}
        for p in paths:
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
            except Exception as e:
                print("[SKIP] %s: %s" % (p.name, e), flush=True)
                continue
            futs[ex.submit(sign_one, rec, profile, a.serve, a.proxy, a.impersonate,
                           "INT_" + p.stem[:8])] = (p, rec)
        for f in concurrent.futures.as_completed(futs):
            p, rec = futs[f]
            try:
                got, msg = f.result()
            except Exception as e:
                got, msg = None, "EXC %s" % str(e)[:120]
            if got:
                table[rec["access_token"]] = got
                ok += 1
                print("[OK] %-22s %s" % (p.stem, msg), flush=True)
                if a.activate:
                    if not got.get("tl_r", "").startswith("1-B") or not got.get("ct_refreshed"):
                        print("    票据未满足 1-B + ct_refreshed，不激活", flush=True)
                        continue
                    dst = pathlib.Path(a.active_dir) / p.name
                    rec2 = dict(rec)
                    rec2["device_id"] = got["dev"]
                    tmp = dst.with_suffix(".json.tmp")
                    tmp.write_text(json.dumps(rec2, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    os.replace(tmp, dst)
                if a.verify_gql:
                    vh = {
                        "User-Agent": rec.get("user_agent") or "", "Accept": "application/json",
                        "Accept-Language": "en-US", "Client-Id": CID,
                        "Origin": "https://www.twitch.tv", "Referer": "https://www.twitch.tv",
                        "X-Device-Id": got["dev"], "Authorization": "OAuth " + rec["access_token"],
                        "Client-Integrity": got["integrity"], "x-kpsdk-ct": got["ct"],
                        "x-kpsdk-cd": got["cd"], "x-kpsdk-v": got["v"],
                        "client-session-id": got["sid"],
                    }
                    vb = {"operationName": "ViewerDropsDashboard",
                          "extensions": {"persistedQuery": {"version": 1, "sha256Hash":
                              "5a4da2ab3d5b47c9f9ce864e727b2cb346af1e3ea8b897fe8f704a97ff017619"}},
                          "variables": {"fetchRewardCampaigns": False}}
                    s3 = session(a.impersonate, a.proxy)
                    try:
                        rv = s3.post("https://gql.twitch.tv/gql", json=vb, headers=vh)
                        vj = rv.json()
                        cu = (vj.get("data") or {}).get("currentUser") or {}
                        print("    GQL status=%d errors=%s campaigns=%s" % (
                            rv.status_code, vj.get("errors"),
                            len(cu.get("dropCampaigns") or [])), flush=True)
                    except Exception as e:
                        print("    GQL ERR %s" % e, flush=True)
                    finally:
                        s3.close()
            else:
                fail += 1
                print("[FAIL] %-22s %s" % (p.stem, msg), flush=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(table, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, out)
    print("汇总: 待签=%d OK=%d FAIL=%d 表=%d -> %s" % (len(paths), ok, fail, len(table), out))
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
