import os as _os
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""Encrypted connections: the server makes a certificate and speaks TLS and plain on one port; 1.4.0 clients
switch to TLS and stay there; old (plain) clients still work; a man in the middle with his own certificate
can't use our proofs."""
import hashlib, hmac, json, os, shutil, socket, ssl, subprocess, sys, tempfile, threading, time
ROOT = os.path.join(tempfile.gettempdir(), "xtls"); shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
os.environ["APPDATA"] = os.environ["XDG_CONFIG_HOME"] = f"{ROOT}/appdata"
sys.path.insert(0, APP)
import reasync_bridge as rb, reasync_launcher as rl
PORT, MITM = 9731, 9732
S = [sys.executable, f"{APP}/reasync_server.py", "--data", f"{ROOT}/server", "--port", str(PORT), "--advertise", "127.0.0.1"]
pcode = subprocess.run(S + ["new", "Secret Song"], capture_output=True, text=True).stdout.strip().rsplit(" ", 1)[-1]
scode = subprocess.run(S + ["code"], capture_output=True, text=True).stdout.strip()
srv = subprocess.Popen(S + ["run", "--no-upnp", "--web-port", "0"], stdout=open(f"{ROOT}/server.log", "w"), stderr=subprocess.STDOUT)
slog = lambda: open(f"{ROOT}/server.log", encoding="utf-8", errors="replace").read()
def wait(cond, t=10):
    end = time.time() + t
    while time.time() < end:
        if cond(): return True
        time.sleep(0.05)
    return False
ok = []
br = None
try:
    ok.append(("server made a certificate and listens encrypted",
               wait(lambda: "(encrypted" in slog()) and os.path.exists(f"{ROOT}/server/tls/cert.pem")))
    # an old client: waits for the challenge in plain text and proves the code without any binding
    s = socket.create_connection(("127.0.0.1", PORT), timeout=5); f = s.makefile("rwb")
    ch = json.loads(f.readline())
    sc = rb.parse_server_code(scode)
    f.write((json.dumps({"type": "admin", "action": "check",
                         "key_mac": hmac.new(sc[2].encode(), ch["nonce"].encode(), hashlib.sha256).hexdigest()}) + "\n").encode()); f.flush()
    rep = json.loads(f.readline()); s.close()
    ok.append(("an old plain client still gets in", ch.get("tls") is True and rep.get("type") == "ok"))
    # the new launcher: goes encrypted after the first look, and remembers
    cfg = {"server_code": scode}
    s, f, ch = rl._connect(cfg); s.close()
    ok.append(("the launcher switches to TLS", ch.get("encrypted") is True and rb.tls_known("127.0.0.1", PORT)))
    ok.append(("...and its server code works over it", rl._admin(cfg, {"action": "check"}).get("type") == "ok"))
    # a man in the middle: terminates TLS with his own certificate and relays to the real server
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-keyout", f"{ROOT}/mk.pem", "-out", f"{ROOT}/mc.pem", "-days", "2", "-subj", "/CN=reasync"],
                   check=True, capture_output=True)
    mctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); mctx.load_cert_chain(f"{ROOT}/mc.pem", f"{ROOT}/mk.pem")
    lst = socket.create_server(("127.0.0.1", MITM))
    def pipe(a, b):
        try:
            while True:
                d = a.recv(65536)
                if not d: break
                b.sendall(d)
        except OSError: pass
        for x in (a, b):
            try: x.close()
            except OSError: pass
    def mitm():
        while True:
            try: c, _ = lst.accept()
            except OSError: return
            try:
                c = mctx.wrap_socket(c, server_side=True)
                u = rb.tls_client_context().wrap_socket(socket.create_connection(("127.0.0.1", PORT)), server_hostname="x")
            except (OSError, ssl.SSLError):
                continue
            threading.Thread(target=pipe, args=(c, u), daemon=True).start()
            threading.Thread(target=pipe, args=(u, c), daemon=True).start()
    threading.Thread(target=mitm, daemon=True).start()
    rb.tls_remember("127.0.0.1", MITM)
    try:
        rl._admin({"server_code": scode, "server": f"127.0.0.1:{MITM}"}, {"action": "check"})
        stopped = False
    except ConnectionError as e:
        stopped = "wrong server code" in str(e)
    ok.append(("a man in the middle can't use the server code", stopped))
    # the bridge: joins encrypted and says so in status.json
    D = f"{ROOT}/bob"; os.makedirs(f"{D}/outbox")
    json.dump({"t": time.time(), "run": "r1"}, open(f"{D}/reasync_alive.json", "w"))
    br = subprocess.Popen([sys.executable, f"{APP}/reasync_bridge.py", "join", pcode, "--server", scode, "--dir", D, "--name", "Bob"],
                          stdout=open(f"{ROOT}/bridge.log", "w"), stderr=subprocess.STDOUT)
    joined = wait(lambda: "Bob joined" in slog(), 15)
    st = {}
    if wait(lambda: os.path.exists(f"{D}/status.json") and json.load(open(f"{D}/status.json")).get("encrypted"), 5):
        st = json.load(open(f"{D}/status.json"))
    ok.append(("the bridge joins encrypted", joined and st.get("encrypted") is True and rb.tls_known("127.0.0.1", PORT, D)))
    # once known, never plain again: a plain-only impostor on that address gets nothing
    srv.terminate(); srv.wait()
    imp = socket.create_server(("127.0.0.1", PORT))
    got = []
    def impostor():
        c, _ = imp.accept(); c.sendall((json.dumps({"type": "challenge", "nonce": "n", "proto": rb.PROTO}) + "\n").encode())
        c.settimeout(3)
        try: got.append(c.recv(4096))
        except OSError: pass
        c.close()
    threading.Thread(target=impostor, daemon=True).start()
    try:
        rl._admin(cfg, {"action": "check"}); refused = False
    except (ConnectionError, OSError, ssl.SSLError, ValueError):
        refused = True
    ok.append(("a plain impostor gets no code proof once the server is known to encrypt",
               refused and not any(b"key_mac" in g for g in got)))
finally:
    if br: br.kill()
    try: srv.terminate()
    except Exception: pass
for k, v in ok: print("PASS" if v else "FAIL", k)
print(f"{sum(v for _, v in ok)}/{len(ok)} passed")
sys.exit(0 if all(v for _, v in ok) else 1)
