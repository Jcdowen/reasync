import os as _os
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""Stopping ReaSync in REAPER (project closed, script ended) leaves the session at once; starting it again rejoins."""
import json, os, shutil, subprocess, sys, tempfile, time
ROOT = os.path.join(tempfile.gettempdir(), "xleave"); shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
S = [sys.executable, f"{APP}/reasync_server.py", "--data", f"{ROOT}/server", "--port", "9661", "--advertise", "127.0.0.1"]
pcode = subprocess.run(S + ["new", "X"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", "0"], stdout=open(f"{ROOT}/server.log", "w"), stderr=subprocess.STDOUT)
time.sleep(1.5)
D = f"{ROOT}/bob"; os.makedirs(f"{D}/outbox")
json.dump({"t": time.time(), "run": "run-1"}, open(f"{D}/reasync_alive.json", "w"))
br = subprocess.Popen([sys.executable, f"{APP}/reasync_bridge.py", "join", pcode, "--server", scode, "--dir", D, "--name", "Bob"],
                      stdout=open(f"{ROOT}/bridge.log", "w"), stderr=subprocess.STDOUT)
slog = lambda: open(f"{ROOT}/server.log", encoding="utf-8", errors="replace").read()
def wait(cond, t=10):
    end = time.time() + t
    while time.time() < end:
        if cond(): return True
        time.sleep(0.05)
    return False
ok = []
try:
    ok.append(("joined", wait(lambda: "Bob joined" in slog())))
    t0 = time.time()
    json.dump({"t": 0, "run": "run-1"}, open(f"{D}/reasync_alive.json", "w"))
    json.dump({"ops": [{"op": "_leave", "run": "run-1", "why": "project closed"}]}, open(f"{D}/outbox/000000000001.json", "w"))
    left = wait(lambda: "Bob left" in slog())
    ok.append((f"left the session within {time.time() - t0:.2f}s", left and time.time() - t0 < 1.5))
    st = json.load(open(f"{D}/status.json"))
    time.sleep(1)
    st = json.load(open(f"{D}/status.json"))
    ok.append(("status says left", st.get("left") is True))
    time.sleep(2)
    ok.append(("stays out while ReaSync is stopped", slog().count("Bob joined") == 1))
    json.dump({"t": time.time(), "run": "run-2"}, open(f"{D}/reasync_alive.json", "w"))
    ok.append(("rejoins when ReaSync runs again", wait(lambda: slog().count("Bob joined") == 2, 8)))
    ok.append(("bridge still running", br.poll() is None))
finally:
    br.kill(); srv.terminate()
for k, v in ok: print("PASS" if v else "FAIL", k)
print(f"{sum(v for _, v in ok)}/{len(ok)} passed")
sys.exit(0 if all(v for _, v in ok) else 1)
if not all(v for _, v in ok):
    print(slog()[-1500:]); print(open(f"{ROOT}/bridge.log", encoding="utf-8", errors="replace").read()[-1500:])
