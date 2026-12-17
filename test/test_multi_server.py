import os as _os
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""The launcher with several servers: each project on its own, invites add servers, one down doesn't stop the rest."""
import json, os, shutil, subprocess, sys, tempfile, time
ROOT = os.path.join(tempfile.gettempdir(), "xmulti"); shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
def server(tag, port, *names):
    S = [sys.executable, f"{APP}/reasync_server.py", "--data", f"{ROOT}/{tag}", "--port", str(port), "--advertise", "127.0.0.1"]
    codes = [subprocess.run(S + ["new", n], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1] for n in names]
    sc = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
    pr = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", "0"], stdout=open(f"{ROOT}/{tag}.log", "w"), stderr=subprocess.STDOUT)
    return sc, codes, pr
scA, (a1,), srvA = server("A", 9691, "Alpha Song")
scB, (b1, b2), srvB = server("B", 9692, "Beta Song", "Beta Two")
time.sleep(1.5)
# an older single-server launcher.json, to check it moves over
base = f"{ROOT}/appdata/REAPER/ReaSync"; os.makedirs(base)
json.dump({"username": "Tester", "server_code": scA, "server": "", "projects": [{"name": "Alpha Song", "code": a1, "last": 5}]},
          open(f"{base}/launcher.json", "w"))
env = dict(os.environ, APPDATA=f"{ROOT}/appdata", XDG_CONFIG_HOME=f"{ROOT}/appdata")   # (Windows / Linux)
h = subprocess.Popen([sys.executable, f"{APP}/reasync_launcher.py", "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     env=env, text=True, encoding="utf-8")
n = 0
def call(cmd, **args):
    global n
    n += 1
    h.stdin.write(json.dumps({"id": n, "cmd": cmd, "args": args}) + "\n"); h.stdin.flush()
    while True:
        m = json.loads(h.stdout.readline())
        if m.get("id") == n and not m.get("event"):
            return m
ok = []
try:
    st = call("state")["result"]
    ok.append(("old launcher.json moves over: one server, project on it",
               len(st["servers"]) == 1 and st["projects"][0]["server"] == st["servers"][0]["code"]))
    r = call("join", text=f"Join my project! project code: {b1}  (server code: {scB})")
    st = call("state")["result"]
    ok.append(("an invite from another server adds that server", r["ok"] and len(st["servers"]) == 2))
    pb = next(p for p in st["projects"] if p["code"] == b1)
    ok.append(("...and the project is on it", pb["server"].lower() == scB.lower().replace(" ", "") or pb["server"] == st["servers"][1]["code"]))
    ok.append(("the first server is still the default", json.load(open(f"{base}/launcher.json"))["server_code"] == st["servers"][0]["code"]))
    r = call("join", text=b2)
    pb2 = next((p for p in call("state")["result"]["projects"] if p["code"] == b2), None)
    ok.append(("a bare project code is found on whichever server knows it", r["ok"] and pb2 and pb2["server"] == st["servers"][1]["code"]))
    r = call("join", text="ZZZZ-ZZZZ-ZZZZZ")
    ok.append(("a code no server knows is refused", not r["ok"]))
    r = call("new_project", name="Made on B", server=st["servers"][1]["code"])
    ok.append(("new project on the chosen server", r["ok"] and scB.split("-")[0] in r["result"]["invite"] or (r["ok"] and r["result"]["code"])))
    st = call("state")["result"]
    mb = next(p for p in st["projects"] if p["name"] == "Made on B")
    ok.append(("...saved as that server's", mb["server"] == st["servers"][1]["code"]))
    pr = call("presence")["result"]
    ok.append(("presence asks both servers", set(pr["servers"]) == {x["code"] for x in st["servers"]}
               and all(v["online"] is not None for v in pr["servers"].values()) and len(pr["projects"]) == 4))
    inv = call("invite", code=b1)["result"]
    ok.append(("the invite has its own server's code", st["servers"][1]["code"] in inv))
    r = call("new_project", name="Copy fails", server=st["servers"][1]["code"], rpp=f"{ROOT}/missing/Song.rpp")
    have = [p for p in call("state")["result"]["projects"] if p["name"] == "Copy fails"]
    ok.append(("a new project whose copy fails is still on your list (trying again won't make a second)",
               not r["ok"] and len(have) == 1 and "in your list" in json.dumps(r)))
    r = call("new_project", name="copy  FAILS", server=st["servers"][1]["code"])
    ok.append(("...and the server refuses a second project with the same title", not r["ok"] and "already" in json.dumps(r)))
    srvB.terminate(); srvB.wait()
    pr = call("presence")["result"]
    ok.append(("one server down: the other still answers", pr["servers"][st["servers"][0]["code"]]["online"] is not None
               and pr["servers"][st["servers"][1]["code"]]["online"] is None))
    st = call("edit_server", code=st["servers"][1]["code"], name="Robin's box", first=True)["result"]
    ok.append(("rename and move to the top", st["servers"][0]["name"] == "Robin's box"
               and json.load(open(f"{base}/launcher.json"))["server_code"] == st["servers"][0]["code"]))
    r = call("edit_server", code=st["servers"][0]["code"], address="not a host:99999")
    ok.append(("a bad address is refused", not r["ok"]))
    st = call("remove_server", code=st["servers"][0]["code"])["result"]
    ok.append(("removing a server takes its projects off the list", len(st["servers"]) == 1 and [p["code"] for p in st["projects"]] == [a1]))
finally:
    h.kill(); srvA.terminate()
    try: srvB.terminate()
    except Exception: pass
for k, v in ok: print("PASS" if v else "FAIL", k)
print(f"{sum(v for _, v in ok)}/{len(ok)} passed")
sys.exit(0 if all(v for _, v in ok) else 1)
