import os, sys, json, subprocess, tempfile, shutil, time
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = REPO + "/ReaSync"
"""'Plugins used in song' in the launcher, and TONE3000's model files on their way through the bridge."""
ROOT = os.path.join(tempfile.gettempdir(), "xplugins"); shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
os.environ["APPDATA"] = os.environ["XDG_CONFIG_HOME"] = f"{ROOT}/appdata"
sys.path.insert(0, APP)
import reasync_bridge as rb, reasync_launcher as L, reasync_server as SV
from pathlib import Path
results = []
def check(label, cond, detail=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"\n     {detail}"))

lab = {"VST: ReaEQ (Cockos)": "ReaEQ", "VST3: Pro-Q 3 (FabFilter)": "Pro-Q 3", "VST3i: Kontakt 7 (Native Instruments) (64 out)": "Kontakt 7",
       "JS:Utility/volume": "JS: Utility/volume", "TONE3000 (needs ReaSync 1.4.9 or newer)": "TONE3000",
       "VST3: TONE3000 (TONE3000)": "TONE3000", "JS:ReaSync/reasync_rehearsal.jsfx": "", "": "", "CLAP: Surge XT (Surge Synth Team)": "Surge XT"}
got = {k: rb.plugin_label(k) for k in lab}
check("PL1. plugin names read well, and ReaSync's own effect isn't listed", got == lab, got)

lua = open(f"{APP}/ReaSync.lua", encoding="utf-8").read()
check("PL2. the bridge, the server and ReaSync.lua agree on TONE3000's name and folder",
      f'KEY = "{rb.TONE3000_KEY}' in lua and f'DIR = "{rb.PLUGIN_DIR}"' in lua)

n1, n2 = "t3k-" + "a" * 32 + ".bin", "t3k-" + "b" * 32 + ".bin"
ops = [{"op": "track", "rec": {"guid": "g", "fx": [{"k": "x", "f": [{"n": n1}, {"n": "../evil.exe"}, {"n": 5}, None]}, None]}},
       {"op": "full", "tracks": [{"fx": [{"f": [{"n": n2}, {"n": n1}]}]}, None]}, {"op": "track"}, None]
check("PL3. only TONE3000 model files are picked out of a track's plugins", rb.plugin_files(ops) == [n1, n2], rb.plugin_files(ops))

