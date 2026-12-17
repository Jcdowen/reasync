import os as _os
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""One ReaSync per PC: an old copy (a download, an old shortcut) never stays in use. The Program Files copy is
brought up to date when it's older, updates reach it too, and once it runs it removes the old copies that
ran before - never a git checkout, REAPER's Scripts folder, the temp folder or anything newer."""
import json, os, shutil, sys, tempfile, types
work = tempfile.mkdtemp(prefix="rs-installs-")
os.environ["APPDATA"] = os.environ["XDG_CONFIG_HOME"] = os.path.join(work, "appdata")   # (logs go here)
os.environ["REASYNC_NO_LINKS"] = "1"
sys.path.insert(0, APP)
import reasync_bridge as rb
import reasync_launcher as L
ok = []
def check(label, cond, detail=""):
    ok.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"\n     {detail}"))

def copy(folder, version, extra=()):
    os.makedirs(folder, exist_ok=True)
    for n in ["reasync_launcher.py", "ReaSync.lua", "README.md", "ReaSync.exe", *extra]:
        open(os.path.join(folder, n), "w").write("x")
    open(os.path.join(folder, "reasync_bridge.py"), "w").write(f'VERSION = "{version}"   # bump\n')
    os.makedirs(os.path.join(folder, ".reasync_backup"), exist_ok=True)
    return L.Path(folder)

pf = copy(os.path.join(work, "Program Files", "ReaSync"), "1.3.6")
here = copy(os.path.join(work, "Downloads", "new"), rb.VERSION)
L.WINDOWS, L.PF_DIR, L.HERE = True, pf, here
L.tempfile = types.SimpleNamespace(gettempdir=lambda: os.path.join(work, "Temp"), mkdtemp=tempfile.mkdtemp)
installed = [False]
L.running_installed = lambda: installed[0]

check("I1. an older installed copy is noticed (its shortcuts would open an old ReaSync)", L.stale_install() == "1.3.6", L.stale_install())

# bringing it up to date (Program Files needs Windows' permission: here the folder is writable)
L.stop_old_bridge = lambda: None
okd, msg = L.update_installed({"reasync_bridge.py": f'VERSION = "{rb.VERSION}"\n'.encode(), "ReaSync.lua": b"new"})
check("I2. 'Update it' copies this version over the installed one", okd and L.installed_version() == rb.version_tuple(rb.VERSION)
      and (pf / "ReaSync.lua").read_bytes() == b"new", msg)
check("I3. ...after which it's no longer stale", L.stale_install() == "")

# an old copy remembers itself; the installed one removes it later
cfg = {"projects": []}
check("I4. a copy that isn't installed remembers where it is", L.remember_copy(cfg) and cfg["copies"] == [str(here)])
check("I5. ...once", not L.remember_copy(cfg))
old = copy(os.path.join(work, "Downloads", "ReaSync-1.1.2", "ReaSync"), "1.4.6", extra=["ReaSync - move 0.3 users.bat"])
mine = os.path.join(work, "Downloads", "ReaSync-1.1.2", "ReaSync-1.2.2.zip")   # (someone's own file next to it)
open(mine, "w").write("zip")
withfile = copy(os.path.join(work, "Desktop", "rs"), "1.4.0")
open(os.path.join(withfile, "my notes.txt"), "w").write("keep me")
gitco = copy(os.path.join(work, "Documents", "reasync", "ReaSync"), "1.4.6")
os.makedirs(os.path.join(work, "Documents", "reasync", ".git"))
scripts = copy(os.path.join(work, "appdata", "REAPER", "Scripts", "ReaSync"), "1.2.0")
tmpc = copy(os.path.join(work, "Temp", "xdemo", "app"), "1.4.0")
newer = copy(os.path.join(work, "Downloads", "next"), "9.9.9")
cfg["copies"] = [str(here), str(old), str(withfile), str(gitco), str(scripts), str(tmpc), str(newer),
                 os.path.join(work, "gone-already")]

check("I6. nothing is removed by a copy that isn't the installed one", L.sweep_copies(dict(cfg)) == [] and old.exists())
installed[0] = True
L.HERE = pf
gone = L.sweep_copies(cfg)
check("I7. the installed copy removes the old copies that ran before", sorted(gone) == sorted([str(here), str(old), str(withfile)]), gone)
check("I8. ...the whole folder when nothing else was in it", not old.exists() and not here.exists())
check("I9. ...but never someone's own files (only ReaSync's, and the folder stays)",
      os.path.exists(mine) and withfile.exists() and sorted(os.listdir(withfile)) == ["my notes.txt"], os.listdir(withfile) if withfile.exists() else "")
check("I10. a git checkout (the developer's), REAPER's Scripts folder, the temp folder and a newer copy are left alone",
      all((p / "reasync_bridge.py").exists() for p in (gitco, scripts, tmpc, newer)))
check("I11. the list keeps only what's still there and wasn't removed",
      sorted(cfg["copies"]) == sorted([str(gitco), str(scripts), str(tmpc), str(newer)]), cfg["copies"])
check("I12. the installed copy itself is never removed", (pf / "reasync_bridge.py").exists() and not L.sweepable(pf))

# an old copy only hands over to the installed one when that's at least as new (it used to open 1.3.6)
src = open(f"{APP}/reasync_launcher.py", encoding="utf-8").read()
check("I13. the classic start hands over only to an installed copy that isn't older",
      "installed_version() >= rb.version_tuple(rb.VERSION)" in src.split("def main():")[1])
rs = open(f"{REPO}/launcher/src/link.rs", encoding="utf-8").read() + open(f"{REPO}/launcher/src/main.rs", encoding="utf-8").read()
check("I14. ReaSync.exe from an old copy opens the installed one when that's at least as new",
      "fn hand_to_installed" in rs and "folder_version(&pf) < folder_version(&here)" in rs and "link::hand_to_installed()" in rs)
check("I15. an update from an old copy updates the installed one too", "update_installed(files)" in src.split("def update(a, progress):")[1].split("def ")[0])

shutil.rmtree(work, ignore_errors=True)
print(f"{sum(ok)}/{len(ok)} passed")
sys.exit(0 if all(ok) else 1)
