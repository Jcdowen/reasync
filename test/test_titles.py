import os as _os, ctypes.util as _cu
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""Codes are never taken as project titles; empty mistakes can be deleted from the dashboard."""
import hashlib, hmac, http.client, json, os, shutil, socket, subprocess, sys, time
ROOT = "/tmp/xtitles"; NEW = APP
shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
results = []
def check(label, cond, detail=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"\n     {detail}"))
sys.path.insert(0, NEW)
import reasync_bridge as rb
WEB = 9622
S = [sys.executable, f"{NEW}/reasync_server.py", "--data", f"{ROOT}/server", "--port", "9621", "--advertise", "127.0.0.1"]
pcode = subprocess.run(S + ["new", "Hound Dog"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
wpw = subprocess.run(S + ["web-password"], capture_output=True, text=True).stdout.strip()
r = subprocess.run(S + ["new", pcode], capture_output=True, text=True)
check("T0. the command line refuses a code as a title", r.returncode != 0 and "Join" in (r.stderr + r.stdout), r)
srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", str(WEB)], stdout=open(f"{ROOT}/server.out", "w"), stderr=subprocess.STDOUT)
time.sleep(1)
def admin(req):
    sc = rb.parse_server_code(scode)
    s = socket.create_connection(("127.0.0.1", 9621), timeout=5); f = s.makefile("rwb")
    ch = json.loads(f.readline())
    s.sendall((json.dumps(dict(req, type="admin", key_mac=hmac.new(sc[2].encode(), ch["nonce"].encode(), hashlib.sha256).hexdigest())) + "\n").encode())
    rep = json.loads(f.readline() or b"{}"); s.close(); return rep
def login():
    c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=10)
    c.request("POST", "/login", body=f"password={wpw}", headers={"Content-Type": "application/x-www-form-urlencoded"})
    r = c.getresponse(); r.read(); return r.getheader("Set-Cookie").split(";")[0]
def api(path, body=None, ck=None):
    c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=10)
    if body is None: c.request("GET", path, headers={"Cookie": ck})
    else: c.request("POST", path, body=json.dumps(body), headers={"Cookie": ck, "X-ReaSync": "1", "Content-Type": "application/json"})
    r = c.getresponse(); return r.status, json.loads(r.read())
try:
    rep = admin({"action": "new_project", "project_name": pcode, "by": "alice"})
    check("T1. an older launcher pasting the code into 'New project' gets an error, not a project", rep.get("type") == "error" and "Join" in rep.get("error", ""), rep)
    rep = admin({"action": "new_project", "project_name": f"Join my ReaSync project - project code: {pcode}", "by": "bob"})
    check("T2. ...the whole invite too", rep.get("type") == "error", rep)
    rep = admin({"action": "new_project", "project_name": scode, "by": "bob"})
    check("T3. ...or the server code", rep.get("type") == "error", rep)
    rep = admin({"action": "new_project", "project_name": "ZZZZ-ZZZZ-ZZZZZ", "by": "bob"})
    check("T4. ...or anything written like a project code", rep.get("type") == "error", rep)
    rep = admin({"action": "new_project", "project_name": "Extraordinary", "by": "bob"})
    check("T5. a normal title (even one long word) is fine", rep.get("type") == "project_created", rep)
    ck = login()
    st, j = api("/api/new", {"title": pcode}, ck)
    check("T6. the dashboard refuses a code as a title", st == 400, (st, j))
    st, j = api("/api/new", {"title": "Oops"}, ck); oops = j["id"]
    st, s = api("/api/stats", ck=ck); ids = {p["name"]: p["id"] for p in s["projects"]}
    hound = ids["Hound Dog"]
    os.makedirs(f"{ROOT}/server/projects/{hound}/media", exist_ok=True)
    st_ = json.load(open(f"{ROOT}/server/projects/{hound}/state.json")) if os.path.exists(f"{ROOT}/server/projects/{hound}/state.json") else {}
    st, j = api("/api/delete", {"id": oops}, ck)
    check("T7. an empty project can be deleted", st == 200, (st, j))
    st, s = api("/api/stats", ck=ck)
    check("T8. ...it's gone from the list, and kept on the server", "Oops" not in [p["name"] for p in s["projects"]]
          and any(d.startswith(f"{oops}-") for d in os.listdir(f"{ROOT}/server/projects-deleted")), [p["name"] for p in s["projects"]])
    open(f"{ROOT}/server/projects/{hound}/media/a.wav", "wb").write(b"x")
    st, j = api("/api/delete", {"id": hound}, ck)
    check("T9. a project with work in it needs its title typed to be deleted", st == 400 and "type its title" in j.get("error", ""), (st, j))
    st, j = api("/api/delete", {"id": hound, "confirm": "hound  DOG"}, ck)
    check("T9b. ...and with its title it's deleted (kept in projects-deleted)", st == 200
          and any(d.startswith(f"{hound}-") and os.path.exists(f"{ROOT}/server/projects-deleted/{d}/media/a.wav")
                  for d in os.listdir(f"{ROOT}/server/projects-deleted")), (st, j))
    st, j = api("/api/new", {"title": "Next"}, ck)
    check("T10. a deleted project's number is never reused (its old code can't open the new one)", j["id"] > oops, j)
finally:
    srv.terminate()
    print(f"\n{sum(results)}/{len(results)} passed")
