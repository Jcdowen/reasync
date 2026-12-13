import os as _os, ctypes.util as _cu
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""The launcher updates ReaSync itself, from the server (checked, verified, never older)."""
import json, os, shutil, socket, subprocess, sys, threading, time
ROOT = "/tmp/lupd"; NEW = APP
shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
results = []
def check(label, cond, detail=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"\n     {detail}"))
sys.path.insert(0, NEW)
import reasync_bridge as rb
S = [sys.executable, f"{NEW}/reasync_server.py", "--data", f"{ROOT}/server", "--port", "9571", "--advertise", "127.0.0.1"]
subprocess.run(S + ["new", "X"], capture_output=True)
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
# the server hands out a newer ReaSync (9.9) from its data/client folder
cl = f"{ROOT}/server/client"; shutil.copytree(NEW, cl, ignore=shutil.ignore_patterns("__pycache__", "server", "windows"))
for fn, a in (("reasync_bridge.py", f'VERSION = "{rb.VERSION}"'), ("ReaSync.lua", f'local VERSION = "{rb.VERSION}"')):
    t = open(f"{cl}/{fn}").read(); assert a in t; open(f"{cl}/{fn}", "w").write(t.replace(a, a.replace(rb.VERSION, "9.9")))
srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", "0"], stdout=open(f"{ROOT}/server.log", "w"), stderr=subprocess.STDOUT)
time.sleep(1)
try:
    import reasync_launcher as LA
    from pathlib import Path
    inst = Path(f"{ROOT}/install"); shutil.copytree(NEW, inst, ignore=shutil.ignore_patterns("__pycache__", "server", "windows"))
    LA.BASE = Path(f"{ROOT}/res/ReaSync"); LA.BASE.mkdir(parents=True); LA.PIDFILE = LA.BASE / "bridge.pid"
    cfg = {"server_code": scode, "server": ""}
    info = LA.check_update(cfg)
    check("LU1. the launcher sees the server's newer ReaSync", info and info["version"] == "9.9", info and info.get("version"))
    ver, files = LA.download_update(cfg)
    check("LU2. downloads it - only ReaSync's own files, each checked", ver == "9.9" and set(files) <= set(rb.UPDATE_FILES) and "reasync_launcher.py" in files)
    ok, msg = LA.apply_update(files, folder=inst)
    check("LU3. installs it (old files backed up)", ok and 'VERSION = "9.9"' in open(inst / "reasync_bridge.py").read()
          and (LA.BASE / ".reasync_backup" / "reasync_bridge.py").exists(), msg)
    # a launcher from before 1.3.0 (it refuses updates with files it doesn't know, and doesn't say what it knows)
    import zipfile
    zipfile.ZipFile(REPO + "/test/fixtures/ReaSync-1.2.8.zip").extractall(f"{ROOT}/old128")
    old_inst = f"{ROOT}/old_inst"; shutil.copytree(f"{ROOT}/old128/ReaSync", old_inst)
    step = f"""
import sys, json, shutil
from pathlib import Path
sys.path.insert(0, sys.argv[1]); import reasync_launcher as LA
LA.BASE = Path(sys.argv[2]); LA.BASE.mkdir(parents=True, exist_ok=True); LA.PIDFILE = LA.BASE / "bridge.pid"
cfg = {{"server_code": "{scode}", "server": ""}}
try:
    info = LA.check_update(cfg)
    if not info: print(json.dumps({{"offered": False}})); raise SystemExit
    ver, files = LA.download_update(cfg)
    ok, msg = LA.apply_update(files, folder=Path(sys.argv[1]))
    print(json.dumps({{"offered": True, "ver": ver, "files": sorted(files), "ok": ok}}))
except Exception as e:
    print(json.dumps({{"error": str(e)}}))
"""
    open(f"{ROOT}/step.py", "w").write(step)
    run = lambda: json.loads(subprocess.run([sys.executable, f"{ROOT}/step.py", old_inst, f"{ROOT}/res_old"], capture_output=True, text=True).stdout.strip().splitlines()[-1])
    r1 = run()
    check("LU6. a 1.2.8 launcher updates without 'unexpected file' - it gets only files it knows",
          r1.get("ok") and r1.get("ver") == "9.9" and "reasync_discord.py" not in r1["files"], r1)
    r2 = run()
    check("LU7. ...then, on its new version, it notices the missing file and fetches it",
          r2.get("ok") and "reasync_discord.py" in r2["files"] and os.path.isfile(f"{old_inst}/reasync_discord.py"), r2)
    r3 = run()
    check("LU8. ...and after that there's nothing more to fetch", r3.get("offered") is False, r3)
    # a fake server that doesn't know the server code's secret can't push anything
    fake = socket.socket(); fake.bind(("127.0.0.1", 9572)); fake.listen(1)
    def serve():
        c, _ = fake.accept(); f = c.makefile("rwb")
        f.write((json.dumps({"type": "challenge", "nonce": "abc", "proto": rb.PROTO}) + "\n").encode()); f.flush()
        f.readline()
        f.write((json.dumps({"type": "update_info", "proof": "0" * 64, "version": "99.0", "files": []}) + "\n").encode()); f.flush()
        time.sleep(0.5); c.close()
    threading.Thread(target=serve, daemon=True).start()
    try:
        LA.check_update(dict(cfg, server="127.0.0.1:9572")); refused = False
    except ConnectionError as e:
        refused = "prove" in str(e)
    check("LU4. an impostor server (doesn't know the secret) is refused", refused)
    # never older
    info_same = LA.check_update(dict(cfg)) if False else None
    for fn in ("reasync_bridge.py",):
        t = open(f"{cl}/{fn}").read(); open(f"{cl}/{fn}", "w").write(t.replace('VERSION = "9.9"', 'VERSION = "0.1"'))
    srv.terminate(); srv.wait()
    srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", "0"], stdout=open(f"{ROOT}/server.log", "a"), stderr=subprocess.STDOUT)
    time.sleep(1)
    check("LU5. an older version on the server is never offered", LA.check_update(cfg) is None)
finally:
    srv.terminate()
    print(f"\n{sum(results)}/{len(results)} passed")
