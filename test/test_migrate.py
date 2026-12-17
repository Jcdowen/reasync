import os as _os, ctypes.util as _cu
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""0.3 client -> temp migration bridge (9339-style) -> update -> moves to the 1.0 server by itself."""
import json, os, shutil, subprocess, sys, time
if not os.path.exists("/tmp/v03/ReaSync/reasync_bridge.py"):   # (an unpacked ReaSync 0.3, to migrate from)
    print("skipped: needs a ReaSync 0.3 install unpacked in /tmp/v03")
    print("0/0 passed")
    sys.exit(0)
ROOT = "/tmp/mig"; NEW = APP
shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
results = []
NEWV = next(l.split("=")[1].split("#")[0].strip().strip('"') for l in open(f"{NEW}/reasync_bridge.py") if l.startswith("VERSION = "))
def check(label, cond, detail=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"\n     {detail}"))
def wait(cond, secs):
    end = time.time() + secs
    while time.time() < end:
        try:
            if cond(): return True
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(0.3)
    return False
S = [sys.executable, f"{NEW}/reasync_server.py", "--data", f"{ROOT}/server", "--port", "9541", "--advertise", "127.0.0.1"]
pcode = subprocess.run(S + ["new", "Moved Song"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
procs = [subprocess.Popen(S + ["run", "--no-upnp", "--web-port", "0"], stdout=open(f"{ROOT}/server.log", "w"), stderr=subprocess.STDOUT)]
time.sleep(1)
# the old host's folder (pairing.key) and the friend's 0.3 install
os.makedirs(f"{ROOT}/hostres/ReaSync")
sys.path.insert(0, "/tmp/v03/ReaSync")
import importlib.util
spec = importlib.util.spec_from_file_location("old", "/tmp/v03/ReaSync/reasync_bridge.py"); old = importlib.util.module_from_spec(spec); spec.loader.exec_module(old)
sec = os.urandom(old.SECRET_LEN)
open(f"{ROOT}/hostres/ReaSync/pairing.key", "w").write(sec.hex())
pairing = old.make_code("127.0.0.1", 9542, sec)
shutil.copytree("/tmp/v03/ReaSync", f"{ROOT}/friend_install")
try:
    procs.append(subprocess.Popen([sys.executable, f"{NEW}/reasync_migrate.py", "--server-code", scode, "--project", pcode,
                                   "--dir", f"{ROOT}/hostres/ReaSync", "--port", "9542"],
                                  stdout=open(f"{ROOT}/migrate.log", "w"), stderr=subprocess.STDOUT))
    time.sleep(1.5)
    FD = f"{ROOT}/friendres/ReaSync"
    procs.append(subprocess.Popen([sys.executable, f"{ROOT}/friend_install/reasync_bridge.py", "join", pairing, "--dir", FD, "--name", "Dana"],
                                  stdout=open(f"{ROOT}/friend.log", "w"), stderr=subprocess.STDOUT))
    st = lambda: json.load(open(f"{FD}/status.json"))
    check("M1. the 0.3 friend connects to the temp bridge with their old pairing code and is offered 1.0",
          wait(lambda: (st().get("update") or {}).get("version") == NEWV, 10), open(f"{ROOT}/friend.log").read()[-500:])
    os.makedirs(f"{FD}/outbox", exist_ok=True)
    open(f"{FD}/outbox/000000000001.json", "w").write(json.dumps({"ops": [{"op": "_update", "action": "accept"}]}))  # 'Update & restart'
    ok = wait(lambda: st().get("server") and st().get("connected") and st().get("project_name") == "Moved Song", 30)
    check("M2. after accepting, the friend's ReaSync is connected to the new server, in the chosen project", ok,
          (open(f"{ROOT}/friend.log").read()[-1500:]))
    check("M3. ...and has the full 1.0 set, launcher included (fetched from the server)",
          wait(lambda: os.path.exists(f"{ROOT}/friend_install/reasync_launcher.py"), 20)
          and 'MIGRATE_SERVER = ""' in open(f"{ROOT}/friend_install/reasync_bridge.py").read(),
          os.listdir(f"{ROOT}/friend_install"))
    ok = wait(lambda: st().get("connected") and st().get("project_name") == "Moved Song" and st().get("version") == NEWV
              and st().get("server_code") == scode, 20)
    check("M4. ...still connected after that second restart (standard 1.0 bridge)", ok, st())
    cfg = json.load(open(f"{FD}/launcher.json"))
    check("M5. the launcher is set up: the server code and the project are saved",
          cfg["server_code"] == scode and cfg["projects"][0]["code"] == pcode and cfg["projects"][0]["name"] == "Moved Song", cfg)
    slog = open(f"{ROOT}/server/logs/server-{time.strftime('%Y-%m-%d')}.log").read()
    check("M6. the server sees Dana join the project", "[Moved Song] Dana joined" in slog, slog[-600:])
    mlog = open(f"{ROOT}/migrate.log").read()
    check("M7. the temp bridge logs who moved", f"Dana has ReaSync {NEWV} now" in mlog, mlog)
    # an impostor with the wrong code is refused
    bad = old.make_code("127.0.0.1", 9542, os.urandom(old.SECRET_LEN))
    p = subprocess.Popen([sys.executable, "/tmp/v03/ReaSync/reasync_bridge.py", "join", bad, "--dir", f"{ROOT}/eve", "--name", "Eve"],
                         stdout=open(f"{ROOT}/eve.log", "w"), stderr=subprocess.STDOUT)
    time.sleep(3); p.terminate()
    check("M8. a wrong pairing code gets nothing", "wrong" in open(f"{ROOT}/eve.log").read()
          and "rejected" in open(f"{ROOT}/migrate.log").read())
    # ---- updates stick: an equal version is never "updated" (that could swap newer files for older) ----
    same = f"{ROOT}/same_install"; shutil.copytree(NEW, same, ignore=shutil.ignore_patterns("__pycache__", "server"))
    open(f"{same}/README.md", "a").write("\nlocal edit\n")   # same version, different files
    p = subprocess.Popen([sys.executable, f"{same}/reasync_bridge.py", "join", pcode, "--server", scode, "--dir", f"{ROOT}/sameres", "--name", "Sam"],
                         stdout=open(f"{ROOT}/same.log", "w"), stderr=subprocess.STDOUT)
    ok = wait(lambda: json.load(open(f"{ROOT}/sameres/status.json")).get("connected"), 10)
    time.sleep(1.5)
    check("U1. the server never offers the same version (no swapping newer files for older ones)",
          ok and json.load(open(f"{ROOT}/sameres/status.json")).get("update") is None
          and "Sam runs ReaSync" not in open(f"{ROOT}/server/logs/server-{time.strftime('%Y-%m-%d')}.log").read())
    p.terminate()
    # ---- an old unzipped copy (e.g. in Downloads) gets brought up to date, so its ReaSync.bat can't revert anything ----
    fake_home = f"{ROOT}/home"; os.makedirs(f"{fake_home}/Downloads")
    shutil.copytree("/tmp/v03/ReaSync", f"{fake_home}/Downloads/ReaSync")
    env = dict(os.environ, HOME=fake_home)
    p = subprocess.Popen([sys.executable, f"{NEW}/reasync_bridge.py", "join", pcode, "--server", scode, "--dir", f"{ROOT}/homeres", "--name", "Hom"],
                         stdout=open(f"{ROOT}/home.log", "w"), stderr=subprocess.STDOUT, env=env)
    ok = wait(lambda: f'VERSION = "{NEWV}"' in open(f"{fake_home}/Downloads/ReaSync/reasync_bridge.py").read(), 10)
    check("U2. an old ReaSync copy in Downloads is updated to the current version (old files kept in .reasync_backup)",
          ok and os.path.exists(f"{fake_home}/Downloads/ReaSync/reasync_launcher.py")
          and 'VERSION = "0.3"' in open(f"{fake_home}/Downloads/ReaSync/.reasync_backup/reasync_bridge.py").read(),
          open(f"{ROOT}/home.log").read()[-400:])
    p.terminate()
finally:
    for p in procs: p.terminate()
    print(f"\n{sum(results)}/{len(results)} passed")
