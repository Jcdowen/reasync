import os as _os
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""Restore points: the launcher lists the server's snapshots of a project and puts one back for everyone."""
import glob, json, os, shutil, subprocess, sys, tempfile, time
ROOT = os.path.join(tempfile.gettempdir(), "xrestore"); shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
os.environ["APPDATA"] = os.environ["XDG_CONFIG_HOME"] = f"{ROOT}/appdata"
S = [sys.executable, f"{APP}/reasync_server.py", "--data", f"{ROOT}/server", "--port", "9751", "--advertise", "127.0.0.1"]
pcode = subprocess.run(S + ["new", "Song"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
other = subprocess.run(S + ["new", "Other"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", "0"], stdout=open(f"{ROOT}/server.out", "w"), stderr=subprocess.STDOUT)
time.sleep(1.5)
D = f"{ROOT}/alice"; os.makedirs(f"{D}/outbox")
json.dump({"t": time.time(), "run": "r"}, open(f"{D}/reasync_alive.json", "w"))
br = subprocess.Popen([sys.executable, f"{APP}/reasync_bridge.py", "join", pcode, "--server", scode, "--dir", D, "--name", "Alice"],
                      stdout=open(f"{ROOT}/alice.out", "w"), stderr=subprocess.STDOUT)
base = f"{ROOT}/appdata/REAPER/ReaSync"; os.makedirs(base, exist_ok=True)
json.dump({"username": "Bob", "server_code": scode, "projects": [{"name": "Song", "code": pcode, "last": 1}]},
          open(f"{base}/launcher.json", "w"))
h = subprocess.Popen([sys.executable, f"{APP}/reasync_launcher.py", "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     text=True, encoding="utf-8")
n = 0
def call(cmd, **args):
    global n
    n += 1
    h.stdin.write(json.dumps({"id": n, "cmd": cmd, "args": args}) + "\n"); h.stdin.flush()
    while True:
        m = json.loads(h.stdout.readline())
        if m.get("id") == n and not m.get("event"):
            return m
def wait(cond, t=10):
    end = time.time() + t
    while time.time() < end:
        if cond(): return True
        time.sleep(0.05)
    return False
k = [0]
def send(ops):
    k[0] += 1
    tmp = f"{D}/outbox/{k[0]:06d}.tmp"; json.dump({"ops": ops}, open(tmp, "w")); os.replace(tmp, tmp[:-4] + ".json")
def track(g, name, i): return {"op": "track", "rec": {"guid": g, "idx": i, "name": name, "color": 0, "depth": 0}}
proj = next(d for d in glob.glob(f"{ROOT}/server/projects/*") if json.load(open(f"{d}/project.json"))["name"] == "Song")
state = lambda: json.load(open(f"{proj}/state.json"))
inbox_text = lambda: "".join(open(f, encoding="utf-8").read() for f in glob.glob(f"{D}/inbox/*.json"))
ok = []
try:
    ok.append(("Alice joined", wait(lambda: json.load(open(f"{D}/status.json")).get("connected") if os.path.exists(f"{D}/status.json") else False, 15)))
    send([track("T1", "Drums", 0)])
    ok.append(("one track on the server", wait(lambda: os.path.exists(f"{proj}/state.json") and len(state()["tracks"]) == 1)))
    shutil.copyfile(f"{proj}/state.json", f"{proj}/snapshots/state-20200101-100000.json")   # (an old snapshot)
    send([track("T2", "Bass", 1), track("T3", "Vox", 2)])
    ok.append(("three tracks now", wait(lambda: len(state()["tracks"]) == 3)))
    r = call("restore_points", code=pcode)
    pts = r.get("result", {}).get("points", [])
    ok.append(("the launcher lists the restore point", r["ok"] and len(pts) == 1 and pts[0]["tracks"] == 1 and pts[0]["names"] == ["Drums"]))
    before = set(glob.glob(f"{D}/inbox/*.json"))
    r = call("restore", code=pcode, name=pts[0]["name"] if pts else "")
    ok.append(("restore: the server is back to one track", r["ok"] and wait(lambda: len(state()["tracks"]) == 1)))
    snaps = sorted(os.listdir(f"{proj}/snapshots"))
    newest = json.load(open(f"{proj}/snapshots/{snaps[-1]}"))
    ok.append(("...after saving the current version as a restore point", len(snaps) == 2 and len(newest["tracks"]) == 3))
    ok.append(("...and everyone in it gets the restored project", wait(lambda: '"op": "full"' in inbox_text() and "Bass" not in
               "".join(open(f, encoding="utf-8").read() for f in set(glob.glob(f"{D}/inbox/*.json")) - before if '"full"' in open(f, encoding="utf-8").read()), 5)))
    ok.append(("...with a note in the chat", wait(lambda: "Bob put the project back" in inbox_text(), 5)))
    for bad in ("../project.json", "state-x/../../project.json", "nothing.json"):
        r = call("restore", code=pcode, name=bad)
        if r["ok"]: break
    ok.append(("only a real restore point can be restored", not r["ok"]))
finally:
    h.kill(); br.kill(); srv.terminate()
for k_, v in ok: print("PASS" if v else "FAIL", k_)
print(f"{sum(v for _, v in ok)}/{len(ok)} passed")
sys.exit(0 if all(v for _, v in ok) else 1)
