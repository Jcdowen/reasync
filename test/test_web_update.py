import os as _os, ctypes.util as _cu
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""Updating ReaSync by dropping the release .zip on the web dashboard."""
import hashlib, hmac, http.client, io, json, os, re, shutil, socket, subprocess, sys, time, zipfile
ROOT = "/tmp/wupd"; NEW = APP
shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
results = []
def check(label, cond, detail=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"\n     {detail}"))
sys.path.insert(0, NEW)
import reasync_bridge as rb
OPT = f"{ROOT}/opt"; shutil.copytree(NEW, OPT, ignore=shutil.ignore_patterns("__pycache__", "windows"))
DATA = f"{ROOT}/data"; PORT, WEB = 9591, 9592
S = [sys.executable, f"{OPT}/reasync_server.py", "--data", DATA, "--port", str(PORT), "--advertise", "127.0.0.1"]
pcode = subprocess.run(S + ["new", "Song"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
wpw = subprocess.run(S + ["web-password"], capture_output=True, text=True).stdout.strip()
def start():
    return subprocess.Popen(S + ["run", "--no-upnp", "--web-port", str(WEB)], stdout=open(f"{ROOT}/server.log", "a"), stderr=subprocess.STDOUT)
def log(): return open(f"{ROOT}/server.log").read()
srv = start(); time.sleep(1.2)

def login():
    c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=10)
    c.request("POST", "/login", body=f"password={wpw}", headers={"Content-Type": "application/x-www-form-urlencoded"})
    r = c.getresponse(); r.read()
    return r.getheader("Set-Cookie").split(";")[0]
def call(method, path, body=b"", cookie=None, hdr=True):
    c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=30)
    h = {"Content-Type": "application/zip"}
    if cookie: h["Cookie"] = cookie
    if hdr: h["X-ReaSync"] = "1"
    c.request(method, path, body=body, headers=h)
    r = c.getresponse(); d = r.read()
    try: return r.status, json.loads(d)
    except ValueError: return r.status, {}

def release(ver, server=True, top="ReaSync/", tweak=None, extra=()):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for fn in sorted(os.listdir(NEW)):
            p = f"{NEW}/{fn}"
            if not os.path.isfile(p) or (not server and fn in ("reasync_server.py", "reasync_web.py")): continue
            b = open(p, "rb").read()
            if fn == "reasync_bridge.py": b = b.replace(f'VERSION = "{rb.VERSION}"'.encode(), f'VERSION = "{ver}"'.encode())
            if fn == "ReaSync.lua": b = b.replace(f'local VERSION = "{rb.VERSION}"'.encode(), f'local VERSION = "{ver}"'.encode())
            if tweak: b = tweak(fn, b)
            z.writestr(top + fn, b)
        for name, b in extra: z.writestr(name, b)
    return buf.getvalue()

# someone connected on an old ReaSync
def connect_old():
    pid, pw = rb.parse_project_code(pcode)
    s = socket.create_connection(("127.0.0.1", PORT), timeout=5); f = s.makefile("rwb")
    ch = json.loads(f.readline())
    s.sendall((json.dumps({"type": "hello", "proto": rb.PROTO, "name": "Olda", "project": pid, "version": "1.0", "build": "old",
                         "mac": hmac.new(pw.encode(), ch["nonce"].encode(), hashlib.sha256).hexdigest()}) + "\n").encode())
    return s
def offers(s, secs=4):
    got, end, buf = [], time.time() + secs, b""
    s.settimeout(0.3)
    while time.time() < end:
        try: d = s.recv(1 << 20)
        except (socket.timeout, OSError): continue
        if not d: break
        buf += d
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            try: m = json.loads(line)
            except ValueError: continue
            if m.get("type") == "update_available": got.append(m["version"])
    return got
try:
    ck = login()
    st, _ = call("POST", "/api/update", release("9.8.0"))
    check("WU1. not logged in: refused", st == 401, st)
    st, _ = call("POST", "/api/update", release("9.8.0"), ck, hdr=False)
    check("WU2. without the dashboard's own header (another website): refused", st == 403, st)
    st, j = call("POST", "/api/update", release("0.5"), ck)
    check("WU3. an older version is refused (updates only go forwards)", st == 400 and "forwards" in j.get("error", ""), (st, j))
    st, j = call("POST", "/api/update", b"not a zip at all", ck)
    check("WU4. something that isn't a zip is refused", st == 400 and "zip" in j.get("error", ""), (st, j))
    st, j = call("POST", "/api/update", release("9.8.0", tweak=lambda fn, b: b.replace(b'local VERSION = "9.8.0"', b'local VERSION = "9.7"') if fn == "ReaSync.lua" else b), ck)
    check("WU5. mismatched versions inside are refused", st == 400 and "match" in j.get("error", ""), (st, j))

    s_old = connect_old(); first = offers(s_old, 2)
    evil = [("ReaSync/../evil.py", b"x"), ("/tmp/wupd/abs.txt", b"x"), ("ReaSync/sub/deep.lua", b"x"), ("ReaSync/.hidden", b"x"),
            ("ReaSync/random_other.exe", b"MZ")]
    st, j = call("POST", "/api/update", release("9.8.0", server=False, extra=evil), ck)
    check("WU6. a client-only release installs: offered to everyone, the server keeps running its own code",
          st == 200 and j.get("version") == "9.8.0" and j.get("server") is False and srv.poll() is None, (st, j))
    got = offers(s_old, 3)
    check("WU7. someone connected on an old version is offered it straight away", "9.8.0" in got, (first, got))
    cl = f"{DATA}/client"
    check("WU8. only ReaSync's own files land, only in the client folder (no paths, no extras)",
          not os.path.exists(f"{ROOT}/evil.py") and not os.path.exists(f"{ROOT}/abs.txt") and not os.path.exists(f"{DATA}/evil.py")
          and set(os.listdir(cl)) <= set(rb.UPDATE_FILES) and "ReaSync.lua" in os.listdir(cl), sorted(os.listdir(cl)))
    st, j = call("POST", "/api/update", release("9.8.0"), ck)
    check("WU9. the same version again is refused", st == 400, (st, j))
    st, j = call("POST", "/api/update", release("9.9.0", tweak=lambda fn, b: b + b"\ndef broken(:\n" if fn == "reasync_server.py" else b), ck)
    check("WU10. a release with a broken server file is refused, nothing changes",
          st == 400 and "broken" in j.get("error", "") and 'VERSION = "9.8.0"' in open(f"{cl}/reasync_bridge.py").read(), (st, j))

    pid0 = srv.pid
    st, j = call("POST", "/api/update", release("9.9.0", top=""), ck)   # (files at the top of the zip works too)
    check("WU11. a full release installs and the server restarts into it", st == 200 and j.get("server") is True, (st, j))
    time.sleep(5)
    st, stats = call("GET", "/api/stats", cookie=ck)   # (still logged in after the restart)
    check("WU12. ...the server now runs 9.9.0 (same process, so systemd doesn't notice) and offers 9.9.0",
          srv.poll() is None and srv.pid == pid0 and stats.get("server_version") == "9.9.0" and stats.get("version") == "9.9.0",
          (srv.poll(), stats.get("server_version"), stats.get("version"), log()[-1500:]))
    check("WU13. ...projects are still there", any(p["name"] == "Song" for p in stats.get("projects", [])))
    time.sleep(10.5)
    check("WU14. once it has run for a bit, it's marked as starting fine", not os.path.exists(f"{DATA}/server/.booting"))

    # a release whose server won't start: it's set aside and the previous one comes back
    bad = release("9.9.1", tweak=lambda fn, b: b.replace(b"\nimport argparse\n", b'\nraise SystemExit("boom")\nimport argparse\n', 1)
                  if fn == "reasync_server.py" else b)
    st, j = call("POST", "/api/update", bad, ck)
    check("WU15. (a release with a server that can't start is accepted - it's valid Python)", st == 200, (st, j))
    for _ in range(30):
        if srv.poll() is not None: break
        time.sleep(0.2)
    check("WU16. ...it dies on start", srv.poll() is not None)
    srv = start(); time.sleep(3)   # what systemd does: start the installed one again
    ck = login(); st, stats = call("GET", "/api/stats", cookie=ck)
    check("WU17. restarted, the broken one is set aside and 9.9.0 runs again",
          srv.poll() is None and stats.get("server_version") == "9.9.0" and os.path.isdir(f"{DATA}/server.failed-9.9.1")
          and "didn't start" in log(), (stats.get("server_version"), log()[-800:]))
    # the installer puts a newer version in /opt: that wins over the uploaded copy
    for fn in ("reasync_bridge.py",):
        t = open(f"{OPT}/{fn}").read(); open(f"{OPT}/{fn}", "w").write(t.replace(f'VERSION = "{rb.VERSION}"', 'VERSION = "10.0"'))
    t = open(f"{OPT}/ReaSync.lua").read(); open(f"{OPT}/ReaSync.lua", "w").write(t.replace(f'local VERSION = "{rb.VERSION}"', 'local VERSION = "10.0"'))
    srv.terminate(); srv.wait(); srv = start(); time.sleep(2)
    ck = login(); st, stats = call("GET", "/api/stats", cookie=ck)
    check("WU18. a newer version installed with the installer wins over an uploaded one",
          stats.get("server_version") == "10.0" and stats.get("version") == "10.0", (stats.get("server_version"), stats.get("version")))
finally:
    srv.terminate()
    print(f"\n{sum(results)}/{len(results)} passed")