srv = f"{ROOT}/server"
S = [sys.executable, f"{APP}/reasync_server.py", "--data", srv, "--port", "9841", "--advertise", "127.0.0.1"]
pcode = subprocess.run(S + ["new", "Song"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
proc = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", "0"], stdout=open(f"{ROOT}/server.log", "w"), stderr=subprocess.STDOUT)
br = []
try:
    time.sleep(1.2)
    def bridge(name):
        d = Path(f"{ROOT}/{name}"); (d / "outbox").mkdir(parents=True); (d / "sessions/Song").mkdir(parents=True)
        (d / "config.json").write_text(json.dumps({"media_root": str(d / "sessions"), "media_dir": str(d / "sessions/Song")}))
        br.append(subprocess.Popen([sys.executable, f"{APP}/reasync_bridge.py", "join", pcode, "--server", scode, "--dir", str(d), "--name", name],
                                   stdout=open(f"{ROOT}/{name}.log", "w"), stderr=subprocess.STDOUT))
        return d
    A, B = bridge("Alice"), bridge("Bob")
    time.sleep(3)
    seq = [0]
    def send(d, ops):
        seq[0] += 1; p = d / "outbox" / f"{seq[0]:012d}.json"
        p.with_suffix(".tmp").write_text(json.dumps({"ops": ops})); os.replace(p.with_suffix(".tmp"), p)
    model = os.urandom(200000)
    (A / "sessions/Song" / rb.PLUGIN_DIR).mkdir(); (A / "sessions/Song" / rb.PLUGIN_DIR / n1).write_bytes(model)
    send(A, [{"op": "track", "rec": {"guid": "{G}", "idx": 0, "name": "Gtr", "fx": [
        {"k": "VST: ReaEQ (Cockos)", "on": True, "p": [0.5]},
        {"k": "TONE3000 (needs ReaSync 1.4.9 or newer)", "on": True, "pm": {}, "c": "x", "s": "", "f": [{"n": n1, "at": 0, "z": len(model)}]}]}}])
    send(A, [{"op": "presence", "plug": ["VST: ReaEQ (Cockos)", "VST3: TONE3000 (TONE3000)", "VST3: Pro-Q 3 (FabFilter)"]}])
    send(B, [{"op": "presence", "plug": ["VST: ReaEQ (Cockos)", "VST3: Pro-Q 3 (FabFilter)", "VST3: Decapitator (Soundtoys)", 7, None]}])
    dst = B / "sessions/Song" / rb.PLUGIN_DIR / n1
    end = time.time() + 12
    while time.time() < end and not dst.exists(): time.sleep(0.2)
    check("PL4. the model reaches Bob, into the session's plugin folder", dst.exists() and dst.read_bytes() == model,
          [str(p) for p in B.rglob("*.bin*")])
    # Bob has used these models in another project before (the same tone, reused in a new song)
    def reuse(k, there, guid):
        n = "t3k-" + k * 32 + ".bin"
        (B / "sessions/Older song" / rb.PLUGIN_DIR).mkdir(parents=True, exist_ok=True)
        (B / "sessions/Older song" / rb.PLUGIN_DIR / n).write_bytes(there)
        return n
    def lands(n, data, secs=10):
        p, end = B / "sessions/Song" / rb.PLUGIN_DIR / n, time.time() + secs
        while time.time() < end and not (p.exists() and p.read_bytes() == data): time.sleep(0.2)
        return p.exists() and p.read_bytes() == data
    def share(n, data, guid):
        (A / "sessions/Song" / rb.PLUGIN_DIR / n).write_bytes(data)
        send(A, [{"op": "track", "rec": {"guid": guid, "idx": 1, "name": "Two", "fx": [
            {"k": "TONE3000 (needs ReaSync 1.4.9 or newer)", "on": True, "pm": {}, "c": n, "s": "", "f": [{"n": n, "at": 0, "z": len(data)}]}]}}])
    m3, m4, m5 = os.urandom(90000), os.urandom(90000), os.urandom(90000)
    n3 = reuse("c", m3, "{H}"); share(n3, m3, "{H}")
    check("PL10. a model Bob already has in another project lands in this one too", lands(n3, m3))
    n4 = reuse("d", m4[:500], "{I}"); share(n4, m4, "{I}")
    check("PL11. ...and a broken copy there doesn't get in the way", lands(n4, m4))
    n5 = reuse("e", m5, "{J}"); send(B, [{"op": "need_media", "names": [n5]}])
    check("PL12. asking for one that's in another project fetches it from there", lands(n5, m5))
    bad = B / "sessions/Song" / rb.PLUGIN_DIR / n3; bad.write_bytes(b"cut short")
    send(B, [{"op": "need_media", "names": [n3]}])
    check("PL13. a damaged model is replaced, under its own name", lands(n3, m3) and not list(bad.parent.glob("*_2.bin")), os.listdir(bad.parent))
    time.sleep(1)
    cfg = {"server_code": scode, "server": ""}
    pl = L.presence(cfg, [pcode])[1][pcode].get("plugins")
    want = [{"n": "ReaEQ", "synced": True, "who": []}, {"n": "TONE3000", "synced": True, "who": []},
            {"n": "Decapitator", "synced": False, "who": ["Bob"]}, {"n": "Pro-Q 3", "synced": False, "who": ["Alice", "Bob"]}]
    check("PL5. the server lists the song's plugins: synced ones, and whose the others are", pl == want, pl)
    inbox = "".join(p.read_text() for p in (B / "inbox").glob("*.json"))
    check("PL6. (the raw list isn't passed around with every presence)", '"presence"' in inbox and '"plug"' not in inbox)
    L.sessions_root = lambda: Path(f"{ROOT}/mine")
    os.makedirs(f"{ROOT}/mine/Song")
    open(f"{ROOT}/mine/Song/Song.rpp", "w").write('<REAPER_PROJECT 0.1\n  <TRACK\n    <FXCHAIN\n      <VST "VST: ReaEQ (Cockos)" reaeq.dll 0 "" 1\n'
        '      <VST "VST3: Valhalla Room (Valhalla DSP, LLC)" x.vst3 0 "my verb" 1\n      <JS "ReaSync/reasync_rehearsal.jsfx" ""\n      <JS utility/volume ""\n      <CLAP "CLAP: Surge XT (Surge)" a ""\n')
    mine = L.project_plugins("Song", pl, "Jack")
    check("PL7. the launcher adds what's in my own copy", [(e["n"], e["synced"], e["who"]) for e in mine if "Jack" in e["who"]] ==
          [("JS: utility/volume", False, ["Jack"]), ("Surge XT", False, ["Jack"]), ("Valhalla Room", False, ["Jack"])]
          and [e["n"] for e in mine if e["synced"]] == ["ReaEQ", "TONE3000"], mine)
    check("PL8. ...also when the server is older or can't be reached", {e["n"] for e in L.project_plugins("Song", None, "Jack")} ==
          {"ReaEQ", "JS: utility/volume", "Surge XT", "Valhalla Room"})
    check("PL9. a project that was never opened here has none", L.project_plugins("Other", None, "Jack") == [])
finally:
    for p in br + [proc]: p.kill()
    print(f"\n{sum(results)}/{len(results)} passed")
