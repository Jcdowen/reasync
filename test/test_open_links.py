import os as _os
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""Open project links (Discord's button and the dashboard's): what's in them, what the launcher's helper
does with one (open a project it has, or offer to join one it hasn't), and the GitHub Pages hop page."""
import json, os, re, secrets, shutil, subprocess, sys, tempfile, time
sys.path.insert(0, APP)
import reasync_bridge as rb
ok = []
def check(label, cond, detail=""):
    ok.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"\n     {detail}"))

pc = rb.make_project_code(7, secrets.token_bytes(16))
sc = rb.make_server_code("203.0.113.5", 9340, secrets.token_bytes(16))
link, web = rb.open_link(pc, sc, "Summer EP & co / 2"), rb.open_link(pc, sc, "Summer EP & co / 2", web=True)
want = {"project": pc, "server": sc, "name": "Summer EP & co / 2"}
check("OL1. a reasync:// link carries the project code, the server code and the title", rb.parse_open_link(link) == want, link)
check("OL2. the Discord (https) link has them after the # (never sent to the website)",
      web.startswith(rb.OPEN_PAGE + "#") and "?" not in web and rb.parse_open_link(web) == want, web)
check("OL3. a link with only a project code works too", rb.parse_open_link(rb.open_link(pc)) == {"project": pc, "server": "", "name": ""})
bad = ["https://example.com/#p=" + pc, "reasync://open/?p=nope", "reasync://evil/?p=" + pc, "javascript:alert(1)",
       "reasync://open/?p=" + pc + "&s=SRV-broken", "", "file:///C:/x"]
refused = []
for b in bad:
    try:
        rb.parse_open_link(b)
    except ValueError:
        refused.append(b)
check("OL4. anything else is refused (other sites, schemes, damaged codes)", refused == bad, set(bad) - set(refused))
check("OL5. a long title is cut short", len(rb.parse_open_link(rb.open_link(pc, sc, "x" * 500))["name"]) == 80)

# the hop page passes on only p, s and n, and only to reasync://
page = open(f"{REPO}/docs/open/index.html", encoding="utf-8").read()
check("OL6. the hop page only ever goes to reasync://, and keeps nothing in the address bar",
      'location.href = link' in page and '"reasync://open/?"' in page and "replaceState" in page
      and not re.search(r"<script[^>]+src=", page) and "fetch(" not in page)
check("OL7. the hop page is where the links point (docs/open/ on GitHub Pages)",
      rb.OPEN_PAGE == "https://jcdowen.github.io/reasync/open/" and os.path.exists(f"{REPO}/docs/.nojekyll"))

# the launcher's helper: a project in the list opens; one that isn't is offered to join
ROOT = os.path.join(tempfile.gettempdir(), "xopenlinks"); shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
appdata = f"{ROOT}/appdata"; base = f"{appdata}/REAPER/ReaSync"; os.makedirs(base)
if os.name != "nt":
    base = f"{ROOT}/xdg/ReaSync"; os.makedirs(base)
known = rb.make_project_code(3, secrets.token_bytes(16))
json.dump({"username": "Tester", "server_code": sc, "servers": [{"code": sc, "name": "Home", "address": ""}],
           "projects": [{"name": "Known one", "code": known, "last": 0, "server": sc}]}, open(f"{base}/launcher.json", "w"))
env = dict(os.environ, APPDATA=appdata, XDG_CONFIG_HOME=f"{ROOT}/xdg", REASYNC_NO_LINKS="1")   # (no registry changes)
h = subprocess.Popen([sys.executable, f"{APP}/reasync_launcher.py", "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=subprocess.DEVNULL, env=env, text=True, bufsize=1)
def ask(cmd, args, i=[0]):
    i[0] += 1
    h.stdin.write(json.dumps({"id": i[0], "cmd": cmd, "args": args}) + "\n"); h.stdin.flush()
    end = time.time() + 20
    while time.time() < end:
        m = json.loads(h.stdout.readline())
        if m.get("id") == i[0] and "ok" in m:
            return m
try:
    r = ask("open_link", {"url": rb.open_link(known, sc, "Known one", web=True)})
    check("OL8. a link to a project you have: the launcher opens it straight away",
          r["ok"] and r["result"] == {"known": True, "code": known, "name": "Known one"}, r)
    r = ask("open_link", {"url": link})
    check("OL9. a link to one you don't have: the launcher asks first, then joins with both codes",
          r["ok"] and r["result"]["known"] is False and r["result"]["name"] == want["name"]
          and rb.parse_project_code(r["result"]["text"]) and rb.parse_server_code(r["result"]["text"]), r)
    r = ask("open_link", {"url": "https://example.com/"})
    check("OL10. a bad link is a plain error", not r["ok"] and "ReaSync link" in r["error"], r)
finally:
    h.kill()
print(f"{sum(ok)}/{len(ok)} passed")
sys.exit(0 if all(ok) else 1)
