import os as _os
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""Deleting projects: the person who made one deletes it from the launcher (with a backup zip first);
the admin deletes any project on the dashboard (people in it are disconnected; 'backup first' deletes
only once the zip has been sent). New projects can be hidden from Discord from the start."""
import glob, hashlib, hmac, http.client, io, json, os, shutil, socket, subprocess, sys, tempfile, time, zipfile
ROOT = os.path.join(tempfile.gettempdir(), "xdelete"); shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
os.environ["APPDATA"] = os.environ["HOME"] = os.environ["XDG_CONFIG_HOME"] = f"{ROOT}/home"; os.makedirs(f"{ROOT}/home", exist_ok=True)
sys.path.insert(0, APP)
import reasync_bridge as rb
import reasync_launcher as L
from pathlib import Path
L.BASE = Path(f"{ROOT}/base"); L.BASE.mkdir()
(L.BASE / "config.json").write_text(json.dumps({"media_root": f"{ROOT}/sessions"}))
PORT, WEB = 9801, 9802
S = [sys.executable, f"{APP}/reasync_server.py", "--data", f"{ROOT}/server", "--port", str(PORT), "--advertise", "127.0.0.1"]
old_code = subprocess.run(S + ["new", "Old Song"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
wpw = subprocess.run(S + ["web-password"], capture_output=True, text=True).stdout.strip().split()[-1]
srv = subprocess.Popen(S + ["run", "--no-upnp", "--no-proxies", "--web-port", str(WEB), "--web-bind", "127.0.0.1"],
                       stdout=open(f"{ROOT}/server.out", "w"), stderr=subprocess.STDOUT)
time.sleep(2)
cfg = {"server_code": scode}
ok = []
def meta(pid): return json.load(open(glob.glob(f"{ROOT}/server/projects/{pid}/project.json")[0]))
def join(code, name):
    """A bare client in the project (plain connection, like a pre-1.4 bridge)."""
    pid, pw = rb.parse_project_code(code)[:2]
    s = socket.create_connection(("127.0.0.1", PORT), timeout=5); f = s.makefile("rwb")
    ch = json.loads(f.readline())
    s.sendall((json.dumps({"type": "hello", "proto": rb.PROTO, "project": pid, "name": name,
                           "mac": hmac.new(pw.encode(), ch["nonce"].encode(), hashlib.sha256).hexdigest()}) + "\n").encode())
    return s, f, json.loads(f.readline() or b"{}")
try:
    # ---- making: hidden from Discord, with an owner token
    name, code, owner = L.create_project(cfg, "Hidden Song", "Robin", discord=False)
    pid = rb.parse_project_code(code)[0]
    ok.append(("a new project can be hidden from Discord from the start", meta(pid).get("discord") is False))
    ok.append(("...and its maker gets an owner token (the server keeps only its hash)",
               len(owner) == 32 and meta(pid)["owner"] == hashlib.sha256(owner.encode()).hexdigest() and owner not in json.dumps(meta(pid))))
    n2, code2, own2 = L.create_project(cfg, "Shown Song", "Robin")
    ok.append(("shown on Discord by default", meta(rb.parse_project_code(code2)[0]).get("discord", True) is True))
    # ---- who may delete
    _, pres = L.presence(cfg, [code, old_code], {code: owner}, "Jack")
    ok.append(("presence: 'mine' for the project whose owner token we hold", pres[code]["mine"] is True and pres[old_code]["mine"] is False))
    _, pres = L.presence(cfg, [code], {}, "Robin")
    ok.append(("...not for someone with the code and the same name but no token", pres[code]["mine"] is False))
    try:
        L.project_admin(cfg, code, {"action": "delete_project", "confirm": "Hidden Song", "by": "Mallory"})
        refused = False
    except ConnectionError as e:
        refused = "only the person who made" in str(e)
    ok.append(("someone else with the code can't delete it", refused and os.path.isdir(f"{ROOT}/server/projects/{pid}")))
    # ---- backup, then delete (as the helper does)
    local = Path(f"{ROOT}/sessions/Hidden Song"); (local / "Audio").mkdir(parents=True); (local / "ReaSync Proxies").mkdir()
    (local / "Hidden Song.rpp").write_text("<REAPER_PROJECT\n>"); (local / "Audio/vox.wav").write_bytes(b"v" * 5000)
    (local / "ReaSync Proxies/big.wav.proxy.opus").write_bytes(b"p" * 10)
    media = Path(f"{ROOT}/server/projects/{pid}/media"); (media / "vox.wav").write_bytes(b"v" * 5000)
    (media / "big.wav").write_bytes(os.urandom(300_000))
    proj = {"name": "Hidden Song", "code": code, "owner": owner}
    dest = Path(f"{ROOT}/backup.zip")
    L.save_backup(cfg, proj, dest)
    z = zipfile.ZipFile(dest); names = z.namelist()
    ok.append(("the backup has your folder (the .rpp and audio, no proxies)", "Hidden Song/Hidden Song.rpp" in names
               and "Hidden Song/Audio/vox.wav" in names and not any("Proxies" in n for n in names)))
    ok.append(("...and the server's copy: the originals you don't have, its state", z.read("Hidden Song/Server copy/media/big.wav") == (media / "big.wav").read_bytes()
               and "Hidden Song/Server copy/project.json" in names and "Hidden Song/Server copy/media/vox.wav" not in names, names))
    try:
        L.project_admin(cfg, code, {"action": "delete_project", "confirm": "wrong", "by": "Robin"}, owner=owner)
        refused = False
    except ConnectionError as e:
        refused = "type its title" in str(e)
    ok.append(("a project with work in it needs its title", refused))
    bob = join(code, "bob")
    L.project_admin(cfg, code, {"action": "delete_project", "confirm": "hidden song", "by": "Robin"}, owner=owner)
    ok.append(("its maker deletes it with its title; it's kept in projects-deleted", not os.path.isdir(f"{ROOT}/server/projects/{pid}")
               and glob.glob(f"{ROOT}/server/projects-deleted/{pid}-*/media/big.wav")))
    bob[0].settimeout(5); got = b""
    try:
        while True:
            b = bob[0].recv(65536)
            if not b: break
            got += b
    except OSError:
        pass
    ok.append(("someone in it is told it was deleted, and disconnected", b"was deleted from the server" in got))
    fails_before = open(f"{ROOT}/server.out").read().count("codes wrong")
    _, _, rep = join(code, "bob")
    ok.append(("coming back: 'that project was deleted' (not counted as a wrong code)", "deleted" in rep.get("error", "")))
    _, pres = L.presence(cfg, [old_code], {}, "command line")
    ok.append(("a project made on the server itself (command line) has no owner: only the admin deletes it", pres[old_code]["mine"] is False))
    # ---- the dashboard: any project, a backup first
    c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=10)
    c.request("POST", "/login", body=f"password={wpw}", headers={"Content-Type": "application/x-www-form-urlencoded"})
    r = c.getresponse(); r.read(); ck = (r.getheader("Set-Cookie") or "").split(";")[0]
    def post(path, body):
        c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=20)
        c.request("POST", path, body=json.dumps(body), headers={"Cookie": ck, "X-ReaSync": "1", "Content-Type": "application/json"})
        r = c.getresponse(); return r.status, json.loads(r.read())
    def get(path):
        c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=20)
        c.request("GET", path, headers={"Cookie": ck}); r = c.getresponse(); return r.status, r.read()
    oid = rb.parse_project_code(old_code)[0]
    om = Path(f"{ROOT}/server/projects/{oid}/media"); om.mkdir(exist_ok=True); (om / "take.wav").write_bytes(b"t" * 1000)
    alice = join(old_code, "alice")
    st, j = post("/api/delete", {"id": oid, "confirm": "nope", "backup": True})
    ok.append(("dashboard: 'backup first' still checks the title", st == 400))
    st, j = post("/api/delete", {"id": oid, "confirm": "Old Song", "backup": True})
    ticket = j.get("ticket", "")
    ok.append(("...a right title gives a short-lived ticket, and deletes nothing yet", st == 200 and ticket and os.path.isdir(f"{ROOT}/server/projects/{oid}")))
    st, _ = get(f"/api/download?id={oid}&ticket=forged")
    ok.append(("a forged ticket deletes nothing", st == 403 and os.path.isdir(f"{ROOT}/server/projects/{oid}")))
    st, body = get(f"/api/download?id={oid}&ticket={ticket}")
    time.sleep(0.5)
    zz = zipfile.ZipFile(io.BytesIO(body))
    ok.append(("the backup downloads, then the project is deleted - even with someone in it",
               st == 200 and "Old Song/media/take.wav" in zz.namelist() and not os.path.isdir(f"{ROOT}/server/projects/{oid}")))
    st, _ = get(f"/api/download?id={oid}&ticket={ticket}")
    ok.append(("a ticket works once", st == 404))
finally:
    srv.terminate()
for k, v, *_ in ok: print("PASS" if v else "FAIL", k)
for k, v, *e in ok:
    if not v and e: print("   ", str(e[0])[:500])
print(f"{sum(bool(v) for _, v, *_ in ok)}/{len(ok)} passed")
sys.exit(0 if all(v for _, v, *_ in ok) else 1)
