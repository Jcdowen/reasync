import os as _os, ctypes.util as _cu
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
PLAYWRIGHT = _os.environ.get("REASYNC_PLAYWRIGHT", "/opt/node22/lib/node_modules/playwright")
CHROME = _os.environ.get("REASYNC_CHROME", "/usr/bin/google-chrome")
"""The dashboard's per-connection stats: latency, traffic, edits, transfers."""
import http.client, json, os, shutil, subprocess, sys, time
ROOT = "/tmp/xconn"; NEW = APP
shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
results = []
def check(label, cond, detail=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"\n     {detail}"))
env = dict(os.environ, REASYNC_TEST_CHUNK_DELAY="0.02")
WEB = 9612
S = [sys.executable, f"{NEW}/reasync_server.py", "--data", f"{ROOT}/server", "--port", "9611", "--advertise", "127.0.0.1"]
pcode = subprocess.run(S + ["new", "Song"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
wpw = subprocess.run(S + ["web-password"], capture_output=True, text=True).stdout.strip()
srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", str(WEB)], stdout=open(f"{ROOT}/server.out", "w"), stderr=subprocess.STDOUT, env=env)
time.sleep(1)
procs = []
def bridge(name):
    d = f"{ROOT}/{name}/ReaSync"; os.makedirs(d); media = f"{ROOT}/{name}/media"; os.makedirs(media)
    json.dump({"media_root": media, "media_dir": media}, open(f"{d}/config.json", "w"))
    procs.append(subprocess.Popen([sys.executable, f"{NEW}/reasync_bridge.py", "join", pcode, "--server", scode, "--dir", d, "--name", name],
                                  stdout=open(f"{ROOT}/{name}.out", "w"), stderr=subprocess.STDOUT, env=env))
    return d, media
adir, amedia = bridge("Alice"); bdir, _ = bridge("Bob")
def login():
    c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=10)
    c.request("POST", "/login", body=f"password={wpw}", headers={"Content-Type": "application/x-www-form-urlencoded"})
    r = c.getresponse(); r.read(); return r.getheader("Set-Cookie").split(";")[0]
def stats(ck):
    c = http.client.HTTPConnection("127.0.0.1", WEB, timeout=10); c.request("GET", "/api/stats", headers={"Cookie": ck})
    return json.loads(c.getresponse().read())
try:
    time.sleep(7)
    big = f"{amedia}/take.wav"; open(big, "wb").write(os.urandom(8 * 1024 * 1024))
    json.dump({"ops": [{"op": "track", "rec": {"guid": "T1", "idx": 0, "name": "Vox"}},
                       {"op": "item", "rec": {"guid": "I1", "track": "T1", "kind": "audio", "path": big, "pos": 0, "len": 1}}]},
              open(f"{adir}/outbox/000001.tmp", "w")); os.replace(f"{adir}/outbox/000001.tmp", f"{adir}/outbox/000001.json")
    ck = login()
    mid = None
    for _ in range(40):
        s = stats(ck)
        a = [c for c in s.get("connections", []) if c["name"] == "Alice"]
        if a and a[0].get("receiving"):
            mid = a[0]; break
        time.sleep(0.25)
    check("CS1. a file coming in shows as a transfer, with progress and speed",
          mid and mid["receiving"]["name"] == "take.wav" and mid["receiving"]["size"] > 0 and mid["receiving"]["rate"] > 0, mid)
    time.sleep(6)
    for _ in range(80):   # (on Windows the paced transfers take a bit longer)
        s = stats(ck); cs = {c["name"]: c for c in s["connections"]}
        if cs.get("Bob", {}).get("files_out"): break
        time.sleep(0.25)
    check("CS2. one row per person connected", set(cs) == {"Alice", "Bob"}, list(cs))
    a, b = cs["Alice"], cs["Bob"]
    L = a.get("latency") or {}
    check("CS3. latency: now, average, min, max, 95th percentile, jitter, and a history",
          all(k in L for k in ("now", "avg", "min", "max", "p95", "jitter")) and len(L["history"]) >= 3
          and L["min"] <= L["avg"] <= L["max"], L)
    check("CS4. pings counted, none lost", a["pings"] >= 3 and a["lost"] == 0, (a["pings"], a["lost"]))
    check("CS5. address, network and version", a["addr"].startswith("127.0.0.1:") and a["net"] == "this machine"
          and a["version"] and a["version"] != "?", (a["addr"], a["net"], a["version"]))
    check("CS6. traffic: Alice sent ~8 MB in, Bob got it out; edits and files counted",
          a["rx_bytes"] > 8_000_000 and b["tx_bytes"] > 8_000_000 and a["ops_in"] >= 2 and b["ops_out"] >= 2
          and a["files_in"] == 1 and b["files_out"] == 1, {k: (a[k], b[k]) for k in ("rx_bytes", "tx_bytes", "ops_in", "ops_out", "files_in", "files_out")})
    check("CS7. connected time and last heard", s["t"] - a["since"] > 5 and a["last_heard"] < 5, (a["since"], a["last_heard"]))
    # the page draws it (in a real browser)
    shot = f"{ROOT}/dash.png"
    js = f"""
const {{ chromium }} = require('{PLAYWRIGHT}');
(async () => {{
  const b = await chromium.launch({{executablePath: '{CHROME}', args: ['--no-sandbox']}});
  const pg = await b.newPage({{viewport: {{width: 1500, height: 1100}}}});
  const errs = []; pg.on('pageerror', e => errs.push(String(e)));
  await pg.goto('http://127.0.0.1:{WEB}/');
  await pg.fill('input[name=password]', '{wpw}'); await pg.press('input[name=password]', 'Enter');
  await pg.waitForSelector('#conns tr td b'); await pg.waitForTimeout(800);
  const txt = await pg.textContent('#conns');
  const svgs = await pg.$$eval('#conns svg polyline', n => n.length);
  const people = await pg.textContent('#rows');
  await pg.screenshot({{path: '{shot}', fullPage: true}});
  console.log(JSON.stringify({{txt, svgs, errs, people}}));
  await b.close();
}})();"""
    open(f"{ROOT}/pw.js", "w").write(js)
    if not shutil.which("node"):
        print("(no node with Playwright here: the dashboard browser check was skipped)")
    else:
        out = subprocess.run(["node", f"{ROOT}/pw.js"], capture_output=True, text=True, timeout=60)
        try: res = json.loads(out.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError): res = {"txt": "", "svgs": 0, "errs": [out.stderr[-800:]]}
        check("CS8. the dashboard shows each person's connection, with a latency graph, no script errors",
              "Alice" in res["txt"] and "Bob" in res["txt"] and " ms" in res["txt"] and "pings lost" in res["txt"]
              and res["svgs"] >= 2 and not res["errs"], res)
        check("CS9. the Projects table lists the people in it (not '[object ...]')", "Alice" in res.get("people", "") and "object" not in res.get("people", ""), res.get("people"))
finally:
    for p in procs: p.terminate()
    srv.terminate()
    print(f"\n{sum(results)}/{len(results)} passed")
