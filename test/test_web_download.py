import os as _os
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""The dashboard's 'download': a project's whole folder as a zip, only when logged in, without proxies."""
import glob, http.client, io, json, os, shutil, subprocess, sys, tempfile, time, zipfile
ROOT = os.path.join(tempfile.gettempdir(), "xwebdl"); shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
WEB = 9782
S = [sys.executable, f"{APP}/reasync_server.py", "--data", f"{ROOT}/server", "--port", "9781", "--advertise", "127.0.0.1"]
subprocess.run(S + ["new", "Song: Take 2"], capture_output=True, text=True)
wpw = subprocess.run(S + ["web-password"], capture_output=True, text=True).stdout.strip().split()[-1]
proj = glob.glob(f"{ROOT}/server/projects/*")[0]
os.makedirs(f"{proj}/media", exist_ok=True); os.makedirs(f"{proj}/proxies", exist_ok=True)
audio = os.urandom(3_000_000)
open(f"{proj}/media/vox.wav", "wb").write(audio)
open(f"{proj}/proxies/vox.wav.proxy.opus", "wb").write(b"x" * 100)
srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", str(WEB), "--web-bind", "127.0.0.1"],
                       stdout=open(f"{ROOT}/server.out", "w"), stderr=subprocess.STDOUT)
time.sleep(2)
def get(path, ck=None):
    c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=20)
    c.request("GET", path, headers={"Cookie": ck} if ck else {})
    r = c.getresponse(); return r.status, dict(r.getheaders()), r.read()
ok = []
try:
    st, _, _ = get("/api/download?id=1")
    ok.append(("not logged in: refused", st == 401))
    c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=10)
    c.request("POST", "/login", body=f"password={wpw}", headers={"Content-Type": "application/x-www-form-urlencoded"})
    r = c.getresponse(); r.read(); ck = (r.getheader("Set-Cookie") or "").split(";")[0]
    st, h, body = get("/api/download?id=1", ck)
    ok.append(("logged in: a zip", st == 200 and h.get("Content-Type") == "application/zip"
               and 'filename="Song_ Take 2.zip"' in h.get("Content-Disposition", "")))
    z = zipfile.ZipFile(io.BytesIO(body)); names = z.namelist()
    ok.append((f"...with the project's files ({len(names)})", "Song_ Take 2/project.json" in names and "Song_ Take 2/media/vox.wav" in names))
    ok.append(("...the audio intact", z.read("Song_ Take 2/media/vox.wav") == audio and z.testzip() is None))
    ok.append(("...and no proxies", not any("proxies" in n for n in names)))
    st, _, _ = get("/api/download?id=99", ck)
    ok.append(("an unknown project: 404", st == 404))
    def post(path, body):
        c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=20)
        c.request("POST", path, body=json.dumps(body), headers={"Cookie": ck, "X-ReaSync": "1", "Content-Type": "application/json"})
        r = c.getresponse(); return r.status, json.loads(r.read())
    st, j = post("/api/delete", {"id": 1})
    ok.append(("delete: a project with audio in it needs its title", st == 400 and "type its title" in j.get("error", "")))
    st, j = post("/api/delete", {"id": 1, "confirm": "Song: Take 3"})
    ok.append(("...the wrong title is refused", st == 400 and os.path.isdir(proj)))
    st, j = post("/api/delete", {"id": 1, "confirm": " song:  take 2 "})
    kept = glob.glob(f"{ROOT}/server/projects-deleted/1-*/media/vox.wav")
    ok.append(("...with its title it's deleted, and kept in projects-deleted", st == 200 and not os.path.exists(proj) and bool(kept)))
    st, _, _ = get("/api/download?id=1", ck)
    ok.append(("...and it's gone from the server", st == 404))
finally:
    srv.terminate()
for k, v in ok: print("PASS" if v else "FAIL", k)
print(f"{sum(v for _, v in ok)}/{len(ok)} passed")
sys.exit(0 if all(v for _, v in ok) else 1)
