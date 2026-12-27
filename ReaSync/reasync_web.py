"""
ReaSync server dashboard: a small web page (default port 8080) with server stats,
who is working on what, and every project's title, code and size. You can create
and rename projects there too.

It shows every project code, so it needs a password (data/web.password; print it
with `reasync web-password`). Keep it on your home network - don't port-forward it.

Standard library only (asyncio), started by reasync_server.py.
"""
import asyncio
import hmac
import json
import os
import secrets
import shutil
import socket
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import parse_qs

SESSION_HOURS = 12
MAX_BODY = 64 * 1024


def _meminfo():
    try:
        vals = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                vals[k] = int(v.split()[0]) * 1024
        return vals.get("MemTotal"), vals.get("MemAvailable")
    except (OSError, ValueError):
        return None, None


def folder_size(path):
    total, files = 0, 0
    for root, _dirs, names in os.walk(path):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(root, n))
                files += 1
            except OSError:
                pass
    return total, files



def peer_addr(writer):
    """(ip, port), an IPv4 address that came in over IPv6 (::ffff:1.2.3.4) as plain IPv4."""
    addr = writer.get_extra_info("peername")
    if not addr:
        return None
    ip = str(addr[0])
    if ip.lower().startswith("::ffff:") and "." in ip:
        ip = ip[7:]
    return (ip,) + tuple(addr[1:2])

