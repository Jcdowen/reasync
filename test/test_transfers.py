import os as _os
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""Transfers: the upload speed limit, pausing (uploads wait, downloads stop and come back on resume), and the
project's audio size in presence (what the launcher shows as 'to download')."""
import hashlib, hmac, json, os, shutil, subprocess, sys, tempfile, time
ROOT = os.path.join(tempfile.gettempdir(), "xxfer"); shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
sys.path.insert(0, APP)
os.environ["APPDATA"] = os.environ["XDG_CONFIG_HOME"] = f"{ROOT}/appdata"
import reasync_bridge as rb, reasync_launcher as rl
S = [sys.executable, f"{APP}/reasync_server.py", "--data", f"{ROOT}/server", "--port", "9741", "--advertise", "127.0.0.1"]
pcode = subprocess.run(S + ["new", "Song"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", "0"], stdout=open(f"{ROOT}/server.out", "w"), stderr=subprocess.STDOUT,
                       env=dict(os.environ, REASYNC_TEST_CHUNK_DELAY="0.02"))   # (the server sends slowly: pause mid-download)
time.sleep(1.5)
procs = []
def bridge(name):
    d = f"{ROOT}/{name}/ReaSync"; os.makedirs(f"{d}/outbox")
    media = f"{ROOT}/{name}/media"; os.makedirs(media)
    json.dump({"media_root": media, "media_dir": media}, open(f"{d}/config.json", "w"))
    json.dump({"t": time.time(), "run": "r"}, open(f"{d}/reasync_alive.json", "w"))
    procs.append(subprocess.Popen([sys.executable, f"{APP}/reasync_bridge.py", "join", pcode, "--server", scode, "--dir", d, "--name", name],
                                  stdout=open(f"{ROOT}/{name}.out", "w"), stderr=subprocess.STDOUT))
    return d, media
def settings(d, **kw): json.dump(kw, open(f"{d}/transfer.json", "w"))
def connected(d):
    try: return json.load(open(f"{d}/status.json")).get("connected")
    except (OSError, ValueError): return False
def blog(d): 
    try: return open(f"{d}/logs/bridge-{time.strftime('%Y-%m-%d')}.log", encoding="utf-8").read()
    except OSError: return ""
def wait(cond, t=10):
    end = time.time() + t
    while time.time() < end:
        if cond(): return True
        time.sleep(0.05)
    return False
n_out = [0]
def send(d, ops):
    n_out[0] += 1
    tmp = f"{d}/outbox/{n_out[0]:06d}.tmp"; json.dump({"ops": ops}, open(tmp, "w")); os.replace(tmp, tmp[:-4] + ".json")
def track(g, name): return {"op": "track", "rec": {"guid": g, "idx": 0, "name": name, "color": 0, "depth": 0}}
def item(g, tg, path): return {"op": "item", "rec": {"guid": g, "track": tg, "kind": "audio", "path": path, "pos": 0, "len": 1, "name": os.path.basename(path)}}
def on_server(name):
    return [os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(f"{ROOT}/server/projects") for f in fs if f == name]
ok = []
try:
    adir, amedia = bridge("Alice")
    ok.append(("Alice connected", wait(lambda: connected(adir), 15)))
    # 1. upload limit: 1.5 MB at 512 KB/s takes about 3 s
    settings(adir, paused=False, up_kbps=512)
    time.sleep(1)
    f1 = f"{amedia}/take1.wav"; open(f1, "wb").write(os.urandom(1536 * 1024))
    t0 = time.time()
    send(adir, [track("T1", "Vox"), item("I1", "T1", f1)])
    got = wait(lambda: on_server("take1.wav") == [1536 * 1024], 20)
    took = time.time() - t0
    ok.append((f"upload speed limit holds (1.5 MB at 512 KB/s took {took:.1f}s)", got and took >= 2.5))
    # 2. pause: an upload in progress waits, and finishes after resume
    settings(adir, paused=False, up_kbps=256)
    time.sleep(1)
    f2 = f"{amedia}/take2.wav"; open(f2, "wb").write(os.urandom(1024 * 1024))
    send(adir, [item("I2", "T1", f2)])
    wait(lambda: "sending take2.wav" in blog(adir), 10)
    time.sleep(1)
    settings(adir, paused=True, up_kbps=256)
    time.sleep(1.2)
    a = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(f"{ROOT}/server/projects") for f in fs if f.startswith("take2"))
    time.sleep(2)
    b = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(f"{ROOT}/server/projects") for f in fs if f.startswith("take2"))
    st = json.load(open(f"{adir}/status.json"))
    ok.append(("pause: the upload stops moving", a == b and 0 < b < 1024 * 1024 and st.get("transfers_paused") is True))
    settings(adir, paused=False, up_kbps=0)
    ok.append(("resume: it finishes", wait(lambda: on_server("take2.wav") == [1024 * 1024], 15)))
    # 3. presence reports the project's audio size
    cfg = {"server_code": scode}
    n, pres = rl.presence(cfg, [pcode])
    size = (pres.get(pcode) or {}).get("bytes")
    ok.append((f"presence says how much audio the project has ({size})", size == 1536 * 1024 + 1024 * 1024))
    # 4. Bob joins with transfers paused: nothing comes; resume and REAPER's request brings it
    bdir, bmedia = bridge("Bob")
    settings(bdir, paused=True)
    ok.append(("Bob connected", wait(lambda: connected(bdir), 15)))
    time.sleep(1)
    need = [{"op": "need_media", "names": ["take1.wav", "take2.wav"]}]
    send(bdir, need)
    time.sleep(2.5)
    ok.append(("paused: Bob downloads nothing", not [f for f in os.listdir(bmedia) if f.endswith(".wav")]))
    settings(bdir, paused=False)
    time.sleep(0.8)
    send(bdir, need)   # (ReaSync.lua asks again every 6 s while files are missing)
    ok.append(("resumed: both files arrive", wait(lambda: sorted(f for f in os.listdir(bmedia) if f.endswith(".wav")) == ["take1.wav", "take2.wav"], 15)))
    # 5. pausing in the middle of a download stops it at once (the half file is dropped); resume brings it
    f3 = f"{amedia}/take3.wav"; open(f3, "wb").write(os.urandom(8 * 1024 * 1024))
    send(adir, [item("I3", "T1", f3)])
    wait(lambda: on_server("take3.wav") == [8 * 1024 * 1024], 20)
    send(bdir, [{"op": "need_media", "names": ["take3.wav"]}])
    wait(lambda: "receiving take3.wav" in blog(bdir), 10)
    time.sleep(0.5)
    settings(bdir, paused=True)
    stopped = wait(lambda: "stopped downloading take3.wav" in blog(bdir), 5)
    slog = open(f"{ROOT}/server/logs/server-{time.strftime('%Y-%m-%d')}.log", encoding="utf-8").read
    ok.append(("pause mid-download: Bob stops, the server stops sending",
               stopped and wait(lambda: "stopped sending take3.wav" in slog(), 5)
               and not [f for f in os.listdir(bmedia) if f.startswith("take3")]))
    settings(bdir, paused=False)
    time.sleep(0.8)
    send(bdir, [{"op": "need_media", "names": ["take3.wav"]}])
    ok.append(("...and it comes after resume", wait(lambda: os.path.exists(f"{bmedia}/take3.wav")
                                                     and os.path.getsize(f"{bmedia}/take3.wav") == 8 * 1024 * 1024, 20)))
finally:
    for p in procs: p.kill()
    srv.terminate()
for k, v in ok: print("PASS" if v else "FAIL", k)
print(f"{sum(v for _, v in ok)}/{len(ok)} passed")
sys.exit(0 if all(v for _, v in ok) else 1)
