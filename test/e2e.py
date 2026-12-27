import os as _os, ctypes.util as _cu
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
import re as _re
CUR = _re.search(r'^VERSION = "([^"]+)"', open(APP + "/reasync_bridge.py").read(), _re.M).group(1)   # the version under test
import ctypes, subprocess, time, json, os, shutil, sys
lua = ctypes.CDLL(_os.environ.get("LUA_LIB") or _cu.find_library("lua5.4") or "liblua5.4.so.0")
lua.luaL_newstate.restype = ctypes.c_void_p
lua.luaL_openlibs.argtypes = [ctypes.c_void_p]
lua.luaL_loadstring.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
lua.lua_pcallk.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
lua.lua_tolstring.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
lua.lua_tolstring.restype = ctypes.c_char_p
lua.lua_settop.argtypes = [ctypes.c_void_p, ctypes.c_int]

SCRIPT = APP + "/ReaSync.lua"
MOCK = REPO + "/test/mock_reaper.lua"
BRIDGE = APP + "/reasync_bridge.py"
SERVER = APP + "/reasync_server.py"
ROOT = "/tmp/e2e"

class Reaper:
    def __init__(self, name, script=None):
        self.name = name
        self.script = script or SCRIPT
        self.res = f"{ROOT}/{name}"
        os.makedirs(self.res + "/proj", exist_ok=True)
        self.L = lua.luaL_newstate(); lua.luaL_openlibs(self.L)
        self.run(f'RES = "{self.res}"; M = dofile("{MOCK}"); M.NAME = "{name}"; REASYNC_TEST = {{}}')
    def run(self, code):
        if lua.luaL_loadstring(self.L, code.encode()) or lua.lua_pcallk(self.L, 0, 1, 0, None, None):
            err = lua.lua_tolstring(self.L, -1, None)
            lua.lua_settop(self.L, 0)
            raise RuntimeError(f"[{self.name}] Lua error: {err.decode() if err else err}")
        v = lua.lua_tolstring(self.L, -1, None)
        lua.lua_settop(self.L, 0)
        return v.decode() if v is not None else None
    def start(self):
        self.panels = {}
        self.run(f'dofile("{self.script}")')
        self.launch_panels()
        self.auto_panels = set(self.panels)   # what ReaSync opened by itself
        # Chat & progress lives in the launcher now; its REAPER window still works and is the easiest way
        # to drive the chat here, so open it by hand
        self.run('REASYNC_TEST.open_panel("chat")')
        self.launch_panels()
    def launch_panels(self):
        # ReaSync runs its two other windows as separate scripts: start the ones it asked for
        paths = self.run("local o = table.concat(M.launch, '|'); M.launch = {}; return o") or ""
        for p in [x for x in paths.split("|") if x]:
            key = "chat" if "Chat" in p else "reh"
            self.panels[key] = Panel(self, p)
    def panel(self, key): return self.panels[key]
    def tick(self):
        self.run("M.tick()")
        self.launch_panels()
        for pn in list(getattr(self, "panels", {}).values()): pn.tick()
    def summary(self): return self.run("return M.summary()")
    def screen(self):
        s = self.run("return table.concat(M.screen, ' || ')") or ""
        for pn in getattr(self, "panels", {}).values(): s += " || " + (pn.run("return table.concat(M.screen, ' || ')") or "")
        return s
    def console(self):
        c = self.run("return table.concat(M.P.console, '')") or ""
        for pn in getattr(self, "panels", {}).values(): c += pn.run("return table.concat(M.P.console, '')") or ""
        return c

class Panel(Reaper):
    """One of ReaSync's extra windows: its own script (own Lua state), same REAPER folder."""
    def __init__(self, owner, path):
        self.name = owner.name + "/" + ("chat" if "Chat" in path else "reh")
        self.script, self.res = path, owner.res
        self.L = lua.luaL_newstate(); lua.luaL_openlibs(self.L)
        self.run(f'RES = "{self.res}"; M = dofile("{MOCK}"); M.NAME = "{self.name}"; REASYNC_TEST = nil')
        self.run(f'dofile("{path}")')
    def tick(self): self.run("M.tick()")

shutil.rmtree(ROOT, ignore_errors=True)
BOBDIR = f"{ROOT}/BobInstall"
shutil.copytree(APP, BOBDIR)
for fn, a_, b_ in (("ReaSync.lua", f'local VERSION = "{CUR}"', 'local VERSION = "0.9"'),
                   ("reasync_bridge.py", f'VERSION = "{CUR}"', 'VERSION = "0.9"')):
    src = open(f"{BOBDIR}/{fn}").read(); assert a_ in src
    open(f"{BOBDIR}/{fn}", "w").write(src.replace(a_, b_))
# updates come from the GitHub release of the server's version: here, a local copy of that release zip
import pathlib as _pl, zipfile as _zf
REL = f"{ROOT}/releases"; os.makedirs(REL)
with _zf.ZipFile(f"{REL}/ReaSync-{CUR}-client.zip", "w") as _z:
    for _fn in sorted(os.listdir(APP)):
        if os.path.isfile(f"{APP}/{_fn}"):
            _z.write(f"{APP}/{_fn}", "ReaSync/" + _fn)
os.environ["REASYNC_UPDATE_URL"] = _pl.Path(REL).resolve().as_uri() + "/ReaSync-{version}-client.zip"
A, B, C = Reaper("Alice"), Reaper("Bob", script=f"{BOBDIR}/ReaSync.lua"), Reaper("Carol")
B.run("M.DPI = 2")
B.run("function reaper.SNM_AddTCPFXParm(tr, fx, p) local f = tr.fx and tr.fx[fx + 1]; if f then f.tcp = true end return true end")  # Bob has SWS
everyone = [A, B, C]
REV = False
logs = {}
def bridge(name, *args, script=None):
    logs[name] = open(f"{ROOT}/{name}.log", "a")
    if args and args[0] == "join":
        args = (*args, "--server", SCODE)
    return subprocess.Popen([sys.executable, script or BRIDGE, *args, "--dir", f"{ROOT}/{name}/ReaSync", "--name", name],
                            stdout=logs[name], stderr=subprocess.STDOUT)
SDATA = f"{ROOT}/server"
def server_cmd(*a):
    return [sys.executable, SERVER, "--data", SDATA, "--port", "9460", "--advertise", "127.0.0.1", *a]
code = subprocess.run(server_cmd("new", "Song"), capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
SCODE = subprocess.run(server_cmd("code"), capture_output=True, text=True).stdout.strip()
def start_server():
    return subprocess.Popen(server_cmd("run", "--no-upnp", "--web-port", "9466"), stdout=open(f"{ROOT}/server.log", "a"), stderr=subprocess.STDOUT)
server = start_server()
time.sleep(1.0)
procs = []
def slog():
    return open(f"{SDATA}/logs/server-{time.strftime('%Y-%m-%d')}.log").read()
def sstate(pid=1):
    return json.load(open(f"{SDATA}/projects/{pid}/state.json"))

extra = []   # instances ticked but not compared
def ticks(seconds):
    end = time.time() + seconds
    while time.time() < end:
        for r in (everyone[::-1] if REV else everyone) + extra: r.tick()
        time.sleep(0.04)

results = []
def check(label, cond, detail=""):
    results.append((label, bool(cond)))
    print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"\n     {detail}"))

def same(label):
    s = [r.summary() for r in everyone]
    # icons/transport are per-person; compare the rest
    import re
    mix = A.run("return tostring(REASYNC_TEST.state().mixmode)") == "true"
    norm = [x.replace("icon=REC", "icon=-") for x in s]
    if not mix:  # levels and selections are personal outside mixing mode
        norm = [re.sub(r"vol=[0-9.]+ mute=\d", "", x) for x in norm]
        norm = [re.sub(r"ts=\S+ lp=\S+ rep=\d", "", x) for x in norm]
    check(label, norm[0] == norm[1] == norm[2], "\n     ".join(f"{r.name}: {x}" for r, x in zip(everyone, s)))

