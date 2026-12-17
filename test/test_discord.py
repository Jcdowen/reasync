import os as _os, ctypes.util as _cu
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
PLAYWRIGHT = _os.environ.get("REASYNC_PLAYWRIGHT", "/opt/node22/lib/node_modules/playwright")
CHROME = _os.environ.get("REASYNC_CHROME", "/usr/bin/google-chrome")
"""Discord: the bot (against a mock Discord: REST + gateway websocket) and Rich Presence (mock IPC socket)."""
import asyncio, base64, hashlib, hmac, http.client, json, os, shutil, socket, struct, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
ROOT = "/tmp/xdiscord"; NEW = APP
shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
results = []
def check(label, cond, detail=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"\n     {detail}"), flush=True)
sys.path.insert(0, NEW)
import reasync_bridge as rb

# ---------------------------------------------------------------- mock Discord REST
CALLS = []; MSG_N = [1000]; GOOD_TOKEN = "Bot good-token"; ARCHIVED = set(); THREADS = {}
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _go(self, method):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        if "multipart/form-data" in (self.headers.get("Content-Type") or ""):   # (the arrangement picture)
            body = {"_files": raw.count(b'name="files['), "_png": b"\x89PNG" in raw}
        else:
            body = json.loads(raw) if raw else None
        path = self.path.replace("/api", "", 1)
        CALLS.append((method, path, body, time.time()))
        if self.headers.get("Authorization") != GOOD_TOKEN:
            return self._send(401, {"message": "401: Unauthorized"})
        if method == "GET" and path == "/oauth2/applications/@me":
            return self._send(200, {"id": "111", "name": "ReaSync", "bot": {"username": "ReaSyncBot"}})
        if method == "GET" and path == "/guilds/999/threads/active":
            return self._send(200, {"threads": [{"id": k, "name": v["name"], "parent_id": v["parent"], "owner_id": v["owner"]}
                                                for k, v in THREADS.items()]})
        if method == "DELETE" and path.count("/") == 2 and path.split("/")[2] in THREADS:
            THREADS.pop(path.split("/")[2])
            return self._send(200, {})
        if method == "PATCH" and path == "/applications/@me":
            return self._send(200, {"id": "111", "icon": "abc123"})
        if method == "PATCH" and path == "/users/@me":
            return self._send(200, {"id": "111", "avatar": "def456"})
        if method == "GET" and path == "/oauth2/applications/111/assets":
            return self._send(200, [])     # (no 'reasync' art asset uploaded)
        if method == "GET" and path == "/channels/555":
            return self._send(200, {"id": "555", "guild_id": "999", "type": 15})    # a forum channel
        if method == "GET" and path == "/channels/556":
            return self._send(200, {"id": "556", "guild_id": "999", "type": 0})     # a text channel
        if method == "POST" and path in ("/channels/555/threads", "/channels/556/threads"):
            MSG_N[0] += 1; tid = str(MSG_N[0]); THREADS[tid] = {"name": (body or {}).get("name"), "parent": path.split("/")[2], "owner": "111"}
            if path.startswith("/channels/555"):
                return self._send(201, {"id": tid, "message": {"id": tid}})
            return self._send(201, {"id": tid})
        if method == "POST" and path.endswith("/messages"):
            MSG_N[0] += 1; return self._send(200, {"id": str(MSG_N[0])})
        if method == "PATCH" and path.count("/") == 4 and path.split("/")[2] in ARCHIVED:
            return self._send(400, {"code": 50083, "message": "Thread is archived"})
        if method == "PATCH" and path.count("/") == 2 and (body or {}).get("archived") is False:
            ARCHIVED.discard(path.split("/")[2])
        if method == "POST" and path.startswith("/webhooks/"):
            MSG_N[0] += 1; return self._send(200, {"id": str(MSG_N[0])})
        if method in ("PATCH", "PUT"):
            return self._send(200, {})
        if method in ("DELETE",) or path.endswith("/callback"):
            return self._send(204, None)
        return self._send(404, {"message": "unknown"})
    def _send(self, code, obj):
        data = json.dumps(obj).encode() if obj is not None else b""
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data)))
        self.end_headers(); self.wfile.write(data)
    def do_GET(self): self._go("GET")
    def do_POST(self): self._go("POST")
    def do_PATCH(self): self._go("PATCH")
    def do_PUT(self): self._go("PUT")
    def do_DELETE(self): self._go("DELETE")
