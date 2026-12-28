#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
drops_ui.py - 本地浏览器 UI，控制 DropSentry 挂哪些掉宝游戏 / 代理 / 配置 / 启停。

用法（只监听 127.0.0.1）：
    py -u tools/drops_ui.py --port 8765
然后浏览器打开 http://127.0.0.1:8765

注意：DropSentry 只在启动时读取 lists/games.txt、lists/proxies.txt 和 data/config.json，
所以修改后需要点「保存并重启挂机」才会生效。
"""
import argparse
import ctypes
import json
import os
import pathlib
import subprocess
import sys
import time
import traceback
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
RESERVED = {"config.json", "cache.json", "cash.json", "integrity.json"}

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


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


def miner_pid():
    st = read_json(STATE_FILE, {})
    pid = st.get("pid")
    if pid_alive(pid):
        return pid
    # 识别手动启动的 miner
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq twitchdrops_miner.exe", "/FO", "CSV", "/NH"],
            encoding="mbcs", errors="replace", timeout=5)
        for line in out.splitlines():
            parts = [x.strip('"') for x in line.split('","')]
            if len(parts) >= 2 and parts[0].lower() == "twitchdrops_miner.exe":
                return int(parts[1])
    except Exception:
        pass
    return None


def bridge_ok():
    try:
        import urllib.request
        with urllib.request.urlopen("http://" + BRIDGE_ADDR + "/health", timeout=2) as r:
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
    f = MINER_OUT.open("ab")
    p = subprocess.Popen(
        cmd, cwd=str(APP), env=env, stdin=subprocess.DEVNULL,
        stdout=f, stderr=subprocess.STDOUT,
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)
    f.close()
    write_json(STATE_FILE, {"pid": p.pid, "debug": debug, "at": time.strftime("%Y-%m-%d %H:%M:%S")})
    return {"ok": True, "msg": "已启动 PID=%d" % p.pid, "pid": p.pid}


def stop_miner():
    pid = miner_pid()
    if not pid:
        return {"ok": False, "msg": "挂机未运行"}
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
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
        },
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


PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>DropSentry 掉宝控制台</title>
<style>
:root{--bg:#111318;--card:#1a1d24;--line:#2b303b;--txt:#e6e9ef;--dim:#929baa;--acc:#5b9cff;--ok:#3ecf8e;--bad:#f26d6d;--warn:#f0b44a}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.5 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:1060px;margin:0 auto;padding:20px}
h1{font-size:20px;margin:0 0 4px} .sub{color:var(--dim);font-size:12px;margin-bottom:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:14px}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.stat{background:#14171d;border:1px solid var(--line);border-radius:8px;padding:10px 12px}
.stat .k{color:var(--dim);font-size:11px}.stat .v{font-size:20px;font-weight:600;margin-top:2px}
button{background:#252b36;color:var(--txt);border:1px solid var(--line);border-radius:6px;padding:6px 12px;cursor:pointer;font-size:13px}
button:hover{border-color:var(--acc)}button.primary{background:var(--acc);border-color:var(--acc);color:#08101c;font-weight:600}
button.danger{background:#3a2226;border-color:#6b353b;color:#ffb3b3}button.sm{padding:2px 8px;font-size:12px}
input[type=text],textarea{background:#11141a;color:var(--txt);border:1px solid var(--line);border-radius:6px;padding:7px 9px;font:inherit;outline:none}
input[type=text]:focus,textarea:focus{border-color:var(--acc)}textarea{width:100%;min-height:88px;resize:vertical;font-family:ui-monospace,Consolas,monospace;font-size:12px}
label{color:var(--dim);font-size:12px}.title{font-size:15px;font-weight:600;margin:0 0 10px}
ul{list-style:none;padding:0;margin:0 0 10px}li{display:flex;gap:8px;align-items:center;padding:5px 8px;border-bottom:1px solid #232833}
li:last-child{border-bottom:0}.idx{color:var(--dim);width:26px;font-size:12px}.gname{flex:1}
.gname input{width:100%;padding:3px 6px}.hint{color:var(--dim);font-size:12px;margin-top:8px}
.msg{font-size:12px;min-height:18px;color:var(--ok)}.msg.err{color:var(--bad)}
pre{background:#0d0f14;border:1px solid var(--line);border-radius:6px;padding:10px;margin:0;max-height:260px;overflow:auto;font:12px/1.45 ui-monospace,Consolas,monospace;color:#b9c4d4}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px}
</style></head><body><div class="wrap">
<h1>DropSentry 掉宝控制台</h1><div class="sub">本地服务 · 修改游戏/代理后需重启挂机才生效 · 签名表自动随挂机注入</div>
<div class="card"><div class="grid" id="stats"></div>
<div class="row" style="margin-top:14px">
<button class="primary" id="btnStart">启动挂机</button><button class="danger" id="btnStop">停止</button>
<button id="btnRestart">重启</button><label><input type="checkbox" id="chkDebug"> --debug</label>
<span id="msg" class="msg"></span></div></div>
<div class="card"><div class="title">挂什么掉宝（游戏优先级：越靠上越优先）</div>
<ul id="games"></ul>
<div class="row"><input type="text" id="newGame" placeholder="输入游戏名，回车添加；支持一次粘贴多个（每行一个）" style="flex:1;min-width:240px">
<button id="btnAdd">添加</button><button id="btnGamesOnly">仅保存</button><button class="primary" id="btnGamesRestart">保存并重启挂机</button></div>
<div class="hint">DropSentry 启动时会一次性读取 games.txt；改完点「保存并重启挂机」立即生效。</div></div>
<div class="card"><div class="title">代理列表（每行一个）</div>
<textarea id="proxies" spellcheck="false"></textarea>
<div class="row" style="margin-top:8px"><button id="btnProxiesOnly">仅保存</button><button class="primary" id="btnProxiesRestart">保存并重启挂机</button></div></div>
<div class="card"><div class="title">其他设置</div>
<div class="row" style="margin-bottom:8px"><label>Discord Webhook</label><input type="text" id="webhook" style="flex:1;min-width:260px" placeholder="留空关闭通知"></div>
<div class="row"><label><input type="checkbox" id="autostart"> 开机自启</label><button id="btnCfg">保存设置</button></div></div>
<div class="card"><div class="row"><div class="title" style="margin:0;flex:1">运行日志（app.log 末尾）</div>
<button id="btnLog">刷新日志</button></div><pre id="log" style="margin-top:10px"></pre></div>
</div><script>
let S=null;
const $=id=>document.getElementById(id);
function say(t,err){const m=$('msg');m.textContent=t;m.className='msg'+(err?' err':'');setTimeout(()=>{if(m.textContent===t)m.textContent=''},6000)}
async function api(path,body){const r=await fetch(path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});const d=await r.json();if(!r.ok||d.ok===false)throw new Error(d.msg||d.error||'请求失败');return d}
function renderStats(){const s=S.status;
$('stats').innerHTML=[
 ['挂机状态',`<span class="dot" style="background:${s.running?'var(--ok)':'var(--bad)'}"></span>${s.running?'运行中':'已停止'}${s.pid?' #'+s.pid:''}`],
 ['活跃账号',s.active_accounts],['已签 integrity',s.integrity_signed],['失败标记',s.failed_marked],
 ['游戏数',S.games.length],['代理数',S.proxies.length]
].map(([k,v])=>`<div class="stat"><div class="k">${k}</div><div class="v">${v}</div></div>`).join('');
$('chkDebug').checked=s.debug;
$('btnStart').disabled=s.running;$('btnStop').disabled=!s.running;$('btnRestart').disabled=!s.running}
function renderGames(){$('games').innerHTML=S.games.map((g,i)=>`<li><span class="idx">${i+1}</span>
<input type="text" data-g="${i}" value="${g.replace(/"/g,'&quot;')}">
<button class="sm" data-up="${i}" ${i===0?'disabled':''}>上移</button>
<button class="sm" data-down="${i}" ${i===S.games.length-1?'disabled':''}>下移</button>
<button class="sm danger" data-del="${i}">删除</button></li>`).join('')||'<div class="hint">（空，添加游戏后才会挂掉宝）</div>'}
function collectGames(){return [...document.querySelectorAll('input[data-g]')].map(e=>e.value.trim()).filter(Boolean)}
async function refresh(){S=await api('/api/state');renderStats();renderGames();
$('proxies').value=S.proxies.join('\n');$('webhook').value=S.config.discord_webhook_url;$('autostart').checked=S.config.autostart;
await refreshLog()}
async function refreshLog(){const lines=await api('/api/log?lines=40');$('log').textContent=Array.isArray(lines)?lines.join('\n'):lines}
async function saveGames(restart){const games=collectGames();const d=await api('/api/games',{games,restart});say(d.msg);await refresh()}
async function saveProxies(restart){const proxies=$('proxies').value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean);const d=await api('/api/proxies',{proxies,restart});say(d.msg);await refresh()}
async function act(a){const d=await api('/api/miner',{action:a,debug:$('chkDebug').checked});say(d.msg);await refresh()}
$('games').addEventListener('click',e=>{const t=e.target;
 if(t.dataset.up!==undefined){const i=+t.dataset.up,g=collectGames();[g[i-1],g[i]]=[g[i],g[i-1]];S.games=g;renderGames()}
 else if(t.dataset.down!==undefined){const i=+t.dataset.down,g=collectGames();[g[i+1],g[i]]=[g[i],g[i+1]];S.games=g;renderGames()}
 else if(t.dataset.del!==undefined){S.games=collectGames().filter((_,j)=>j!==+t.dataset.del);renderGames()}});
function addGame(){const v=$('newGame').value.trim();if(!v)return;S.games=[...collectGames(),...v.split(/\r?\n/).map(x=>x.trim()).filter(Boolean)];$('newGame').value='';renderGames()}
$('btnAdd').onclick=addGame;$('newGame').addEventListener('keydown',e=>{if(e.key==='Enter')addGame()});
$('btnGamesOnly').onclick=()=>saveGames(false);$('btnGamesRestart').onclick=()=>saveGames(true);
$('btnProxiesOnly').onclick=()=>saveProxies(false);$('btnProxiesRestart').onclick=()=>saveProxies(true);
$('btnStart').onclick=()=>act('start');$('btnStop').onclick=()=>act('stop');$('btnRestart').onclick=()=>act('restart');
$('btnCfg').onclick=async()=>{const d=await api('/api/config',{autostart:$('autostart').checked,discord_webhook_url:$('webhook').value.trim()});say(d.msg);await refresh()};
$('btnLog').onclick=refreshLog;
refresh().catch(e=>say('加载失败: '+e.message,true));setInterval(()=>{refresh().catch(()=>{})},15000);
</script></body></html>"""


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
        time.sleep(0.5)
        return start_miner(debug)
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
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
