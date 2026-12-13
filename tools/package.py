"""Build the release zips into dist/:
  ReaSync-<version>.zip         everything (drag onto the dashboard's Update box, or install a server from it)
  ReaSync-<version>-client.zip  just what a Windows PC needs, plus the installer (ReaSync Setup.bat)
Run tools/embed.py and tools/embed_launcher.py first if you changed the panel scripts or windows/*.ps1."""
import os, sys, zipfile
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(REPO, "ReaSync")
sys.path.insert(0, APP)
import reasync_bridge as rb   # noqa: E402

def add(z, rel, arc=None):
    z.write(os.path.join(APP, rel), "ReaSync/" + (arc or rel).replace(os.sep, "/"))

os.makedirs(os.path.join(REPO, "dist"), exist_ok=True)
full = os.path.join(REPO, "dist", f"ReaSync-{rb.VERSION}.zip")
client = os.path.join(REPO, "dist", f"ReaSync-{rb.VERSION}-client.zip")
with zipfile.ZipFile(full, "w", zipfile.ZIP_DEFLATED) as z:
    for dp, dns, fns in os.walk(APP):
        dns[:] = [d for d in dns if d not in ("__pycache__", "windows")]   # (windows/*.ps1 are embedded in the launcher)
        for fn in sorted(fns):
            if not fn.endswith(".pyc"):
                add(z, os.path.relpath(os.path.join(dp, fn), APP))
    add(z, "ReaSync.bat", "ReaSync Setup.bat")
with zipfile.ZipFile(client, "w", zipfile.ZIP_DEFLATED) as z:
    for fn in rb.UPDATE_FILES:
        add(z, fn)
    add(z, "ReaSync.bat", "ReaSync Setup.bat")
print(full); print(client)
