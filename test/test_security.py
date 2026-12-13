import os as _os
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""Signed update offers, code-guessing protection, the pre-login size cap and received-file limits."""
import base64, hashlib, hmac, json, os, shutil, socket, subprocess, sys, tempfile, time
ROOT = os.path.join(tempfile.gettempdir(), "xsecurity")
shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
results = []
def check(label, cond, detail=""):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"\n     {detail}"))
sys.path.insert(0, APP)
import reasync_bridge as rb
PORT = 9641
S = [sys.executable, f"{APP}/reasync_server.py", "--data", f"{ROOT}/server", "--port", str(PORT), "--advertise", "127.0.0.1"]
pcode = subprocess.run(S + ["new", "Blue Moon"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", "0"], stdout=open(f"{ROOT}/server.out", "w"),
                       stderr=subprocess.STDOUT)
time.sleep(1.5)
pid, pw = rb.parse_project_code(pcode)
skey = rb.parse_server_code(scode)[2].encode()

def join(password=pw, version="0.1", build="old"):
    s = socket.create_connection(("127.0.0.1", PORT), timeout=10); f = s.makefile("rwb")
    ch = json.loads(f.readline() or b"{}")
    cn = "c" * 32
    if ch.get("type") != "challenge":     # (a refused address gets the error straight away)
        return s, f, cn, ch
    s.sendall((json.dumps({"type": "hello", "proto": rb.PROTO, "name": "tester", "project": pid, "version": version,
                           "build": build, "cnonce": cn,
                           "mac": hmac.new(password.encode(), ch["nonce"].encode(), hashlib.sha256).hexdigest()})
               + "\n").encode())
    return s, f, cn, json.loads(f.readline() or b"{}")

def wait_for(f, kind, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        line = f.readline()
        if not line:
            return None
        m = json.loads(line)
        if m.get("type") == kind:
            return m
    return None

def send(s, m):
    s.sendall((json.dumps(m) + "\n").encode())

try:
    # --- signed update offers
    s, f, cn, wl = join()
    check("S0. a member joins", wl.get("type") == "welcome", wl)
    offer = wait_for(f, "update_available")
    check("S1. an old client is offered an update", offer is not None)
    offer = offer or {}
    check("S2. the offer is signed with the server code's secret", rb.update_sig_ok(skey, cn, offer, "sig_server"))
    check("S3. ... and with the project code's secret", rb.update_sig_ok(pw.encode(), cn, offer))
    bad = dict(offer, files=[dict(x, sha256="0" * 64) for x in offer.get("files", [])])
    check("S4. a swapped file list fails the signature", not rb.update_sig_ok(skey, cn, bad, "sig_server"))
    check("S5. another connection's nonce fails the signature", not rb.update_sig_ok(skey, "d" * 32, offer, "sig_server"))

    # --- received-file limits
    media = os.path.join(ROOT, "server", "projects")
    send(s, {"type": "file_offer", "id": "big", "path": "C:/x/huge.wav", "name": "huge.wav", "size": 40 * 1024 ** 3,
             "sha1": ""})
    rep = wait_for(f, "file_reply")
    check("S6. a 40 GB file is refused", rep and rep.get("want") is False, rep)
    send(s, {"type": "file_offer", "id": "ovr", "path": "C:/x/small.wav", "name": "small.wav", "size": 10, "sha1": ""})
    rep = wait_for(f, "file_reply")
    check("S7. a 10-byte file is accepted", rep and rep.get("want") is True, rep)
    send(s, {"type": "file_chunk", "id": "ovr", "data": base64.b64encode(b"x" * 64).decode()})
    send(s, {"type": "file_end", "id": "ovr"})
    time.sleep(1)
    found = [n for _, _, fs in os.walk(media) for n in fs if n.startswith("small.wav")]
    check("S8. sending more than the announced size drops the file", not found, found)
    s.close()

    # --- before a code is proved: no huge messages
    s2 = socket.create_connection(("127.0.0.1", PORT), timeout=10); f2 = s2.makefile("rwb")
    f2.readline()
    try:
        s2.sendall(b"{" + b" " * (2 * 1024 * 1024))
        s2.sendall(b"}\n")
        closed = f2.readline() == b""
    except OSError:
        closed = True
    check("S9. a 2 MB message before login is refused", closed)
    s2.close()

    # --- guessing protection
    for i in range(20):
        _, _, _, r = join(password="WRONGWRONG")
    _, _, _, r = join(password="WRONGWRONG")
    check("S10. after 20 wrong codes the address is refused", "too many" in str(r.get("error", "")), r)
    _, _, _, r = join()
    check("S11. ... even with the right code, for a while", r.get("type") != "welcome", r)
    log = open(f"{ROOT}/server.out", encoding="utf-8", errors="replace").read()
    check("S12. the server logs it", "refusing it for a while" in log)
finally:
    srv.terminate()
    srv.wait(10)

print(f"{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
