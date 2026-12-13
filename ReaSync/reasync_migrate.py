#!/usr/bin/env python3
"""
ReaSync 0.3 -> 1.0 move-over helper. Run it ONCE on the PC that used to host (port 9339),
in place of the old bridge:

    python reasync_migrate.py --server-code SRV-... --project ABCD-EFGH-JKLMN

Everyone still on ReaSync 0.3 connects to it with the pairing code they already have
(their old bridge reconnects by itself, or they run their old ReaSync.bat and pick Join).
Their ReaSync window then offers "Update available ... ReaSync 1.0": after they accept,
their ReaSync moves to the new server (port 9340) and straight into the project you give
here, and their launcher remembers the server and the project for next time.

Stop it (Ctrl+C) once everyone has moved. Standard library only.
"""
import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import os
import secrets
import socket
import sys
import time
from pathlib import Path

HERE = Path(os.path.abspath(__file__)).parent
sys.path.insert(0, str(HERE))
import reasync_bridge as rb  # noqa: E402

OLD_PROTO = 2          # what ReaSync 0.3 speaks
OLD_PORT = 9339
# the files a 0.3 client accepts as an update (its own whitelist)
OLD_UPDATE_FILES = ["ReaSync.lua", "reasync_bridge.py", "ReaSync - Toggle rehearsal on selected tracks.lua",
                    "ReaSync.bat", "firewall.ps1", "README.md"]


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def build_payload(server_code, project_code, project_name):
    files = {}
    for name in OLD_UPDATE_FILES:
        p = HERE / name
        if p.is_file():
            files[name] = p.read_bytes()
    src = files["reasync_bridge.py"].decode("utf-8")
    for var, val in (("MIGRATE_SERVER", server_code), ("MIGRATE_PROJECT", project_code),
                     ("MIGRATE_PROJECT_NAME", project_name)):
        old = f'{var} = ""\n'
        if src.count(old) != 1:
            raise SystemExit(f"reasync_bridge.py next to this script doesn't look like ReaSync 1.0 ({var})")
        src = src.replace(old, f"{var} = {json.dumps(val)}\n")
    files["reasync_bridge.py"] = src.encode("utf-8")
    manifest = [{"name": n, "size": len(d), "sha256": hashlib.sha256(d).hexdigest()} for n, d in files.items()]
    h = hashlib.sha256()
    for f in manifest:
        h.update(f["name"].encode() + b"\0" + f["sha256"].encode())
    return files, manifest, h.hexdigest()[:12]


def check_codes(server_code, project_code):
    """Make sure the new server answers and knows the project; returns its title."""
    host, port, key_hex = rb.parse_server_code(server_code)
    prj = rb.parse_project_code(project_code)
    s = socket.create_connection((host, port), timeout=8)
    try:
        f = s.makefile("rwb")
        ch = json.loads(f.readline() or b"{}")
        if ch.get("type") != "challenge" or ch.get("proto") != rb.PROTO:
            raise SystemExit(f"{host}:{port} isn't a ReaSync {rb.VERSION} server")
        f.write((json.dumps({"type": "hello", "proto": rb.PROTO, "name": "migration check", "project": prj[0],
                             "mac": hmac.new(prj[1].encode(), ch["nonce"].encode(), hashlib.sha256).hexdigest()})
                 + "\n").encode())
        f.flush()
        wl = json.loads(f.readline() or b"{}")
        if wl.get("type") != "welcome":
            raise SystemExit("the server doesn't know that project code")
        return wl.get("project_name") or "Project"
    finally:
        s.close()