rest = ThreadingHTTPServer(("127.0.0.1", 0), H); RPORT = rest.server_address[1]
threading.Thread(target=rest.serve_forever, daemon=True).start()

# ---------------------------------------------------------------- mock Discord gateway (websocket)
GW = {"conns": [], "identify": [], "loop": None}
async def ws_send(w, obj):
    p = json.dumps(obj).encode(); n = len(p)
    head = bytes([0x81]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack(">H", n) if n < 65536 else bytes([127]) + struct.pack(">Q", n))
    w.write(head + p); await w.drain()
async def ws_recv(r):
    b1, b2 = await r.readexactly(2); n = b2 & 0x7F
    if n == 126: n = struct.unpack(">H", await r.readexactly(2))[0]
    elif n == 127: n = struct.unpack(">Q", await r.readexactly(8))[0]
    m = await r.readexactly(4); d = await r.readexactly(n)
    d = bytes(x ^ m[i % 4] for i, x in enumerate(d))
    if b1 & 0x0F == 8: raise ConnectionError("closed")
    return json.loads(d) if b1 & 0x0F == 1 else None
async def gw_client(r, w):
    req = await r.readuntil(b"\r\n\r\n")
    key = [l.split(b":", 1)[1].strip() for l in req.split(b"\r\n") if l.lower().startswith(b"sec-websocket-key")][0]
    acc = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()).decode()
    w.write(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {acc}\r\n\r\n".encode())
    await ws_send(w, {"op": 10, "d": {"heartbeat_interval": 2000}})
    GW["conns"].append(w); seq = 0
    try:
        while True:
            m = await ws_recv(r)
            if not m: continue
            if m["op"] == 2:
                GW["identify"].append(m["d"]); seq += 1
                await ws_send(w, {"op": 0, "t": "READY", "s": seq, "d": {"user": {"id": "111"}}})
            elif m["op"] == 1:
                await ws_send(w, {"op": 11})
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
def gw_thread():
    loop = asyncio.new_event_loop(); GW["loop"] = loop; asyncio.set_event_loop(loop)
    srv = loop.run_until_complete(asyncio.start_server(gw_client, "127.0.0.1", 0)); GW["port"] = srv.sockets[0].getsockname()[1]
    loop.run_forever()
threading.Thread(target=gw_thread, daemon=True).start()
while "port" not in GW: time.sleep(0.05)
N_INT = [0]
def interact(kind, uid, uname, data, perms="0"):
    N_INT[0] += 1
    d = {"id": f"int{N_INT[0]}", "token": f"tok{N_INT[0]}", "type": kind, "guild_id": "999", "channel_id": "555",
         "member": {"user": {"id": uid, "username": uname}, "permissions": perms}, "data": data}
    w = GW["conns"][-1]
    asyncio.run_coroutine_threadsafe(ws_send(w, {"op": 0, "t": "INTERACTION_CREATE", "s": 100 + N_INT[0], "d": d}), GW["loop"]).result(5)
    return d
def reply_to(d, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        for c in CALLS:
            if c[1] == f"/interactions/{d['id']}/{d['token']}/callback": return c[2]
        time.sleep(0.05)
    return None
def followup_of(d, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        for c in CALLS:
            if c[1] == f"/webhooks/111/{d['token']}": return c[2]
        time.sleep(0.05)
    return None
def calls(method, prefix, since=0):
    return [c for c in CALLS if c[0] == method and c[1].startswith(prefix) and c[3] >= since]

# ---------------------------------------------------------------- mock Discord app on this computer (Rich Presence)
RUN = f"{ROOT}/run"; os.makedirs(RUN)
IPC = {"frames": [], "client_id": None}
def ipc_server():
    s = socket.socket(socket.AF_UNIX); s.bind(f"{RUN}/discord-ipc-0"); s.listen(2)
    while True:
        c, _ = s.accept()
        def handle(c=c):
            def exact(n):
                b = b""
                while len(b) < n:
                    x = c.recv(n - len(b))
                    if not x: raise OSError
                    b += x
                return b
            try:
                while True:
                    op, n = struct.unpack("<II", exact(8)); msg = json.loads(exact(n))
                    if op == 0:
                        IPC["client_id"] = msg.get("client_id"); out = {"cmd": "DISPATCH", "evt": "READY", "data": {"v": 1}}
                    else:
                        IPC["frames"].append((time.time(), msg)); out = {"cmd": msg.get("cmd"), "nonce": msg.get("nonce"), "data": {}}
                    data = json.dumps(out).encode(); c.sendall(struct.pack("<II", 1, len(data)) + data)
            except OSError:
                pass
        threading.Thread(target=handle, daemon=True).start()
threading.Thread(target=ipc_server, daemon=True).start()

# ---------------------------------------------------------------- the ReaSync server
env = dict(os.environ, REASYNC_DISCORD_API=f"http://127.0.0.1:{RPORT}/api", REASYNC_DISCORD_GATEWAY=f"ws://127.0.0.1:{GW['port']}",
           XDG_RUNTIME_DIR=RUN)
WEB = 9632
S = [sys.executable, f"{NEW}/reasync_server.py", "--data", f"{ROOT}/server", "--port", "9631", "--advertise", "127.0.0.1"]
codeA = subprocess.run(S + ["new", "Hound Dog"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
codeB = subprocess.run(S + ["new", "Energy"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
wpw = subprocess.run(S + ["web-password"], capture_output=True, text=True).stdout.strip()
json.dump({"channel": "555", "messages": {"1": "777"}}, open(f"{ROOT}/server/discord.json", "w"))   # (1.3.0's message per project)
THREADS.update({"50": {"name": "Hound Dog", "parent": "555", "owner": "111"},     # made by the bot, then forgotten (a restart halfway)
                "51": {"name": "Hound Dog", "parent": "555", "owner": "111"},     # ...and a duplicate of it
                "52": {"name": "Hound Dog", "parent": "555", "owner": "4242"}})   # someone's own post: never touched
srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", str(WEB)], stdout=open(f"{ROOT}/server.out", "w"), stderr=subprocess.STDOUT, env=env)
time.sleep(1)
def login():
    c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=10)
    c.request("POST", "/login", body=f"password={wpw}", headers={"Content-Type": "application/x-www-form-urlencoded"})
    r = c.getresponse(); r.read(); return r.getheader("Set-Cookie").split(";")[0]
def api(path, body=None):
    c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=10)
    if body is None: c.request("GET", path, headers={"Cookie": CK})
    else: c.request("POST", path, body=json.dumps(body), headers={"Cookie": CK, "X-ReaSync": "1", "Content-Type": "application/json"})
    r = c.getresponse(); return r.status, json.loads(r.read())
def admin(req):
    sc = rb.parse_server_code(scode)
    s = socket.create_connection(("127.0.0.1", 9631), timeout=5); f = s.makefile("rwb")
    ch = json.loads(f.readline())
    s.sendall((json.dumps(dict(req, type="admin", key_mac=hmac.new(sc[2].encode(), ch["nonce"].encode(), hashlib.sha256).hexdigest())) + "\n").encode())
    rep = json.loads(f.readline() or b"{}"); s.close(); return rep
def slog(): return open(f"{ROOT}/server/logs/server-{time.strftime('%Y-%m-%d')}.log").read()
procs = []
try:
    CK = login()
    st, j = api("/api/discord", {"token": "bad-token", "channel": "555"})
    time.sleep(1.5)
    st, s = api("/api/stats")
    check("D0. a wrong bot token shows as an error on the dashboard", s["discord"]["state"] == "error" and "token" in s["discord"]["error"], s["discord"])
    st, j = api("/api/discord", {"token": "good-token", "channel": "555"})
    for _ in range(40):
        st, s = api("/api/stats")
        if s["discord"]["state"] == "online": break
        time.sleep(0.25)
    d = s["discord"]
    check("D1. with the right token the bot comes online; the dashboard has the 'add the bot' link",
          d["state"] == "online" and d["bot"] == "ReaSyncBot" and "client_id=111" in d["invite"] and "token" not in json.dumps(d), d)
    check("D2. it registered /link, /unlink and /projects on your Discord server",
          any(c[1] == "/applications/111/guilds/999/commands" and {x["name"] for x in c[2]} == {"link", "unlink", "projects"} for c in calls("PUT", "/applications")))
    for _ in range(40):
        if len(calls("POST", "/channels/555/threads")) >= 1 and calls("PATCH", "/channels/50/messages/50"): break
        time.sleep(0.25)
    time.sleep(1)
    posts = calls("POST", "/channels/555/threads")
    titles = [p[2]["name"] for p in posts]
    check("D3. each project is a post (thread) in the forum channel, its first message with Request to join",
          titles == ["Energy"] and all(p[2]["message"]["embeds"][0]["title"] == p[2]["name"]
          and p[2]["message"]["components"][0]["components"][0]["custom_id"].startswith("join:") for p in posts), posts)
    check("D3c. a post the bot made but forgot is used again (not made twice); its duplicate is deleted; people's posts are left alone",
          calls("PATCH", "/channels/50/messages/50") and calls("DELETE", "/channels/51") and not calls("DELETE", "/channels/52")
          and "50" in THREADS and "51" not in THREADS and "52" in THREADS, ([c[:2] for c in CALLS if "/channels/5" in c[1]][:12], THREADS))
    hd = calls("PATCH", "/channels/50/messages/50")[0]
    posts.append((hd[0], hd[1], {"name": "Hound Dog", "message": hd[2]}, hd[3]))
    check("D3b. the old message-per-project messages (1.3.0) are removed", calls("DELETE", "/channels/555/messages/777"))
    for p in posts: p[2]["components"] = p[2]["message"]["components"]; p[2]["embeds"] = p[2]["message"]["embeds"]
    tid = {p[2]["name"]: [c for c in THREADS if THREADS[c]["name"] == p[2]["name"] and THREADS[c]["owner"] == "111"][0] for p in posts}
    allbody = json.dumps([c[2] for c in CALLS if c[2]])
    check("D4. no project or server codes ever appear in the channel", codeA not in allbody and codeB not in allbody and scode not in allbody)
    pidA = [p[2]["components"][0]["components"][0]["custom_id"] for p in posts if p[2]["embeds"][0]["title"] == "Hound Dog"][0].split(":")[1]
    pidB = [p[2]["components"][0]["components"][0]["custom_id"] for p in posts if p[2]["embeds"][0]["title"] == "Energy"][0].split(":")[1]

    # Alice opens Hound Dog (a real bridge, with Discord on her computer for Rich Presence)
    ad = f"{ROOT}/Alice/ReaSync"; os.makedirs(ad)
    json.dump({"username": "Alice"}, open(f"{ad}/launcher.json", "w"))
    procs.append(subprocess.Popen([sys.executable, f"{NEW}/reasync_bridge.py", "join", codeA, "--server", scode, "--dir", ad, "--name", "Alice"],
                                  stdout=open(f"{ROOT}/alice.out", "w"), stderr=subprocess.STDOUT, env=env))
    t0 = time.time(); live = None
    for _ in range(80):
        for c in calls("PATCH", f"/channels/{tid['Hound Dog']}/messages/", t0):
            e = c[2]["embeds"][0]
            if e["title"] == "Hound Dog" and "LIVE" in e["description"]: live = e
        if live: break
        time.sleep(0.25)
    check("D5. when Alice opens it, its message shows LIVE and Alice in it", live and "Alice" in json.dumps(live["fields"]), live)
    # Rich Presence
    for _ in range(40):
        if IPC["frames"]: break
        time.sleep(0.25)
    act = IPC["frames"][-1][1]["args"]["activity"] if IPC["frames"] else None
    time.sleep(1)
    stt = json.load(open(f"{ad}/status.json"))
    check("D6b. the launcher can see it's showing", stt.get("rich_presence") == "showing", stt.get("rich_presence"))
    check("D6. Rich Presence: Alice's Discord shows 'In Hound Dog', with the bot's application (timer in ms)",
          IPC["client_id"] == "111" and act and act["details"] == "In Hound Dog" and act["state"] == "In the session"
          and act["timestamps"]["start"] > 1e12
          and act["assets"]["large_image"] == "https://cdn.discordapp.com/app-icons/111/abc123.png?size=512"
          and act["party"]["size"][0] == 1, (IPC, act))
    ic = [c for c in calls("PATCH", "/applications/@me") if str((c[2] or {}).get("icon", "")).startswith("data:image/png;base64,")]
    av = [c for c in calls("PATCH", "/users/@me") if str((c[2] or {}).get("avatar", "")).startswith("data:image/png;base64,")]
    import base64 as b64, io
    png = b64.b64decode(ic[0][2]["icon"].split(",", 1)[1]) if ic else b""
    check("D6c. the bot gives the application and itself the ReaSync logo; Rich Presence shows it (from Discord's image server)",
          ic and av and png[:8] == b"\x89PNG\r\n\x1a\n" and png[16:24] == (512).to_bytes(4, "big") * 2, (len(ic), len(av), len(png)))
    # /link
    d_ = interact(2, "1001", "alice_d", {"name": "link"})
    r = reply_to(d_)
    code = r and r["data"]["content"].split("`")[1]
    check("D7. /link answers privately with a code", r and r["data"]["flags"] == 64 and code and len(code) == 6, r)
    rep = admin({"action": "discord_link", "code": "WRONG1", "name": "Alice"})
    check("D8. a wrong link code is refused", rep.get("type") == "error", rep)
    rep = admin({"action": "discord_link", "code": code, "name": "Alice"})
    check("D9. the launcher links it: Alice = @alice_d", rep.get("type") == "ok" and rep.get("user") == "alice_d", rep)
    rep = admin({"action": "discord_link", "code": code, "name": "Mallory"})
    check("D10. ...a code works once", rep.get("type") == "error", rep)
    # request to join
    t1 = time.time()
    d_ = interact(3, "2002", "bob_d", {"custom_id": f"join:{pidA}", "component_type": 2})
    r = reply_to(d_)
    req = [c for c in calls("POST", f"/channels/{tid['Hound Dog']}/messages", t1) if "would like to join" in (c[2] or {}).get("content", "")]
    check("D11. Bob presses Request to join: Alice gets pinged with Approve / Deny, in the project's thread",
          req and "<@1001>" in req[0][2]["content"] and "<@2002>" in req[0][2]["content"] and req[0][2]["allowed_mentions"]["users"] == ["1001"]
          and [b["custom_id"] for b in req[0][2]["components"][0]["components"]] == [f"ok:{pidA}:2002", f"no:{pidA}:2002"], req)
    check("D12. ...and Bob is told (privately) who was asked", r and r["data"]["flags"] == 64 and "alice_d" in r["data"]["content"], r)
    d_ = interact(3, "2002", "bob_d", {"custom_id": f"join:{pidA}"})
    check("D13. asking twice: 'hang on'", "already asked" in (reply_to(d_) or {}).get("data", {}).get("content", ""))
    d_ = interact(3, "3003", "eve_d", {"custom_id": f"ok:{pidA}:2002"})
    check("D14. someone who isn't in the project can't approve", "Only the people" in (reply_to(d_) or {}).get("data", {}).get("content", ""))
    d_ = interact(3, "2002", "bob_d", {"custom_id": f"ok:{pidA}:2002"})
    check("D15. ...nor can Bob approve himself", "Only the people" in (reply_to(d_) or {}).get("data", {}).get("content", ""))
    d_ = interact(3, "1001", "alice_d", {"custom_id": f"ok:{pidA}:2002"})
    r, fu = reply_to(d_), followup_of(d_)
    check("D16. Alice approves: the request message says so, and Bob is pinged with a 'Get my invite' button",
          r and r["type"] == 7 and "approved by <@1001>" in r["data"]["content"] and r["data"]["components"] == []
          and fu and "<@2002>" in fu["content"] and fu["components"][0]["components"][0]["custom_id"] == f"inv:{pidA}:2002", (r, fu))
    d_ = interact(3, "3003", "eve_d", {"custom_id": f"inv:{pidA}:2002"})
    r = reply_to(d_)
    check("D17. someone else pressing Bob's invite button gets nothing", r and codeA not in json.dumps(r) and "someone else" in r["data"]["content"], r)
    d_ = interact(3, "2002", "bob_d", {"custom_id": f"inv:{pidA}:2002"})
    r = reply_to(d_)
    check("D18. Bob gets the invite - only he can see it - and the launcher can read it",
          r and r["data"]["flags"] == 64 and codeA in r["data"]["content"] and scode in r["data"]["content"]
          and rb.parse_project_code(r["data"]["content"]) and rb.parse_server_code(r["data"]["content"]), r)
    # deny, by a server admin, on a project nobody has linked
    t2 = time.time()
    d_ = interact(3, "4004", "carl_d", {"custom_id": f"join:{pidB}"})
    reply_to(d_)
    req = [c for c in calls("POST", f"/channels/{tid['Energy']}/messages", t2) if "would like to join" in (c[2] or {}).get("content", "")]
    check("D19. nobody linked in the project: the request says a server admin can answer", req and "server admin" in req[0][2]["content"], req)
    d_ = interact(3, "5005", "admin_d", {"custom_id": f"no:{pidB}:4004"}, perms=str(0x20))
    r, fu = reply_to(d_), followup_of(d_)
    check("D20. a server admin (Manage Server) declines: Carl is told", r and r["type"] == 7 and "declined" in r["data"]["content"]
          and fu and "<@4004>" in fu["content"] and "wasn't approved" in fu["content"], (r, fu))
    d_ = interact(3, "1001", "alice_d", {"custom_id": f"join:{pidA}"})
    r = reply_to(d_)
    check("D21. Alice (already in it) pressing Request to join just gets the invite again", r and codeA in r["data"]["content"], r)
    d_ = interact(2, "1001", "alice_d", {"name": "projects"})
    r = reply_to(d_)
    check("D22. /projects lists them privately, marking Alice's", r and r["data"]["flags"] == 64 and "Hound Dog" in r["data"]["content"]
          and "you're in it" in r["data"]["content"] and codeA not in r["data"]["content"], r)
    st, s = api("/api/stats")
    check("D23. the dashboard lists who's linked", any(l["name"] == "Alice" and l["user"] == "alice_d" for l in s["discord"]["links"]), s["discord"])
    # hide a project from Discord
    t3 = time.time()
    api("/api/discord_list", {"id": int(pidB), "show": False})
    for _ in range(40):
        if calls("DELETE", f"/channels/{tid['Energy']}", t3): break
        time.sleep(0.25)
    check("D24. 'hide from Discord' deletes its thread", calls("DELETE", f"/channels/{tid['Energy']}", t3))
    # a thread Discord archived (a quiet week) is woken up to update it; a rename renames the thread
    ARCHIVED.add(tid["Hound Dog"]); t4 = time.time()
    api("/api/rename", {"id": int(pidA), "title": "Hound Dog (final)"})
    ok_ = False
    for _ in range(80):
        ren = [c for c in calls("PATCH", f"/channels/{tid['Hound Dog']}", t4) if c[1] == f"/channels/{tid['Hound Dog']}" and (c[2] or {}).get("name")]
        upd = [c for c in calls("PATCH", f"/channels/{tid['Hound Dog']}/messages/", t4) if c[2]["embeds"][0]["title"] == "Hound Dog (final)"]
        if ren and upd and tid["Hound Dog"] not in ARCHIVED: ok_ = True; break
        time.sleep(0.25)
    check("D29. renaming a project renames its thread; an archived thread is woken up to update it", ok_,
          [c[:3] for c in CALLS if c[3] >= t4][:8])
    # Rich Presence switches in the launcher
    n0 = len(IPC["frames"])
    json.dump({"username": "Alice", "discord_show_project": False}, open(f"{ad}/launcher.json", "w"))
    for _ in range(100):
        if len(IPC["frames"]) > n0: break
        time.sleep(0.25)
    act = IPC["frames"][-1][1]["args"]["activity"]
    check("D25. 'with the project's name' off: Discord shows 'In a session'", act and act["details"] == "In a session", act)
    n0 = len(IPC["frames"])
    json.dump({"username": "Alice", "discord_presence": False}, open(f"{ad}/launcher.json", "w"))
    for _ in range(100):
        if len(IPC["frames"]) > n0: break
        time.sleep(0.25)
    time.sleep(1)
    check("D26b. ...the launcher says it's switched off", json.load(open(f"{ad}/status.json")).get("rich_presence") == "switched off")
    check("D26. Rich Presence off: it's cleared", len(IPC["frames"]) > n0 and IPC["frames"][-1][1]["args"]["activity"] is None,
          IPC["frames"][-1] if IPC["frames"] else None)
    js = f"""
const {{ chromium }} = require('{PLAYWRIGHT}');
(async () => {{
  const b = await chromium.launch({{executablePath: '{CHROME}', args: ['--no-sandbox']}});
  const pg = await b.newPage({{viewport: {{width: 1400, height: 1000}}}});
  const errs = []; pg.on('pageerror', e => errs.push(String(e)));
  await pg.goto('http://127.0.0.1:{WEB}/');
  await pg.fill('input[name=password]', '{wpw}'); await pg.press('input[name=password]', 'Enter');
  await pg.waitForSelector('#dinfo a'); await pg.waitForTimeout(600);
  const st = await pg.textContent('#dstate'); const info = await pg.textContent('#dinfo'); const rows = await pg.textContent('#rows');
  const el = await pg.$('#dstate'); await (await el.evaluateHandle(e => e.parentElement.nextElementSibling)).asElement().screenshot({{path: '{ROOT}/discord_card.png'}});
  console.log(JSON.stringify({{st, info, rows, errs}})); await b.close();
}})();"""
    open(f"{ROOT}/pw.js", "w").write(js)
    if not shutil.which("node"):
        print("(no node with Playwright here: the dashboard browser check was skipped)")
    else:
        out = subprocess.run(["node", f"{ROOT}/pw.js"], capture_output=True, text=True, timeout=60)
        try: res = json.loads(out.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError): res = {"errs": [out.stderr[-600:]]}
        check("D28. the dashboard's Discord section: online, the add-bot link, who's linked, show/hide per project",
              not res.get("errs") and "online as ReaSyncBot" in res.get("st", "") and "Add the bot" in res.get("info", "")
              and "Alice = @alice_d" in res.get("info", "") and "show on Discord" in res.get("rows", "") and "hide from Discord" in res.get("rows", ""), res)
    t5 = time.time()
    api("/api/discord", {"token": None, "channel": "556"})
    for _ in range(60):
        if len(calls("POST", "/channels/556/threads", t5)) >= 1 and calls("POST", "/channels/", t5): break
        time.sleep(0.25)
    time.sleep(1.5)
    th = calls("POST", "/channels/556/threads", t5)
    msgs_in = [c for c in calls("POST", "/channels/", t5) if c[1].endswith("/messages") and c[2].get("embeds")]
    check("D30. in a normal text channel: a thread per project, with the project message inside it",
          th and th[0][2].get("type") == 11 and msgs_in and msgs_in[0][1].split("/")[2] in THREADS, ([c[:3] for c in th], [c[1] for c in msgs_in]))
    check("D31. ...and the threads in the old channel are tidied away", calls("DELETE", f"/channels/{tid['Hound Dog']}", t5), [c[:2] for c in calls("DELETE", "/channels/", t5)])
    check("D27. the bot identified once per connection, and no errors in the server log",
          len(GW["identify"]) >= 1 and "interaction failed" not in slog() and "Traceback" not in slog(), slog()[-1500:])
finally:
    for p in procs: p.terminate()
    srv.terminate()
    print(f"\n{sum(results)}/{len(results)} passed")
