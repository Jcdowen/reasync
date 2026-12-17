"""Build the release zips into dist/:
  ReaSync-<version>.zip         everything (drag onto the dashboard's Update box, or install a server from it)
  ReaSync-<version>-client.zip  just what a Windows PC needs, plus the installer (ReaSync Setup.bat)
Run tools/embed.py and tools/embed_launcher.py first if you changed the panel scripts or windows/*.ps1."""
import os, sys, zipfile
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(REPO, "ReaSync")
sys.path.insert(0, APP)
import reasync_bridge as rb   # noqa: E402

EXE = os.path.join(REPO, "launcher", "target", "release", "ReaSync.exe")


def add(z, rel, arc=None):
    src = EXE if rel == "ReaSync.exe" else os.path.join(APP, rel)
    z.write(src, "ReaSync/" + (arc or rel).replace(os.sep, "/"))


# ReaSync.exe (the launcher window) is built from launcher/ on Windows - it isn't kept in git
if os.name == "nt" and "--no-exe" not in sys.argv:
    import subprocess
    subprocess.run(["cargo", "build", "--release"], cwd=os.path.join(REPO, "launcher"), check=True)
if not os.path.exists(EXE):
    print("WARNING: no ReaSync.exe - these zips won't have the launcher window (run this on Windows)")

os.makedirs(os.path.join(REPO, "dist"), exist_ok=True)
full = os.path.join(REPO, "dist", f"ReaSync-{rb.VERSION}.zip")
client = os.path.join(REPO, "dist", f"ReaSync-{rb.VERSION}-client.zip")
with zipfile.ZipFile(full, "w", zipfile.ZIP_DEFLATED) as z:
    for dp, dns, fns in os.walk(APP):
        dns[:] = [d for d in dns if d not in ("__pycache__", "windows")]   # (windows/*.ps1 are embedded in the launcher)
        for fn in sorted(fns):
            if not fn.endswith((".pyc", ".exe", ".old")):
                add(z, os.path.relpath(os.path.join(dp, fn), APP))
    if os.path.exists(EXE):
        add(z, "ReaSync.exe")
    add(z, "ReaSync.bat", "ReaSync Setup.bat")
with zipfile.ZipFile(client, "w", zipfile.ZIP_DEFLATED) as z:
    for fn in rb.UPDATE_FILES:
        if fn != "ReaSync.exe" or os.path.exists(EXE):
            add(z, fn)
    add(z, "ReaSync.bat", "ReaSync Setup.bat")
print(full); print(client)