class Mover:
    def __init__(self, password, files, manifest, build, project_name):
        self.password = password.encode()
        self.files, self.manifest, self.build = files, manifest, build
        self.project_name = project_name
        self.seen = {}   # name -> state

    def mac(self, nonce):
        return hmac.new(self.password, nonce.encode(), hashlib.sha256).hexdigest()

    async def send(self, w, msg):
        w.write((json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8"))
        await w.drain()

    async def on_client(self, reader, writer):
        addr = writer.get_extra_info("peername")
        name = "?"
        try:
            nonce = secrets.token_hex(16)
            await self.send(writer, {"type": "challenge", "nonce": nonce, "proto": OLD_PROTO, "name": "ReaSync update"})
            hello = json.loads(await asyncio.wait_for(reader.readline(), 10) or b"{}")
            if hello.get("type") != "hello" or hello.get("proto") != OLD_PROTO:
                raise ConnectionError("not a ReaSync 0.3 client (newer ones use the launcher)")
            if not hmac.compare_digest(str(hello.get("mac", "")), self.mac(nonce)):
                await self.send(writer, {"type": "error", "error": "wrong password"})
                raise ConnectionError("wrong pairing code")
            name = str(hello.get("name") or addr)[:40]
            welcome = {"type": "welcome", "name": "ReaSync update", "you": "p" + secrets.token_hex(2),
                       "version": rb.VERSION, "build": self.build}
            if hello.get("cnonce"):   # 0.3 only accepts updates from a host that proves it knows the code
                welcome["proof"] = self.mac("host:" + str(hello["cnonce"]))
            await self.send(writer, welcome)
            log(f"{name} connected (ReaSync {hello.get('version', '?')}) - offering ReaSync {rb.VERSION}")
            self.seen[name] = "offered - waiting for them to press 'Update & restart'"
            await self.send(writer, {"type": "update_available", "version": rb.VERSION, "build": self.build,
                                     "from": "your host (moving to the new server)", "files": self.manifest})

            async def pinger():
                while True:
                    await asyncio.sleep(5)
                    await self.send(writer, {"type": "ping", "t": time.monotonic()})
            ping = asyncio.ensure_future(pinger())
            try:
                while True:
                    line = await asyncio.wait_for(reader.readline(), 60)
                    if not line:
                        break
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    t = msg.get("type")
                    if t == "ping":
                        await self.send(writer, {"type": "pong", "t": msg.get("t")})
                    elif t == "update_request":
                        log(f"{name} is updating...")
                        for f in self.manifest:
                            await self.send(writer, {"type": "update_file", "name": f["name"],
                                                     "data": base64.b64encode(self.files[f["name"]]).decode("ascii")})
                        await self.send(writer, {"type": "update_done"})
                        self.seen[name] = f"updated - moving to the server, project \"{self.project_name}\""
                        log(f"{name} has ReaSync {rb.VERSION} now and is moving to the new server")
            finally:
                ping.cancel()
        except (ConnectionError, OSError, asyncio.TimeoutError, ValueError) as e:
            if name == "?":
                log("rejected", addr, "-", e)
        finally:
            try:
                writer.close()
            except OSError:
                pass
            if name != "?":
                log(f"{name} disconnected ({self.seen.get(name, '')})")


def main():
    ap = argparse.ArgumentParser(description="Move ReaSync 0.3 users to the new server")
    ap.add_argument("--server-code", required=True, help="SRV-... (sudo reasync code on the server)")
    ap.add_argument("--project", required=True, help="the project everyone goes into (a project code)")
    ap.add_argument("--dir", default="", help="the old host's ReaSync folder (has pairing.key)")
    ap.add_argument("--port", type=int, default=OLD_PORT, help=f"the old host port (default {OLD_PORT})")
    ap.add_argument("--password", default="", help="if the old session used a password instead of a pairing code")
    a = ap.parse_args()
    if not rb.parse_server_code(a.server_code):
        raise SystemExit("--server-code should look like SRV-XXXXXX-XXXXXX-XXXXXX-XXXXX")
    if not rb.parse_project_code(a.project):
        raise SystemExit("--project should be a project code like ABCD-EFGH-JKLMN")
    a.project = rb.format_project_code(a.project)
    password = a.password
    if not password:
        key = Path(a.dir) / "pairing.key" if a.dir else rb.default_dir() / "pairing.key"
        try:
            sec = bytes.fromhex(key.read_text().strip())
        except (OSError, ValueError):
            raise SystemExit(f"couldn't read {key} - pass --dir <your REAPER folder>\\ReaSync (or --password)")
        password = rb.b32(sec)
    host, port, _ = rb.parse_server_code(a.server_code)
    log(f"checking the new server ({host}:{port})...")
    try:
        pname = check_codes(a.server_code, a.project)
        log(f"ok: project \"{pname}\"")
    except (OSError, SystemExit) as e:
        # Normal from inside your own network if the router doesn't loop back to its public IP.
        # Friends outside can still reach it (with TCP 9340 forwarded), so push the update anyway.
        pname = "ReaSync project"
        log(f"couldn't check the server from here ({e or type(e).__name__}) - pushing the update anyway.")
        log(f"   (friends need to reach {host}:{port} from outside: forward TCP {port} to the server)")
    files, manifest, build = build_payload(a.server_code, a.project, pname)
    mover = Mover(password, files, manifest, build, pname)

    async def run():
        srv = await asyncio.start_server(mover.on_client, "0.0.0.0", a.port, limit=64 * 1024 * 1024)
        log(f"waiting for ReaSync 0.3 users on port {a.port} (they use their old pairing code). Ctrl+C when done.")
        async with srv:
            await srv.serve_forever()
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    finally:
        log("stopped. Summary:")
        for n, s in mover.seen.items():
            log(f"  {n}: {s}")


if __name__ == "__main__":
    main()