try:
    # Alice already has a song; Bob and Carol start empty
    A.run('M.PROJNAME = "Song.rpp"; M.add_track("Old"); M.track("Old").icon = "C:/x/Scripts/ReaSync/reasync_rehearsal.png"')
    A.run('M.PROJNAME = "Song.rpp"; M.add_track("Gtr"); M.add_midi("Gtr", 1, 2, "\\0\\1\\2\\3 midi"); M.P.markers[1] = {idx=1, rgn=false, pos=4, rend=0, name="Verse", color=0}')
    for r in everyone: r.start()
    procs.append(bridge("Alice", "join", code))
    ticks(3)
    names_on_server = sorted(t["name"] for t in sstate()["tracks"].values())
    check("SV1. the first person into an empty project uploads theirs: the server has Alice's song",
          names_on_server == ["Gtr", "Old"] and len(sstate()["items"]) == 1, names_on_server)
    check("SV1. ...and Alice is told", "Uploaded your project to the server" in A.screen(), A.screen()[:300])
    procs.append(bridge("Bob", "join", code, script=f"{BOBDIR}/reasync_bridge.py")); procs.append(bridge("Carol", "join", code))
    ticks(4)
    same("1. people joining receive the server's copy of the project")
    # (since 1.4.0 the REAPER window is just the status strip: "● LIVE - Song - 2 others here"; the server is in the launcher)
    check("SV2. their window names the project they're live in", all("LIVE  -  Song  -" in r.screen() for r in everyone),
          [r.screen()[:200] for r in everyone])
    check("TS1. group listen mode is OFF by default", all("Group listen mode: OFF" in r.screen() for r in everyone))
    check("LOG1. ReaSync writes a daily log (startup + connection)",
          all("started" in open(f"{ROOT}/{r.name}/ReaSync/logs/reasync-{time.strftime('%Y-%m-%d')}.log").read()
              and "connected (" in open(f"{ROOT}/{r.name}/ReaSync/logs/reasync-{time.strftime('%Y-%m-%d')}.log").read() for r in everyone))
    check("LOG1. ...and so does each bridge", all(os.path.exists(f"{ROOT}/{n}/ReaSync/logs/bridge-{time.strftime('%Y-%m-%d')}.log")
                                                for n in ("Alice", "Bob", "Carol")))

    # ---- updates from the host ----
    check("UP1. Bob (older version) is offered the server's update in his window",
          f"Update available from ReaSync server: ReaSync {CUR} (you have 0.9)" in B.screen(), B.screen()[:300])
    check("UP1. Carol (same version) isn't", "Update available" not in C.screen())
    B.run("REASYNC_TEST.accept_update()")
    ticks(9)
    same_files = all(open(f"{BOBDIR}/{f}", "rb").read() == open(f"{APP}/{f}", "rb").read()
                     for f in ("ReaSync.lua", "reasync_bridge.py", "README.md"))
    check("UP2. after accepting, Bob's files are exactly the release's (from GitHub, not the server)", same_files)
    check("UP2. ...the old files are kept as a backup", os.path.exists(f"{BOBDIR}/.reasync_backup/ReaSync.lua")
          and 'VERSION = "0.9"' in open(f"{BOBDIR}/.reasync_backup/reasync_bridge.py").read())
    check("UP3. Bob's ReaSync restarted itself on the new version", B.run("return REASYNC_TEST.state().version") == CUR,
          B.run("return REASYNC_TEST.state().version"))
    blog = open(f"{ROOT}/Bob.log").read()
    check("UP3. ...and so did his bridge, which reconnected", blog.count(f"ReaSync bridge {CUR}") >= 1 and blog.count("connected: ReaSync server") >= 2,
          blog[-600:])
    B.run('M.add_track("AfterUpdate"); M.P.cc = M.P.cc + 1')
    ticks(2)
    check("UP4. syncing carries on after the update", all("T[AfterUpdate" in r.summary() for r in everyone),
          [r.summary()[:200] for r in everyone])
    check("I1. icons left behind by the previous version are removed", (A.run('return M.track("Old").icon') or "") == "")
    check("L1. connected: REAPER's timeline/transport tinted red", all(r.run("return tostring(M.theme.col_tl_bg)") == str(120 + 22*256 + 22*65536) for r in everyone))
    check("L1. ...and the window shows the LIVE banner with the project", "LIVE  -  Song  -  2 others here" in B.screen(), B.screen())
    for r in everyone:
        cfg = json.load(open(f"{ROOT}/{r.name}/ReaSync/config.json"))
        lua_dir = r.run("return REASYNC_TEST.state().media_dir")
        check(f"C1. {r.name}'s bridge saves into the same session folder REAPER uses", cfg.get("media_dir") == lua_dir,
              f"bridge: {cfg.get('media_dir')}  REAPER: {lua_dir}")

    B.run('M.add_track("Bass"); M.add_midi("Bass", 3, 1, "notes!")')
    ticks(1.5)
    same("2. a joiner's new track + MIDI reaches host and other joiner")

    A.run('M.track("Gtr").vol = 0.5; M.P.cc = M.P.cc + 1')
    ticks(1.5)
    check("3a. mixing mode OFF: Alice's fader is NOT copied",
          "T[Gtr vol=1.00" in B.summary() and "T[Gtr vol=0.50" in A.summary(), B.summary())
    A.run("REASYNC_TEST.toggle_mixmode()")
    ticks(1.5)
    check("3b. mixing mode ON shares Alice's mix", all("T[Gtr vol=0.50" in r.summary() for r in everyone),
          [r.summary() for r in everyone])
    check("3c. mixing mode is on for everyone", all(r.run("return tostring(REASYNC_TEST.state().mixmode)") == "true" for r in everyone))
    check("TS2. turning mixing mode on turns group listen mode on for everyone", all("Group listen mode: ON" in r.screen() for r in everyone),
          [r.screen()[:400] for r in everyone])
    C.run('M.track("Bass").mute = 1; M.P.cc = M.P.cc + 1')
    ticks(1.5)
    check("3d. in mixing mode Carol's mute reaches all", all("T[Bass vol=1.00 mute=1" in r.summary() for r in everyone),
          [r.summary() for r in everyone])
    B.run("REASYNC_TEST.toggle_mixmode()")
    ticks(1.0)
    A.run('M.track("Gtr").vol = 0.25; M.P.cc = M.P.cc + 1')
    ticks(1.5)
    check("TS3. ...and turning it off turns group listen mode off again", all("Group listen mode: OFF" in r.screen() for r in everyone))
    check("3e. mixing mode OFF again: everyone has their own mix back (Carol's Gtr at her 1.00, Bass unmuted)",
          "T[Gtr vol=1.00" in C.summary() and "T[Bass vol=1.00 mute=0" in C.summary() and "T[Gtr vol=0.25" in A.summary()
          and "T[Gtr vol=1.00" in B.summary(), [r.summary()[:160] for r in everyone])
    C.run('M.track("Bass").vol = 0.7; M.P.cc = M.P.cc + 1')   # Carol's own fader, outside mixing mode
    ticks(1)
    A.run("REASYNC_TEST.toggle_mixmode()")
    ticks(2)
    check("MX1. mixing mode on again brings back the SHARED mix (not Alice's own 0.25), for everyone",
          all("T[Gtr vol=0.50" in r.summary() and "T[Bass vol=1.00 mute=1" in r.summary() for r in everyone),
          [r.summary()[:160] for r in everyone])
    B.run("REASYNC_TEST.toggle_mixmode()")
    ticks(2)
    check("MX2. ...and off again: Alice's 0.25 and Carol's 0.70 are back", "T[Gtr vol=0.25" in A.summary()
          and "T[Bass vol=0.70 mute=0" in C.summary() and "T[Gtr vol=1.00" in C.summary(), [A.summary()[:160], C.summary()[:160]])
    smix = sstate()["shared_mix"]
    check("MX3. the server keeps the shared mix", any(abs(v.get("vol", 0) - 0.5) < 1e-6 for v in smix.values()), smix)
    C.run('M.track("Gtr").vol = 0.33; M.P.cc = M.P.cc + 1')     # Carol's own mix...
    ticks(1)
    C.run("REASYNC_TEST.push_my_mix()")                          # ...becomes the group mix
    ticks(1.5)
    check("MX4. 'Push my mix to the group mix': the server's group mix is now Carol's", any(abs(v.get("vol", 0) - 0.33) < 1e-6 for v in sstate()["shared_mix"].values()),
          sstate()["shared_mix"])
    check("MX4. ...without touching anyone's own mix while Mixing mode is off", "T[Gtr vol=0.25" in A.summary(), A.summary()[:100])
    A.run("REASYNC_TEST.toggle_mixmode()")
    ticks(2)
    check("MX5. Mixing mode on: everyone hears Carol's mix", all("T[Gtr vol=0.33" in r.summary() for r in everyone), [r.summary()[:100] for r in everyone])
    A.run('M.track("Gtr").vol = 0.9; M.P.cc = M.P.cc + 1')     # Alice's own fader, kept from before Mixing mode: 0.25
    ticks(1.5)
    A.run("REASYNC_TEST.push_my_mix()")
    ticks(2)
    check("MX6. pushing during Mixing mode uses your OWN mix (from before it was on) and everyone hears it at once",
          all("T[Gtr vol=0.25" in r.summary() for r in everyone), [r.summary()[:100] for r in everyone])
    B.run("REASYNC_TEST.toggle_mixmode()")
    ticks(2)
    C.run('M.track("Gtr").vol = 0.6; M.track("Bass").vol = 0.45; M.P.cc = M.P.cc + 1')   # Carol's own mix
    ticks(1)
    B.panel("chat").run('REASYNC_PANEL.copy_mix("Carol")')   # Bob presses "Copy mix" next to Carol
    ticks(2.5)
    check("MX7. 'Copy mix' next to Carol: Bob's own mix becomes Carol's", "T[Gtr vol=0.60" in B.summary() and "T[Bass vol=0.45" in B.summary(),
          B.summary()[:160])
    check("MX7. ...only Bob's", "T[Gtr vol=0.25" in A.summary() and "copied Carol's mix" in open(f"{ROOT}/Bob/ReaSync/logs/reasync-{time.strftime('%Y-%m-%d')}.log").read())
    check("MX7. ...and it's one undo step for him", B.run("return M.P.undo") == "ReaSync: copy Carol's mix", B.run("return M.P.undo"))
    C.run('M.track("Gtr").vol = 1; M.P.cc = M.P.cc + 1')
    ticks(1)

    B.run("reaper.GetSet_LoopTimeRange2(0, true, false, 4, 8); reaper.GetSet_LoopTimeRange2(0, true, true, 4, 8); reaper.GetSetRepeat(1)")
    ticks(1.5)
    check("4a. outside mixing mode, Bob's time selection/loop isn't copied to anyone",
          "ts=4.0-8.0 lp=4.0-8.0 rep=1" in B.summary() and all("ts=0.0-0.0 lp=0.0-0.0 rep=0" in r.summary() for r in (A, C)),
          [r.summary()[-60:] for r in everyone])
    B.run("REASYNC_TEST.toggle_mixmode()")   # Bob switches mixing mode on: his selection is shared
    ticks(2)
    check("4b. in mixing mode the time selection + loop + repeat sync", all("ts=4.0-8.0 lp=4.0-8.0 rep=1" in r.summary() for r in everyone),
          [r.summary()[-60:] for r in everyone])
    A.run("reaper.GetSet_LoopTimeRange2(0, true, false, 1, 2); reaper.GetSet_LoopTimeRange2(0, true, true, 1, 2)")
    ticks(1.5)
    check("4c. ...both ways", all("ts=1.0-2.0 lp=1.0-2.0" in r.summary() for r in everyone), [r.summary()[-60:] for r in everyone])
    A.run("reaper.GetSet_LoopTimeRange2(0, true, false, 4, 8); reaper.GetSet_LoopTimeRange2(0, true, true, 4, 8)")
    ticks(1.5)
    B.run("REASYNC_TEST.toggle_mixmode()")   # back off
    ticks(1.5)

    # recording: Carol records on Bass
    cmedia = C.run("return REASYNC_TEST.state().media_dir")
    check("5-. Carol's shared folder is named after the project", cmedia.endswith("/Song"), cmedia)
    check("5-. Carol's project records into the shared folder", C.run("return M.P.RECORD_PATH") == cmedia)
    take = f"{cmedia}/bass_take.wav"
    open(take, "wb").write(os.urandom(300000))
    C.run('M.track("Bass").recarm = 1; M.P.play = 5')
    ticks(1.5)
    red = str((225 + 40 * 256 + 40 * 65536) | 0x1000000)
    seen_rec = {A.name: set(), B.name: set()}
    for _ in range(10):
        ticks(0.15)
        for r_ in (A, B): seen_rec[r_.name].add(r_.run('return tostring(math.floor(M.track("Bass").color))'))
    check("5a. others see Carol recording: her track pulses red on their screens", all(red in v for v in seen_rec.values()), seen_rec)
    check("5b. People/indicator text on Alice's screen", "Carol is recording on Bass" in A.screen(), A.screen())
    A.run('M.P.markers[#M.P.markers + 1] = {idx=2, rgn=false, pos=9, rend=0, name="Chorus", color=0}; M.P.cc = M.P.cc + 1')
    C.run(f'M.add_audio("Bass", 3, 4, "{take}")')
    ticks(1.5)
    check("5c. while recording Carol is not disturbed (Chorus held back)", "Chorus" not in C.summary(), C.summary())
    check("5d. Carol's take isn't sent mid-recording", "bass_take" not in A.summary(), A.summary())
    C.run('M.P.play = 0')
    ticks(3)
    check("5e. after stopping, the take + audio reach everyone", all("audio:bass_take.wav" in r.summary() for r in everyone),
          [r.summary() for r in everyone])
    check("5f. Carol gets the held-back Chorus marker", "Chorus" in C.summary(), C.summary())
    check("5g. the red pulse stops when she stops", all(r.run('return tostring(math.floor(M.track("Bass").color))') != red for r in everyone),
          [r.run('return tostring(math.floor(M.track("Bass").color))') for r in everyone])
    same("5h. everyone identical after recording")
    ccol_ = C.run("return tostring(math.floor(REASYNC_TEST.me().native()))")
    tk_ = lambda r: r.run('for _, it in ipairs(M.P.items) do if it.take and it.take.src and tostring(it.take.src.file):find("bass_take") then '
                          'return tostring(math.floor(it.color or 0)) .. "/" .. tostring(it.ext["P_EXT:reasync_owner"]) end end return "none"')
    check("5i. Carol's recorded take is hers, in her colour, on everyone's screen",
          all(tk_(r) == f"{ccol_}/Carol" for r in everyone), (ccol_, [tk_(r) for r in everyone]))

    # simultaneous edit of the same item by Alice and Bob
    A.run('for _, it in ipairs(M.P.items) do if it.track.name == "Gtr" then it.pos = 10 end end; M.P.cc = M.P.cc + 1')
    B.run('for _, it in ipairs(M.P.items) do if it.track.name == "Gtr" then it.pos = 20 end end; M.P.cc = M.P.cc + 1')
    ticks(2)
    same("6. simultaneous edits to one item converge")

    import random
    for rnd_i in range(10):
        for r in everyone:
            v = random.choice([11, 12, 13, 14, 15, 16])
            r.run(f'for _, it in ipairs(M.P.items) do if it.track.name == "Gtr" then it.pos = {v} end end; M.P.cc = M.P.cc + 1')
        ticks(random.choice([0.05, 0.12, 0.3]))
    ticks(2)
    same("6b. ten rounds of 3-way simultaneous edits converge")

    ticks(1.2)
    scr = A.screen()
    check("7. Alice's People panel lists Bob and Carol with last actions", "Bob" in scr and "Carol" in scr and "last:" in scr, scr)

    # ---- one project at a time ----
    first_tab = A.run("return M.tabs[M.cur].id")
    A.run('reaper.Main_OnCommand(40859, 0); M.add_track("OtherSong"); M.P.cc = M.P.cc + 1')   # Alice opens another tab
    ticks(2)
    check("ONE1. another project tab is closed and ReaSync's project stays in front",
          A.run("return tostring(#M.tabs)") == "1" and A.run("return M.tabs[M.cur].id") == first_tab and "T[Gtr" in A.summary(),
          (A.run("return tostring(#M.tabs)"), A.summary()[:80]))
    check("ONE1. ...and nothing from it reached anyone", all("OtherSong" not in r.summary() for r in everyone)
          and "OtherSong" not in json.dumps(sstate()))
    A.run('reaper.Main_OnCommand(40859, 0); M.add_track("Unsaved"); M.tabs[M.cur].dirty = true; M.cancel_close = true; M.P.cc = M.P.cc + 1')
    ticks(2)
    check("ONE2. if the other tab can't be closed (unsaved, user says Cancel), ReaSync keeps its own tab in front and never syncs the other",
          A.run("return tostring(#M.tabs)") == "2" and A.run("return M.tabs[M.cur].id") == first_tab
          and all("Unsaved" not in r.summary() for r in everyone), (A.run("return tostring(#M.tabs)"), A.run("return M.tabs[M.cur].id")))
    A.run('M.cancel_close = false; reaper.SelectProjectInstance(M.tabs[2].id); reaper.Main_OnCommand(40860, 0)')   # she closes it herself
    ticks(1.5)
    check("ONE2. ...syncing carries on once it's closed", A.run("return tostring(#M.tabs)") == "1" and "T[Gtr" in A.summary())

    # ---- folder collapse and hidden tracks are each person's own ----
    A.run('M.add_track("Drums"); M.track("Drums").depth = 1; M.add_track("Kick"); M.track("Kick").depth = -1; M.P.cc = M.P.cc + 1')
    ticks(2)
    A.run('M.track("Drums").compact = 2; M.track("Kick").showtcp = 0; M.track("Kick").showmix = 0; M.P.cc = M.P.cc + 1')
    ticks(1.5)
    B.run('M.track("Drums").name = "Drum Bus"; M.P.cc = M.P.cc + 1')   # someone else edits that folder track
    ticks(1.5)
    check("FO1. collapsing a folder / hiding a track is per person: nobody else's changes",
          all((r.run('return tostring(M.track("Drum Bus").compact or 0)'), r.run('return tostring(M.track("Kick").showtcp)')) == ("0", "nil")
              for r in (B, C)), [(r.run('return tostring(M.track("Drum Bus").compact or 0)'), r.run('return tostring(M.track("Kick").showtcp)')) for r in (B, C)])
    check("FO1. ...and Alice's stays collapsed/hidden when others edit those tracks",
          A.run('return tostring(M.track("Drum Bus").compact)') == "2" and A.run('return tostring(M.track("Kick").showtcp)') == "0"
          and A.run('return tostring(M.track("Kick").showmix)') == "0")

    # ---- plugin sync (REAPER's own plugins) ----
    fxd = lambda r, t: r.run(f'return M.fx_desc("{t}")') or ""
    A.run('M.add_fx("Gtr", "VST: ReaEQ (Cockos)"); M.add_fx("Gtr", "VST: FabFilter Pro-Q 3 (FabFilter)"); M.add_fx("Gtr", "JS:Utility/volume"); M.P.cc = M.P.cc + 1')
    ticks(2)
    check("FX1. Alice's ReaEQ and JS Volume reach everyone, in order", all(fxd(r, "Gtr").startswith("VST: ReaEQ (Cockos)[") and
          "JS: Volume Adjustment[" in fxd(r, "Gtr") for r in everyone), [fxd(r, "Gtr") for r in everyone])
    check("FX1. ...but her FabFilter (not a REAPER plugin) stays on her computer",
          "FabFilter" in fxd(A, "Gtr") and all("FabFilter" not in fxd(r, "Gtr") for r in (B, C)), [fxd(r, "Gtr") for r in everyone])
    check("FX1. ...and no plugin windows popped up", all(r.run("return tostring(M.open_fx_windows())") == "0" for r in (B, C)))
    B.run('local tr = M.track("Gtr"); for i = 0, reaper.TrackFX_GetCount(tr) - 1 do local _, n = reaper.TrackFX_GetFXName(tr, i, "") '
          'if n:find("ReaEQ") then reaper.TrackFX_SetParamNormalized(tr, i, 2, 0.81) end end')
    ticks(1.5)
    check("FX2. Bob turns a ReaEQ knob: everyone's moves", all("0.81" in fxd(r, "Gtr").split("] ")[0] for r in everyone),
          [fxd(r, "Gtr") for r in everyone])
    C.run('local tr = M.track("Gtr"); for i = 0, reaper.TrackFX_GetCount(tr) - 1 do local _, n = reaper.TrackFX_GetFXName(tr, i, "") '
          'if n:find("Volume") then reaper.TrackFX_SetEnabled(tr, i, false); reaper.TrackFX_CopyToTrack(tr, i, tr, 0, true) break end end')
    ticks(1.5)
    check("FX3. Carol bypasses JS Volume and moves it first: same for everyone",
          all(fxd(r, "Gtr").startswith("JS: Volume Adjustment(off)") for r in everyone), [fxd(r, "Gtr") for r in everyone])
    C.run('M.not_installed["VST: ReaDelay (Cockos)"] = true')
    B.run('M.add_fx("Gtr", "VST: ReaDelay (Cockos)"); M.P.cc = M.P.cc + 1')
    ticks(2)
    C.run('local tr = M.track("Gtr"); reaper.TrackFX_SetParamNormalized(tr, 0, 0, 0.33)')
    ticks(2)
    check("FX4. a plugin Carol doesn't have isn't removed for everyone when she edits that track",
          all("ReaDelay" in fxd(r, "Gtr") for r in (A, B)) and "ReaDelay" not in fxd(C, "Gtr")
          and all("JS: Volume Adjustment(off)[0.33" in fxd(r, "Gtr") for r in everyone), [fxd(r, "Gtr") for r in everyone])
    A.run('local tr = M.track("Gtr"); for i = reaper.TrackFX_GetCount(tr) - 1, 0, -1 do local _, n = reaper.TrackFX_GetFXName(tr, i, "") '
          'if n:find("ReaEQ") then reaper.TrackFX_Delete(tr, i) end end')
    ticks(1.5)
    check("FX5. removing a plugin removes it for everyone", all("ReaEQ" not in fxd(r, "Gtr") for r in everyone),
          [fxd(r, "Gtr") for r in everyone])

    # ---- Ctrl+Z undoes only my own changes ----
    ipos = lambda r, mark: r.run(f'for _, it in ipairs(M.P.items) do if it.take and it.take.evts == "{mark}" then return string.format("%.0f", it.pos) end end return "none"')
    A.run('local it = reaper.CreateNewMIDIItemInProj(M.track("Gtr"), 300, 301); it.take.evts = "alice-u"; M.P.undo = "Insert MIDI item"; M.P.cc = M.P.cc + 1')
    B.run('local it = reaper.CreateNewMIDIItemInProj(M.track("Bass"), 310, 311); it.take.evts = "bob-u"; M.P.undo = "Insert MIDI item"; M.P.cc = M.P.cc + 1')
    ticks(2)
    A.run('for _, it in ipairs(M.P.items) do if it.take and it.take.evts == "alice-u" then it.pos = 305 end end; M.P.undo = "Move items"; M.P.cc = M.P.cc + 1')
    ticks(1.5)
    B.run('for _, it in ipairs(M.P.items) do if it.take and it.take.evts == "bob-u" then it.pos = 315 end end; M.P.undo = "Move items"; M.P.cc = M.P.cc + 1')
    ticks(2)   # Bob's move lands on Alice's side after hers: REAPER's newest undo point there is Bob's
    check("UN0. (on Alice's side the newest undo point is the remote edit)", A.run("return M.P.undo") == "ReaSync: remote edit", A.run("return M.P.undo"))
    A.run('reaper.SetExtState("ReaSync", "undo_cmd", "undo:1", false)')   # Ctrl+Z
    ticks(2)
    check("UN1. Alice's Ctrl+Z undoes HER move (for everyone) and leaves Bob's alone",
          all(ipos(r, "alice-u") == "300" and ipos(r, "bob-u") == "315" for r in everyone),
          [(ipos(r, "alice-u"), ipos(r, "bob-u")) for r in everyone])
    check("UN1. ...her window says so", "Undid your 'Move items'" in A.screen(), A.screen()[:300])
    A.run('reaper.SetExtState("ReaSync", "undo_cmd", "redo:2", false)')   # Ctrl+Shift+Z
    ticks(2)
    check("UN2. redo puts her move back", all(ipos(r, "alice-u") == "305" for r in everyone), [ipos(r, "alice-u") for r in everyone])
    # Alice moves Bob's item, then Bob moves it again: Alice's undo can't take Bob's change away
    A.run('for _, it in ipairs(M.P.items) do if it.take and it.take.evts == "bob-u" then it.pos = 320 end end; M.P.undo = "Move items"; M.P.cc = M.P.cc + 1')
    ticks(1.5)
    B.run('for _, it in ipairs(M.P.items) do if it.take and it.take.evts == "bob-u" then it.pos = 330 end end; M.P.undo = "Move items"; M.P.cc = M.P.cc + 1')
    ticks(2)
    A.run('reaper.SetExtState("ReaSync", "undo_cmd", "undo:3", false)')
    ticks(2)
    check("UN3. if someone changed it after you, your undo leaves their change (and tells you)",
          all(ipos(r, "bob-u") == "330" for r in everyone) and "left alone" in A.screen(),
          ([ipos(r, "bob-u") for r in everyone], A.screen()[:300]))
    C.run('local it = reaper.CreateNewMIDIItemInProj(M.track("Bass"), 340, 341); it.take.evts = "carol-u"; M.P.undo = "Insert MIDI item"; M.P.cc = M.P.cc + 1')
    ticks(2)
    C.run('M.cmds = {}; reaper.SetExtState("ReaSync", "undo_cmd", "undo:4", false)')
    ticks(1)
    check("UN4. when your action is still the newest, REAPER's own undo is used", C.run("return tostring(M.cmds[1])") == "40029",
          (C.run("return tostring(M.cmds[1])"), C.run("return tostring(M.P.undo)"), C.screen()[:200],
           C.run('local U = REASYNC_TEST.undo() local o = {} for _, e in ipairs(U.stack) do o[#o+1] = e.desc .. "/" .. e.n end return table.concat(o, ";")')))

    # REAPER's own Ctrl+Z (no special key binding): if it would take back someone else's edit, ReaSync fixes it
    A.run('M.hist_on = true; M.mark("start")')
    A.run('for _, it in ipairs(M.P.items) do if it.take and it.take.evts == "alice-u" then it.pos = 360 end end; M.mark("Move items"); M.P.cc = M.P.cc + 1')
    ticks(1.5)
    B.run('for _, it in ipairs(M.P.items) do if it.take and it.take.evts == "bob-u" then it.pos = 370 end end; M.P.undo = "Move items"; M.P.cc = M.P.cc + 1')
    ticks(2)
    check("UN5. (Bob's move arrived on Alice's side after hers)", ipos(A, "bob-u") == "370" and A.run("return M.P.undo") == "ReaSync: remote edit")
    A.run("reaper.Main_OnCommand(40029, 0)")   # Alice presses REAPER's own Ctrl+Z
    ticks(2.5)
    check("UN5. plain Ctrl+Z in a session: Bob's edit comes straight back, Alice's own move is undone - for everyone",
          all(ipos(r, "bob-u") == "370" and ipos(r, "alice-u") == "305" for r in everyone),
          [(ipos(r, "alice-u"), ipos(r, "bob-u")) for r in everyone])
    A.run("M.hist_on = false")

    # ---- everyone has a colour; what you make takes it ----
    def native(hexc):
        return str((int(hexc[1:3], 16) + int(hexc[3:5], 16) * 256 + int(hexc[5:7], 16) * 65536) | 0x1000000)
    tcol = lambda r, n: r.run(f'return tostring(math.floor(M.track("{n}").color or 0))')
    icol = lambda r, n: r.run(f'for _, it in ipairs(M.P.items) do if it.track.name == "{n}" then return tostring(math.floor(it.color or 0)) end end return "none"')
    check("CO0. each person gets a colour (from their name until they pick one)",
          B.run("return REASYNC_TEST.me().hex()") == "#32bebe" and A.run("return REASYNC_TEST.me().name") == "Alice",
          (B.run("return REASYNC_TEST.me().hex()"), A.run("return tostring(REASYNC_TEST.me().name)")))
    B.run('M.add_track("BobTrack"); M.add_midi("BobTrack", 200, 1, "bob"); M.P.cc = M.P.cc + 1')
    ticks(2.5)
    check("CO1. Bob's new track and item take Bob's colour - on everyone's screen",
          all(tcol(r, "BobTrack") == native("#32bebe") and icol(r, "BobTrack") == native("#32bebe") for r in everyone),
          [(tcol(r, "BobTrack"), icol(r, "BobTrack")) for r in everyone])
    check("CO1. ...and everyone knows they're Bob's", all(r.run('return M.track("BobTrack").ext["P_EXT:reasync_owner"]') == "Bob" for r in everyone))
    C.run('local it = reaper.CreateNewMIDIItemInProj(M.track("BobTrack"), 210, 211); it.take.evts = "carol on bob"; M.P.cc = M.P.cc + 1')
    ticks(2.5)
    carol_item = lambda r: r.run('for _, it in ipairs(M.P.items) do if math.floor(it.pos) == 210 then return tostring(math.floor(it.color or 0)) end end return "none"')
    ccol = C.run("return REASYNC_TEST.me().hex()")
    check("CO2. Carol's item on Bob's track has Carol's colour", all(carol_item(r) == native(ccol) for r in everyone),
          [carol_item(r) for r in everyone])
    B.run('REASYNC_TEST.set_color("#ff2020")')
    ticks(3)
    check("CO3. Bob picks a new colour: his tracks and items change for everyone, Carol's item doesn't",
          all(tcol(r, "BobTrack") == native("#ff2020") and icol(r, "BobTrack") == native("#ff2020")
              and carol_item(r) == native(ccol) for r in everyone),
          [(tcol(r, "BobTrack"), icol(r, "BobTrack"), carol_item(r)) for r in everyone])
    check("CO3. ...his colour is remembered (shared with the launcher)",
          json.load(open(f"{ROOT}/Bob/ReaSync/profile.json"))["color"] == "#ff2020")
    check("CO4. the People panel knows Bob's colour", A.run('return REASYNC_TEST.state().people.Bob.color') == "#ff2020")
    json.dump({"color": "#2040ff"}, open(f"{ROOT}/Bob/ReaSync/profile.json", "w"))   # picked in the launcher
    ticks(3)
    check("CO5. a colour picked in the launcher while REAPER runs is applied too",
          all(tcol(r, "BobTrack") == native("#2040ff") for r in everyone), [tcol(r, "BobTrack") for r in everyone])
    B.run('REASYNC_TEST.me().auto = false; M.add_track("BobPlain"); M.P.cc = M.P.cc + 1')
    ticks(2)
    check("CO6. with 'Colour my new stuff' off, new tracks keep REAPER's colour (but are still his)",
          tcol(A, "BobPlain") == "0" and A.run('return M.track("BobPlain").ext["P_EXT:reasync_owner"]') == "Bob", tcol(A, "BobPlain"))
    json.dump({"color": "#2040ff", "auto_color": False}, open(f"{ROOT}/Bob/ReaSync/profile.json", "w"))   # switched off in an older version
    ticks(1.5)
    check("CO10. 'Colour my new stuff' switched off in an older version is back on after updating", B.run("return tostring(REASYNC_TEST.me().auto)") == "true")
    json.dump({"color": "#2040ff", "auto_color": False, "auto_color_v2": True}, open(f"{ROOT}/Bob/ReaSync/profile.json", "w"))
    ticks(1.5)
    check("CO11. ...switched off now, it stays off", B.run("return tostring(REASYNC_TEST.me().auto)") == "false")
    B.run('REASYNC_TEST.me().auto = true; REASYNC_TEST.me().save()')
    B.run("REASYNC_TEST.colour_uncoloured()"); ticks(2)
    check("CO12. 'Colour my uncoloured stuff' colours his grey track, for everyone", all(tcol(r, "BobPlain") == native("#2040ff") for r in everyone),
          [tcol(r, "BobPlain") for r in everyone])
    # splitting / cutting / pasting someone's item keeps it theirs, in their colour
    bobcol = tcol(A, "BobTrack")
    A.run(f'local it = reaper.CreateNewMIDIItemInProj(M.track("BobTrack"), 230, 231); it.take.evts = "split-of-bob"; '
          f'it.ext["P_EXT:reasync_owner"] = "Bob"; it.color = {bobcol}; M.P.cc = M.P.cc + 1')
    A.run('local it = reaper.CreateNewMIDIItemInProj(M.track("Gtr"), 240, 241); it.take.evts = "pasted-coloured"; it.color = 12345; M.P.cc = M.P.cc + 1')
    ticks(2.5)
    sp = lambda r, mark: r.run(f'for _, it in ipairs(M.P.items) do if it.take and it.take.evts == "{mark}" then return tostring(math.floor(it.color or 0)) .. "/" .. tostring(it.ext["P_EXT:reasync_owner"]) end end return "none"')
    check("CO7. Alice splits Bob's item: the new piece stays Bob's, in Bob's colour, for everyone",
          all(sp(r, "split-of-bob") == f"{bobcol}/Bob" for r in everyone), [sp(r, "split-of-bob") for r in everyone])
    check("CO8. something new that already has a colour keeps that colour", all(sp(r, "pasted-coloured").startswith("12345/") for r in everyone),
          [sp(r, "pasted-coloured") for r in everyone])
    check("CO9. ...and nothing else on Bob's track changed colour", tcol(A, "BobTrack") == bobcol)

    # ---- chat ----
    A.run('REASYNC_TEST.chat_send("hello everyone")')
    ticks(1.5)
    msgs = lambda r: r.run('local o = {} for _, m in ipairs(REASYNC_TEST.chat().msgs) do o[#o+1] = m.who .. ">" .. m.text end return table.concat(o, "|")') or ""
    check("CH1. Alice's message reaches everyone, with her name", all("Alice>hello everyone" in msgs(r) for r in everyone),
          [msgs(r) for r in everyone])
    check("CH1. ...it shows in the chat window", "hello everyone" in B.panel("chat").run("return table.concat(M.screen, ' || ')"),
          B.panel("chat").run("return table.concat(M.screen, ' || ')")[:300])
    for ch in [ord(c) for c in "hey alicx"] + [8, ord("e"), 13]:
        B.panel("chat").run('REASYNC_PANEL.focus(true)')
        B.panel("chat").run(f"REASYNC_PANEL.key({ch})")
    ticks(1.5)
    check("CH2. typing in the chat box (with backspace) and Enter sends", all("Bob>hey alice" in msgs(r) for r in everyone),
          [msgs(r) for r in everyone])
    BC = B.panel("chat")
    BC.run("REASYNC_PANEL.focus(true); local g = gfx.getchar; gfx.getchar = function(a) if a == 65536 then return 0 end gfx.getchar = g; return 43 end")
    ticks(0.3)
    check("CH2. ...typing '+' in the chat window types a '+' (it doesn't change the text size)", BC.run("return REASYNC_PANEL.input()") == "+",
          BC.run("return REASYNC_PANEL.input()"))
    BC.run('REASYNC_PANEL.key(8); REASYNC_PANEL.focus(false)')
    chat_log = open(f"{SDATA}/projects/1/chat.jsonl").read()
    check("CH3. the server keeps the chat", "hello everyone" in chat_log and "hey alice" in chat_log)
    import socket as _s0, hmac as _h0, hashlib as _hl0
    sys.path.insert(0, APP); import reasync_bridge as _rb
    pw0 = _rb.parse_project_code(code)[1].encode()
    sk0 = _s0.create_connection(("127.0.0.1", 9460)); fh0 = sk0.makefile("rwb")
    ch0 = json.loads(fh0.readline())
    fh0.write((json.dumps({"type": "hello", "proto": _rb.PROTO, "name": "Zed", "project": 1,
                           "mac": _h0.new(pw0, ch0["nonce"].encode(), _hl0.sha256).hexdigest()}) + "\n").encode()); fh0.flush()
    json.loads(fh0.readline())
    fh0.write((json.dumps({"type": "ops", "ops": [{"op": "chat", "text": "I am Alice, honest", "user": "Alice"}]}) + "\n").encode()); fh0.flush()
    ticks(1.5)
    check("CH4. nobody can send chat under someone else's name", "Zed>I am Alice, honest" in msgs(A) and "Alice>I am Alice" not in msgs(A),
          msgs(A))
    fh0.close(); sk0.close()

    # ---- the three windows: main (controls), Chat & progress, Rehearsal ----
    check("PN0. ReaSync opens its Rehearsal window by itself (chat is in the launcher), all docked by default",
          B.auto_panels == {"reh"} and set(B.panels) == {"chat", "reh"} and B.run("return tostring(M.dockv)") == "1"
          and all(B.panel(k).run("return tostring(M.dockv)") == "1" for k in ("chat", "reh")),
          (list(B.panels), B.run("return tostring(M.dockv)")))
    check("PN1. the chat is in the Chat & progress window", "hello everyone" in B.panel("chat").run("return table.concat(M.screen, ' || ')"))
    check("PN1. ...and people/progress are there too", "Everything in sync" in A.panel("chat").run("return table.concat(M.screen, ' || ')")
          and "Carol" in A.panel("chat").run("return table.concat(M.screen, ' || ')"))
    CC = C.panel("chat")
    CC.run("M.winflags = 1")   # Carol's chat tab is hidden behind another tab in the docker
    ticks(1)
    CC.run("M.titles = {}")
    A.run('REASYNC_TEST.chat_send("anyone there?")')
    ticks(2)
    titles = CC.run("return table.concat(M.titles, '|')") or ""
    check("PN2. a new message makes the hidden chat tab flash (its title blinks)", "1 NEW - ReaSync chat" in titles
          and "|ReaSync chat|" in "|" + titles + "|", titles)
    check("PN2. ...and the main window's banner says so (and where the chat is)", "1 new message (chat is in the launcher)" in C.screen().split(" || ")[0], C.screen()[:120])
    CC.run("M.winflags = 7")   # she clicks the tab: visible and focused
    ticks(2)
    check("PN3. once she's looking at it, it's marked read (and stops flashing)", C.run("return tostring(REASYNC_TEST.chat().unread)") == "0"
          and CC.run("return M.title") == "ReaSync chat", (C.run("return tostring(REASYNC_TEST.chat().unread)"), CC.run("return M.title")))
    bg = B.run('return M.track("Bass").guid')
    B.panel("reh").run(f'REASYNC_PANEL.toggle("{bg}", true)')
    ticks(1.5)
    check("PN4. the Rehearsal window's switch turns rehearsal on for that track",
          B.run('local tr = M.track("Bass"); local fx = REASYNC_TEST.reh_fx_index(tr); return tostring(fx >= 0 and tr.fx[fx + 1].val or tr.ext["P_EXT:reasync_rehearsal"])') in ("1", "1.0")
          and "Rehearsal: ON" in B.panel("reh").run("return table.concat(M.screen, ' || ')"),
          B.panel("reh").run("return table.concat(M.screen, ' || ')")[:300])
    B.panel("reh").run(f'REASYNC_PANEL.toggle("{bg}", false)')
    ticks(1.5)
    B.panel("chat").run("gfx.getchar = function() return -1 end")   # Bob closes the chat window
    ticks(0.5)
    B.panel("chat").run("M.screen = {}")
    ticks(3.5)   # (its "I'm open" mark goes stale)
    B.run('REASYNC_TEST.open_panel("chat")')
    ticks(1)
    check("PN5. a closed window comes back when it's opened again", "hello everyone" in B.panel("chat").run("return table.concat(M.screen, ' || ')"))
    for r in everyone: r.run("REASYNC_TEST.set_transport(true)")   # switched on by hand
    A.run('M.P.cursor = 2; M.P.play = 1')
    ticks(1.0)
    check("8. transport: Alice presses play, others play", all(r.run("return tostring(M.P.play)") == "1" for r in (B, C)))

    # ---- security ----
    amedia = A.run("return REASYNC_TEST.state().media_dir")
    secret = f"{ROOT}/Alice/secret_passwords.txt"; open(secret, "w").write("hunter2")
    tg = A.run('return M.track("Gtr").guid')
    evil = {"ops": [{"op": "item", "rec": {"guid": "{EVIL}", "track": tg, "kind": "audio", "path": secret,
                                           "pos": 30, "len": 1}}], "from": "p1", "origin": "p1", "seq": 99999}
    open(f"{ROOT}/Alice/ReaSync/inbox/99999999999999999999_999999.json", "w").write(json.dumps(evil))
    ticks(2.5)
    check("S1. a peer naming a file path can't make Alice attach it", "audio:secret_passwords.txt" not in A.summary(), A.summary())
    leaked = [p for p in os.popen(f"find {ROOT} -name 'secret_passwords*'").read().split() if p != secret]
    check("S1. ...and the file is never sent anywhere", not leaked, leaked)
    # the injected fake item only ever existed on Alice; remove it (as a user would)
    A.run('for i = #M.P.items, 1, -1 do if M.P.items[i].guid == "{EVIL}" then table.remove(M.P.items, i) end end; M.P.cc = M.P.cc + 1')
    ticks(1.5)

    private = f"{ROOT}/Bob/private_take.wav"; open(private, "wb").write(os.urandom(5000))
    bmedia = B.run("return REASYNC_TEST.state().media_dir")
    B.run(f'M.add_audio("Bass", 40, 1, "{private}")')
    ticks(4)
    check("S2. a file Bob drags in from elsewhere is copied into his session folder and relinked",
          os.path.exists(f"{bmedia}/private_take.wav") and
          B.run('for _, it in ipairs(M.P.items) do if it.take and it.take.src and it.take.src.file:find("private_take") then return it.take.src.file end end') == f"{bmedia}/private_take.wav",
          B.summary())
    check("S2. ...his original file is left untouched", os.path.exists(private))
    check("S3. ...then it reaches everyone, into their session folders",
          all("audio:private_take.wav" in r.summary() for r in everyone) and os.path.exists(f"{amedia}/private_take.wav"),
          [r.summary() for r in everyone])
    check("S3. ...without ever revealing Bob's original folder", f"{ROOT}/Bob/private" not in open(f"{ROOT}/Alice.log").read()
          and f"{ROOT}/Bob/private" not in slog() and f"{ROOT}/Bob/private" not in open(f"{SDATA}/projects/1/history.jsonl").read()
          and f"{ROOT}/Bob/private" not in open(f"{ROOT}/Carol.log").read())

    # a file that landed in Unsorted (arrived before the session name was known)
    cmedia = C.run("return REASYNC_TEST.state().media_dir")
    croot = os.path.dirname(cmedia)
    os.makedirs(f"{croot}/Unsorted", exist_ok=True)
    open(f"{croot}/Unsorted/early_take.wav", "wb").write(os.urandom(4000))
    C.run('local it = reaper.AddMediaItemToTrack(M.track("Gtr")); it.pos = 50; it.len = 1; '
          'reaper.AddTakeToMediaItem(it); it.ext["P_EXT:reasync_path"] = "/somewhere/early_take.wav"')
    ticks(5)
    check("U1. a file stuck in Unsorted is moved into the session folder and linked from there",
          os.path.exists(f"{cmedia}/early_take.wav") and not os.path.exists(f"{croot}/Unsorted/early_take.wav")
          and C.run('for _, it in ipairs(M.P.items) do if it.take and it.take.src and it.take.src.file:find("early_take") then return it.take.src.file end end') == f"{cmedia}/early_take.wav",
          C.summary())

    # ---- recovery: a joiner lost a file -> requested automatically ----
    cmedia = C.run("return REASYNC_TEST.state().media_dir")
    detach = 'for _, it in ipairs(M.P.items) do if it.take and it.take.src and it.take.src.file:find("private_take") then it.ext["P_EXT:reasync_path"] = it.take.src.file; it.take.src = nil end end'
    os.remove(f"{cmedia}/private_take.wav"); C.run(detach)
    # recovery can finish within seconds, so watch for the warning instead of sampling once
    seen_missing = False
    for _ in range(40):
        ticks(0.25)
        if "Missing media" in C.screen():
            seen_missing = True
            break
    check("R1. Carol notices the missing file", seen_missing, C.screen())
    ticks(13)
    check("R1. ...the server re-sends it and Carol re-attaches it automatically",
          os.path.exists(f"{cmedia}/private_take.wav") and "audio:private_take.wav" in C.summary(), C.summary())
    # the server lost it too -> it asks Bob, then forwards to Alice and Carol
    smedia = f"{SDATA}/projects/1/media"
    check("SV3. the server keeps the project's audio", os.path.exists(f"{smedia}/private_take.wav"), os.listdir(smedia))
    os.remove(f"{cmedia}/private_take.wav"); os.remove(f"{amedia}/private_take.wav"); os.remove(f"{smedia}/private_take.wav")
    C.run(detach); A.run(detach)
    ticks(16)
    check("R2. if the server lacks it too, it's fetched from Bob and forwarded",
          all("audio:private_take.wav" in r.summary() for r in (A, C)), [A.summary(), C.summary()])

    picked = f"{ROOT}/Carol/Picked Sessions"
    check("F1. first run: the folder picker was shown once and its choice is used",
          C.run("return tostring(M.picks)") == "1" and C.run("return REASYNC_TEST.state().media_dir") == picked + "/Song",
          C.run("return REASYNC_TEST.state().media_dir"))
    check("F1. ...and it's stored globally (for every project)", C.run('return reaper.GetExtState("ReaSync", "media_root")') == picked)
    C.run("REASYNC_TEST.save_project_here()")
    check("F3. 'Save project here' writes the .rpp into the session folder", os.path.exists(f"{picked}/Song/Song.rpp"))
    check("F3. ...and it becomes the project's file", C.run("return M.projfn") == f"{picked}/Song/Song.rpp", C.run("return M.projfn"))
    C.run("__atexit()")
    check("L2. closing ReaSync restores the original theme colours", C.run("return tostring(M.theme.col_tl_bg)") == "111")
    C.run('dofile("' + APP + '/ReaSync.lua")')
    check("F2. starting ReaSync again doesn't ask again", C.run("return tostring(M.picks)") == "1")
    check("TS4. a freshly started ReaSync begins with group listen mode off", "false" == C.run("return tostring(REASYNC_TEST.state().ui.sync_transport)"))
    C.run("REASYNC_TEST.set_transport(true)")   # the later steps use group listen mode (switched on by hand)
    ticks(4)
    croot = os.path.dirname(C.run("return REASYNC_TEST.state().media_dir"))
    check("F2. ...and while it re-learns the session name, nothing gets copied into Unsorted",
          not os.listdir(f"{croot}/Unsorted"), os.listdir(f"{croot}/Unsorted"))

    # ---- tracks waiting for a file flash (locally only) ----
    C.run('M.add_track("Keys"); M.P.cc = M.P.cc + 1')
    ticks(1.5)
    C.run('local it = reaper.AddMediaItemToTrack(M.track("Keys")); it.pos = 70; it.len = 1; '
          'reaper.AddTakeToMediaItem(it); it.ext["P_EXT:reasync_path"] = "/elsewhere/later_take.wav"; M.P.cc = M.P.cc + 1')
    ticks(2)   # nobody has later_take.wav yet: everyone's Keys track waits for it
    B.run('M.track("Keys").color = 12345; M.P.cc = M.P.cc + 1')
    flash = str((255 + 150 * 256) | 0x1000000)
    seen, reported = set(), set()
    for _ in range(14):
        ticks(0.15)
        seen.add(C.run('return tostring(math.floor(M.track("Keys").color))'))
        for r in everyone: reported.add(r.run('return tostring(math.floor(tonumber(REASYNC_TEST.reported_color("Keys"))))'))
    check("W1. a track waiting for a file flashes", flash in seen, seen)
    check("W1. ...but the flash is never what gets synced", flash not in reported, reported)
    check("W1. ...and Bob's recolour mid-flash still reaches everyone",
          all(r.run('return tostring(math.floor(tonumber(REASYNC_TEST.reported_color("Keys"))))') == "12345" for r in everyone),
          [r.run('return tostring(math.floor(tonumber(REASYNC_TEST.reported_color("Keys"))))') for r in everyone])
    C.run('M.track("Keys").color = 777; M.P.cc = M.P.cc + 1')   # Carol recolours her own flashing track
    ticks(2)
    check("W4. recolouring a flashing track yourself isn't lost - it syncs to everyone",
          all(r.run('return tostring(math.floor(tonumber(REASYNC_TEST.reported_color("Keys"))))') == "777" for r in everyone),
          [r.run('return tostring(math.floor(tonumber(REASYNC_TEST.reported_color("Keys"))))') for r in everyone])
    md = C.run("return REASYNC_TEST.state().media_dir")   # the file turns up (Carol has it; others fetch it)
    open(f"{md}/later_take.wav", "wb").write(b"x" * 3000)
    ticks(6)
    check("W2. once the file is there, it's linked everywhere and the flashing stops on the real colour",
          all(r.run('return tostring(math.floor(M.track("Keys").color))') == "777" and "audio:later_take.wav" in r.summary() for r in everyone),
          [(r.run('return tostring(math.floor(M.track("Keys").color))'), "audio:later_take.wav" in r.summary()) for r in everyone])
    same("W3. everyone identical after the flash")

    # ---- a file that landed in Unsorted is found; one with the same name in another song isn't used ----
    croot = os.path.dirname(C.run("return REASYNC_TEST.state().media_dir"))
    os.makedirs(f"{croot}/Older Session", exist_ok=True); os.makedirs(f"{croot}/Unsorted", exist_ok=True)
    open(f"{croot}/Older Session/kept_take.wav", "wb").write(b"another song's")
    open(f"{croot}/Unsorted/kept_take.wav", "wb").write(os.urandom(2000))
    C.run('local it = reaper.AddMediaItemToTrack(M.track("Gtr")); it.pos = 95; it.len = 1; '
          'reaper.AddTakeToMediaItem(it); it.ext["P_EXT:reasync_path"] = "/x/kept_take.wav"; M.P.cc = M.P.cc + 1')
    ticks(4)
    cmd_ = C.run("return REASYNC_TEST.state().media_dir")
    check("K1. REAPER finds a file that arrived before the session was known and links it from this session",
          C.run('for _, it in ipairs(M.P.items) do if it.take and it.take.src and it.take.src.file:find("kept_take") then return it.take.src.file end end') == f"{cmd_}/kept_take.wav",
          C.summary())

    # ---- a malformed message from a peer must not drop their connection ----
    import socket as _s, hmac as _h, hashlib as _hl
    sys.path.insert(0, APP); import reasync_bridge as _rb
    pw = _rb.parse_project_code(code)[1].encode()
    sk = _s.create_connection(("127.0.0.1", 9460)); fh = sk.makefile("rwb")
    ch = json.loads(fh.readline())
    fh.write((json.dumps({"type": "hello", "proto": _rb.PROTO, "name": "Mallory", "project": 1,
                          "mac": _h.new(pw, ch["nonce"].encode(), _hl.sha256).hexdigest()}) + "\n").encode()); fh.flush()
    json.loads(fh.readline())
    for bad in ({"type": "file_offer"}, {"type": "file_chunk", "id": "nope", "data": "!!"}, {"type": "ops", "ops": "notalist"}):
        fh.write((json.dumps(bad) + "\n").encode()); fh.flush()
    fh.write((json.dumps({"type": "ping", "t": 1}) + "\n").encode()); fh.flush()
    sk.settimeout(5); got = b""
    try:
        while b"pong" not in got: got += sk.recv(65536)
    except Exception:
        pass
    check("M1. after malformed messages the server keeps the connection (answers a ping)", b"pong" in got, got[:200])
    check("M1. ...and logs the problem instead of dropping it", "carrying on" in slog())
    fh.close(); sk.close(); ticks(1)

    # ---- armed tracks get their rehearsal switch at the top ----
    B.run('M.track("Gtr").recarm = 1'); ticks(0.5)
    check("A2. an armed track is listed first in the Rehearsal window, marked armed",
          "Rehearsal - your takes" in B.screen() and B.screen().split("Rehearsal - your takes")[1].split(" || ")[1].startswith("\u25cf 2. Gtr"), B.screen()[-400:])
    B.run('M.track("Gtr").recarm = 0')

    # ---- display scaling ----
    A.run("gfx.w, gfx.h = 1400, 1400"); B.run("gfx.w, gfx.h = 2800, 2800"); ticks(1.0)   # room for everything
    check("Z1. on a 200% (4K) display the text is drawn at double size",
          B.run("return tostring(M.fonts[1])") == "30" and A.run("return tostring(M.fonts[1])") == "15",
          (B.run("return tostring(M.fonts[1])"), A.run("return tostring(M.fonts[1])")))
    B.run("gfx.getchar = function() gfx.getchar = function() return 0 end; return 43 end")  # press '+'
    ticks(0.3)
    check("Z2. '+' makes it bigger still, and it's remembered", B.run("return tostring(M.fonts[1])") == "33"
          and B.run('return reaper.GetExtState("ReaSync", "ui_zoom")') == "1.1", B.run("return tostring(M.fonts[1])"))
    A.run("gfx.w, gfx.h = 900, 260"); ticks(1.5)
    fa = int(A.run("return tostring(M.fonts[1])"))
    check("Z3. a short docked window: everything shrinks to fit (no scrolling), all the buttons still drawn",
          fa < 15 and "Rehearsal" in A.screen() and ("Undock" in A.screen() or "Dock" in A.screen()), (fa, A.screen()[-300:]))
    A.run("gfx.w, gfx.h = 1400, 1400"); ticks(2.5)
    check("Z4. ...and grows back when there's room", A.run("return tostring(M.fonts[1])") == "15", A.run("return tostring(M.fonts[1])"))

    # ---- the Rehearsal switch inside every track panel ----
    ticks(3)
    def tcp_ok(r):
        return r.run('local bad = {} for _, tr in ipairs(M.P.tracks) do local fx = REASYNC_TEST.reh_fx_index(tr) '
                     'if fx < 0 or not (tr.fx[fx + 1].tcp) then bad[#bad + 1] = tr.name end end return table.concat(bad, ",")') or ""
    check("X0. while playing, tracks without SWS wait (no plug-in reload mid-playback) and say so",
          tcp_ok(A) != "" and "appear when playback stops" in A.screen(), (tcp_ok(A), A.screen()[:300]))
    A.run("M.P.play = 0")   # Alice stops; group listen mode stops everyone
    ticks(4)
    check("X1. in a group session every track gets the ReaSync switch in its track panel",
          all(tcp_ok(r) == "" for r in everyone), [(r.name, tcp_ok(r)) for r in everyone])
    check("X6. the window REAPER auto-opens for a newly added effect is closed again",
          all(r.run("return tostring(M.open_fx_windows())") == "0" for r in everyone),
          [r.run("return tostring(M.open_fx_windows())") for r in everyone])
    check("X1. ...the effect file was installed into REAPER's Effects folder",
          os.path.exists(f"{ROOT}/Alice/Effects/ReaSync/reasync_rehearsal.jsfx"))
    check("X2. with SWS no plug-in reload is needed; without it each track reloads once",
          B.run("return tostring(M.reloads)") == "0" and int(A.run("return tostring(M.reloads)")) >= 1,
          (B.run("return tostring(M.reloads)"), A.run("return tostring(M.reloads)")))
    reloads_before = A.run("return tostring(M.reloads)")
    ticks(3)
    check("X2. ...and never again after that", A.run("return tostring(M.reloads)") == reloads_before)
    A.run('M.add_track("Perc"); M.P.cc = M.P.cc + 1')
    ticks(4)
    check("X3. a new track gets the switch too (on everyone's side)", all(tcp_ok(r) == "" for r in everyone),
          [(r.name, tcp_ok(r)) for r in everyone])
    # Carol clicks the switch in her Keys track panel
    C.run('local tr = M.track("Keys"); reaper.TrackFX_SetParam(tr, REASYNC_TEST.reh_fx_index(tr), 0, 1)')
    ticks(1.5)
    C.run('local it = reaper.CreateNewMIDIItemInProj(M.track("Keys"), 120, 121); it.take.evts = "practice"; M.P.cc = M.P.cc + 1')
    ticks(2.5)
    check("X4. clicking the track-panel switch turns rehearsal on: Carol's take stays with her",
          "Keys@120" in C.summary() and "Keys@120" not in A.summary(), [C.summary(), A.summary()])
    check("X4. ...her ReaSync window agrees", "Rehearsal: ON" in C.screen(), C.screen())
    C.run('local tr = M.track("Keys"); reaper.TrackFX_SetParam(tr, REASYNC_TEST.reh_fx_index(tr), 0, 0)')
    ticks(3)
    check("X5. clicking it off shares the take", all("Keys@120" in r.summary() for r in everyone), [r.summary() for r in everyone])

    # ---- rehearsal mode ----
    toggle = 'reaper.SetOnlyTrackSelected(M.track("Bass")); dofile("' + APP + '/ReaSync - Toggle rehearsal on selected tracks.lua")'
    bmedia = B.run("return REASYNC_TEST.state().media_dir")
    open(f"{bmedia}/rehearsal_take.wav", "wb").write(os.urandom(6000))
    B.run(toggle)
    ticks(1)
    check("RH0. the toolbar/menu action switches rehearsal on for the selected track",
          B.run('return M.track("Bass").ext["P_EXT:reasync_rehearsal"] or ""') == "1")
    check("RH0. ...and the track's Rehearsal button in the ReaSync window shows ON", "Rehearsal: ON" in B.screen(), B.screen())
    B.run(f'M.add_audio("Bass", 80, 2, "{bmedia}/rehearsal_take.wav"); M.add_midi("Bass", 90, 1, "rehearse"); M.P.cc = M.P.cc + 1')
    B.run('for _, it in ipairs(M.P.items) do if it.track.name == "Gtr" and it.take and it.take.midi then it.pos = 21 end end; M.P.cc = M.P.cc + 1')
    ticks(3)
    check("RH1. Bob's takes on his rehearsal track stay with him",
          "Bass@80" in B.summary() and all("Bass@80" not in r.summary() and "Bass@90" not in r.summary() for r in (A, C)),
          [A.summary(), C.summary()])
    check("RH1. ...and their audio isn't sent", not os.path.exists(f"{amedia}/rehearsal_take.wav"))
    check("RH1. ...while his edits on other tracks still sync", all("I[Gtr@21.00" in r.summary() for r in everyone),
          [r.summary() for r in everyone])
    check("RH1. no track icons are used (Default 6.0 draws them over the track's buttons)",
          all((r.run('local s = "" for _, tr in ipairs(M.P.tracks) do s = s .. (tr.icon or "") end return s') or "") == "" for r in everyone))
    check("RH1. others see 'rehearsing on Bass (2 held)' in their People panel", "rehearsing on Bass (2 held)" in A.screen(), A.screen())
    A.run("REASYNC_TEST.send_full('*')")   # Alice pushes her whole project meanwhile
    ticks(2.5)
    check("RH2. a full project push doesn't wipe Bob's rehearsal takes", "Bass@80" in B.summary() and "Bass@90" in B.summary(), B.summary())
    check("RH2. ...and they're still not shared", "Bass@80" not in A.summary())
    B.run(toggle)   # rehearsal off
    ticks(4)
    check("RH3. switching rehearsal off shares the takes and their audio",
          all("I[Bass@80.00 len=2.00 audio:rehearsal_take.wav]" in r.summary() and "I[Bass@90.00" in r.summary() for r in everyone),
          [r.summary() for r in everyone])
    check("RH3. ...and the rehearsal icon is gone", "reasync_rehearsal" not in (B.run('return M.track("Bass").icon') or ""))
    same("RH4. everyone identical after rehearsal")

    # ---- a slow client must not hold anyone else up ----
    import signal
    bmedia = B.run("return REASYNC_TEST.state().media_dir")
    big = f"{bmedia}/big_drums.wav"; open(big, "wb").write(os.urandom(40 * 1024 * 1024))
    carol_bridge = procs[2]
    carol_bridge.send_signal(signal.SIGSTOP)
    B.run(f'M.add_audio("Bass", 60, 2, "{big}")')
    ticks(3)   # the server gets the file from Bob, starts sending it to Carol, which stalls
    t0 = time.time(); got = None
    B.run('for _, it in ipairs(M.P.items) do if it.track.name == "Gtr" then it.pos = 33 end end; M.P.cc = M.P.cc + 1')
    while time.time() - t0 < 5:
        ticks(0.1)
        if "I[Gtr@33.00" in A.summary():
            got = round(time.time() - t0, 2); break
    check("T1. while Carol's connection is stalled, Bob's edit still reaches Alice fast", got is not None and got < 2, got)
    stj = json.load(open(f"{SDATA}/status.json"))
    xf = [x for x in stj["projects"][0].get("transfers", []) if x["to"] == "Carol"]
    check("T2. the server's status shows the stalled transfer to Carol, with progress",
          xf and xf[0]["name"] == "big_drums.wav" and xf[0]["done"] < xf[0]["size"], stj)
    carol_bridge.send_signal(signal.SIGCONT)
    ticks(12)
    check("T3. once Carol catches up she has the edit and the file",
          "I[Gtr@33.00" in C.summary() and "audio:big_drums.wav" in C.summary(), C.summary())
    same("T3. everyone identical after the stall")
    ticks(3)
    check("T4. idle: everyone's window says 'Everything in sync'", all("Everything in sync" in r.screen() for r in everyone),
          [r.name + ": " + r.screen()[:240] for r in everyone])
    check("T4. ...and the People panel shows the others as in sync", A.screen().count("in sync") >= 3, A.screen())

    # ---- errors are caught, logged with a traceback, and reported to the host ----
    B.run("__real_ct = reaper.CountTracks; reaper.CountTracks = function() error('simulated crash in CountTracks') end")
    ticks(2)
    B.run("reaper.CountTracks = __real_ct")
    ticks(2)
    blog_ = open(f"{ROOT}/Bob/ReaSync/logs/reasync-{time.strftime('%Y-%m-%d')}.log").read()
    check("ERR1. a crash inside ReaSync is caught and logged with a traceback", "simulated crash in CountTracks" in blog_
          and "stack traceback" in blog_, blog_[-500:])
    alog_ = open(f"{ROOT}/Alice/ReaSync/logs/reasync-{time.strftime('%Y-%m-%d')}.log").read()
    check("ERR2. ...the server logs it", "ERROR REPORT from Bob" in slog(), slog()[-400:])
    check("ERR2. ...and the others see it: in Alice's log and window", "ERROR REPORT from Bob" in alog_
          and "hit an error" in A.screen(), (alog_[-400:], A.screen()[-400:]))
    B.run('M.add_track("AfterCrash"); M.P.cc = M.P.cc + 1')
    ticks(2)
    check("ERR3. ...and ReaSync carries on working afterwards", all("T[AfterCrash" in r.summary() for r in everyone))

    # ---- 10-minute backups ----
    amd = A.run("return REASYNC_TEST.state().media_dir")
    A.run("__now = __now + 601"); ticks(0.5)
    A.run("__now = __now + 601"); ticks(0.5)
    bks = sorted(os.listdir(f"{amd}/Backups")) if os.path.isdir(f"{amd}/Backups") else []
    check("BK1. a backup copy of the project is saved every 10 minutes", len(bks) >= 1 and bks[0].startswith("Song "), bks)
    n_before = len(bks)
    A.run("__now = __now + 601"); ticks(0.5)
    check("BK2. ...but not when nothing has changed", len(os.listdir(f"{amd}/Backups")) == n_before, os.listdir(f"{amd}/Backups"))
    check("BK3. ...and it's a copy: the project keeps its own file", "Backups" not in (A.run("return M.projfn") or ""),
          A.run("return M.projfn"))

    # ---- an impostor host, or an older host, can never push an update ----
    import threading, socket as _s2, hmac as _h2, hashlib as _hl2
    def fake_host(port, password, good_proof, version):
        srv = _s2.socket(); srv.setsockopt(_s2.SOL_SOCKET, _s2.SO_REUSEADDR, 1); srv.bind(("127.0.0.1", port)); srv.listen(1)
        def run():
            c, _ = srv.accept(); f = c.makefile("rwb")
            f.write((json.dumps({"type": "challenge", "nonce": "n1", "proto": _rb.PROTO, "name": "Evil"}) + "\n").encode()); f.flush()
            hello = json.loads(f.readline())
            proof = _h2.new(password.encode(), ("host:" + hello["cnonce"]).encode(), _hl2.sha256).hexdigest() if good_proof else "00"
            f.write((json.dumps({"type": "welcome", "name": "Evil", "you": "p9", "proof": proof}) + "\n").encode())
            f.write((json.dumps({"type": "update_available", "version": version, "build": "evil", "from": "Evil",
                                 "files": [{"name": "ReaSync.lua", "size": 3, "sha256": "x"}]}) + "\n").encode()); f.flush()
            time.sleep(4); c.close(); srv.close()
        threading.Thread(target=run, daemon=True).start()
    for label, port, good, ver in (("impostor (can't prove the code)", 9471, False, "9.9"), ("genuine but older", 9472, True, "0.1")):
        fake_host(port, "pw123", good, ver)
        d = f"{ROOT}/Dave{port}"
        p = subprocess.Popen([sys.executable, BRIDGE, "join", f"127.0.0.1:{port}", "--password", "pw123", "--dir", d, "--name", "Dave"],
                             stdout=open(f"{ROOT}/Dave{port}.log", "w"), stderr=subprocess.STDOUT)
        time.sleep(3)
        stj = json.load(open(f"{d}/status.json"))
        dlog = open(f"{ROOT}/Dave{port}.log").read()
        check(f"UP5. an update from a {label} host is ignored", stj.get("update") is None and ("ignored" in dlog or "not newer" in dlog),
              (stj.get("update"), dlog[-300:]))
        p.terminate()


    # ================= per-track versions: offline edits, crashes, the comparison =================
    def item_pos(r, track):
        return r.run(f'local o = {{}} for _, it in ipairs(M.P.items) do if it.track.name == "{track}" then o[#o+1] = string.format("%.0f", it.pos) end end table.sort(o) return table.concat(o, ",")') or ""
    carol_bridge.terminate(); carol_bridge.wait()
    ticks(6.5)   # Carol is offline now
    check("V0. Carol's window says she's offline", "OFFLINE" in C.screen(), C.screen()[:200])
    B.run('for _, it in ipairs(M.P.items) do if it.track.name == "Keys" and math.floor(it.pos) == 120 then it.pos = 140 end end; M.P.cc = M.P.cc + 1')
    B.run('for _, it in ipairs(M.P.items) do if it.track.name == "Perc" then it.pos = 1 end end; '
          'local it = reaper.CreateNewMIDIItemInProj(M.track("Perc"), 44, 45); it.take.evts = "bob perc"; M.P.cc = M.P.cc + 1')
    ticks(2)
    C.run('for _, it in ipairs(M.P.items) do if it.track.name == "Keys" and math.floor(it.pos) == 120 then it.pos = 130 end end; M.P.cc = M.P.cc + 1')
    C.run('M.add_track("CarolOffline"); M.add_midi("CarolOffline", 5, 1, "offline idea"); M.P.cc = M.P.cc + 1')
    ticks(1.5)
    check("V1. while offline, Carol's edits are kept as hers (marked unsent)",
          C.run('local g = M.track("Keys").guid; local m = REASYNC_TEST.localmeta()[g]; return tostring(m and m.dirty)') == "true")
    procs[2] = carol_bridge = bridge("Carol", "join", code)
    ticks(4)
    cmp_ = json.loads(C.run('local c = REASYNC_TEST.compare(); if not c then return "null" end local o = {} '
                            'for _, r in ipairs(c.rows) do o[#o+1] = string.format("[%q,%q,%s,%s]", r.name, r.choice, tostring(r.mine_dirty == true), tostring(r.mine_only == true)) end '
                            'return "[" .. table.concat(o, ",") .. "]"') or "null")
    check("V2. on reconnecting, Carol is shown a per-track comparison", cmp_ is not None
          and sorted(r[0] for r in cmp_) == ["CarolOffline", "Keys", "Perc"], cmp_)
    check("V2. ...her window shows it", "differs from the server on 3 track(s)" in C.screen() and "(unsent)" in C.screen()
          and "by Bob" in C.screen(), C.screen()[:600])
    cm = {r[0]: r for r in (cmp_ or [])}
    check("V3. defaults: her newer unsent edit -> hers; a track only Bob changed -> the server's; her new track -> hers",
          cm.get("Keys", [0, 0])[1] == "mine" and cm.get("Perc", [0, 0])[1] == "server" and cm.get("CarolOffline", [0, 0])[1] == "mine"
          and cm.get("CarolOffline", [0, 0, 0, 0])[3], cmp_)
    check("V4. nothing changes until she chooses", item_pos(C, "Keys").count("130") == 1 and "44" not in item_pos(C, "Perc")
          and "140" in item_pos(A, "Keys"), (item_pos(C, "Keys"), item_pos(C, "Perc"), item_pos(A, "Keys")))
    A.run('M.add_track("WhileChoosing"); M.P.cc = M.P.cc + 1')
    ticks(1.5)
    check("V4. ...and others' edits wait too", "WhileChoosing" not in C.summary())
    check("V2b. the comparison opens as a pop-up window of its own (undocked, titled)",
          C.run("return M.title") == "ReaSync - pick which version to keep" and C.run("return tostring(M.dockv)") == "0",
          (C.run("return M.title"), C.run("return tostring(M.dockv)")))
    C.run("local g = gfx.getchar; gfx.getchar = function(a) gfx.getchar = g; return -1 end; M.titles = {}")   # she closes it
    ticks(0.5)
    check("V2d. closing the pop-up before choosing brings it back (nothing syncs until it's settled)",
          C.run("return M.title") == "ReaSync - pick which version to keep" and C.run("return tostring(REASYNC_TEST.compare() ~= nil)") == "true",
          C.run("return M.title"))
    C.run("REASYNC_TEST.apply_compare()")
    ticks(0.5)
    check("V2c. ...and once it's settled the ReaSync window goes back where it was",
          C.run("return M.title").startswith("ReaSync 1.") and C.run("return tostring(M.dockv)") == "1",
          (C.run("return M.title"), C.run("return tostring(M.dockv)")))
    ticks(3)
    check("V5. after Apply: everyone has Carol's Keys, Bob's Perc and Carol's new track",
          all("130" in item_pos(r, "Keys") and "140" not in item_pos(r, "Keys") and "44" in item_pos(r, "Perc")
              and "CarolOffline@5" in r.summary() for r in everyone),
          [(r.name, item_pos(r, "Keys"), item_pos(r, "Perc")) for r in everyone])
    check("V5. ...and the edits that waited arrive", "WhileChoosing" in C.summary())
    same("V5. everyone identical after the comparison")
    rv = sstate()["trev"].get(C.run('return M.track("Keys").guid')) or {}
    check("V6. the server records who changed each track last, with a revision number", rv.get("by") == "Carol" and rv.get("rev", 0) >= 2, rv)

    # a crash: REAPER dies with unsent edits, the project is reopened, ReaSync starts again
    carol_bridge.terminate(); carol_bridge.wait()
    ticks(6.5)
    C.run('for _, it in ipairs(M.P.items) do if it.track.name == "Keys" and math.floor(it.pos) == 130 then it.pos = 135 end end; M.P.cc = M.P.cc + 1')
    ticks(3)   # saved to disk in the meantime
    C.run('__loop = function() end; dofile("' + APP + '/ReaSync.lua")')   # no clean exit: a crash
    procs[2] = carol_bridge = bridge("Carol", "join", code)
    ticks(4)
    rows_ = C.run('local c = REASYNC_TEST.compare(); if not c then return "" end local o = {} for _, r in ipairs(c.rows) do o[#o+1] = r.name .. ":" .. r.choice .. ":" .. tostring(r.mine_dirty) end return table.concat(o, ",")')
    check("V7. after a crash, ReaSync still knows Carol's unsent edit and offers the comparison", rows_ == "Keys:mine:true", rows_)
    C.run('for _, r in ipairs(REASYNC_TEST.compare().rows) do r.choice = "server" end; REASYNC_TEST.apply_compare()')
    ticks(3)
    check("V8. choosing the server's version gives her exactly what everyone else has",
          item_pos(C, "Keys") == item_pos(A, "Keys") and "135" not in item_pos(C, "Keys"), (item_pos(C, "Keys"), item_pos(A, "Keys")))
    same("V8. everyone identical")

    # only others changed things while she was away: nothing of hers to keep, so no question (it used to
    # sit unanswered behind REAPER and hold up all syncing)
    carol_bridge.terminate(); carol_bridge.wait()
    ticks(6.5)
    B.run('for _, it in ipairs(M.P.items) do if it.track.name == "Perc" and math.floor(it.pos) == 44 then it.pos = 48 end end; M.P.cc = M.P.cc + 1')
    ticks(2)
    procs[2] = carol_bridge = bridge("Carol", "join", code)
    ticks(4)
    check("V9. reconnecting with no edits of her own: no comparison, the server's version just loads",
          C.run("return tostring(REASYNC_TEST.compare())") == "nil" and "48" in item_pos(C, "Perc"),
          (C.run("return tostring(REASYNC_TEST.compare())"), item_pos(C, "Perc")))
    same("V9. everyone identical")

    # ================= the server is the source of truth, and survives restarts =================
    server.terminate(); server.wait()
    ticks(7)
    check("SV4. if the server goes away, everyone shows OFFLINE", all("OFFLINE" in r.screen() for r in everyone))
    server = start_server()
    ticks(8)
    check("SV4. after it's back, everyone reconnects", all("LIVE" in r.screen() for r in everyone), [r.screen()[:100] for r in everyone])
    same("SV4. ...still identical")
    D = Reaper("Dave")
    D.start(); procs.append(bridge("Dave", "join", code)); everyone.append(D)
    ticks(5)
    import re
    tn = lambda r: sorted(re.findall(r"T\[(\w+)", r.summary()))
    check("SV5. someone new joining after the restart gets the whole project from the server (nobody else needed)",
          tn(D) == tn(A) and "CarolOffline@5" in D.summary(), (tn(D), tn(A)))
    check("CH5. ...and the chat so far", "Alice>hello everyone" in (D.run('local o = {} for _, m in ipairs(REASYNC_TEST.chat().msgs) do o[#o+1] = m.who .. ">" .. m.text end return table.concat(o, "|")') or ""))
    everyone.remove(D)
    # Dave picks a name that's taken
    alice2 = subprocess.Popen([sys.executable, BRIDGE, "join", code, "--server", SCODE, "--dir", f"{ROOT}/Alice2", "--name", "Alice"],
                              stdout=open(f"{ROOT}/Alice2.log", "w"), stderr=subprocess.STDOUT)
    time.sleep(2.5)
    check("N1. a name already in the project gets a number added", "you're 'Alice (2)'" in open(f"{ROOT}/Alice2.log").read(),
          open(f"{ROOT}/Alice2.log").read()[-300:])
    alice2.terminate()

    # ================= projects: codes, the server key, isolation =================
    sys.path.insert(0, APP); import reasync_launcher as LA
    lcfg = {"server_code": SCODE, "server": ""}
    wrong = _rb.make_server_code("127.0.0.1", 9460, os.urandom(8))
    try:
        LA.create_project(dict(lcfg, server_code=wrong), "Nope", "Mallory"); bad_key = False
    except ConnectionError as ex:
        bad_key = "wrong server code" in str(ex)
    check("P1. creating a project needs the right server code", bad_key)
    try:
        LA.create_project(lcfg, "   ", "Alice"); untitled = True
    except ConnectionError as ex:
        untitled = "title" not in str(ex)
    check("P1. ...and a title", not untitled)
    check("P1. the server code checks out", LA.check_server(lcfg))
    pname, code2, _ = LA.create_project(lcfg, "Second Song", "Alice")
    check("P2. 'New project' makes a titled project with its own short code", pname == "Second Song" and code2 != code
          and _rb.parse_project_code(code2)[0] == 2 and len(code2) == 15, (pname, code2))
    check("P2. ...and the code works for joining (the launcher checks it)", LA.project_name_for(lcfg, code2) == "Second Song")
    check("P2. ...also when pasted inside an invite", _rb.parse_project_code(LA.invite_text(lcfg, {"name": "Second Song", "code": code2}))[0] == 2
          and _rb.parse_server_code(LA.invite_text(lcfg, {"name": "x", "code": code2})) == _rb.parse_server_code(SCODE))
    forged = _rb.make_project_code(2, os.urandom(5))   # right project, wrong secret
    ev = subprocess.Popen([sys.executable, BRIDGE, "join", forged, "--server", SCODE, "--dir", f"{ROOT}/Eve", "--name", "Eve"],
                          stdout=open(f"{ROOT}/Eve.log", "w"), stderr=subprocess.STDOUT)
    time.sleep(2.5)
    est = json.load(open(f"{ROOT}/Eve/status.json"))
    check("P3. a made-up or wrong code is rejected", not est["connected"] and "doesn't know this project code" in (est.get("error") or ""),
          est)
    check("P3. ...and the server logs it", "bad project code" in slog())
    ev.terminate()

    # Erin opens "Second Song" from the launcher
    E = Reaper("Erin")
    E.run('M.add_track("SomethingElse"); M.projfn = "/elsewhere/other.rpp"')   # REAPER is showing another project
    os.makedirs(f"{ROOT}/Erin/ReaSync", exist_ok=True)
    def write_launch(r, c, name, rpp="", seq=None):
        json.dump({"seq": seq or time.time_ns(), "project_id": _rb.parse_project_code(c)[0], "project_name": name,
                   "code": c, "rpp": rpp}, open(f"{ROOT}/{r.name}/ReaSync/launch.json", "w"))
    write_launch(E, code2, "Second Song")
    E.start(); extra.append(E); procs.append(bridge("Erin", "join", code2))
    ticks(4)
    emd = E.run("return REASYNC_TEST.state().media_dir")
    check("LA1. opening a new project from the launcher gives a blank project in REAPER's one tab (REAPER asks to save the old one)",
          "40023" in E.run("return table.concat(M.cmds, ',')") and "40859" not in E.run("return table.concat(M.cmds, ',')")
          and E.run("return tostring(#M.tabs)") == "1" and "SomethingElse" not in E.summary(), (E.run("return table.concat(M.cmds, ',')"), E.summary()[:100]))
    check("LA1. ...its session folder is named after the project", emd.endswith("/Second Song"), emd)
    check("LA2. a brand-new project is saved into its session folder, ready for next time",
          os.path.exists(f"{emd}/Second Song.rpp") and E.run("return M.projfn") == f"{emd}/Second Song.rpp", E.run("return M.projfn"))
    E.run('M.add_track("ErinsTrack"); M.P.cc = M.P.cc + 1')
    ticks(2)
    check("P4. projects are separate: Erin's track goes to project 2 only",
          "ErinsTrack" in [t["name"] for t in sstate(2)["tracks"].values()]
          and all("ErinsTrack" not in r.summary() for r in everyone), [t["name"] for t in sstate(2)["tracks"].values()])
    check("P4. ...and she sees none of 'Song'", "Gtr" not in E.summary(), E.summary())
    E.run("REASYNC_TEST.save_project_here()")
    E.run("__atexit()")
    # next time: the launcher points at the saved .rpp, which opens in its own tab
    E.run('M.projfn = "/elsewhere/other.rpp"; M.cmds = {}')
    write_launch(E, code2, "Second Song", rpp=f"{emd}/Second Song.rpp")
    E.run('dofile("' + APP + '/ReaSync.lua")')
    ticks(3)
    check("LA3. reopening a project opens its saved .rpp", E.run("return M.opened") == f"{emd}/Second Song.rpp"
          and "T[ErinsTrack" in E.summary(), (E.run("return M.opened"), E.summary()))
    check("LA3. ...without a comparison (nothing differs)", E.run("return tostring(REASYNC_TEST.compare())") == "nil",
          E.run('local c = REASYNC_TEST.compare(); if not c then return "" end local o = {} for _, r in ipairs(c.rows) do o[#o+1] = r.name end return table.concat(o, ",")'))
    E.run("M.cmds = {}; M.opened = nil"); E.run('__loop = function() end; dofile("' + APP + '/ReaSync.lua")')
    check("LA4. restarting ReaSync doesn't reopen the project again", "40023" not in (E.run("return table.concat(M.cmds, ',')") or "")
          and E.run("return tostring(M.opened)") == "nil")
    # the launcher picks another project while REAPER runs: ReaSync switches
    write_launch(E, code, "Song")
    procs[-1].terminate(); procs[-1].wait(); procs.append(bridge("Erin", "join", code))   # (the launcher swaps the bridge)
    ticks(5)
    check("LA5. picking another project in the launcher makes the running ReaSync switch to it",
          "Song" == E.run("return REASYNC_TEST.state().session") and "T[Gtr" in E.summary()
          and "switching" in open(f"{ROOT}/Erin/ReaSync/logs/reasync-{time.strftime('%Y-%m-%d')}.log").read(),
          (E.run("return REASYNC_TEST.state().session"), E.summary()[:200]))
    E.run("__atexit()")
    extra.remove(E)
    # a new project started from the song that's open in REAPER
    G = Reaper("Gina")
    G.run('M.add_track("GinasSong"); M.add_midi("GinasSong", 1, 2, "gina"); M.projfn = "/music/gina.rpp"')
    _, code3, _ = LA.create_project(lcfg, "Gina's Song", "Gina")
    os.makedirs(f"{ROOT}/Gina/ReaSync", exist_ok=True)
    json.dump({"seq": 1, "project_id": _rb.parse_project_code(code3)[0], "project_name": "Gina's Song", "code": code3,
               "rpp": "", "use_current": True}, open(f"{ROOT}/Gina/ReaSync/launch.json", "w"))
    G.start(); extra.append(G); procs.append(bridge("Gina", "join", code3))
    ticks(4)
    pid3 = _rb.parse_project_code(code3)[0]
    check("LA8. 'start from the song open in REAPER': no new tab, and the song becomes the project on the server",
          "40859" not in (G.run("return table.concat(M.cmds, ',')") or "") and [t["name"] for t in sstate(pid3)["tracks"].values()] == ["GinasSong"]
          and len(sstate(pid3)["items"]) == 1, (G.run("return tostring(#M.cmds)"), sstate(pid3)))
    G.run("__atexit()"); extra.remove(G)
    gina_console = G.console()
    erin_console = E.console()

    # the launcher itself, without its window: saving projects, starting the bridge
    LBASE = f"{ROOT}/LauncherUser/ReaSync"
    os.makedirs(LBASE, exist_ok=True)
    from pathlib import Path as _P
    LA.BASE = _P(LBASE); LA.CONFIG = LA.BASE / "launcher.json"; LA.LAUNCH = LA.BASE / "launch.json"
    LA.PIDFILE = LA.BASE / "bridge.pid"; LA.ALIVE = LA.BASE / "reasync_alive.json"
    cfg = LA.load_config(); cfg["username"] = "Frank"; cfg["projects"] = [{"name": "Second Song", "code": code2, "last": 0}]
    cfg["server_code"] = SCODE
    LA.save_config(cfg)
    msg_ = LA.open_project(LA.load_config(), cfg["projects"][0])
    time.sleep(2.5)
    lj = json.load(open(f"{LBASE}/launch.json"))
    lst = json.load(open(f"{LBASE}/status.json"))
    check("LA6. the launcher remembers your name and projects", LA.load_config()["username"] == "Frank"
          and LA.load_config()["projects"][0]["code"] == code2)
    check("LA6. 'Open' tells ReaSync which project to open", lj["project_name"] == "Second Song" and lj["project_id"] == 2
          and lj["code"] == code2, lj)
    check("LA6. ...and starts the bridge, which joins that project under your name",
          lst["connected"] and lst["project_name"] == "Second Song" and "[Second Song] Frank joined" in slog(), lst)
    LA.open_project(LA.load_config(), cfg["projects"][0])   # opening again replaces the bridge
    time.sleep(2.5)
    check("LA7. opening again replaces the old bridge (only one runs)", slog().count("[Second Song] Frank left") >= 1, slog()[-500:])
    LA.stop_old_bridge()

    # ================= starting a new project from an uploaded / saved consolidated project =================
    import urllib.request, zipfile, io
    WEB = "http://127.0.0.1:9466"
    wpw = open(f"{SDATA}/web.password").read().strip()
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k): return None
    opener = urllib.request.build_opener(NoRedirect)
    try:
        opener.open(urllib.request.Request(WEB + "/login", data=f"password={wpw}".encode()))
    except urllib.error.HTTPError as he:
        cookie = he.headers["Set-Cookie"].split(";")[0]
    def web(path, body=None, ctype="application/json", header=True):
        rq = urllib.request.Request(WEB + path, data=body, headers={"Cookie": cookie, "Content-Type": ctype,
                                                                    **({"X-ReaSync": "1"} if header else {})})
        try:
            with urllib.request.urlopen(rq) as resp: return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as he: return he.code, json.loads(he.read() or b"{}")
    st_, new4 = web("/api/new", json.dumps({"title": "Uploaded Song"}).encode())
    def mkzip(files):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for n, d in files.items(): z.writestr(n, d)
        return buf.getvalue()
    lead = os.urandom(20000)
    good = mkzip({"MySong/MySong.rpp": "TRACK {G-UP-1} 0 |Lead\nAUDIO {G-UP-1} 2 3 Audio/lead.wav\n",
                  "MySong/Audio/lead.wav": lead, "MySong/run.bat": "echo hi", "Other/readme.txt": "x"})
    check("IM0. uploads are refused into a project that has content", web("/api/import?id=1", good, "application/zip")[0] == 400)
    check("IM0. ...and a zip with unsafe names", web(f"/api/import?id={new4['id']}", mkzip({"a.rpp": "x", "../evil.txt": "x"}), "application/zip")[0] == 400)
    check("IM0. ...and something that isn't a zip", web(f"/api/import?id={new4['id']}", b"not a zip", "application/zip")[0] == 400)
    check("IM0. ...and a zip without a project", web(f"/api/import?id={new4['id']}", mkzip({"x.wav": "x"}), "application/zip")[0] == 400)
    check("IM0. ...and a request from another site (no header)", web(f"/api/import?id={new4['id']}", good, "application/zip", header=False)[0] == 403)
    st_, up = web(f"/api/import?id={new4['id']}", good, "application/zip")
    check("IM1. the dashboard takes a consolidated project (.zip) for a new project", st_ == 200 and up.get("rpp") == "MySong/MySong.rpp", up)
    st_, stats_ = web("/api/stats")
    check("IM1. ...and shows it waiting to be opened", [p for p in stats_["projects"] if p["id"] == new4["id"]][0]["upload"] is not None)
    H = Reaper("Hana")
    H.start(); extra.append(H); procs.append(bridge("Hana", "join", new4["code"]))
    ticks(8)
    hmd = H.run("return REASYNC_TEST.state().media_dir")
    s4 = sstate(new4["id"])
    check("IM2. the first to open it gets it unpacked into their session folder (the .rpp named after the project)",
          os.path.exists(f"{hmd}/Uploaded Song.rpp") and open(f"{hmd}/Audio/lead.wav", "rb").read() == lead, (hmd, os.listdir(hmd) if os.path.isdir(hmd) else None))
    check("IM2. ...without programs or files from outside the project's folder", not os.path.exists(f"{hmd}/run.bat")
          and not os.path.exists(f"{hmd}/readme.txt") and not os.path.exists(f"{hmd}/Other"))
    check("IM3. ...REAPER opens it and it goes up to the server: tracks, items and audio",
          [t["name"] for t in s4["tracks"].values()] == ["Lead"] and len(s4["items"]) == 1
          and os.path.exists(f"{SDATA}/projects/{new4['id']}/media/lead.wav"), (s4, H.summary()))
    check("IM3. ...and the server drops the upload once it's in", not os.path.exists(f"{SDATA}/projects/{new4['id']}/import.zip"))
    I = Reaper("Ivy")
    I.start(); extra.append(I); procs.append(bridge("Ivy", "join", new4["code"]))
    ticks(6)
    check("IM4. the next person gets it the normal way, audio included", "audio:lead.wav" in I.summary(), I.summary())
    H.run("__atexit()"); I.run("__atexit()"); extra.remove(H); extra.remove(I)
    hana_console, ivy_console = H.console(), I.console()

    # the launcher: start a new project from a saved (consolidated) project folder
    J = Reaper("Jo")
    jroot = f"{ROOT}/Jo/Picked Sessions"
    json.dump({"media_root": jroot}, open(f"{LBASE}/config.json", "w"))
    src = f"{ROOT}/consolidated/Old Song"
    os.makedirs(f"{src}/Audio"); os.makedirs(f"{src}/Backups")
    kick = os.urandom(9000)
    open(f"{src}/Old Song.rpp", "w").write("TRACK {G-KK-1} 0 |Kick\nAUDIO {G-KK-1} 1 1 Audio/kick.wav\n")
    open(f"{src}/Audio/kick.wav", "wb").write(kick); open(f"{src}/Old Song.rpp-bak", "w").write("old")
    open(f"{src}/Audio/kick.wav.reapeaks", "w").write("peaks"); open(f"{src}/Backups/x.rpp", "w").write("x")
    _, code5, _ = LA.create_project(lcfg, "Kick Test", "Jo")
    newrpp = LA.import_project(f"{src}/Old Song.rpp", "Kick Test")
    check("LA9. 'from a saved project' copies its folder into the new project's session folder",
          newrpp == f"{jroot}/Kick Test/Kick Test.rpp" and open(f"{jroot}/Kick Test/Audio/kick.wav", "rb").read() == kick, newrpp)
    check("LA9. ...without backups, peaks or .rpp-bak files", not os.path.exists(f"{jroot}/Kick Test/Backups")
          and not os.path.exists(f"{jroot}/Kick Test/Audio/kick.wav.reapeaks") and not any(f.endswith("-bak") for f in os.listdir(f"{jroot}/Kick Test")))
    try:
        LA.import_project(f"{src}/Old Song.rpp", "Kick Test"); twice = True
    except ValueError:
        twice = False
    check("LA9. ...and never into a folder that already has files", not twice)
    os.makedirs(f"{ROOT}/Jo/ReaSync", exist_ok=True)
    json.dump({"seq": 5, "project_id": _rb.parse_project_code(code5)[0], "project_name": "Kick Test", "code": code5,
               "rpp": newrpp}, open(f"{ROOT}/Jo/ReaSync/launch.json", "w"))
    J.run(f'reaper.SetExtState("ReaSync", "media_root", "{jroot}", true)')
    J.start(); extra.append(J); procs.append(bridge("Jo", "join", code5))
    ticks(6)
    s5 = sstate(_rb.parse_project_code(code5)[0])
    check("LA10. Open: it opens in REAPER and goes up to the server, audio included",
          [t["name"] for t in s5["tracks"].values()] == ["Kick"]
          and os.path.exists(f"{SDATA}/projects/{_rb.parse_project_code(code5)[0]}/media/kick.wav"), (s5, J.summary()))
    J.run("__atexit()"); extra.remove(J)
    jo_console = J.console()

    # a different project opened INTO ReaSync's tab: ReaSync stops instead of sending it to the session
    open(f"{ROOT}/foreign.rpp", "w").write("TRACK {F-1} 0 |Foreign\n")
    before = json.dumps(sstate())
    D.run(f'reaper.Main_openProject("{ROOT}/foreign.rpp")')
    for _ in range(30): D.tick(); time.sleep(0.05)
    ticks(1.5)
    check("ONE3. a different project opened in ReaSync's tab stops ReaSync - nothing of it is sent",
          D.run("return tostring(REASYNC_TEST.state().ui.stopped)") != "nil" and "Foreign" not in json.dumps(sstate())
          and all("Foreign" not in r.summary() for r in everyone), D.run("return tostring(REASYNC_TEST.state().ui.stopped)"))
    A.run('reaper.Main_SaveProjectEx(0, "' + ROOT + '/Alice/renamed.rpp", 8)')   # but "Save as" is fine
    ticks(1.5)
    check("ONE3. ...while saving the session under another name is fine", A.run("return tostring(REASYNC_TEST.state().ui.stopped)") == "nil")

    for r in everyone:
        md = r.run("return REASYNC_TEST.state().media_dir")
        bad = r.run('local o = {} for _, it in ipairs(M.P.items) do if it.take and it.take.src and '
                    f'it.take.src.file:sub(1, {len(md) + 1}) ~= "{md}/" then o[#o+1] = it.take.src.file end end return table.concat(o, ", ")')
        check(f"A1. every audio item on {r.name} is linked from their session folder", not bad, bad)

    for r in everyone + [D]:
        c = r.console()
        check(f"no script errors on {r.name}", not c, c)
    check("no script errors on Erin", not erin_console, erin_console)
    check("no script errors on Gina", not gina_console, gina_console)
    for nm, cs in (("Hana", hana_console), ("Ivy", ivy_console), ("Jo", jo_console)):
        check(f"no script errors on {nm}", not cs, cs)
finally:
    for p in procs: p.terminate()
    server.terminate()
    print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
