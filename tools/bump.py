"""Set the release version everywhere it lives:  python3 tools/bump.py 1.3.5
Updates only ever go to a HIGHER number (clients refuse anything else), so always go up."""
import os, re, sys
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
new = sys.argv[1]
for fn, pat in (("ReaSync.lua", r'^local VERSION = "[^"]+"'), ("reasync_bridge.py", r'^VERSION = "[^"]+"')):
    p = os.path.join(REPO, "ReaSync", fn)
    s = open(p, encoding="utf-8").read()
    old = re.search(pat, s, re.M).group(0)
    s = s.replace(old, old.rsplit('"', 2)[0] + f'"{new}"', 1)
    open(p, "w", encoding="utf-8", newline="").write(s)
    print(f"{fn}: {old} -> {new}")
