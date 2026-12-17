import os as _os
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""Proxies: the server makes a small Opus copy of big audio with ffmpeg; joiners get it unless they turn on
Full-res, which brings the originals. Small files and Full-res users get originals as always."""
import glob, json, os, shutil, struct, subprocess, sys, tempfile, time, wave
if not shutil.which("ffmpeg"):
    print("SKIP: no ffmpeg on this machine\n0/0 passed"); sys.exit(0)
ROOT = os.path.join(tempfile.gettempdir(), "xproxy"); shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
sys.path.insert(0, APP)
os.environ["APPDATA"] = os.environ["XDG_CONFIG_HOME"] = f"{ROOT}/appdata"
import reasync_launcher as rl
S = [sys.executable, f"{APP}/reasync_server.py", "--data", f"{ROOT}/server", "--port", "9771", "--advertise", "127.0.0.1"]
pcode = subprocess.run(S + ["new", "Song"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", "0"], stdout=open(f"{ROOT}/server.out", "w"), stderr=subprocess.STDOUT)
time.sleep(1.5)
procs = []
def bridge(name, full_res=False):
    d = f"{ROOT}/{name}/ReaSync"; os.makedirs(f"{d}/outbox")
    media = f"{ROOT}/{name}/media"; os.makedirs(media)
    json.dump({"media_root": media, "media_dir": media}, open(f"{d}/config.json", "w"))
    json.dump({"t": time.time(), "run": "r"}, open(f"{d}/reasync_alive.json", "w"))
    if full_res:
        pid = rl.rb.parse_project_code(pcode)[0]
        json.dump({str(pid): True}, open(f"{d}/full_res.json", "w"))
    procs.append(subprocess.Popen([sys.executable, f"{APP}/reasync_bridge.py", "join", pcode, "--server", scode, "--dir", d, "--name", name],
                                  stdout=open(f"{ROOT}/{name}.out", "w"), stderr=subprocess.STDOUT))
    return d, media
def connected(d):
    try: return json.load(open(f"{d}/status.json")).get("connected")
    except (OSError, ValueError): return False
def wait(cond, t=10):
    end = time.time() + t
    while time.time() < end:
        if cond(): return True
        time.sleep(0.1)
    return False
n_out = [0]
def send(d, ops):
    n_out[0] += 1
    tmp = f"{d}/outbox/{n_out[0]:06d}.tmp"; json.dump({"ops": ops}, open(tmp, "w")); os.replace(tmp, tmp[:-4] + ".json")
def item(g, path): return {"op": "item", "rec": {"guid": g, "track": "T1", "kind": "audio", "path": path, "pos": 0, "len": 1, "name": os.path.basename(path)}}
def make_wav(path, mb):
    with wave.open(path, "wb") as w:
        w.setnchannels(2); w.setsampwidth(3); w.setframerate(48000)
        block = os.urandom(6 * 48000)   # one second of noise
        for _ in range(int(mb * 1e6 / len(block)) + 1): w.writeframes(block)
slog = lambda: open(f"{ROOT}/server.out", encoding="utf-8", errors="replace").read()
ok = []
try:
    ok.append(("the server makes proxies (ffmpeg found)", "Opus 128k copy" in slog()))
    adir, amedia = bridge("Alice")
    ok.append(("Alice connected", wait(lambda: connected(adir), 15)))
    big, small = f"{amedia}/big.wav", f"{amedia}/small.wav"
    make_wav(big, 60); make_wav(small, 20)
    send(adir, [{"op": "track", "rec": {"guid": "T1", "idx": 0, "name": "Vox", "color": 0, "depth": 0}}, item("I1", big), item("I2", small)])
    made = wait(lambda: "made a proxy of big.wav" in slog(), 90)
    pxs = glob.glob(f"{ROOT}/server/projects/*/proxies/*")
    ok.append(("a proxy of the 60 MB file, none of the 20 MB one", made and [os.path.basename(x) for x in pxs] == ["big.wav.proxy.opus"]))
    psize = os.path.getsize(pxs[0]) if pxs else 0
    ok.append((f"...about 20x smaller ({os.path.getsize(big) / 1e6:.0f} MB -> {psize / 1e6:.1f} MB)", 0 < psize < os.path.getsize(big) / 10))
    # Bob: proxies by default
    bdir, bmedia = bridge("Bob")
    ok.append(("Bob connected", wait(lambda: connected(bdir), 15)))
    send(bdir, [{"op": "need_media", "names": ["big.wav", "small.wav"]}])
    got = wait(lambda: os.path.exists(f"{bmedia}/ReaSync Proxies/big.wav.proxy.opus") and os.path.exists(f"{bmedia}/small.wav"), 30)
    time.sleep(1)
    ok.append(("Bob gets the proxy of the big file and the small one as it is", got and not os.path.exists(f"{bmedia}/big.wav")))
    ok.append(("...and the proxy is the server's", got and os.path.getsize(f"{bmedia}/ReaSync Proxies/big.wav.proxy.opus") == psize))
    # REAPER never gets the proxy's path in an item
    inbox = "".join(open(f, encoding="utf-8").read() for f in glob.glob(f"{bdir}/inbox/*.json"))
    ok.append(("items still name the original", "proxy.opus" not in inbox))
    # Full-res on: the original comes
    send(bdir, [{"op": "_full_res", "on": True}])
    ok.append(("Full-res on reaches the server", wait(lambda: "Bob switched Full-res on" in slog(), 5)))
    time.sleep(0.5)
    send(bdir, [{"op": "need_media", "names": ["big.wav"]}])
    ok.append(("...and the original arrives", wait(lambda: os.path.exists(f"{bmedia}/big.wav") and os.path.getsize(f"{bmedia}/big.wav") == os.path.getsize(big), 30)))
    ok.append(("...remembered for this project", wait(lambda: json.load(open(f"{bdir}/status.json")).get("full_res") is True, 3)))
    # Carol, Full-res from the start: originals only
    cdir, cmedia = bridge("Carol", full_res=True)
    wait(lambda: connected(cdir), 15)
    send(cdir, [{"op": "need_media", "names": ["big.wav"]}])
    ok.append(("a Full-res joiner gets the original", wait(lambda: os.path.exists(f"{cmedia}/big.wav"), 30)
               and not os.path.exists(f"{cmedia}/ReaSync Proxies")))
    # an old take nobody uses any more doesn't count as something to download
    smedia = glob.glob(f"{ROOT}/server/projects/*/media")[0]
    open(f"{smedia}/deleted_take.wav", "wb").write(os.urandom(5_000_000))
    # the launcher sees both sizes
    rl.BASE = rl.Path(bdir)
    n, pres = rl.presence({"server_code": scode}, [pcode])
    v = pres.get(pcode) or {}
    ok.append((f"presence: {v.get('proxy_bytes', 0) / 1e6:.0f} MB to start, {v.get('bytes', 0) / 1e6:.0f} MB in full-res",
               0 < v.get("proxy_bytes", 0) < v.get("bytes", 0) / 2))
    ok.append(("only the audio the project uses counts", v.get("bytes") == os.path.getsize(big) + os.path.getsize(small)
               and [m[0] for m in v.get("media", [])] == ["big.wav", "small.wav"]))
    # file by file against the session folder here
    T = rl.Path(ROOT) / "launcher"; (T / "sessions" / "Song" / "sub").mkdir(parents=True)
    json.dump({"media_root": str(T / "sessions")}, open(T / "config.json", "w"))
    rl.BASE = T
    (T / "sessions" / "Song" / "x.wav").write_bytes(b"1" * 100)
    media = [["x.wav", 100, 0], ["y.wav", 200, 10], ["z.wav", 300, 0]]
    a = rl.download_needed("Song", media, False)
    (T / "sessions" / "Song" / "sub" / "y.wav.proxy.opus").write_bytes(b"1" * 10)
    b = rl.download_needed("Song", media, False)
    c = rl.download_needed("Song", media, True)
    ok.append((f"what's left to download, file by file ({a}, {b}, {c})", a == (310, 500) and b == (300, 500) and c == (500, 500)))
finally:
    for p in procs: p.kill()
    srv.terminate()
for k, v in ok: print("PASS" if v else "FAIL", k)
print(f"{sum(v for _, v in ok)}/{len(ok)} passed")
sys.exit(0 if all(v for _, v in ok) else 1)