class WebUI:
    def __init__(self, server, port, bind="0.0.0.0"):
        self.srv = server
        self.port, self.bind = port, bind
        pw_file = server.data / "web.password"
        if not pw_file.exists():
            pw_file.write_text(secrets.token_urlsafe(9))
            os.chmod(pw_file, 0o600)
        self.password = pw_file.read_text().strip()
        self.sessions = {}          # token -> expiry
        carry = server.data / "web.sessions"   # logins kept across a restart for an update (a minute at most)
        try:
            if time.time() - carry.stat().st_mtime < 60:
                self.sessions = {k: float(v) for k, v in json.loads(carry.read_text()).items() if float(v) > time.time()}
        except (OSError, ValueError, AttributeError):
            pass
        carry.unlink(missing_ok=True)
        self.fail_at = {}           # ip -> last failed login
        self.sizes = {}             # project id -> (bytes, files, media files)
        self.sizes_at = 0.0

    # ----- data -----
    async def refresh_sizes(self, force=False):
        if not force and time.time() - self.sizes_at < 30:
            return
        self.sizes_at = time.time()
        loop = asyncio.get_running_loop()
        for p in list(self.srv.projects.values()):
            total, files = await loop.run_in_executor(None, folder_size, p.folder)
            media = sum(1 for f in p.media.iterdir() if f.is_file()) if p.media.exists() else 0
            self.sizes[p.id] = (total, files, media)

    @staticmethod
    def conn_stats(p, peer, now):
        """Everything the dashboard shows about one person's connection."""
        rtts = list(getattr(peer, "rtts", ()))
        lat = None
        if rtts:
            srt = sorted(rtts)
            jit = (sum(abs(a - b) for a, b in zip(rtts, rtts[1:])) / (len(rtts) - 1)) if len(rtts) > 1 else 0.0
            lat = {"now": rtts[-1], "avg": round(sum(rtts) / len(rtts), 1), "min": srt[0], "max": srt[-1],
                   "p95": srt[min(len(srt) - 1, int(len(srt) * 0.95))], "jitter": round(jit, 1),
                   "history": rtts[-30:]}
        rates = list(getattr(peer, "rates", ()))
        rx_rate = tx_rate = 0.0
        if len(rates) >= 2 and rates[-1][0] > rates[0][0]:
            dt = rates[-1][0] - rates[0][0]
            rx_rate, tx_rate = (rates[-1][1] - rates[0][1]) / dt, (rates[-1][2] - rates[0][2]) / dt
        sent, pongs = getattr(peer, "pings_sent", 0), getattr(peer, "pongs", 0)
        lost = max(0, sent - pongs - 1)   # (one may be on its way)

        def xfer(x):
            if not x:
                return None
            el = max(0.001, time.monotonic() - x.get("t0", time.monotonic()))
            return {"name": x.get("name"), "size": x.get("size") or 0, "done": x.get("done") or 0,
                    "rate": (x.get("done") or 0) / el, "waiting": bool(x.get("waiting"))}
        inc = next(iter(peer.incoming.values()), None) if getattr(peer, "incoming", None) else None
        pres = getattr(peer, "presence", None) or {}
        return {
            "name": peer.name, "project": p.name, "project_id": p.id, "color": pres.get("color") or "",
            "addr": getattr(peer, "addr", "?"), "net": getattr(peer, "net", "?"),
            "version": getattr(peer, "version", "?"), "since": getattr(peer, "joined", now),
            "joins": getattr(peer, "joins", 1), "last_heard": round(time.monotonic() - peer.last_rx, 1),
            "latency": lat, "pings": sent, "lost": lost, "loss_pct": round(100.0 * lost / sent, 1) if sent else 0.0,
            "rx_bytes": getattr(peer, "rx_bytes", 0), "tx_bytes": getattr(peer, "tx_bytes", 0),
            "rx_rate": round(rx_rate), "tx_rate": round(tx_rate),
            "rx_msgs": getattr(peer, "rx_msgs", 0), "tx_msgs": getattr(peer, "tx_msgs", 0),
            "ops_in": getattr(peer, "ops_in", 0), "ops_out": getattr(peer, "ops_out", 0),
            "files_in": getattr(peer, "files_in", 0), "files_out": getattr(peer, "files_out", 0),
            "queue_edits": peer.queue.qsize(), "queue_files": peer.file_queue.qsize(),
            "sending": xfer(peer.out_xfer), "receiving": xfer(inc and {"name": inc["final"].name, "size": inc["size"],
                                                                        "done": inc["done"], "t0": inc["t0"]}),
        }

    def stats(self):
        srv = self.srv
        mem_total, mem_avail = _meminfo()
        try:
            du = shutil.disk_usage(srv.data)
            disk = {"total": du.total, "free": du.free}
        except OSError:
            disk = None
        try:
            load = os.getloadavg()
        except (OSError, AttributeError):   # (Windows has no load average)
            load = None
        now = time.time()
        projects, online, conns = [], 0, []
        for p in sorted(srv.projects.values(), key=lambda x: -(x.last_change or x.meta.get("created", 0))):
            people = []
            for peer in p.peers.values():
                try:
                    conns.append(self.conn_stats(p, peer, now))
                except (AttributeError, KeyError, TypeError, ValueError):
                    pass
                pres = getattr(peer, "presence", None) or {}
                if pres.get("rec"):
                    doing = "recording"
                elif pres.get("play"):
                    doing = "playing"
                else:
                    doing = "editing" if pres.get("act") else "here"
                people.append({"name": peer.name, "since": getattr(peer, "joined", now), "doing": doing,
                               "last": pres.get("act") or "", "color": pres.get("color") or "",
                               "latency": round(peer.latency_ms) if peer.latency_ms is not None else None,
                               "sending": (peer.out_xfer or {}).get("name") or None})
            online += len(people)
            size = self.sizes.get(p.id, (None, None, None))
            projects.append({
                "id": p.id, "name": p.name, "code": srv.code_for(p),
                "created": p.meta.get("created"), "created_by": p.meta.get("created_by") or "",
                "tracks": len(p.state.get("tracks", {})), "items": len(p.state.get("items", {})),
                "markers": len(p.state.get("markers", {})),
                "size": size[0], "files": size[1], "media": size[2],
                "last_change": p.last_change, "last_by": p.last_by,
                "people": people, "chat": len(p.chat), "on_discord": p.meta.get("discord", True),
                "upload": (lambda m: {"size": m["size"], "files": m.get("files"), "rpp": m["rpp"]} if m else None)(p.pending_import()),
            })
        return {
            "t": now, "version": srv.client_version, "server_version": __import__("reasync_server").VERSION,
            "started": srv.started, "host": socket.gethostname(),
            "address": f"{srv.advertised_ip()}:{srv.ext_port()}", "upnp": srv.upnp_state,
            "server_code": srv.server_code(),
            "load": load, "cpus": os.cpu_count(), "mem_total": mem_total, "mem_avail": mem_avail,
            "disk": disk, "online": online, "counters": dict(srv.counters),
            "data_size": sum(v[0] or 0 for v in self.sizes.values()),
            "projects": projects,
            "connections": sorted(conns, key=lambda c: (c["project"].lower(), c["name"].lower())),
            "discord": srv.discord.status() if srv.discord else {"configured": False, "state": "unavailable"},
        }

    # ----- http -----
    def authed(self, headers):
        for part in headers.get("cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "reasync" and self.sessions.get(v, 0) > time.time():
                return True
        return False

    async def handle(self, reader, writer):
        try:
            line = await asyncio.wait_for(reader.readline(), 10)
            method, path, _ = line.decode("latin-1").split(" ", 2)
            headers = {}
            while True:
                h = await asyncio.wait_for(reader.readline(), 10)
                if h in (b"\r\n", b"\n", b""):
                    break
                if len(headers) >= 100:
                    return await self.send(writer, 400, "text/plain", b"too many headers")
                k, _, v = h.decode("latin-1").partition(":")
                headers[k.strip().lower()] = v.strip()
            n = int(headers.get("content-length") or 0)
            if method == "POST" and path.split("?", 1)[0] == "/api/import":
                await self.upload(reader, writer, path, headers, n)
                return await self.linger(reader)
            if method == "POST" and path.split("?", 1)[0] == "/api/update":
                await self.upload_update(reader, writer, headers, n)
                return await self.linger(reader)
            if method == "GET" and path.split("?", 1)[0] == "/api/download":
                return await self.download(writer, path, headers)
            if n > MAX_BODY:
                return await self.send(writer, 413, "text/plain", b"too big")
            body = await asyncio.wait_for(reader.readexactly(n), 10) if n else b""
            await self.route(writer, method, path.split("?", 1)[0], headers, body)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError, ConnectionError, OSError):
            pass
        finally:
            try:
                writer.close()
            except OSError:
                pass

    async def linger(self, reader):
        """After refusing an upload, take what's still coming for a moment: closing with data unread resets
        the connection, and the browser shows a network error instead of the reason."""
        left = 64 << 20
        try:
            while left > 0:
                d = await asyncio.wait_for(reader.read(1 << 20), 0.5)
                if not d:
                    break
                left -= len(d)
        except asyncio.TimeoutError:
            pass

    async def send(self, writer, code, ctype, body, extra=()):
        reason = {200: "OK", 303: "See Other", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
                  404: "Not Found", 409: "Conflict", 413: "Too Large"}.get(code, "OK")
        head = [f"HTTP/1.1 {code} {reason}", f"Content-Type: {ctype}", f"Content-Length: {len(body)}",
                "Connection: close", "Cache-Control: no-store", "X-Frame-Options: DENY",
                "X-Content-Type-Options: nosniff", "Referrer-Policy: no-referrer",
                "Content-Security-Policy: default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                "connect-src 'self'; img-src data:; form-action 'self'; frame-ancestors 'none'", *extra]
        writer.write(("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body)
        await writer.drain()

    async def download(self, writer, path, headers):
        """The project's whole folder on the server as a zip (state, history, restore points, chat, audio),
        streamed as it's made - nothing is copied on the server first. Proxies are left out (rebuilt any time)."""
        if not self.authed(headers):
            return await self.send(writer, 401, "text/plain", b"log in first")
        try:
            pid = int((parse_qs(path.partition("?")[2]).get("id") or ["x"])[0])
        except ValueError:
            pid = None
        p = self.srv.projects.get(pid)
        if p is None:
            return await self.send(writer, 404, "text/plain", b"no such project")
        # 'download a backup, then delete': a ticket from POST /api/delete (so no link elsewhere can delete)
        ticket = (parse_qs(path.partition("?")[2]).get("ticket") or [""])[0]
        then_delete = None
        if ticket:
            t = getattr(self, "tickets", {}).pop(ticket, None)
            if not t or t[0] != p.id or t[2] < time.time():
                return await self.send(writer, 403, "text/plain", b"that delete has expired - try again")
            then_delete = t[1]
        try:
            p.save(force=True)
        except OSError:
            pass
        root = Path(p.folder)
        files = []
        for f in sorted(root.rglob("*")):
            rel = f.relative_to(root)
            if f.is_file() and rel.parts[0] not in ("proxies", "peaks") and not f.name.endswith((".part", ".tmp")):
                files.append((f, rel.as_posix()))
        safe = "".join(c if c.isalnum() or c in " -_." else "_" for c in p.name).strip() or f"project-{p.id}"
        head = ["HTTP/1.1 200 OK", "Content-Type: application/zip",
                f'Content-Disposition: attachment; filename="{safe}.zip"', "Connection: close", "Cache-Control: no-store",
                "X-Content-Type-Options: nosniff", "Referrer-Policy: no-referrer"]
        writer.write(("\r\n".join(head) + "\r\n\r\n").encode("latin-1"))
        await writer.drain()
        loop = asyncio.get_running_loop()
        self.srv.log_web(f"dashboard: downloading project #{p.id} '{p.name}' as a zip ({len(files)} files)")

        class Out:   # a write-only stream into the socket (zipfile copes with no seek); waits while it's full
            def write(self, b):
                b = bytes(b)

                async def put():
                    writer.write(b)
                    await writer.drain()
                asyncio.run_coroutine_threadsafe(put(), loop).result(300)
                return len(b)

            def flush(self):
                pass

        def make():
            with zipfile.ZipFile(Out(), "w", allowZip64=True) as z:
                for f, rel in files:
                    audio = f.suffix.lower() in (".wav", ".aif", ".aiff", ".flac", ".mp3", ".ogg", ".opus", ".m4a", ".w64")
                    z.write(f, f"{safe}/{rel}", compress_type=zipfile.ZIP_STORED if audio else zipfile.ZIP_DEFLATED)
        t0 = time.time()
        try:
            await loop.run_in_executor(None, make)
            await writer.drain()
            self.srv.log_web(f"dashboard: project #{p.id} downloaded in {time.time() - t0:.0f}s")
        except Exception as e:   # (the browser cancelled, or a file vanished)
            self.srv.log_web(f"dashboard: download of project #{p.id} stopped: {e!r}"
                             + (" - so it wasn't deleted" if then_delete is not None else ""))
            return
        if then_delete is not None and self.srv.projects.get(p.id) is p:
            try:
                self.srv.delete_project(p, "the web dashboard (after a backup)", then_delete)
                self.sizes.pop(p.id, None)
            except (ValueError, OSError) as e:
                self.srv.log_web(f"dashboard: project #{p.id} wasn't deleted after its backup: {e}")

    async def json_reply(self, writer, obj, code=200):
        await self.send(writer, code, "application/json", json.dumps(obj).encode())

    async def route(self, writer, method, path, headers, body):
        ip = (peer_addr(writer) or ("?",))[0]
        if method == "GET" and path == "/":
            page = (DASHBOARD if self.authed(headers) else LOGIN.replace("{{ERR}}", "")).replace("LOGO32", LOGO32).replace("LOGO64", LOGO64)
            return await self.send(writer, 200, "text/html; charset=utf-8", page.encode())
        if method == "POST" and path == "/login":
            if time.time() - self.fail_at.get(ip, 0) < 2:
                await asyncio.sleep(2)
            pw = (parse_qs(body.decode("utf-8", "replace")).get("password") or [""])[0]
            if hmac.compare_digest(pw.strip().encode(), self.password.encode()):
                tok = secrets.token_urlsafe(24)
                now = time.time()
                self.sessions = {k: v for k, v in self.sessions.items() if v > now}
                self.sessions[tok] = now + SESSION_HOURS * 3600
                return await self.send(writer, 303, "text/plain", b"", (
                    "Location: /", f"Set-Cookie: reasync={tok}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_HOURS * 3600}"))
            self.fail_at[ip] = time.time()
            self.srv.log_web(f"failed dashboard login from {ip}")
            page = LOGIN.replace("{{ERR}}", '<p class="err">Wrong password.</p>').replace("LOGO32", LOGO32).replace("LOGO64", LOGO64)
            return await self.send(writer, 401, "text/html; charset=utf-8", page.encode())
        if method == "POST" and path == "/logout":
            for part in headers.get("cookie", "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == "reasync":
                    self.sessions.pop(v, None)
            return await self.send(writer, 303, "text/plain", b"", ("Location: /", "Set-Cookie: reasync=; Path=/; Max-Age=0"))
        if not path.startswith("/api/"):
            return await self.send(writer, 404, "text/plain", b"not found")
        if not self.authed(headers):
            return await self.json_reply(writer, {"error": "log in first"}, 401)
        if method == "GET" and path == "/api/stats":
            await self.refresh_sizes()
            return await self.json_reply(writer, self.stats())
        if method == "GET" and path == "/api/latest":
            return await self.json_reply(writer, await self.latest())
        if method == "POST":
            # a custom header can't be sent by another site without CORS: blocks cross-site requests
            if headers.get("x-reasync") != "1":
                return await self.json_reply(writer, {"error": "missing header"}, 403)
            try:
                req = json.loads(body or b"{}")
            except ValueError:
                return await self.json_reply(writer, {"error": "bad request"}, 400)
            if path == "/api/upgrade" and isinstance(req, dict):
                return await self.upgrade(writer, req)
            if path == "/api/new":
                title = str(req.get("title") or "").strip()[:80]
                if not title:
                    return await self.json_reply(writer, {"error": "give the project a title"}, 400)
                problem = self.srv.title_problem(title)
                if problem:
                    return await self.json_reply(writer, {"error": "That's a project code, not a title. "
                                                          "Give the new project a name." if "code" in problem.split(" - ")[0]
                                                          else problem[0].upper() + problem[1:] + "."}, 400)
                p = self.srv.new_project(title, "web dashboard")
                await self.refresh_sizes(force=True)
                return await self.json_reply(writer, {"id": p.id, "name": p.name, "code": self.srv.code_for(p)})
            if path == "/api/rename":
                p = self.srv.projects.get(int(req.get("id") or 0))
                title = str(req.get("title") or "").strip()[:80]
                if not p or not title:
                    return await self.json_reply(writer, {"error": "no such project / empty title"}, 400)
                self.srv.rename_project(p, title)
                return await self.json_reply(writer, {"ok": True})
            if path == "/api/discord":
                if not self.srv.discord:
                    return await self.json_reply(writer, {"error": "Discord support isn't installed on this server"}, 400)
                token = req.get("token")
                token = str(token).strip() if token else None    # (blank: keep the saved one)
                channel = str(req.get("channel") or "").strip()
                if not channel.isdigit():
                    return await self.json_reply(writer, {"error": "the channel ID is a long number "
                                                          "(right-click the channel > Copy Channel ID)"}, 400)
                if not token and not self.srv.discord.cfg.get("token"):
                    return await self.json_reply(writer, {"error": "paste the bot token"}, 400)
                await self.srv.discord.configure(token, channel)
                self.srv.log_web("Discord settings changed on the dashboard")
                return await self.json_reply(writer, {"ok": True})
            if path == "/api/discord_off":
                if self.srv.discord:
                    self.srv.discord.cfg.pop("token", None)
                    self.srv.discord.save()
                    await self.srv.discord.restart()
                return await self.json_reply(writer, {"ok": True})
            if path == "/api/discord_list":
                p = self.srv.projects.get(int(req.get("id") or 0))
                if not p:
                    return await self.json_reply(writer, {"error": "no such project"}, 400)
                p.meta["discord"] = bool(req.get("show"))
                from reasync_server import atomic_write
                atomic_write(p.folder / "project.json", json.dumps(p.meta, indent=1))
                return await self.json_reply(writer, {"ok": True})
            if path == "/api/delete":
                p = self.srv.projects.get(int(req.get("id") or 0))
                if not p:
                    return await self.json_reply(writer, {"error": "no such project"}, 400)
                if req.get("backup"):   # (a ticket for 'download a backup, then delete')
                    try:
                        self.srv.delete_check(p, req.get("confirm"))
                    except ValueError as e:
                        return await self.json_reply(writer, {"error": str(e)}, 400)
                    self.tickets = {k: v for k, v in getattr(self, "tickets", {}).items() if v[2] > time.time()}
                    t = secrets.token_urlsafe(24)
                    self.tickets[t] = (p.id, req.get("confirm"), time.time() + 300)
                    return await self.json_reply(writer, {"ticket": t})
                try:
                    self.srv.delete_project(p, "the web dashboard", req.get("confirm"))
                except (ValueError, OSError) as e:
                    return await self.json_reply(writer, {"error": str(e)}, 400)
                self.sizes.pop(p.id, None)
                return await self.json_reply(writer, {"ok": True})
        return await self.json_reply(writer, {"error": "not found"}, 404)

    async def upload(self, reader, writer, path, headers, n):
        """A consolidated project as a .zip, streamed to disk: only for a new, empty project."""
        from urllib.parse import urlparse
        q = parse_qs(urlparse(path).query)
        if not self.authed(headers):
            return await self.json_reply(writer, {"error": "log in first"}, 401)
        if headers.get("x-reasync") != "1":
            return await self.json_reply(writer, {"error": "missing header"}, 403)
        try:
            p = self.srv.projects.get(int((q.get("id") or ["0"])[0]))
        except ValueError:
            p = None
        import reasync_server as rs
        if not p:
            return await self.json_reply(writer, {"error": "no such project"}, 400)
        if not p.is_empty() or p.pending_import():
            return await self.json_reply(writer, {"error": "uploads are only for new, empty projects"}, 400)
        if n <= 0 or n > rs.MAX_IMPORT:
            return await self.json_reply(writer, {"error": "the file is empty or too big"}, 413)
        part = p.folder / "import.zip.part"
        got = 0
        try:
            with open(part, "wb") as f:
                while got < n:
                    chunk = await asyncio.wait_for(reader.read(min(1 << 20, n - got)), 60)
                    if not chunk:
                        raise ConnectionError("upload cut off")
                    f.write(chunk)
                    got += len(chunk)
            meta = await asyncio.get_running_loop().run_in_executor(None, self.srv.store_import, p, part, "web dashboard")
        except ValueError as e:
            part.unlink(missing_ok=True)
            return await self.json_reply(writer, {"error": str(e)}, 400)
        except (ConnectionError, OSError, asyncio.TimeoutError) as e:
            part.unlink(missing_ok=True)
            self.srv.log_web(f"upload for '{p.name}' failed: {e}")
            return
        await self.refresh_sizes(force=True)
        return await self.json_reply(writer, {"ok": True, "files": meta["files"], "rpp": meta["rpp"]})

    async def upload_update(self, reader, writer, headers, n):
        """A ReaSync release .zip dropped on the dashboard: checked, installed, offered to everyone."""
        import reasync_server as rs
        if not self.authed(headers):
            return await self.json_reply(writer, {"error": "log in first"}, 401)
        if headers.get("x-reasync") != "1":
            return await self.json_reply(writer, {"error": "missing header"}, 403)
        if n <= 0 or n > rs.MAX_UPDATE_ZIP:
            return await self.json_reply(writer, {"error": "the file is empty or too big for a ReaSync release"}, 413)
        if getattr(self, "updating", False):
            return await self.json_reply(writer, {"error": "an update is already being installed"}, 409)
        self.updating = True
        part = self.srv.data / "update.zip.part"
        ip = (peer_addr(writer) or ("?",))[0]
        try:
            got = 0
            with open(part, "wb") as f:
                while got < n:
                    chunk = await asyncio.wait_for(reader.read(min(1 << 20, n - got)), 60)
                    if not chunk:
                        raise ConnectionError("upload cut off")
                    f.write(chunk)
                    got += len(chunk)
            res = await asyncio.get_running_loop().run_in_executor(
                None, self.srv.install_update_zip, part, f"the dashboard ({ip})")
        except ValueError as e:
            self.srv.log_web(f"update from the dashboard ({ip}) refused: {e}")
            return await self.json_reply(writer, {"error": str(e)}, 400)
        except (ConnectionError, OSError, asyncio.TimeoutError) as e:
            self.srv.log_web(f"update upload from {ip} failed: {e}")
            return
        finally:
            self.updating = False
            part.unlink(missing_ok=True)
        await self.update_done(writer, res)

    async def latest(self, force=False):
        """{current, latest} with the newest release on GitHub (asked at most every 10 minutes)."""
        import reasync_server as rs
        now = time.time()
        got = getattr(self, "_latest", None)
        if force or not got or now - got[0] > 600:
            try:
                v = await asyncio.get_running_loop().run_in_executor(None, self.srv.latest_release)
                got = (now, {"latest": v})
            except ConnectionError as e:
                got = (now - 540, {"latest": None, "error": str(e)})   # (try again in a minute)
            self._latest = got
        return {"current": rs.VERSION, **got[1]}

    async def upgrade(self, writer, req):
        """The Upgrade button: the newest release, straight from GitHub."""
        if getattr(self, "updating", False):
            return await self.json_reply(writer, {"error": "an update is already being installed"}, 409)
        self.updating = True
        try:
            version = str(req.get("version") or "") or (await self.latest(force=True)).get("latest")
            if not version:
                return await self.json_reply(writer, {"error": "couldn't find the newest version on GitHub"}, 502)
            res = await asyncio.get_running_loop().run_in_executor(
                None, self.srv.upgrade_from_github, version, "the dashboard's Upgrade button")
        except ValueError as e:
            self.srv.log_web(f"upgrade refused: {e}")
            return await self.json_reply(writer, {"error": str(e)}, 400)
        finally:
            self.updating = False
        await self.update_done(writer, res)

    async def update_done(self, writer, res):
        res["offered"] = await self.srv.offer_update_to_all()
        await self.json_reply(writer, res)
        if res["server"]:
            carry = self.srv.data / "web.sessions"
            try:
                fd = os.open(carry, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w") as f:
                    json.dump(self.sessions, f)
            except OSError:
                pass
            asyncio.get_running_loop().call_later(1.5, self.srv.restart_self)

    async def start(self):
        server = await asyncio.start_server(self.handle, self.bind, self.port)
        await self.refresh_sizes(force=True)
        self.srv.log_web(f"dashboard on http://{self.bind}:{self.port}/  (password: reasync web-password)")
        return server


LOGO32 = "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAYAAABzenr0AAABsUlEQVR42mNgGIxAXtNcAYgLgHg9EO+nEK+HmqVAjMUCQNwPxP9phEFmC+Cz/DwNLYfh81gdQWOfY4QEtjgnSrO7sd3/Dhev/3uDglEwSAwkR4IjFJAdUEBIQ4iZw/9ToaH/P8XH4MUgNSC1RDigANkB6/EpXuzth2LJ05gosK+nufuAMYgNEkNWA9JDwAHrkR2wH5dCZF/fiAj/n2fritNQkBxIDXJo4HHAfqwOsDSwAWN0n4PYOjqWBIMWpAZdH0kOABkACk4iDSEq2mAeIsoBIIwcn6AgxeXz/LIGMMYVEqD0gcNy/A4AJSrkBAXiI2cx94CY/1bO/v8PHDkJxiA2SIzEUMLtAJDLYZZv8Av4n2jljKIZZGnXhBlwB8DYVHMAKDVXO7pjBP2m7XvhlmFzAIgGqaHYAbgwumXYHEBCSAxBB5ATBaBoBEUnlgKMdAeQkghBCReUgGGJGZSwqeYAQtkQlGWxZWWSHQAqREAuJ7cgQq4XQIUbSQ4AWU6tohjEBjkAzSOEQ4CalRFyJUdSGqBXdTzgDZIBb5INbKN0wJvlg6JjMuBds0HROR0IAABSztceSaJ9ZgAAAABJRU5ErkJggg=="
LOGO64 = "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAADEklEQVR42u1bu2obQRT1J+wfuA6oEBgUFOKgoBiBE4SwZRLCgrGruDFbpAsGQZoQXLhK0rgK6UOaVP6BNG7zAwGTIgKDMbgZ6yxas1pmZue9o/guXJB253XPfc5rZYUeerSf1QcPkxn1ZpTNaNIwZfOxJCGYRmfnM2KR0vl8jIlr5oH0NGLGq4SxTlww3o5c4ioa0bZhfrrEzJe1oX1fmTcDYcnVXmgOOg6P/ac0UQl13lS/237Mxp0e+/Bsk0v4hjKeTSGRAZC57hRMfX0+ZL9fvWSXu6kSoSzqoK4HELIgtn+4vqHFtAwMtOXdF8zV34nEXTDOA8KhRiQ8AHo2jbZa3VxtXTNeJfSBviwB6Dm1fwzo185O7eBR5tPgRa7SkGaZ8A7fVNuxBCFzFv4Ga0/Yn/S1cLD4Bg+v491RFnXq2kXfzsKhCQCQgmyQYMJGUqiLNmQgGLZvD4BM7fHeQjpcLZP1ZQCCHgB7j/rs3dPBwjuRwzvb2nbhpLiAo22RY/QKAJxUgXbhtETM+05nRSBohkh9EwjgmY1NDzkCtNQrADJnBzKx+cEozcnEJ5QjTBAnKFI90PfhyIj5q+ubnExAgMQtNE4fACQpMg0AQDp2OE7f3AGA341Pi+sAQBRQTVW5ttvpsx8/z9jn029CAPANZVA2OgBEnr/sBJHOitTy6P3xAsNVAMr/UTY6AJCe8jIxmIbIAcK2C2l+PPmiDADKFlpj4h+8ZYJlp1c3R98/eJszc/H3X86ILgCog7r4j7aiAACeV3VSU2VYFwCeRjQOgA4RAAQAAUAAhAYADlpxUuQfgJBhECEZobkI01EA4DsRQvKFJIw3S1UI1ZPge4IuUmGk2ZB23cqxwqQsPAAuJkOq+w7V5bsoAHA1HYZ0ZWsTIJhGMACglprLUU4WRMpOz2Bt0g0A5c2LJpbEZPsFXgGAxKsboE0uivLIKwCxLouDCnBqIoG9CcS8MYIoUOOXaGuMNkdpe5wOSNARGTokRcfk6KAkHZWlw9J0XJ4uTNCVGbo0Rdfm6OIkXZ2l574+t+sXRfyAz5fwAAAAAElFTkSuQmCC"

LOGIN = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ReaSync server</title><link rel="icon" href="data:image/png;base64,LOGO32"><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#141418;color:#e8e8ec;font:15px/1.4 system-ui,Segoe UI,sans-serif}
form{background:#1e1e24;padding:32px 36px;border-radius:14px;box-shadow:0 10px 40px #0008;width:300px}
h1{margin:0 0 4px;font-size:22px}h1 span{color:#e0453c}p{color:#9a9aa6;margin:0 0 18px}
input{width:100%;box-sizing:border-box;padding:10px 12px;border-radius:8px;border:1px solid #3a3a44;background:#121216;color:#fff;font-size:15px}
button{margin-top:14px;width:100%;padding:10px;border:0;border-radius:8px;background:#c9352e;color:#fff;font-size:15px;cursor:pointer}
.err{color:#ff7a70;margin:10px 0 0}</style></head><body>
<form method="post" action="/login"><img src="data:image/png;base64,LOGO64" alt="" style="height:64px;display:block;margin:0 auto 10px"><h1><span>&#9679;</span> ReaSync server</h1><p>Dashboard password<br><small>(on the server: sudo reasync web-password)</small></p>
<input type="password" name="password" autofocus required><button>Log in</button>{{ERR}}</form></body></html>"""

DASHBOARD = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ReaSync server</title><link rel="icon" href="data:image/png;base64,LOGO32"><style>
:root{--bg:#141418;--card:#1e1e24;--line:#2e2e36;--mute:#9a9aa6;--red:#e0453c}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:#e8e8ec;font:14px/1.45 system-ui,Segoe UI,sans-serif}
header{display:flex;align-items:center;gap:14px;padding:16px 28px;border-bottom:1px solid var(--line)}
header h1{font-size:19px;margin:0}header h1 span{color:var(--red)}header .sp{flex:1}
header small{color:var(--mute)}
main{padding:22px 28px;max-width:1300px;margin:auto}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:22px}
.card{background:var(--card);border-radius:12px;padding:14px 16px}
.card b{display:block;font-size:22px;font-weight:600;margin-top:2px}.card small{color:var(--mute)}
.bar{height:5px;background:#33333c;border-radius:3px;margin-top:8px;overflow:hidden}.bar i{display:block;height:100%;background:#5a9be6}
.row{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:12px}
h2{font-size:16px;margin:26px 0 10px}
input{padding:9px 11px;border-radius:8px;border:1px solid #3a3a44;background:#121216;color:#fff;font-size:14px}
button{padding:9px 14px;border:0;border-radius:8px;background:#34343e;color:#fff;cursor:pointer;font-size:13px}
button.go{background:#c9352e}a.open{display:inline-block;margin:0 6px 0 4px;padding:1px 10px;border-radius:6px;background:#c9352e;color:#fff;font-size:12.5px;font-weight:600;text-decoration:none}a.open:hover{filter:brightness(1.15)}button:hover{filter:brightness(1.15)}
table{width:100%;border-collapse:collapse;background:var(--card);border-radius:12px;overflow:hidden}
th,td{text-align:left;padding:10px 12px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mute);font-weight:500;font-size:12px;text-transform:uppercase;letter-spacing:.04em}
tr:last-child td{border-bottom:0}
.code{font-family:ui-monospace,Consolas,monospace;background:#121216;padding:3px 7px;border-radius:6px}
.live{color:#fff;background:var(--red);border-radius:10px;padding:1px 8px;font-size:11px;font-weight:600;animation:p 1.6s infinite}
@keyframes p{50%{opacity:.6}}
.who{display:inline-flex;align-items:center;gap:5px;margin:0 10px 3px 0;white-space:nowrap}
.dot{width:10px;height:10px;border-radius:3px;display:inline-block;background:#888}
.mute{color:var(--mute)}.small{font-size:12px}.rec{color:#ff6a60;font-weight:600}
.srvcode{display:flex;gap:10px;align-items:center;background:var(--card);border-radius:12px;padding:12px 16px;margin-bottom:22px;flex-wrap:wrap}
#msg{min-height:20px;color:#8fd18f}.name{font-weight:600;font-size:15px}
.link{background:none;padding:0 4px;color:var(--mute);font-size:12px}
a.link{text-decoration:none}
.dcard{background:var(--card);border-radius:12px;padding:14px 16px;max-width:900px;margin-bottom:8px}
.tablewrap{overflow-x:auto;margin-bottom:8px}.good{color:#6fd36f}.ok{color:#e8c34a}.bad{color:#ff6a60}
.spark{display:block}.num{font-variant-numeric:tabular-nums;white-space:nowrap}
.drop{border:2px dashed #3a3a44;border-radius:12px;padding:18px;text-align:center;cursor:pointer;margin-bottom:8px;max-width:720px}
.drop.over{border-color:var(--red);background:#2a1a1a}
</style></head><body>
<header><img src="data:image/png;base64,LOGO64" alt="" style="height:34px"><h1><span>&#9679;</span> ReaSync server</h1><small id="host"></small><div class="sp"></div>
<small id="upd"></small><form method="post" action="/logout"><button>Log out</button></form></header>
<main>
<div class="cards" id="cards"></div>
<div class="srvcode"><span class="mute">Server code</span><span class="code" id="scode"></span>
<button onclick="copy(document.getElementById('scode').textContent,'Server code copied')">Copy</button>
<span class="mute small">Everyone using this server pastes it into their launcher once. Anyone who has it can create projects.</span></div>
<h2>New project</h2>
<div class="row"><input id="title" maxlength="80" placeholder="Project title, e.g. Summer EP - vocals" style="width:340px">
<label class="mute small">Start from a consolidated project (optional, .zip): <input type="file" id="zip" accept=".zip"></label>
<button class="go" onclick="newProject()">Create</button><span id="msg"></span></div>
<div class="mute small" style="margin:-4px 0 8px">In REAPER: <i>File &rarr; Save project as&hellip;</i> with <i>Copy all media into project directory</i>, then zip that folder.
The first person to open the project unpacks it; everyone else gets it from the server.</div>
<div class="bar" id="upbar" style="display:none;max-width:520px"><i id="upfill" style="width:0"></i></div>
<h2>Update ReaSync</h2>
<div class="row"><span id="updinfo">Checking GitHub for a newer version...</span>
<button class="go" id="upgrade" style="display:none" onclick="upgrade()"></button></div>
<div class="mute small" style="margin:-4px 0 8px">It comes from the official GitHub release. The server updates itself, and everyone is offered the new version (each person clicks Update).</div>
<h2>Discord <span class="small" id="dstate"></span></h2>
<div class="dcard">
<div class="small mute" id="dhelp">Each project gets its own post in a forum channel, with a picture of it and an <b>Open project</b> button.
The button opens the project in ReaSync, so <b>anyone who can see the channel can join</b> the projects listed there (hide one from Discord to keep it out).
People link their Discord with <code>/link</code> and the launcher's <b>Link Discord...</b>.</div>
<details id="dsetup" style="margin:8px 0"><summary class="small">How to set it up (once, about 2 minutes)</summary><ol class="small">
<li>Go to <b>discord.com/developers/applications</b> &rarr; <b>New Application</b>, call it <i>ReaSync</i>.</li>
<li><b>Bot</b> page &rarr; <b>Reset Token</b> &rarr; copy the token and paste it below.</li>
<li>In Discord, make a channel for it - a <b>Forum</b> channel works best (each project is a post). Turn on <i>User Settings &rarr; Advanced &rarr; Developer Mode</i>, right-click the channel &rarr; <b>Copy Channel ID</b>, paste it below.</li>
<li>Press <b>Save</b>, then use the <b>Add the bot to your server</b> link that appears.</li></ol></details>
<div class="row"><input id="dtoken" type="password" placeholder="Bot token" style="width:360px" autocomplete="off">
<input id="dchan" placeholder="Channel ID" style="width:200px"><button class="go" onclick="saveDiscord()">Save</button>
<button onclick="discordOff()">Turn off</button></div>
<div class="small" id="dinfo"></div></div>
<h2>Connections <span class="mute small" id="ccount"></span></h2>
<div class="tablewrap"><table><thead><tr><th>Person</th><th>Connection</th><th>Latency (round trip)</th><th>Last 60 s</th>
<th>Traffic</th><th>Edits / files</th><th>Transfer now</th></tr></thead><tbody id="conns"></tbody></table></div>
<h2>Projects <span class="mute small" id="pcount"></span></h2>
<div class="row"><input id="filter" placeholder="Filter by title or person" oninput="draw()" style="width:260px"></div>
<table><thead><tr><th>Project</th><th>Code</th><th>People here now</th><th>Contents</th><th>Size</th><th>Last change</th></tr></thead>
<tbody id="rows"></tbody></table>
</main>
<script>
let S=null;
const $=id=>document.getElementById(id);
function el(tag,attrs,...kids){const e=document.createElement(tag);for(const k in (attrs||{})){if(k==='class')e.className=attrs[k];else if(k==='style')e.style.cssText=attrs[k];else if(k.startsWith('on'))e[k]=attrs[k];else e.setAttribute(k,attrs[k]);}
 for(const c of kids.flat(3)){if(c==null)continue;e.append(c.nodeType?c:document.createTextNode(String(c)));}return e;}
function bytes(n){if(n==null)return '…';const u=['B','KB','MB','GB','TB'];let i=0;while(n>=1024&&i<4){n/=1024;i++;}return (i?n.toFixed(1):n)+' '+u[i];}
function ago(t){if(!t)return '–';const s=Math.max(0,Date.now()/1000-t);if(s<60)return Math.floor(s)+'s ago';if(s<3600)return Math.floor(s/60)+'m ago';if(s<86400)return Math.floor(s/3600)+'h ago';return new Date(t*1000).toLocaleDateString();}
function dur(s){s=Math.floor(s);const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return (d?d+'d ':'')+(h?h+'h ':'')+m+'m';}
function copy(text,note){
 const done=()=>flash(note||'Copied');
 if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(text).then(done);return;}
 const t=el('textarea',{style:'position:fixed;opacity:0'});t.value=text;document.body.append(t);t.select();try{document.execCommand('copy');done();}catch(e){prompt('Copy this:',text);}t.remove();}
function flash(m){$('msg').textContent=m;clearTimeout(flash.t);flash.t=setTimeout(()=>$('msg').textContent='',3000);}
async function api(path,body){const r=await fetch(path,body?{method:'POST',headers:{'Content-Type':'application/json','X-ReaSync':'1'},body:JSON.stringify(body)}:{});
 if(r.status===401){location.reload();throw new Error('logged out');}return r.json();}
async function newProject(){const title=$('title').value.trim();if(!title){flash('Give the project a title first');$('title').focus();return;}
 const file=$('zip').files[0];
 if(file&&!/\.zip$/i.test(file.name)){flash('The project has to be a .zip of the consolidated folder');return;}
 const r=await api('/api/new',{title});if(r.error){flash(r.error);return;}$('title').value='';
 if(file){const ok=await upload(r.id,file);if(!ok)return;$('zip').value='';}
 copy('Join my ReaSync project "'+r.name+'" - project code: '+r.code,'Created "'+r.name+'"'+(file?' from '+file.name:'')+' - invite copied');load();}
function upload(id,file){return new Promise(res=>{const x=new XMLHttpRequest();x.open('POST','/api/import?id='+id);
 x.setRequestHeader('X-ReaSync','1');x.setRequestHeader('Content-Type','application/zip');
 $('upbar').style.display='block';
 x.upload.onprogress=e=>{if(e.lengthComputable){$('upfill').style.width=(100*e.loaded/e.total)+'%';flash('Uploading '+file.name+' '+Math.floor(100*e.loaded/e.total)+'%');}};
 x.onload=()=>{$('upbar').style.display='none';let j={};try{j=JSON.parse(x.responseText)}catch(e){}
  if(x.status!==200){flash('Upload failed: '+(j.error||x.status));res(false);}else{flash('Uploaded ('+j.files+' files)');res(true);}};
 x.onerror=()=>{$('upbar').style.display='none';flash('Upload failed');res(false);};x.send(file);});}
async function saveDiscord(){const t=$('dtoken').value.trim(),c=$('dchan').value.trim();
 const r=await api('/api/discord',{token:t||null,channel:c});if(r.error){alert(r.error);return;}$('dtoken').value='';flash('Discord settings saved');load();}
async function discordOff(){if(!confirm('Disconnect the Discord bot?'))return;await api('/api/discord_off',{});load();}
async function listOnDiscord(p,show){await api('/api/discord_list',{id:p.id,show});load();}
function drawDiscord(){const d=S.discord||{};const col={online:'good',connecting:'ok',reconnecting:'ok',error:'bad'}[d.state]||'mute';
 $('dstate').className='small '+col;$('dstate').textContent=d.configured?('\u25cf '+d.state+(d.bot?' as '+d.bot:'')):(d.state==='unavailable'?'(not installed)':'(off)');
 if(document.activeElement!==$('dchan')&&!$('dchan').value&&d.channel)$('dchan').value=d.channel;
 if(d.configured)$('dtoken').placeholder='Bot token (saved - paste a new one to change it)';
 $('dsetup').open=!d.configured&&!$('dsetup').dataset.seen;$('dsetup').dataset.seen=1;
 $('dinfo').replaceChildren(...[d.error?el('div',{class:'bad'},d.error):null,
  d.state==='online'?el('div',{class:d.forum?'mute':'ok'},d.forum?'Forum channel: each project is a post.'
   :'That\'s a normal text channel, so projects are threads in it. For a post per project, make a Forum channel and paste its ID instead.'):null,
  d.picture_note?el('div',{class:'bad'},d.picture_note):null,
  d.invite?el('div',null,el('a',{href:d.invite,target:'_blank',rel:'noopener',style:'color:#8fb8ff'},'Add the bot to your server'),
   el('span',{class:'mute'},' (pick your server, keep the permissions ticked - do it again after updating, it may need new ones)')):null,
  (d.links&&d.links.length)?el('div',{class:'mute'},'Linked: '+d.links.map(l=>l.name+' = @'+l.user).join(', ')):null].filter(Boolean));}
function del(p){const empty=!p.tracks&&!p.items&&!p.media&&!p.upload;
 const bg=el('div',{style:'position:fixed;inset:0;background:#000a;display:flex;align-items:center;justify-content:center;z-index:9'});
 const inp=el('input',{type:'text',placeholder:p.name,style:'width:100%;margin:8px 0'});
 const bk=el('input',{type:'checkbox'});bk.checked=!empty;
 const close=()=>bg.remove();
 const go=async()=>{const c=inp.value;
  if(bk.checked){const r=await api('/api/delete',{id:p.id,confirm:c,backup:true});if(r.error){alert(r.error);return;}
   close();location.href='/api/download?id='+p.id+'&ticket='+encodeURIComponent(r.ticket);
   flash('Downloading the backup - "'+p.name+'" is deleted once it has finished');setTimeout(load,4000);return;}
  const r=await api('/api/delete',{id:p.id,confirm:c});if(r.error){alert(r.error);return;}close();flash('Deleted "'+p.name+'"');load();};
 bg.append(el('div',{class:'card',style:'max-width:520px;padding:18px'},
  el('h3',{},'Delete "'+p.name+'" (#'+p.id+')?'),
  el('p',{class:'mute small'},(empty?'It is empty. ':'It has '+p.tracks+' tracks, '+p.items+' items and '+p.media+' audio files ('+bytes(p.size)+'). ')+
   (p.people.length?'The '+p.people.length+' people in it now are disconnected. ':'')+
   'Its code stops working for everyone and its Discord post goes. It is moved to projects-deleted on the server, not erased.'),
  empty?null:el('div',{},el('div',{},'Type its title to confirm:'),inp),
  el('label',{},bk,' Download a backup first (a zip of everything; the project is deleted only once the download has finished)'),
  el('div',{style:'margin-top:12px;display:flex;gap:8px'},el('button',{onclick:go},'Delete'),el('button',{class:'link',onclick:close},'Cancel'))));
 document.body.append(bg);if(!empty)inp.focus();}
async function rename(p){const t=prompt('New title for "'+p.name+'":',p.name);if(!t||!t.trim())return;await api('/api/rename',{id:p.id,title:t.trim()});load();}
function card(label,value,sub,pct){return el('div',{class:'card'},el('small',null,label),el('b',null,value),sub?el('small',null,sub):null,
 pct!=null?el('div',{class:'bar'},el('i',{style:'width:'+Math.min(100,Math.max(0,pct)).toFixed(0)+'%'})):null);}
function draw(){if(!S)return;
 $('host').textContent=S.host+' · '+S.address+' · ReaSync '+S.version;$('scode').textContent=S.server_code;
 $('upd').textContent='updated '+new Date(S.t*1000).toLocaleTimeString();
 const live=S.projects.filter(p=>p.people.length).length,c=S.counters;
 const memUsed=S.mem_total?(S.mem_total-S.mem_avail):null;
 $('cards').replaceChildren(
  card('People online',S.online,live+' project'+(live==1?'':'s')+' being worked on'),
  card('Projects',S.projects.length,bytes(S.data_size)+' stored'),
  card('Uptime',dur(S.t-S.started),'since '+new Date(S.started*1000).toLocaleString()),
  card('Edits relayed',(c.ops||0).toLocaleString(),(c.files_in||0)+' files in · '+(c.files_out||0)+' out'),
  card('Traffic',bytes((c.bytes_in||0)+(c.bytes_out||0)),bytes(c.bytes_in||0)+' in · '+bytes(c.bytes_out||0)+' out'),
  card('CPU load',S.load?S.load[0].toFixed(2):'–',S.cpus+' cores',S.load?100*S.load[0]/S.cpus:null),
  card('Memory',memUsed!=null?bytes(memUsed):'–',S.mem_total?'of '+bytes(S.mem_total):'',S.mem_total?100*memUsed/S.mem_total:null),
  card('Disk free',S.disk?bytes(S.disk.free):'–',S.disk?'of '+bytes(S.disk.total):'',S.disk?100*(S.disk.total-S.disk.free)/S.disk.total:null));
 const f=$('filter').value.toLowerCase();
 const ps=S.projects.filter(p=>!f||p.name.toLowerCase().includes(f)||p.people.some(x=>x.name.toLowerCase().includes(f)));
 $('pcount').textContent='('+S.projects.length+')';
 $('rows').replaceChildren(...ps.map(p=>el('tr',null,
  el('td',null,el('div',null,el('span',{class:'name'},p.name),' ',p.people.length?el('span',{class:'live'},'LIVE'):null,
     el('a',{class:'open',href:openLink(p),title:'Open it in ReaSync on this PC (your browser asks first)'},'Open'),
     el('button',{class:'link',title:'Rename',onclick:()=>rename(p)},'rename'),
     el('a',{class:'link',href:'/api/download?id='+p.id,title:'Download the whole project folder (audio, history, restore points, chat) as a zip'},'download'),
     el('button',{class:'link',title:'Delete this project (kept on the server in projects-deleted)',onclick:()=>del(p)},'delete'),
     (S.discord&&S.discord.configured)?el('button',{class:'link',title:p.on_discord?'Take it off the Discord channel':'List it on the Discord channel',
       onclick:()=>listOnDiscord(p,!p.on_discord)},p.on_discord?'hide from Discord':'show on Discord'):null),
   el('div',{class:'mute small'},'#'+p.id+' · made '+(p.created?new Date(p.created*1000).toLocaleDateString():'?')+(p.created_by?' by '+p.created_by:''))),
  el('td',null,el('span',{class:'code'},p.code),' ',el('button',{class:'link',onclick:()=>copy('Join my ReaSync project "'+p.name+'" - project code: '+p.code,'Invite for "'+p.name+'" copied')},'copy')),
  el('td',null,p.people.length?p.people.map(x=>el('div',{class:'who'},el('span',{class:'dot',style:'background:'+(/^#[0-9a-f]{6}$/i.test(x.color)?x.color:'#888')}),
     el('span',null,x.name),el('span',{class:x.doing=='recording'?'rec small':'mute small'},x.doing+(x.sending?' · getting '+x.sending:'')+(x.latency!=null?' · '+x.latency+' ms':'')))):el('span',{class:'mute'},'nobody')),
  el('td',{class:'small'},p.upload?el('span',{class:'rec'},'uploaded project waiting to be opened ('+bytes(p.upload.size)+')'):p.tracks+' tracks · '+p.items+' items',
     el('div',{class:'mute'},p.media+' audio files · '+p.chat+' chat messages')),
  el('td',null,bytes(p.size)),
  el('td',{class:'small'},ago(p.last_change),p.last_by?el('div',{class:'mute'},'by '+p.last_by):null))));}
function lc(ms){return ms==null?'mute':ms<60?'good':ms<150?'ok':'bad';}
function rate(b){return bytes(Math.round(b))+'/s';}
function spark(h){const w=120,ht=28;if(!h||h.length<2)return el('span',{class:'mute small'},'…');
 const mx=Math.max(50,...h),ns='http://www.w3.org/2000/svg',s=document.createElementNS(ns,'svg');
 s.setAttribute('width',w);s.setAttribute('height',ht);s.setAttribute('class','spark');
 const pts=h.map((v,i)=>(i*(w-2)/(h.length-1)+1).toFixed(1)+','+(ht-1-(v/mx)*(ht-3)).toFixed(1)).join(' ');
 const pl=document.createElementNS(ns,'polyline');pl.setAttribute('points',pts);pl.setAttribute('fill','none');
 pl.setAttribute('stroke',h[h.length-1]<60?'#6fd36f':h[h.length-1]<150?'#e8c34a':'#ff6a60');pl.setAttribute('stroke-width','1.5');
 s.append(pl);const t=document.createElementNS(ns,'title');t.textContent='peak '+Math.round(Math.max(...h))+' ms';s.append(t);return s;}
function xf(x,arrow){if(!x)return null;const pct=x.size?Math.floor(100*x.done/x.size):0;
 return el('div',{class:'small num'},arrow+' '+x.name+' '+(x.waiting?'(waiting for an answer)':pct+'% of '+bytes(x.size)+' · '+rate(x.rate)));}
function drawConns(){const cs=S.connections||[];$('ccount').textContent='('+cs.length+')';
 $('conns').replaceChildren(...(cs.length?cs.map(c=>{const L=c.latency;return el('tr',null,
  el('td',null,el('div',{class:'who'},el('span',{class:'dot',style:'background:'+(/^#[0-9a-f]{6}$/i.test(c.color)?c.color:'#888')}),el('b',null,c.name)),
   el('div',{class:'mute small'},c.project)),
  el('td',{class:'small'},el('div',{class:'num'},c.addr),el('div',{class:'mute'},c.net+' · ReaSync '+c.version),
   el('div',{class:'mute'},'connected '+dur(S.t-c.since)+(c.joins>1?' · '+c.joins+' connects since the server started':'')),
   el('div',{class:c.last_heard>10?'bad':'mute'},'last heard '+c.last_heard+'s ago')),
  el('td',{class:'small num'},L?el('div',null,el('b',{class:lc(L.now),style:'font-size:18px;display:inline'},(L.now<10?L.now.toFixed(1):Math.round(L.now))+' ms'),
    el('div',{class:'mute'},'avg '+L.avg+' · min '+L.min+' · max '+L.max),el('div',{class:'mute'},'95% under '+L.p95+' · jitter '+L.jitter+' ms'),
    el('div',{class:c.lost?'bad':'mute'},c.lost+' of '+c.pings+' pings lost ('+c.loss_pct+'%)')):el('span',{class:'mute'},'measuring…')),
  el('td',null,spark(L&&L.history)),
  el('td',{class:'small num'},el('div',null,'\u2193 '+rate(c.rx_rate)+' \u2191 '+rate(c.tx_rate)),
   el('div',{class:'mute'},'in '+bytes(c.rx_bytes)+' · out '+bytes(c.tx_bytes)),el('div',{class:'mute'},c.rx_msgs+' / '+c.tx_msgs+' messages')),
  el('td',{class:'small num'},el('div',null,c.ops_in+' edits in · '+c.ops_out+' out'),el('div',{class:'mute'},c.files_in+' files in · '+c.files_out+' out'),
   (c.queue_edits||c.queue_files)?el('div',{class:'ok'},'waiting: '+c.queue_edits+' edits, '+c.queue_files+' files'):null),
  el('td',null,xf(c.receiving,'\u2193'),xf(c.sending,'\u2191'),(!c.receiving&&!c.sending)?el('span',{class:'mute small'},'–'):null));})
  :[el('tr',null,el('td',{colspan:7,class:'mute'},'Nobody connected right now'))]));}
async function load(){try{S=await api('/api/stats');draw();drawConns();drawDiscord();}catch(e){}}
function openLink(p){const q=new URLSearchParams();q.set('p',p.code);if(S.server_code)q.set('s',S.server_code);q.set('n',p.name.slice(0,80));
 return 'reasync://open/?'+q.toString().replace(/\+/g,'%20');}
function vnum(v){return String(v||'0').split('.').map(Number);}
function newer(a,b){a=vnum(a);b=vnum(b);for(let i=0;i<Math.max(a.length,b.length);i++){if((a[i]||0)!==(b[i]||0))return (a[i]||0)>(b[i]||0);}return false;}
let LATEST=null;
async function checkLatest(){try{const j=await api('/api/latest');LATEST=j.latest;const b=$('upgrade');
 if(!j.latest){$('updinfo').textContent='ReaSync '+j.current+'. Couldn\'t check GitHub'+(j.error?' ('+j.error+')':'')+'.';b.style.display='none';}
 else if(newer(j.latest,j.current)){$('updinfo').innerHTML='';$('updinfo').append('ReaSync '+j.current+'. ',el('b',null,'ReaSync '+j.latest+' is out.'));
  b.textContent='Upgrade to '+j.latest;b.style.display='';b.disabled=false;}
 else{$('updinfo').textContent='ReaSync '+j.current+': up to date.';b.style.display='none';}}catch(e){}}
async function upgrade(){if(!LATEST||!confirm('Upgrade the server to ReaSync '+LATEST+' from GitHub, and offer it to everyone?'))return;
 const b=$('upgrade');b.disabled=true;b.textContent='Upgrading...';
 let j={},st=0;try{const r=await fetch('/api/upgrade',{method:'POST',headers:{'X-ReaSync':'1','Content-Type':'application/json'},body:JSON.stringify({version:LATEST})});
  st=r.status;j=await r.json();}catch(e){}
 if(st!==200){alert('Not upgraded: '+(j.error||('error '+st)));checkLatest();return;}
 const msg='ReaSync '+j.version+' installed. '+(j.offered?j.offered+' connected '+(j.offered==1?'person was':'people were')+' offered it now; ':'')+
  'everyone else gets it next time they connect or open the launcher.';
 if(j.server){flash('Restarting the server...');setTimeout(()=>{alert(msg+' The server restarted on the new version.');location.reload();},6000);}
 else{alert(msg);checkLatest();}}
checkLatest();
window.addEventListener('dragover',e=>e.preventDefault());window.addEventListener('drop',e=>e.preventDefault());
load();setInterval(load,3000);
</script></body></html>"""
