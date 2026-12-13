import os as _os, ctypes.util as _cu
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""Drive the launcher window with a stand-in tkinter (no display here): every button, real server."""
import json, os, shutil, subprocess, sys, time, types
ROOT = "/tmp/lgui"; NEW = APP
shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
results = []
def check(label, cond, detail=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"\n     {detail}"))

# ---- a permissive fake tkinter that records buttons and answers dialogs from a script ----
buttons, answers, shown = {}, [], []
class W:
    def __init__(self, *a, **k):
        self.k = k
        if "command" in k and "text" in k: buttons[k["text"]] = k["command"]
    def __getattr__(self, n): return lambda *a, **k: None
class Tree(W):
    def __init__(self, *a, **k): super().__init__(*a, **k); self.rows, self.sel = {}, ()
    def insert(self, parent, where, iid=None, values=()): self.rows[iid] = values
    def delete(self, *iids): [self.rows.pop(i, None) for i in iids]
    def get_children(self): return list(self.rows)
    def selection(self): return self.sel
    def selection_set(self, i): self.sel = (i,)
trees = []
vars_ = []
class Var:
    def __init__(self, value=""): self.v = value; self.cb = []; vars_.append(self)
    def get(self): return self.v
    def set(self, v): self.v = v; [c() for c in self.cb]
    def trace_add(self, mode, cb): self.cb.append(cb)
class Root(W):
    clip = ""
    def clipboard_clear(self): Root.clip = ""
    def clipboard_append(self, t): Root.clip += t
    q = []
    def after(self, ms, f): Root.q.append(f)
    def mainloop(self): pass
    def wait_window(self, w): pass
    tk = types.SimpleNamespace(call=lambda *a: None)
    def winfo_fpixels(self, x): return 96
def mk_tree(*a, **k):
    t = Tree(*a, **k); trees.append(t); return t
tk = types.ModuleType("tkinter")
tk.Tk = Root; tk.Toplevel = Root; tk.StringVar = Var; tk.BooleanVar = Var; tk.Label = W; tk.TclError = Exception
ttk = types.ModuleType("tkinter.ttk")
for n in ("Frame", "Label", "Entry", "Button", "Scrollbar", "Checkbutton"): setattr(ttk, n, W)
ttk.Treeview = mk_tree
mb = types.ModuleType("tkinter.messagebox")
mb.showinfo = lambda *a, **k: shown.append(("info", a)); mb.showerror = lambda *a, **k: shown.append(("error", a))
mb.askyesno = lambda *a, **k: answers.pop(0)
sd = types.ModuleType("tkinter.simpledialog"); sd.askstring = lambda *a, **k: answers.pop(0)
cc = types.ModuleType("tkinter.colorchooser"); cc.askcolor = lambda *a, **k: (None, answers.pop(0))
fd = types.ModuleType("tkinter.filedialog"); fd.askopenfilename = lambda *a, **k: answers.pop(0)
tk.ttk, tk.messagebox, tk.simpledialog, tk.colorchooser, tk.filedialog = ttk, mb, sd, cc, fd
sys.modules.update({"tkinter": tk, "tkinter.ttk": ttk, "tkinter.messagebox": mb, "tkinter.simpledialog": sd,
                    "tkinter.colorchooser": cc, "tkinter.filedialog": fd})

S = [sys.executable, f"{NEW}/reasync_server.py", "--data", f"{ROOT}/server", "--port", "9551", "--advertise", "127.0.0.1"]
pcode = subprocess.run(S + ["new", "Band Song"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", "0"], stdout=open(f"{ROOT}/server.log", "w"), stderr=subprocess.STDOUT)
time.sleep(1)
sys.path.insert(0, NEW)
import reasync_launcher as LA
from pathlib import Path
LA.BASE = Path(f"{ROOT}/res/ReaSync"); LA.BASE.mkdir(parents=True)
LA.CONFIG = LA.BASE / "launcher.json"; LA.LAUNCH = LA.BASE / "launch.json"; LA.PIDFILE = LA.BASE / "bridge.pid"; LA.ALIVE = LA.BASE / "reasync_alive.json"
try:
    cfg = LA.load_config(); cfg["username"] = "Hal"
    LA.run_gui(cfg, "")
    root_after = None
    check("G0. the window builds, with all its buttons", {"Open", "Join with code...", "New project...", "Copy invite", "Remove",
          "Save settings", "Set server...", "Your colour...", "Link Discord..."} <= set(buttons), sorted(buttons))
    tree = trees[0]
    # join with a whole invite text (sets the server too)
    answers[:] = [f'Join my ReaSync project "Band Song" - project code: {pcode}  (server code, if you haven\'t set it yet: {scode})']
    buttons["Join with code..."]()
    check("G1. pasting the whole invite sets the server and adds the project", LA.load_config()["server_code"] == scode
          and pcode in tree.rows and tree.rows[pcode][0] == "Band Song", (shown, tree.rows))
    # new project needs a title; empty title asks again
    answers[:] = ["   ", "Drum Ideas", False, False]
    buttons["New project..."]()
    names = [v[0] for v in tree.rows.values()]
    check("G2. New project asks for a title (again if empty) and adds it", "Drum Ideas" in names, (names, shown))
    check("G2. ...and copies an invite with both codes", "Drum Ideas" in Root.clip and scode in Root.clip, Root.clip)
    # new project from a saved project file
    src = f"{ROOT}/saved/Demo"; os.makedirs(f"{src}/Audio")
    open(f"{src}/Demo.rpp", "w").write("x"); open(f"{src}/Audio/a.wav", "wb").write(b"a" * 100)
    (LA.BASE / "config.json").write_text(json.dumps({"media_root": f"{ROOT}/sessions"}))
    answers[:] = ["From Disk", True, f"{src}/Demo.rpp"]
    buttons["New project..."]()
    check("G2b. New project from a saved .rpp copies its folder in", os.path.exists(f"{ROOT}/sessions/From Disk/From Disk.rpp")
          and os.path.exists(f"{ROOT}/sessions/From Disk/Audio/a.wav") and "From Disk" in [v[0] for v in tree.rows.values()], shown)
    # copy invite of the selected one
    tree.selection_set(pcode); buttons["Copy invite"]()
    check("G3. Copy invite", pcode in Root.clip and "Band Song" in Root.clip, Root.clip)
    # colour
    answers[:] = ["#11aa33"]; buttons["Your colour..."]()
    check("G4. picking a colour saves it for ReaSync", json.load(open(LA.BASE / "profile.json"))["color"] == "#11aa33")
    # open: starts the bridge into the project
    tree.selection_set(pcode); buttons["Open"]()
    ok = False
    for _ in range(20):
        time.sleep(0.4)
        try:
            st = json.load(open(LA.BASE / "status.json"))
            if st.get("connected") and st.get("project_name") == "Band Song": ok = True; break
        except (OSError, ValueError): pass
    # (G5 checked below) who's online: poll the server (runs in a thread; the fake root keeps the last 'after' callback)
    def run_after(n=40):
        for _ in range(n):
            q, Root.q[:] = list(Root.q), []
            for f in q:
                if getattr(f, "__name__", "") == "done": f()   # (only the background-work callbacks)
            time.sleep(0.1)
    run_after(5)
    buttons["Save settings"](); run_after()
    on = [v for v in tree.rows.values() if v[0] == "Band Song"][0][1]
    check("G5b. the Online column shows people now / everyone in the project", on == "1/1 online", tree.rows)
    check("G5c. ...and the users online on the server at the top", any(getattr(v, "v", "") == "\u25cf 1 user online" for v in vars_), [getattr(v, "v", "") for v in vars_])
    p2 = [v for v in tree.rows.values() if v[0] == "Drum Ideas"][0][1]
    check("G5d. a project nobody has opened: 0/0", p2 == "0/0 online", p2)
    s, f, ch = LA._connect(LA.load_config())
    sc = LA.rb.parse_server_code(scode)
    f.write((json.dumps({"type": "admin", "action": "presence", "projects": [{"id": LA.rb.parse_project_code(pcode)[0], "mac": "0" * 64}],
                         "key_mac": LA.hmac.new(sc[2].encode(), ch["nonce"].encode(), LA.hashlib.sha256).hexdigest()}) + "\n").encode()); f.flush()
    rep = json.loads(f.readline()); s.close()
    check("G5e. without the project's own code you get no counts for it", rep.get("projects") == {}, rep)
    check("G5. Open starts the bridge, connected to the project as Hal", ok and "[Band Song] Hal joined" in open(
          f"{ROOT}/server/logs/server-{time.strftime('%Y-%m-%d')}.log").read())
    # a bad code
    shown.clear(); answers[:] = ["ZZZZ-ZZZZ-ZZZZZ"]; buttons["Join with code..."]()
    check("G6. a wrong project code is refused with a message", shown and shown[-1][0] == "error", shown)
    answers[:] = [True]; tree.selection_set(pcode); buttons["Remove"]()
    check("G7. Remove takes it off the list", pcode not in tree.rows)
    before = subprocess.run(S + ["list"], capture_output=True, text=True).stdout.count("#")
    shown.clear(); answers[:] = [pcode]; buttons["New project..."]()
    after = subprocess.run(S + ["list"], capture_output=True, text=True).stdout.count("#")
    check("G8. a project code typed as a new project's title joins that project - no new project made",
          before == after and pcode in tree.rows and tree.rows[pcode][0] == "Band Song" and shown and shown[0][0] == "info",
          (before, after, tree.rows, shown))
finally:
    LA.stop_old_bridge(); srv.terminate()
    print(f"\n{sum(results)}/{len(results)} passed")
