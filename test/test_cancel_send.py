import os as _os, ctypes.util as _cu
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""Deleting a track while its audio is being sent stops the send; undo brings it back and it's sent."""
import json, os, shutil, subprocess, sys, time
ROOT = "/tmp/xcancel"; NEW = APP
shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
results = []
def check(label, cond, detail=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"\n     {detail}"))
env = dict(os.environ, REASYNC_TEST_CHUNK_DELAY="0.02")   # 64 KB every 20 ms (Windows skips waits under 16 ms): slow enough to catch mid-transfer
S = [sys.executable, f"{NEW}/reasync_server.py", "--data", f"{ROOT}/server", "--port", "9601", "--advertise", "127.0.0.1"]
pcode = subprocess.run(S + ["new", "Song"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", "0"], stdout=open(f"{ROOT}/server.out", "w"), stderr=subprocess.STDOUT, env=env)
time.sleep(1)
procs = []
def bridge(name):
    d = f"{ROOT}/{name}/ReaSync"; os.makedirs(d)
    media = f"{ROOT}/{name}/media"; os.makedirs(media)
    json.dump({"media_root": media, "media_dir": media}, open(f"{d}/config.json", "w"))
    procs.append(subprocess.Popen([sys.executable, f"{NEW}/reasync_bridge.py", "join", pcode, "--server", scode, "--dir", d, "--name", name],
                                  stdout=open(f"{ROOT}/{name}.out", "w"), stderr=subprocess.STDOUT, env=env))
    return d, media
adir, amedia = bridge("Alice"); bdir, bmedia = bridge("Bob")
def connected(d):
    try: return json.load(open(f"{d}/status.json")).get("connected")
    except (OSError, ValueError): return False
for _ in range(50):
    if connected(adir) and connected(bdir): break
    time.sleep(0.2)
n_out = [0]
def send(ops):
    n_out[0] += 1
    tmp = f"{adir}/outbox/{n_out[0]:06d}.tmp"; json.dump({"ops": ops}, open(tmp, "w")); os.replace(tmp, tmp[:-4] + ".json")
def alog(): return open(f"{adir}/logs/bridge-{time.strftime('%Y-%m-%d')}.log").read()
def slog(): return open(f"{ROOT}/server/logs/server-{time.strftime('%Y-%m-%d')}.log").read()
def bfiles():
    out = {}
    for dp, _, fs in os.walk(f"{ROOT}/Bob"):
        for f in fs:
            if f.endswith(".wav") or f.endswith(".part"): out[f] = os.path.getsize(os.path.join(dp, f))
    return out
def sfiles():
    return {f: os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(f"{ROOT}/server/projects") for f in fs
            if f.endswith(".wav") or f.endswith(".part")}
def track(g, name): return {"op": "track", "rec": {"guid": g, "idx": 0, "name": name, "color": 0, "depth": 0}}
def item(g, tg, path): return {"op": "item", "rec": {"guid": g, "track": tg, "kind": "audio", "path": path, "pos": 0, "len": 1, "name": os.path.basename(path)}}
try:
    check("C0. both connected", connected(adir) and connected(bdir), (alog()[-500:]))
    # 1. deleted while Alice is still uploading it
    big = f"{amedia}/take1.wav"; open(big, "wb").write(os.urandom(12 * 1024 * 1024))   # ~2 s at the test pace
    send([track("T1", "Vox"), item("I1", "T1", big)])
    for _ in range(60):
        if "sending take1.wav" in alog(): break
        time.sleep(0.1)
    time.sleep(0.8)
    send([{"op": "item_del", "key": "I1"}, {"op": "track_del", "key": "T1"}])
    time.sleep(3)
    check("C1. Alice deletes the track mid-upload: her send stops", "stopped sending take1.wav" in alog(), alog()[-800:])
    check("C2. the server throws the half-received file away", "take1.wav" not in sfiles() and "take1.wav.part" not in sfiles()
          and "deleted on their side" in slog(), (sfiles(), slog()[-600:]))
    check("C3. Bob never gets it", "take1.wav" not in bfiles(), bfiles())
    # 2. undo: the track and item come back -> sent in full
    send([track("T1", "Vox"), item("I1", "T1", big)])
    for _ in range(100):
        if bfiles().get("take1.wav") == os.path.getsize(big): break
        time.sleep(0.2)
    check("C4. undo brings it back: the whole file reaches the server and Bob", bfiles().get("take1.wav") == os.path.getsize(big)
          and sfiles().get("take1.wav") == os.path.getsize(big), (bfiles(), sfiles()))
    # 3. deleted after the server has it, while it's still passing it on to Bob
    f2 = f"{amedia}/take2.wav"; open(f2, "wb").write(os.urandom(6 * 1024 * 1024))
    send([track("T2", "Gtr"), item("I2", "T2", f2)])
    for _ in range(100):
        if "receiving take2.wav" in open(f"{bdir}/logs/bridge-{time.strftime('%Y-%m-%d')}.log").read(): break
        time.sleep(0.1)
    time.sleep(0.4)
    send([{"op": "item_del", "key": "I2"}, {"op": "track_del", "key": "T2"}])
    time.sleep(2.5)
    check("C5. deleted while the server passes it on to Bob: that stops too, Bob keeps no half file",
          "stopped sending take2.wav to Bob" in slog() and "take2.wav" not in bfiles() and "take2.wav.part" not in bfiles(),
          (bfiles(), slog()[-600:]))
    check("C6. ...the server keeps its copy (an undo needs no re-upload)", sfiles().get("take2.wav") == os.path.getsize(f2), sfiles())
    send([track("T2", "Gtr"), item("I2", "T2", f2)])
    for _ in range(100):
        if bfiles().get("take2.wav") == os.path.getsize(f2): break
        time.sleep(0.2)
    check("C7. undo: Bob gets it after all", bfiles().get("take2.wav") == os.path.getsize(f2), bfiles())
    # 4. a file another item still uses keeps going
    f3 = f"{amedia}/take3.wav"; open(f3, "wb").write(os.urandom(6 * 1024 * 1024))
    send([track("T3", "Keys"), item("I3", "T3", f3), track("T4", "Keys copy"), item("I4", "T4", f3)])
    time.sleep(1.2)
    send([{"op": "item_del", "key": "I3"}, {"op": "track_del", "key": "T3"}])
    for _ in range(100):
        if bfiles().get("take3.wav") == os.path.getsize(f3): break
        time.sleep(0.2)
    check("C8. deleting one of two tracks using a file doesn't stop it", bfiles().get("take3.wav") == os.path.getsize(f3), bfiles())
finally:
    for p in procs: p.terminate()
    srv.terminate()
    print(f"\n{sum(results)}/{len(results)} passed")
