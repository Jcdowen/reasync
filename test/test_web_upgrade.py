import os as _os
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""The dashboard's Upgrade button: the server finds the newest GitHub release and installs it itself.
GitHub is stood in for by a local web server (REASYNC_LATEST_URL / REASYNC_RELEASE_ZIP_URL)."""
import http.client, http.server, io, json, os, shutil, subprocess, sys, tempfile, threading, time, zipfile
ROOT = os.path.join(tempfile.gettempdir(), "xwupg"); shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
sys.path.insert(0, APP)
import reasync_bridge as rb
results = []
def check(label, cond, detail=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"\n     {detail}"))

def release(ver, inner=None):
    """A full release zip claiming to be <ver> (the versions inside say <inner>, if given)."""
    inner = inner or ver
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for fn in sorted(os.listdir(APP)):
            p = f"{APP}/{fn}"
            if not os.path.isfile(p):
                continue
            b = open(p, "rb").read()
            if fn == "reasync_bridge.py": b = b.replace(f'VERSION = "{rb.VERSION}"'.encode(), f'VERSION = "{inner}"'.encode())
            if fn == "ReaSync.lua": b = b.replace(f'local VERSION = "{rb.VERSION}"'.encode(), f'local VERSION = "{inner}"'.encode())
            z.writestr("ReaSync/" + fn, b)
    return buf.getvalue()

# --- "GitHub"
GH = {"latest": "9.8.0", "zips": {}, "down": False}
class Hub(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if GH["down"]:
            self.send_response(503); self.send_header("Content-Length", "0"); self.end_headers(); return
        if self.path == "/latest":
            body, code = json.dumps({"tag_name": "v" + GH["latest"]}).encode(), 200
        elif self.path.startswith("/ReaSync-") and self.path[len("/ReaSync-"):-4] in GH["zips"]:
            body, code = GH["zips"][self.path[len("/ReaSync-"):-4]], 200
        else:
            body, code = b"Not Found", 404
        self.send_response(code); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
hub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hub); threading.Thread(target=hub.serve_forever, daemon=True).start()
HUB = f"http://127.0.0.1:{hub.server_address[1]}"

OPT = f"{ROOT}/opt"; shutil.copytree(APP, OPT, ignore=shutil.ignore_patterns("__pycache__", "windows", "*.exe"))
DATA = f"{ROOT}/data"; PORT, WEB = 9595, 9596
env = dict(os.environ, REASYNC_LATEST_URL=HUB + "/latest", REASYNC_RELEASE_ZIP_URL=HUB + "/ReaSync-{version}.zip")
S = [sys.executable, f"{OPT}/reasync_server.py", "--data", DATA, "--port", str(PORT), "--advertise", "127.0.0.1"]
subprocess.run(S + ["new", "Song"], capture_output=True, text=True, env=env)
wpw = subprocess.run(S + ["web-password"], capture_output=True, text=True, env=env).stdout.strip()
srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", str(WEB)], env=env,
                       stdout=open(f"{ROOT}/server.log", "a"), stderr=subprocess.STDOUT)

def login():
    for _ in range(40):
        try:
            c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=10)
            c.request("POST", "/login", body=f"password={wpw}", headers={"Content-Type": "application/x-www-form-urlencoded"})
            r = c.getresponse(); r.read()
            return r.getheader("Set-Cookie").split(";")[0]
        except (OSError, AttributeError):
            time.sleep(0.25)
def call(method, path, body=None, cookie=None, hdr=True):
    c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=90)
    h = {"Content-Type": "application/json"}
    if cookie: h["Cookie"] = cookie
    if hdr: h["X-ReaSync"] = "1"
    c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
    r = c.getresponse(); d = r.read()
    try: return r.status, json.loads(d)
    except ValueError: return r.status, d
try:
    ck = login()
    st, page = call("GET", "/", cookie=ck)
    page = page.decode() if isinstance(page, bytes) else ""
    check("UG1. the dashboard has an Upgrade button, not the zip drop zone",
          'id="upgrade"' in page and 'id="drop"' not in page and "ReaSync-x.y.z.zip" not in page)
    st, j = call("GET", "/api/latest", cookie=ck)
    check("UG2. it asks GitHub for the newest version", st == 200 and j.get("latest") == "9.8.0" and j.get("current") == rb.VERSION, (st, j))
    st, _ = call("POST", "/api/upgrade", {"version": "9.8.0"})
    check("UG3. not logged in: refused", st == 401, st)
    st, _ = call("POST", "/api/upgrade", {"version": "9.8.0"}, ck, hdr=False)
    check("UG4. without the dashboard's own header (another website): refused", st == 403, st)
    st, j = call("POST", "/api/upgrade", {"version": "0.5"}, ck)
    check("UG5. an older version is refused", st == 400 and "already has" in j.get("error", ""), (st, j))
    st, j = call("POST", "/api/upgrade", {"version": "9.8.0"}, ck)
    check("UG6. a version GitHub has no zip for: a plain error", st == 400 and "no ReaSync 9.8.0" in j.get("error", ""), (st, j))
    GH["zips"]["9.8.0"] = release("9.8.0", inner="9.7.5")
    st, j = call("POST", "/api/upgrade", {"version": "9.8.0"}, ck)
    check("UG7. a download that isn't the version it should be is refused", st == 400 and "isn't ReaSync 9.8.0" in j.get("error", ""), (st, j))
    check("UG8. ...and nothing was installed", not os.path.exists(f"{DATA}/client/reasync_bridge.py")
          or 'VERSION = "9.7.5"' not in open(f"{DATA}/client/reasync_bridge.py").read())
    GH["zips"]["9.8.0"] = release("9.8.0")
    st, j = call("POST", "/api/upgrade", {"version": "9.8.0"}, ck)
    check("UG9. Upgrade: the server downloads the release, installs it and restarts into it",
          st == 200 and j.get("version") == "9.8.0" and j.get("server") is True, (st, j))
    time.sleep(5)
    if os.name == "nt" and srv.poll() is not None:   # (Windows can't restart in place: start it again, as Docker would)
        srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", str(WEB)], env=env,
                               stdout=open(f"{ROOT}/server.log", "a"), stderr=subprocess.STDOUT)
    ck = login()
    st, stats = call("GET", "/api/stats", cookie=ck)
    check("UG10. ...it now runs 9.8.0 and offers 9.8.0 to everyone",
          isinstance(stats, dict) and stats.get("server_version") == "9.8.0" and stats.get("version") == "9.8.0"
          and any(p["name"] == "Song" for p in stats.get("projects", [])),
          (stats if not isinstance(stats, dict) else (stats.get("server_version"), stats.get("version")), open(f"{ROOT}/server.log").read()[-1500:]))
    st, j = call("GET", "/api/latest", cookie=ck)
    check("UG11. ...and is up to date", j.get("latest") == "9.8.0" and j.get("current") == "9.8.0", j)
    st, j = call("POST", "/api/upgrade", {"version": "9.8.0"}, ck)
    check("UG12. the same version again is refused", st == 400, (st, j))
    check("UG13. no download is left lying around", not os.path.exists(f"{DATA}/update.zip.part"))
finally:
    srv.terminate()
    try:
        srv.wait(10)
    except subprocess.TimeoutExpired:
        srv.kill()
    hub.shutdown()
    if os.name == "nt":   # (a server that restarted itself on Windows runs on as its own process)
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*xwupg*reasync_server.py*' } | "
                        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"], capture_output=True)
print(f"{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
