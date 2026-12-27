import json, os, shutil, subprocess, sys, tempfile, time
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = REPO + "/ReaSync"
"""Files with the same name in different songs are different files; and a file that can't be read
doesn't cut the connection."""
ROOT = os.path.join(tempfile.gettempdir(), "xsamename"); shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
from pathlib import Path
results = []
def check(label, cond, detail=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"\n     {detail}"))
S = [sys.executable, f"{APP}/reasync_server.py", "--data", f"{ROOT}/server", "--port", "9851", "--advertise", "127.0.0.1"]
pcode = subprocess.run(S + ["new", "Song"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
procs = [subprocess.Popen(S + ["run", "--no-upnp", "--web-port", "0"], stdout=open(f"{ROOT}/server.log", "w"), stderr=subprocess.STDOUT)]
def bridge(name):
    d = Path(f"{ROOT}/{name}"); (d / "outbox").mkdir(parents=True); (d / "sessions/Song").mkdir(parents=True); (d / "sessions/Other").mkdir()
    (d / "config.json").write_text(json.dumps({"media_root": str(d / "sessions"), "media_dir": str(d / "sessions/Song")}))
    procs.append(subprocess.Popen([sys.executable, f"{APP}/reasync_bridge.py", "join", pcode, "--server", scode, "--dir", str(d), "--name", name],
                                  stdout=open(f"{ROOT}/{name}.log", "w"), stderr=subprocess.STDOUT))
    return d
def log(name): return open(f"{ROOT}/{name}.log", encoding="utf-8", errors="replace").read()
def wait(cond, t=10):
    end = time.time() + t
    while time.time() < end:
        if cond(): return True
        time.sleep(0.1)
    return bool(cond())
seq = [0]
def send(d, ops):
    seq[0] += 1; p = d / "outbox" / f"{seq[0]:012d}.json"
    p.with_suffix(".tmp").write_text(json.dumps({"ops": ops})); os.replace(p.with_suffix(".tmp"), p)
def item(g, path): return {"op": "item", "rec": {"guid": g, "track": "T", "kind": "audio", "path": str(path), "pos": 0, "len": 1}}
def is_(p, data): return p.is_file() and p.read_bytes() == data
try:
    time.sleep(1.2)
    A, B = bridge("Alice"), bridge("Bob")
    a, b, b2, media = A / "sessions/Song", B / "sessions/Song", B / "sessions/Other", Path(f"{ROOT}/server/projects/1/media")
    check("SN0. both connected", wait(lambda: all("connected: " in log(n) for n in ("Alice", "Bob")), 15))
    kick, other, snare, hat, tom = (os.urandom(50000) for _ in range(5))
    (b2 / "Kick.wav").write_bytes(other); (b2 / "Snare.wav").write_bytes(snare); (b2 / "Hat.wav").write_bytes(hat)
    send(A, [{"op": "track", "rec": {"guid": "T", "idx": 0, "name": "Drums"}}])
    (a / "Kick.wav").write_bytes(kick); send(A, [item("K", a / "Kick.wav")])
    check("SN1. Bob gets Alice's Kick.wav, though another song of his has a different one", wait(lambda: is_(b / "Kick.wav", kick)))
    (b / "Kick.wav").unlink(); send(B, [{"op": "need_media", "names": ["Kick.wav"]}])
    check("SN2. asked for again, it comes from the server (not 'I have one of that name')", wait(lambda: is_(b / "Kick.wav", kick)))
    (a / "Snare.wav").write_bytes(snare); send(A, [item("S", a / "Snare.wav")])
    check("SN3. the very same file in another song is copied over, not downloaded",
          wait(lambda: is_(b / "Snare.wav", snare)) and "receiving Snare.wav" not in log("Bob"), log("Bob")[-600:])
    send(A, [{"op": "need_media", "names": ["Hat.wav"]}]); time.sleep(3)
    check("SN4. a file nobody has in this song isn't filled in with another song's",
          not (media / "Hat.wav").exists() and not (a / "Hat.wav").exists())
    # a file another program holds
    (a / "Tom.wav").write_bytes(tom)
    if os.name == "nt":
        import msvcrt
        fh = open(a / "Tom.wav", "r+b"); msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, len(tom))
        def unlock(): fh.seek(0); msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, len(tom)); fh.close()
    else:
        os.chmod(a / "Tom.wav", 0)
        def unlock(): os.chmod(a / "Tom.wav", 0o644)
    if os.name == "nt" or os.geteuid() != 0:
        send(A, [item("M", a / "Tom.wav")])
        said = wait(lambda: "couldn't read Tom.wav" in log("Alice"), 8); time.sleep(1)
        check("SN5. a file that can't be read doesn't cut the connection", said and "disconnected" not in log("Alice"), log("Alice")[-600:])
        unlock()
        check("SN6. ...and it's sent once it can be", wait(lambda: is_(b / "Tom.wav", tom), 25), log("Alice")[-600:])
finally:
    for p in procs: p.kill()
    print(f"\n{sum(results)}/{len(results)} passed")
