"""ReaSync <-> Discord.

Server side (DiscordBot, run inside reasync_server.py):
  - one message per project in a channel you pick: title, LIVE, who's in it, contents, last change,
    and a "Request to join" button (no codes are ever shown in the channel)
  - a request pings the project's people (whoever linked their Discord) with Approve / Deny;
    people with Manage Server can answer too. Approved: the requester gets a private
    "Get my invite" button (the codes, only visible to them)
  - /link gives a code to paste into the launcher: that's how the bot knows who's who
Client side (RichPresence, run by the bridge): "Playing ReaSync - In Hound Dog - Recording".

Only the Python standard library: the gateway websocket is done by hand.
"""
import asyncio
import base64
import hashlib
import json
import os
import secrets
import socket
import ssl
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
import zlib
from array import array
from pathlib import Path

API = os.environ.get("REASYNC_DISCORD_API", "https://discord.com/api/v10")
GATEWAY = os.environ.get("REASYNC_DISCORD_GATEWAY", "")          # (tests point these at a mock)
# view channel, send messages, embed links, read history, manage threads, create public threads,
# send messages in threads
PERMS = 1024 | 2048 | 16384 | 65536 | (1 << 34) | (1 << 35) | (1 << 38)
MANAGE_GUILD = 0x20
RED, GREY = 0xE0453C, 0x3A3A44


# ============================================================================ websocket client
# FONT5x7 (made by tools/make_font.py)
FONT5x7 = (
    "00000004444404aaa0000aavavaa4fke5u4op248j3cik8lid448000024888428422248"
    "04lel40044v4400000c48000v00000000cc01248g0ehjlphe4c4444eeh1248vv2421he"
    "26aiv22vgu11he68guhhev124888ehhehheehhf12c0cc0cc00cc0c48248g84200v0v00"
    "8421248eh12404eh1dlleehhvhhhuhhuhhuehggghesihhhisvgguggvvggugggehgnhhf"
    "hhhvhhhe44444e72222ichikokihggggggvhrllhhhhhpljhhehhhhheuhhugggehhhlid"
    "uhhukihfgge11uv444444hhhhhhehhhhha4hhhlllahha4ahhhha4444v1248gve88888e"
    "0g84210e22222e4ah0000000000v842000000e1fhfggmphhu00egghe11djhhf00ehvge"
    "698s8880fhhf1eggmphhh40c444e20622icggikokic44444e00qllhh00mphhh00ehhhe"
    "00uhugg00djf1100mpggg00ege1u88s889600hhhjd00hhha400hhlla00ha4ah00hhf1e"
    "00v248v244844244444448442448008l200"
)
# /FONT5x7


# ---------------------------------------------------------------- the arrangement preview
# A picture of a project's tracks and items, like REAPER's arrange view, for its Discord post.
# Drawn here (no image library): rectangles, waveforms from the server's own audio, and the 5x7 font.
PEAK_RATE = 100            # waveform points per second (each a min and a max)
PREVIEW_W = 1280
PREVIEW_EVERY = 120        # seconds between two pictures of one project
PREVIEW_QUIET = 20         # ...and only once nobody has changed it for this long
PREVIEW_MAX_TRACKS = 40


class Canvas:
    def __init__(self, w, h, bg):
        self.w, self.h = w, h
        self.px = bytearray(bytes(bg) * (w * h))

    def rect(self, x0, y0, x1, y1, c):
        x0, x1 = max(0, int(x0)), min(self.w, int(x1))
        y0, y1 = max(0, int(y0)), min(self.h, int(y1))
        if x1 <= x0 or y1 <= y0:
            return
        row = bytes(c) * (x1 - x0)
        for y in range(y0, y1):
            i = (y * self.w + x0) * 3
            self.px[i:i + len(row)] = row

    def text(self, x, y, s, c, scale=1, right=None):
        """Draws s from (x, y); stops before 'right'. Returns where it ended."""
        for ch in s:
            code = ord(ch) if 32 <= ord(ch) < 127 else 63
            if right is not None and x + 5 * scale > right:
                break
            g = FONT5x7[(code - 32) * 7:(code - 32) * 7 + 7]
            for r in range(7):
                v = int(g[r], 32)
                for col in range(5):
                    if v & (16 >> col):
                        self.rect(x + col * scale, y + r * scale, x + (col + 1) * scale, y + (r + 1) * scale, c)
            x += 6 * scale
        return x

    def png(self):
        stride = self.w * 3
        raw = b"".join(b"\0" + bytes(self.px[y * stride:(y + 1) * stride]) for y in range(self.h))

        def chunk(t, d):
            return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _decode_mono(src: Path, ffmpeg):
    """The file as 16-bit mono at about 4000 samples a second (enough for a waveform), or None."""
    if ffmpeg:
        try:
            r = subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-i", str(src), "-ac", "1", "-ar", "4000",
                                "-f", "s16le", "-"], capture_output=True, timeout=180,
                               **({"preexec_fn": lambda: os.nice(15)} if hasattr(os, "nice") else {}))
            if r.returncode == 0 and r.stdout:
                a = array("h")
                a.frombytes(r.stdout[:len(r.stdout) // 2 * 2])
                if sys.byteorder == "big":
                    a.byteswap()
                return a
        except (OSError, subprocess.SubprocessError):
            pass
    try:   # (no ffmpeg: plain 16-bit WAVs only)
        with wave.open(str(src), "rb") as w:
            if w.getsampwidth() != 2:
                return None
            ch, rate = w.getnchannels(), w.getframerate()
            a = array("h")
            a.frombytes(w.readframes(w.getnframes()))
            if sys.byteorder == "big":
                a.byteswap()
            return a[0::ch * max(1, round(rate / 4000))]
    except (OSError, EOFError, wave.Error):
        return None


def file_peaks(src: Path, cache: Path, ffmpeg=None):
    """(mins, maxs) per 1/PEAK_RATE s, -128..127; kept in the project's peaks/ folder."""
    try:
        st = src.stat()
    except OSError:
        return None
    key = f"{st.st_size}-{int(st.st_mtime)}".encode()
    cf = cache / (src.name + ".peaks")
    body = None
    try:
        head, _, rest = cf.read_bytes().partition(b"\n")
        if head == key:
            body = rest
    except OSError:
        pass
    if body is None:
        a = _decode_mono(src, ffmpeg)
        if a is None:
            return None
        step, out = 4000 // PEAK_RATE, bytearray()
        for i in range(0, len(a), step):
            blk = a[i:i + step]
            out.append((min(blk) >> 8) & 0xFF)
            out.append((max(blk) >> 8) & 0xFF)
        body = bytes(out)
        try:
            cache.mkdir(parents=True, exist_ok=True)
            cf.write_bytes(key + b"\n" + body)
        except OSError:
            pass
    sig = [v - 256 if v > 127 else v for v in body]
    return sig[0::2], sig[1::2]


def reaper_color(v):
    """REAPER's I_CUSTOMCOLOR (0x01BBGGRR on Windows; 0 = none) as (r, g, b), or None."""
    try:
        v = int(v or 0)
    except (TypeError, ValueError):
        return None
    if not v & 0x1000000:
        return None
    return (v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF)


def _shade(c, k):
    return tuple(max(0, min(255, int(x * k))) for x in c)


def preview_key(p):
    """Changes when the picture would: tracks, items, markers (not who's online, not the mix)."""
    st = p.state
    tr = sorted(json.dumps([t.get("idx"), t.get("name"), t.get("color"), t.get("depth")], default=str)
                for t in (st.get("tracks") or {}).values() if isinstance(t, dict))
    it = sorted(json.dumps([i.get(k) for k in ("track", "pos", "len", "color", "mute", "kind", "path", "soffs", "rate")],
                           default=str) for i in (st.get("items") or {}).values() if isinstance(i, dict))
    mk = sorted(json.dumps([m.get("pos"), m.get("rgn"), m.get("rend")], default=str)
                for m in (st.get("markers") or {}).values() if isinstance(m, dict))
    return hashlib.sha1(json.dumps([tr, it, mk]).encode()).hexdigest()


def render_preview(p, ffmpeg=None):
    """The project's arrangement as a PNG, or None when it has no tracks."""
    st = p.state
    tracks = sorted((t for t in (st.get("tracks") or {}).values() if isinstance(t, dict)),
                    key=lambda t: (t.get("idx") if isinstance(t.get("idx"), (int, float)) else 1e9))
    if not tracks:
        return None
    items = [i for i in (st.get("items") or {}).values() if isinstance(i, dict)]

    def num(v, d=0.0):
        try:
            return float(v)
        except (TypeError, ValueError):
            return d
    end = max([num(i.get("pos")) + num(i.get("len")) for i in items] + [10.0]) * 1.03
    shown = tracks[:PREVIEW_MAX_TRACKS]
    W, HEAD, RULER = PREVIEW_W, 200, 24
    th = max(18, min(34, 720 // len(shown)))
    more = len(tracks) - len(shown)
    H = RULER + th * len(shown) + (22 if more else 0)
    BG, LANE, LANE2, LINE = (30, 30, 32), (42, 42, 44), (38, 38, 40), (24, 24, 26)
    cv = Canvas(W, H, BG)
    x_of = lambda t: HEAD + (W - HEAD - 6) * (t / end)

    # the ruler: m:ss every so often
    cv.rect(0, 0, W, RULER, (24, 24, 26))
    step = next((s for s in (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600) if end / s <= 12), 3600)
    t = 0.0
    while t <= end:
        x = int(x_of(t))
        cv.rect(x, RULER - 7, x + 1, RULER, (110, 110, 115))
        label, sc = f"{int(t) // 60}:{int(t) % 60:02d}", (2 if step >= 5 else 1)
        if x + 4 + len(label) * 6 * sc <= W:     # (a label that doesn't fit whole isn't drawn)
            cv.text(x + 4, 5, label, (150, 150, 155), sc)
        t += step
    cv.text(8, 5, "ReaSync", (110, 110, 115), 2)

    row = {}
    level = 0
    for n, tr in enumerate(shown):
        y = RULER + n * th
        row[str(tr.get("guid"))] = (y, tr)
        cv.rect(HEAD, y, W, y + th, LANE if n % 2 == 0 else LANE2)
        cv.rect(0, y, HEAD, y + th, (54, 54, 57))
        tc = reaper_color(tr.get("color"))
        if tc:
            cv.rect(0, y, 5, y + th, tc)
        scale = 2 if th >= 26 else 1
        name = str(tr.get("name") or "") or f"Track {n + 1}"
        cv.text(12 + min(level, 6) * 10, y + (th - 7 * scale) // 2, name, (225, 225, 228), scale, right=HEAD - 6)
        cv.rect(0, y + th - 1, W, y + th, LINE)
        try:
            level = max(0, level + int(num(tr.get("depth"))))
        except (TypeError, ValueError):
            pass
    cv.rect(HEAD - 1, RULER, HEAD, RULER + th * len(shown), LINE)
    if more:
        cv.text(12, H - 18, f"+ {more} more track{'s' if more > 1 else ''}", (160, 160, 165), 2)

    peaks = {}
    for it in sorted(items, key=lambda i: num(i.get("pos"))):
        r = row.get(str(it.get("track")))
        if not r:
            continue
        y, tr = r
        pos, ln = num(it.get("pos")), num(it.get("len"))
        x0, x1 = int(x_of(pos)), max(int(x_of(pos + ln)), int(x_of(pos)) + 2)
        y0, y1 = y + 2, y + th - 3
        c = reaper_color(it.get("color")) or reaper_color(tr.get("color")) or (72, 160, 168)
        if num(it.get("mute")):
            c = (88, 88, 92)
        cv.rect(x0, y0, x1, y1, c)
        cv.rect(x0, y0, x1, y0 + 1, _shade(c, 1.25))
        cv.rect(x0, y0, x0 + 1, y1, _shade(c, 0.6))
        cv.rect(x1 - 1, y0, x1, y1, _shade(c, 0.6))
        wavc = _shade(c, 0.42)
        mid, half = (y0 + y1) / 2, (y1 - y0) / 2 - 1
        if it.get("kind") == "audio" and it.get("path"):
            name = Path(str(it["path"]).replace("\\", "/")).name
            if name not in peaks:
                peaks[name] = file_peaks(p.media / name, p.folder / "peaks", ffmpeg)
            pk = peaks[name]
            if pk:
                mins, maxs = pk
                soffs, rate = num(it.get("soffs")), num(it.get("rate"), 1.0) or 1.0
                w = max(1, x1 - x0)
                for cx in range(x0 + 1, x1 - 1):
                    a = int((soffs + (cx - x0) / w * ln * rate) * PEAK_RATE)
                    b = max(a + 1, int((soffs + (cx + 1 - x0) / w * ln * rate) * PEAK_RATE))
                    if a >= len(maxs) or b <= 0:
                        continue
                    a = max(a, 0)
                    hi, lo = max(maxs[a:b]), min(mins[a:b])
                    cv.rect(cx, mid - hi / 128 * half, cx + 1, mid - lo / 128 * half + 1, wavc)
        elif it.get("kind") == "midi":
            for k in (0.3, 0.5, 0.7):
                yy = int(y0 + (y1 - y0) * k)
                for xx in range(x0 + 3, x1 - 3, 6):
                    cv.rect(xx, yy, min(xx + 3, x1 - 3), yy + 2, wavc)

    for m in (st.get("markers") or {}).values():   # markers: dotted lines; regions: a band in the ruler
        if not isinstance(m, dict):
            continue
        x = int(x_of(num(m.get("pos"))))
        if m.get("rgn"):
            cv.rect(x, RULER - 4, int(x_of(num(m.get("rend"), num(m.get("pos"))))), RULER - 1, (150, 110, 60))
        else:
            for yy in range(RULER, H, 4):
                cv.rect(x, yy, x + 1, yy + 2, (200, 70, 70))
    return cv.png()


class WSClosed(Exception):
    pass


class WebSocket:
    """Just enough RFC 6455 for Discord's gateway: text frames, ping/pong, close, continuation."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    @classmethod
    async def connect(cls, url, timeout=20):
        u = urllib.parse.urlsplit(url)
        secure = u.scheme == "wss"
        port = u.port or (443 if secure else 80)
        ctx = ssl.create_default_context() if secure else None
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(u.hostname, port, ssl=ctx, server_hostname=u.hostname if secure else None,
                                    limit=1 << 24), timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + ("?" + u.query if u.query else "")
        writer.write((f"GET {path} HTTP/1.1\r\nHost: {u.hostname}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        await writer.drain()
        status = await asyncio.wait_for(reader.readline(), timeout)
        if b" 101 " not in status:
            writer.close()
            raise ConnectionError(f"websocket refused: {status.decode(errors='replace').strip()}")
        want = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        ok = False
        while True:
            h = await asyncio.wait_for(reader.readline(), timeout)
            if h in (b"\r\n", b"\n", b""):
                break
            k, _, v = h.decode(errors="replace").partition(":")
            if k.strip().lower() == "sec-websocket-accept" and v.strip() == want:
                ok = True
        if not ok:
            writer.close()
            raise ConnectionError("websocket handshake failed")
        return cls(reader, writer)

    async def _frame(self, opcode, payload: bytes):
        head = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.writer.write(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
        await self.writer.drain()

    async def send(self, obj):
        await self._frame(1, json.dumps(obj, separators=(",", ":")).encode())

    async def recv(self):
        """The next text message, decoded from JSON."""
        buf, op0 = b"", None
        while True:
            b1, b2 = await self.reader.readexactly(2)
            fin, op = b1 & 0x80, b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", await self.reader.readexactly(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", await self.reader.readexactly(8))[0]
            mask = await self.reader.readexactly(4) if b2 & 0x80 else None
            data = await self.reader.readexactly(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if op == 8:
                code = struct.unpack(">H", data[:2])[0] if len(data) >= 2 else 1000
                raise WSClosed(code)
            if op == 9:
                await self._frame(10, data)
                continue
            if op == 10:
                continue
            if op in (1, 2):
                buf, op0 = data, op
            elif op == 0:
                buf += data
            if fin and op0 is not None:
                return json.loads(buf.decode("utf-8"))

    async def close(self, code=1000):
        try:
            await self._frame(8, struct.pack(">H", code))
        except (ConnectionError, OSError):
            pass
        try:
            self.writer.close()
        except OSError:
            pass


# ============================================================================ the bot
class DiscordBot:
    def __init__(self, server, log):
        self.srv, self.log = server, log
        self.file = server.data / "discord.json"
        self.cfg = self.load()
        self.state, self.error = "off", ""
        self.app_id = self.cfg.get("app_id") or ""
        self.bot_name = ""
        self.guild_id = self.cfg.get("guild_id") or ""
        self.pending_links = {}     # code -> (discord user id, username, expiry)
        self.requests = {}          # (pid, user id) -> time asked
        # approvals survive a server restart (e.g. an update): "pid:user id" -> expiry
        self.approved = {k: v for k, v in (self.cfg.get("approved") or {}).items() if v > time.time()}
        self.posted = {}            # pid -> (hash, time) of what the channel shows
        self.task = None
        self.ws = None
        self.forum = False
        self.bot_user = ""          # the bot's own user id (threads it made are 'owned' by it)
        self.reconciled = 0         # when the channel's threads were last checked against our list
        self.art = False            # the application has a 'reasync' Rich Presence art asset
        self.image = ""             # the picture Rich Presence shows (art asset key or an image URL)
        self.picture_note = ""
        self.rest_lock = asyncio.Lock()

    # ----- settings -----
    def load(self):
        try:
            return json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save(self):
        tmp = self.file.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f, indent=1)
        os.replace(tmp, self.file)

    def configured(self):
        return bool(self.cfg.get("token") and self.cfg.get("channel"))

    def links(self):
        return self.cfg.setdefault("links", {})      # discord user id -> {"name": ReaSync name, "user": tag}

    def status(self):
        return {"configured": self.configured(), "state": self.state, "error": self.error, "bot": self.bot_name,
                "forum": self.forum, "image": self.image, "picture_note": self.picture_note,
                "channel": self.cfg.get("channel", ""), "app_id": self.app_id,
                "invite": (f"https://discord.com/oauth2/authorize?client_id={self.app_id}&scope=bot%20applications.commands"
                           f"&permissions={PERMS}") if self.app_id else "",
                "links": [{"name": v.get("name"), "user": v.get("user")} for v in self.links().values()]}

    async def configure(self, token=None, channel=None):
        if token is not None:
            self.cfg["token"] = token.strip()
            self.cfg.pop("app_id", None)
        if channel is not None:
            ch = "".join(c for c in str(channel) if c.isdigit())
            if ch != self.cfg.get("channel"):
                self.cfg["messages"] = {}
                old = [t["thread"] for t in (self.cfg.get("threads") or {}).values()]
                self.cfg["old_threads"] = (self.cfg.get("old_threads") or []) + old   # (tidied up from the old channel)
                self.cfg["threads"] = {}
            self.cfg["channel"] = ch
        self.save()
        await self.restart()

    async def restart(self):
        if self.task:
            self.task.cancel()
            if self.ws:
                await self.ws.close()
            self.task = None
        self.posted = {}
        if self.configured():
            self.task = asyncio.ensure_future(self.run())
        else:
            self.state = "off"

    # ----- REST -----
    def _http(self, method, path, body=None, files=None):
        """files: [(name, bytes)] to attach (a multipart request with body as payload_json)."""
        ctype = "application/json"
        data = json.dumps(body).encode() if body is not None else None
        if files:
            b = "ReaSync" + secrets.token_hex(12)
            parts = [f'--{b}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
                     f'Content-Type: application/json\r\n\r\n'.encode() + (data or b"{}") + b"\r\n"]
            for i, (name, blob) in enumerate(files):
                parts.append(f'--{b}\r\nContent-Disposition: form-data; name="files[{i}]"; filename="{name}"\r\n'
                             f'Content-Type: image/png\r\n\r\n'.encode() + blob + b"\r\n")
            data, ctype = b"".join(parts) + f"--{b}--\r\n".encode(), f"multipart/form-data; boundary={b}"
        req = urllib.request.Request(API + path, data=data, method=method, headers={
            "Authorization": "Bot " + self.cfg.get("token", ""), "Content-Type": ctype,
            "User-Agent": "DiscordBot (https://github.com/reasync, 1) ReaSync"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"message": raw.decode(errors="replace")[:200]}

    async def rest(self, method, path, body=None, files=None):
        loop = asyncio.get_running_loop()
        async with self.rest_lock:   # one at a time: kind to Discord's rate limits
            for _ in range(5):
                code, res = await loop.run_in_executor(None, self._http, method, path, body, files)
                if code == 429:
                    await asyncio.sleep(float((res or {}).get("retry_after", 1)) + 0.1)
                    continue
                return code, res
            return 429, {"message": "rate limited"}

    # ----- main loop -----
    async def run(self):
        delay = 2
        updater = None
        try:
            while True:
                try:
                    self.state, self.error = "connecting", ""
                    code, me = await self.rest("GET", "/oauth2/applications/@me")
                    if code == 401:
                        raise PermissionError("Discord says the bot token is wrong")
                    if code != 200:
                        raise ConnectionError(f"Discord answered {code}: {(me or {}).get('message', '')}")
                    self.app_id = str(me["id"])
                    self.bot_name = (me.get("bot") or {}).get("username") or me.get("name") or "ReaSync"
                    self.cfg["app_id"] = self.app_id
                    await self.dress_up(me)
                    code, ch = await self.rest("GET", f"/channels/{self.cfg['channel']}")
                    if code in (403, 404):
                        raise PermissionError("the bot can't see that channel - add it to your Discord server "
                                              "(the invite link) and check the channel ID")
                    if code != 200:
                        raise ConnectionError(f"couldn't read the channel ({code})")
                    self.guild_id = str(ch.get("guild_id") or "")
                    self.cfg["guild_id"] = self.guild_id
                    self.forum = ch.get("type") == 15     # a forum channel: each project is a post
                    self.save()
                    await self.register_commands()
                    if updater is None or updater.done():
                        updater = asyncio.ensure_future(self.update_loop())
                    await self.gateway()
                    delay = 2
                except PermissionError as e:
                    self.state, self.error = "error", str(e)
                    self.log(f"Discord: {e}")
                    await asyncio.sleep(60)
                except (ConnectionError, OSError, WSClosed, ValueError, KeyError, asyncio.TimeoutError,
                        asyncio.IncompleteReadError) as e:
                    self.state, self.error = "reconnecting", str(e) or type(e).__name__
                    self.log(f"Discord: {self.error} - reconnecting in {delay}s")
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 120)
        finally:   # (however run() ends - a restart, even mid-reconnect - its channel updater goes with it)
            if updater:
                updater.cancel()

    async def dress_up(self, me):
        """The ReaSync logo as the application's icon and the bot's avatar (only where there's none).
        Rich Presence shows a picture only when it's handed one: the 'reasync' art asset if you uploaded
        one, otherwise the icon, from Discord's own image server."""
        uri = "data:image/png;base64," + "".join(LOGO_PNG_B64)
        icon, self.picture_note = me.get("icon"), ""
        # replace a logo ReaSync set itself once the ReaSync logo changes (servers from before 1.3.6
        # didn't record it: the icon they find was set by ReaSync, so it's replaced once too)
        logo = hashlib.sha256("".join(LOGO_PNG_B64).encode()).hexdigest()[:16]
        renew = self.cfg.get("logo") != logo
        if not icon or renew:
            code, res = await self.rest("PATCH", "/applications/@me", {"icon": uri})
            if code == 200:
                icon = (res or {}).get("icon")
                self.log("Discord: set the application's icon to the ReaSync logo")
            else:
                self.picture_note = f"couldn't set the application's icon ({code}: {(res or {}).get('message', '')})"
                self.log("Discord: " + self.picture_note)
        bot = me.get("bot") or {}
        avatar = bot.get("avatar")
        if not avatar or renew:
            code, res = await self.rest("PATCH", "/users/@me", {"avatar": uri})
            if code == 200:
                avatar = (res or {}).get("avatar")
                self.log("Discord: set the bot's picture to the ReaSync logo")
        if renew:
            self.cfg["logo"] = logo
            self.save()
        code, assets = await self.rest("GET", f"/oauth2/applications/{self.app_id}/assets")
        self.art = code == 200 and any(isinstance(a, dict) and a.get("name") == "reasync" for a in (assets or []))
        if self.art:
            self.image = "reasync"
        elif icon:
            self.image = f"https://cdn.discordapp.com/app-icons/{self.app_id}/{icon}.png?size=512"
        elif avatar and bot.get("id"):
            self.image = f"https://cdn.discordapp.com/avatars/{bot['id']}/{avatar}.png?size=512"
        else:
            self.image = ""

    async def register_commands(self):
        cmds = [{"name": "link", "description": "Link your Discord to your ReaSync name (gives you a code for the launcher)"},
                {"name": "unlink", "description": "Unlink your Discord from ReaSync"},
                {"name": "projects", "description": "What's on the ReaSync server (only you see the answer)"}]
        path = f"/applications/{self.app_id}/guilds/{self.guild_id}/commands" if self.guild_id \
            else f"/applications/{self.app_id}/commands"
        code, res = await self.rest("PUT", path, cmds)
        if code not in (200, 201):
            self.log(f"Discord: couldn't register the commands ({code}: {(res or {}).get('message', '')})")

    async def gateway(self):
        url = GATEWAY
        if not url:
            code, g = await self.rest("GET", "/gateway/bot")
            if code != 200:
                raise ConnectionError(f"no gateway ({code})")
            url = g["url"]
        self.ws = ws = await WebSocket.connect(url.rstrip("/") + "/?v=10&encoding=json")
        hello = await asyncio.wait_for(ws.recv(), 20)
        interval = hello["d"]["heartbeat_interval"] / 1000.0
        seq = {"s": None, "acked": True}
        await ws.send({"op": 2, "d": {"token": self.cfg["token"], "intents": 1,
                                      "properties": {"os": sys.platform, "browser": "reasync", "device": "reasync"}}})

        async def heartbeat():
            await asyncio.sleep(interval * 0.5)
            while True:
                if not seq["acked"]:
                    await ws.close(4000)   # zombie connection: reconnect
                    return
                seq["acked"] = False
                await ws.send({"op": 1, "d": seq["s"]})
                await asyncio.sleep(interval)
        hb = asyncio.ensure_future(heartbeat())
        try:
            while True:
                msg = await ws.recv()
                if msg.get("s") is not None:
                    seq["s"] = msg["s"]
                op = msg.get("op")
                if op == 11:
                    seq["acked"] = True
                elif op == 1:
                    await ws.send({"op": 1, "d": seq["s"]})
                elif op in (7, 9):
                    raise ConnectionError("Discord asked for a reconnect")
                elif op == 0:
                    t = msg.get("t")
                    if t == "READY":
                        self.bot_user = str(((msg.get("d") or {}).get("user") or {}).get("id") or "")
                        self.reconciled = 0
                        self.state, self.error = "online", ""
                        self.log(f"Discord: online as {self.bot_name}")
                    elif t == "INTERACTION_CREATE":
                        asyncio.ensure_future(self.on_interaction(msg["d"]))
        except WSClosed as e:
            if e.args and e.args[0] in (4004, 4010, 4011, 4012, 4013, 4014):
                raise PermissionError(f"Discord closed the connection ({e.args[0]}) - check the bot token")
            raise
        finally:
            hb.cancel()
            await ws.close()
            self.ws = None

    # ----- the project list in the channel -----
    def project_embed(self, p):
        names = {}
        for x in p.peers.values():
            if x.name.lower() == "launcher":
                continue
            pres = getattr(x, "presence", None) or {}
            names[x.name] = "recording" if pres.get("rec") else "playing" if pres.get("play") else "here"
        live = bool(names)
        here = "\n".join(f"{'🔴' if d == 'recording' else '▶️' if d == 'playing' else '🟢'} {self.mention(n)} · {d}"
                         for n, d in sorted(names.items(), key=lambda kv: kv[0].lower())) or "nobody"
        st = p.state
        fields = [{"name": "Here now", "value": here[:1000], "inline": True},
                  {"name": "Contents", "value": f"{len(st.get('tracks', {}))} tracks · {len(st.get('items', {}))} items",
                   "inline": True}]
        if p.last_change:
            fields.append({"name": "Last change", "value": f"<t:{int(p.last_change)}:R>"
                           + (f" by {self.mention(p.last_by)}" if p.last_by else ""), "inline": True})
        members = len(p.members()) if hasattr(p, "members") else 0
        return {"title": p.name[:250], "color": RED if live else GREY,
                "description": (f"🔴 **LIVE** - {len(names)} here now" if live else "Nobody's in it right now"),
                "fields": fields, "footer": {"text": f"#{p.id} · {members} {'person has' if members == 1 else 'people have'}"
                                                     " worked on it · ReaSync"}}

    def mention(self, name):
        for uid, v in self.links().items():
            if (v.get("name") or "").lower() == str(name or "").lower():
                return f"<@{uid}>"
        return str(name)

    def listed(self):
        return [p for p in sorted(self.srv.projects.values(), key=lambda x: x.id) if p.meta.get("discord", True)]

    async def update_loop(self):
        while True:
            try:
                await self.sync_channel()
            except (ConnectionError, OSError, ValueError, KeyError) as e:
                self.log(f"Discord: couldn't update the channel: {e}")
            await asyncio.sleep(2)

    def thread_of(self, p):
        t = (self.cfg.get("threads") or {}).get(str(p.id))
        return t["thread"] if t else None

    async def sync_channel(self):
        """Each project is a thread (in a forum channel: a post) whose first message shows the project
        and has the Request to join button. Requests and answers happen inside that thread.
        Only one runs at a time: two at once would each make a post for a new project."""
        lock = self.__dict__.setdefault("_sync_lock", asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            await self._sync_channel()

    async def _sync_channel(self):
        if self.state != "online":
            return
        ch = self.cfg["channel"]
        threads = self.cfg.setdefault("threads", {})
        # (before 1.3.2 each project was a message in the channel: those go)
        for pid, mid in list((self.cfg.get("messages") or {}).items()):
            await self.rest("DELETE", f"/channels/{ch}/messages/{mid}")
            self.cfg["messages"].pop(pid, None)
            self.save()
        for t in list(self.cfg.get("old_threads") or []):
            await self.rest("DELETE", f"/channels/{t}")
            self.cfg["old_threads"].remove(t)
            self.save()
        want = {str(p.id): p for p in self.listed()}
        now = time.time()
        if now - self.reconciled > 300 or any(pid not in threads for pid in want):
            await self.reconcile(want)
        for pid in [k for k in threads if k not in want]:     # deleted or hidden: its thread goes
            code, _ = await self.rest("DELETE", f"/channels/{threads[pid]['thread']}")
            if code not in (200, 204, 404):
                self.log(f"Discord: couldn't delete a project's thread ({code}) - "
                         "give the bot 'Manage Threads', or delete it by hand")
            threads.pop(pid, None)
            self.posted.pop(pid, None)
            self.save()
        for pid, p in want.items():
            body = {"embeds": [self.project_embed(p)], "allowed_mentions": {"parse": []},
                    "components": [{"type": 1, "components": [
                        {"type": 2, "style": 1, "label": "Request to join", "custom_id": f"join:{p.id}", "emoji": {"name": "🎛️"}}]}]}
            name = p.name[:95] or f"Project {p.id}"
            h = hashlib.sha1(json.dumps([body, name], sort_keys=True).encode()).hexdigest()
            last = self.posted.get(pid)
            if last and last[0] == h:
                continue
            if last and now - last[1] < 10:     # at most one edit per project every 10 s
                continue
            t = threads.get(pid)
            ok = False
            if t:
                if t.get("name") != name:        # renamed (Discord allows few renames: only then)
                    await self.rest("PATCH", f"/channels/{t['thread']}", {"name": name, "archived": False})
                    t["name"] = name
                    self.save()
                code, res = await self.rest("PATCH", f"/channels/{t['thread']}/messages/{t['message']}", body)
                if code == 400 and (res or {}).get("code") == 50083:     # archived after a quiet week
                    await self.rest("PATCH", f"/channels/{t['thread']}", {"archived": False})
                    code, res = await self.rest("PATCH", f"/channels/{t['thread']}/messages/{t['message']}", body)
                ok = code in (200, 201)
                if code == 404:                  # someone deleted it: make it again
                    threads.pop(pid, None)
                    t = None
            if not t:
                t = await self.make_thread(ch, name, body)
                if t:
                    threads[pid] = t
                    self.save()
                    ok = True
            if ok:
                self.posted[pid] = (h, now)
        await self.update_preview(want, threads)

    async def update_preview(self, want, threads):
        """Each post shows a picture of its project's arrangement (an attached PNG, so the post's
        other updates leave it alone). Drawn again when the tracks or items change, once it's been
        quiet for PREVIEW_QUIET s, and at most every PREVIEW_EVERY s per project; one per pass."""
        now = time.time()
        done = self.cfg.setdefault("previews", {})
        at = self.__dict__.setdefault("preview_at", {})
        for pid, p in want.items():
            t = threads.get(pid)
            if not t or not t.get("message") or not (p.state.get("tracks") or {}):
                continue
            key = preview_key(p)
            if done.get(pid) == [t["message"], key]:
                continue
            if now - at.get(pid, 0) < PREVIEW_EVERY or (p.last_change and now - p.last_change < PREVIEW_QUIET):
                continue
            at[pid] = now
            png = await asyncio.get_running_loop().run_in_executor(None, render_preview, p, shutil.which("ffmpeg"))
            if not png:
                continue
            body = {"attachments": [{"id": 0, "filename": "arrangement.png",
                                     "description": f"The tracks and items of {p.name[:900]}"}]}
            where = f"/channels/{t['thread']}/messages/{t['message']}"
            code, res = await self.rest("PATCH", where, body, files=[("arrangement.png", png)])
            if code == 400 and (res or {}).get("code") == 50083:     # (archived after a quiet week)
                await self.rest("PATCH", f"/channels/{t['thread']}", {"archived": False})
                code, res = await self.rest("PATCH", where, body, files=[("arrangement.png", png)])
            if code in (200, 201):
                done[pid] = [t["message"], key]
                self.save()
            else:
                self.log(f"Discord: couldn't attach the picture of '{p.name}' ({code}: {(res or {}).get('message', '')})")
            return

    async def reconcile(self, want):
        """Make our list match what's really in the channel, archived posts included (Discord archives a
        quiet post after a day or so). A post the bot made but never wrote down (it restarted halfway, say)
        is used again for its project, read from its Request to join button; a second post for a project
        is deleted. Posts made by people are never touched."""
        self.reconciled = time.time()
        if not (self.guild_id and self.bot_user):
            return
        code, res = await self.rest("GET", f"/guilds/{self.guild_id}/threads/active")
        if code != 200:
            return
        ch, threads = self.cfg["channel"], self.cfg.setdefault("threads", {})
        found = list((res or {}).get("threads") or [])
        before = ""
        for _ in range(10):
            c2, arch = await self.rest("GET", f"/channels/{ch}/threads/archived/public?limit=100"
                                              + (f"&before={before}" if before else ""))
            got = (arch or {}).get("threads") or [] if c2 == 200 else []
            found += got
            before = ((got[-1].get("thread_metadata") or {}).get("archive_timestamp") or "") if got else ""
            if not (arch or {}).get("has_more") or not before:
                break
        mine = {str(t["id"]): t for t in found
                if str(t.get("parent_id")) == ch and str(t.get("owner_id")) == self.bot_user}
        known = {t["thread"] for t in threads.values()}
        names = {}      # projects without a post, by title (only for posts whose project can't be read)
        for pid, p in want.items():
            if pid not in threads:
                names.setdefault(p.name[:95] or f"Project {p.id}", []).append(pid)
        for tid in sorted(mine, key=int):      # (oldest first)
            if tid in known:                   # a post we know is never moved to another project
                continue
            t = mine[tid]
            # which project is it? its first message's Request to join button says ("join:<number>");
            # several projects can share a title, so the title is only a fallback
            mid, pid = (tid if self.forum else None), None
            c2, msgs = await self.rest("GET", f"/channels/{tid}/messages?limit=10")
            for m in reversed(msgs or [] if c2 == 200 else []):
                if str((m.get("author") or {}).get("id")) != self.bot_user or not m.get("embeds"):
                    continue
                mid = str(m["id"])
                for row in m.get("components") or []:
                    for c in row.get("components") or []:
                        cid = str(c.get("custom_id") or "")
                        if cid.startswith("join:"):
                            pid = cid[5:]
                break
            if pid is None and names.get(t.get("name")):
                pid = names[t.get("name")][0]
            if pid in want and pid not in threads and mid:
                threads[pid] = {"thread": tid, "message": mid, "name": t.get("name")}
                known.add(tid)
                if pid in (names.get(t.get("name")) or []):
                    names[t.get("name")].remove(pid)
                self.posted.pop(pid, None)
                self.log(f"Discord: found the post for '{t.get('name')}' (#{pid}) again")
                continue
            # a second post for a project that has one, or for one that's gone: it goes
            code, _ = await self.rest("DELETE", f"/channels/{tid}")
            self.log(f"Discord: deleted a duplicate post '{t.get('name')}'" + ("" if code in (200, 204, 404) else f" - couldn't ({code})"))
        self.save()

    async def make_thread(self, ch, name, body):
        if self.forum:
            code, res = await self.rest("POST", f"/channels/{ch}/threads",
                                        {"name": name, "auto_archive_duration": 10080, "message": body})
            if code in (200, 201):
                return {"thread": str(res["id"]), "message": str((res.get("message") or {}).get("id") or res["id"]),
                        "name": name}
        else:
            code, res = await self.rest("POST", f"/channels/{ch}/threads",
                                        {"name": name, "type": 11, "auto_archive_duration": 10080})
            if code in (200, 201):
                tid = str(res["id"])
                code2, m = await self.rest("POST", f"/channels/{tid}/messages", body)
                if code2 in (200, 201):
                    return {"thread": tid, "message": str(m["id"]), "name": name}
                code = code2
        self.log(f"Discord: couldn't make a thread for '{name}' ({code}: {(res or {}).get('message', '')}) - "
                 "the bot needs 'Create Public Threads' and 'Send Messages in Threads' (use the dashboard's "
                 "'Add the bot' link again to update its permissions)")
        return None

    # ----- who can answer a request -----
    def approvers(self, p):
        names = {n.lower() for n in (p.members() if hasattr(p, "members") else [])}
        if p.meta.get("created_by"):
            names.add(str(p.meta["created_by"]).lower())
        return [uid for uid, v in self.links().items() if (v.get("name") or "").lower() in names]

    def may_answer(self, p, inter):
        uid = str(((inter.get("member") or {}).get("user") or inter.get("user") or {}).get("id", ""))
        perms = int((inter.get("member") or {}).get("permissions") or 0)
        return uid in self.approvers(p) or bool(perms & MANAGE_GUILD) or bool(perms & 0x8)

    def invite_text(self, p):
        return (f"**{p.name}**\nProject code: `{self.srv.code_for(p)}`\nServer code: `{self.srv.server_code()}`\n\n"
                "In the ReaSync launcher press **Join with code...** and paste this whole message "
                "(it sets the server too). Keep the codes to yourself.")

    # ----- interactions -----
    async def reply(self, inter, kind, data):
        await self.rest("POST", f"/interactions/{inter['id']}/{inter['token']}/callback", {"type": kind, "data": data})

    async def ephemeral(self, inter, text, components=None):
        d = {"content": text, "flags": 64, "allowed_mentions": {"parse": []}}
        if components:
            d["components"] = components
        await self.reply(inter, 4, d)

    async def followup(self, inter, data):
        await self.rest("POST", f"/webhooks/{self.app_id}/{inter['token']}", data)

    async def on_interaction(self, inter):
        try:
            user = (inter.get("member") or {}).get("user") or inter.get("user") or {}
            uid, tag = str(user.get("id", "")), user.get("global_name") or user.get("username") or "?"
            if inter.get("type") == 2:
                await self.on_command(inter, uid, tag, (inter.get("data") or {}).get("name"))
            elif inter.get("type") == 3:
                await self.on_button(inter, uid, tag, (inter.get("data") or {}).get("custom_id", ""))
        except (ConnectionError, OSError, ValueError, KeyError) as e:
            self.log(f"Discord: interaction failed: {e!r}")

    async def on_command(self, inter, uid, tag, name):
        if name == "link":
            now = time.time()
            self.pending_links = {c: v for c, v in self.pending_links.items() if v[2] > now and v[0] != uid}
            code = "".join(secrets.choice("ABCDEFGHJKMNPQRSTVWXYZ23456789") for _ in range(6))
            self.pending_links[code] = (uid, tag, now + 600)
            await self.ephemeral(inter, f"Your link code: **`{code}`** (works for 10 minutes).\n"
                                        "In the ReaSync launcher press **Link Discord...** and type it in. "
                                        "Then people can ping you about your projects, and you can approve requests to join them.")
        elif name == "unlink":
            gone = self.links().pop(uid, None)
            self.save()
            await self.ephemeral(inter, f"Unlinked from **{gone['name']}**." if gone else "You weren't linked.")
        elif name == "projects":
            mine = (self.links().get(uid) or {}).get("name", "").lower()
            lines = []
            for p in self.listed():
                n = sum(1 for x in p.peers.values() if x.name.lower() != "launcher")
                member = mine and mine in {m.lower() for m in p.members()}
                lines.append(f"{'🔴' if n else '⚪'} **{p.name}**" + (f" - {n} here now" if n else "")
                             + (" · you're in it" if member else ""))
            await self.ephemeral(inter, "\n".join(lines) or "No projects yet.")

    async def on_button(self, inter, uid, tag, cid):
        kind, _, rest = cid.partition(":")
        pid_s, _, who = rest.partition(":")
        p = self.srv.projects.get(int(pid_s)) if pid_s.isdigit() else None
        if p is None:
            return await self.ephemeral(inter, "That project isn't on the server any more.")
        if kind == "join":
            mine = (self.links().get(uid) or {}).get("name", "").lower()
            if mine and mine in {m.lower() for m in p.members()}:
                return await self.ephemeral(inter, "You're already in it - here's the invite again:\n\n" + self.invite_text(p))
            asked = self.requests.get((p.id, uid))
            if asked and time.time() - asked < 600:
                return await self.ephemeral(inter, "You've already asked - hang on for an answer.")
            self.requests[(p.id, uid)] = time.time()
            appr = [a for a in self.approvers(p) if a != uid]
            pings = " ".join(f"<@{a}>" for a in appr)
            body = {"content": (f"{pings} " if pings else "") + f"<@{uid}> would like to join **{p.name}**."
                    + ("" if appr else "\n(Nobody in it has linked their Discord yet, so a server admin can answer.)"),
                    "allowed_mentions": {"users": appr[:50]},
                    "components": [{"type": 1, "components": [
                        {"type": 2, "style": 3, "label": "Approve", "custom_id": f"ok:{p.id}:{uid}"},
                        {"type": 2, "style": 4, "label": "Deny", "custom_id": f"no:{p.id}:{uid}"}]}]}
            where = self.thread_of(p) or self.cfg["channel"]      # (in the project's own thread)
            code, _ = await self.rest("POST", f"/channels/{where}/messages", body)
            if code == 400:     # (an archived thread: wake it up)
                await self.rest("PATCH", f"/channels/{where}", {"archived": False})
                code, _ = await self.rest("POST", f"/channels/{where}/messages", body)
            if code not in (200, 201):
                self.requests.pop((p.id, uid), None)
                return await self.ephemeral(inter, "Couldn't post your request - try again in a bit.")
            self.log(f"Discord: {tag} asked to join '{p.name}'")
            who_txt = ", ".join((self.links()[a].get("user") or "?") for a in appr) or "the server admins"
            return await self.ephemeral(inter, f"Asked {who_txt}. You'll be pinged here when they answer.")
        if kind in ("ok", "no"):
            if not self.may_answer(p, inter):
                return await self.ephemeral(inter, f"Only the people in **{p.name}** (with their Discord linked) "
                                                   "or a server admin can answer this.")
            self.requests.pop((p.id, who), None)
            if kind == "ok":
                self.approved[f"{p.id}:{who}"] = time.time() + 86400
                self.cfg["approved"] = {k: v for k, v in self.approved.items() if v > time.time()}
                self.save()
                await self.reply(inter, 7, {"content": f"✅ <@{who}> can join **{p.name}** - approved by <@{uid}>.",
                                            "components": [], "allowed_mentions": {"parse": []}})
                await self.followup(inter, {"content": f"<@{who}> you're in! Press the button for your invite to **{p.name}** "
                                                       "(only you can see it).",
                                            "allowed_mentions": {"users": [who]},
                                            "components": [{"type": 1, "components": [
                                                {"type": 2, "style": 1, "label": "Get my invite",
                                                 "custom_id": f"inv:{p.id}:{who}"}]}]})
                self.log(f"Discord: {tag} approved a request to join '{p.name}'")
            else:
                await self.reply(inter, 7, {"content": f"❌ <@{who}>'s request to join **{p.name}** was declined by <@{uid}>.",
                                            "components": [], "allowed_mentions": {"parse": []}})
                await self.followup(inter, {"content": f"<@{who}> sorry - your request to join **{p.name}** wasn't approved.",
                                            "allowed_mentions": {"users": [who]}})
            return
        if kind == "inv":
            if uid != who:
                return await self.ephemeral(inter, "That invite is for someone else - press **Request to join** on the project.")
            if self.approved.get(f"{p.id}:{uid}", 0) < time.time():
                return await self.ephemeral(inter, "That approval has run out - ask again with **Request to join**.")
            return await self.ephemeral(inter, self.invite_text(p))

    # ----- from the launcher -----
    def complete_link(self, code, name):
        code = "".join(c for c in str(code).upper() if c.isalnum())
        v = self.pending_links.pop(code, None)
        if not v or v[2] < time.time():
            raise ValueError("that link code is wrong or has run out - type /link in Discord for a new one")
        name = str(name or "").strip()[:40]
        if not name:
            raise ValueError("pick your name in the launcher first")
        for uid in [u for u, x in self.links().items() if (x.get("name") or "").lower() == name.lower()]:
            self.links().pop(uid)      # one Discord account per name
        self.links()[v[0]] = {"name": name, "user": v[1], "t": time.time()}
        self.save()
        self.posted = {}               # mentions in the channel change
        self.log(f"Discord: {name} linked to {v[1]}")
        return v[1]


# ============================================================================ Rich Presence (clients)
class RichPresence:
    """Talks to the Discord app on this computer (local IPC), in a thread of its own."""

    def __init__(self, log=print):
        self.log = log
        self.app_id = None
        self.want = None            # the activity we'd like shown (None = nothing)
        self.shown = "unset"
        self.last_send = 0.0
        self.conn = None
        self.next_try = 0.0
        self.lock = threading.Lock()
        self.stop = False
        self.status = "starting"       # shown in the launcher: what Rich Presence is doing
        self.last_err = ""
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def set(self, app_id, activity):
        with self.lock:
            self.app_id, self.want = (str(app_id) if app_id else None), activity

    # --- the pipe / socket ---
    @staticmethod
    def candidates():
        if os.name == "nt":
            return [rf"\\.\pipe\discord-ipc-{i}" for i in range(10)]
        base = os.environ.get("XDG_RUNTIME_DIR") or os.environ.get("TMPDIR") or os.environ.get("TMP") or "/tmp"
        out = []
        for sub in ("", "app/com.discordapp.Discord/", "snap.discord/", ".flatpak/com.discordapp.Discord/xdg-run/"):
            out += [os.path.join(base, sub + f"discord-ipc-{i}") for i in range(10)]
        return out

    def _open(self):
        self.last_err = ""
        for path in self.candidates():
            try:
                if os.name == "nt":
                    try:
                        f = open(path, "r+b", buffering=0)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        # busy (another program's turn) or refused: the \\?\ spelling, once
                        f = open(path.replace("\\\\.\\", "\\\\?\\"), "r+b", buffering=0)
                    return ("pipe", f)
                if os.path.exists(path):
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.settimeout(5)
                    s.connect(path)
                    return ("sock", s)
            except OSError as e:
                self.last_err = f"{path}: {e}"
                continue
        return None

    def _write(self, op, obj):
        data = json.dumps(obj).encode()
        frame = struct.pack("<II", op, len(data)) + data
        kind, h = self.conn
        if kind == "pipe":
            h.write(frame)
        else:
            h.sendall(frame)

    def _read(self):
        kind, h = self.conn

        def exact(n):
            buf = b""
            while len(buf) < n:
                chunk = h.read(n - len(buf)) if kind == "pipe" else h.recv(n - len(buf))
                if not chunk:
                    raise OSError("Discord closed the connection")
                buf += chunk
            return buf
        op, n = struct.unpack("<II", exact(8))
        return op, json.loads(exact(n) or b"{}")

    def _close(self):
        if self.conn:
            try:
                self.conn[1].close()
            except OSError:
                pass
        self.conn, self.shown = None, "unset"

    def loop(self):
        while not self.stop:
            time.sleep(1.0)
            with self.lock:
                app, want = self.app_id, self.want
            key = json.dumps(want, sort_keys=True) if want else ""
            if not app:
                continue
            if key == self.shown:
                if self.conn:
                    self.status = "showing" if want else "off"
                continue
            if time.time() - self.last_send < 15 and self.shown != "unset":
                continue      # Discord allows an update every 15 s
            try:
                if not self.conn:
                    if time.time() < self.next_try:
                        continue
                    self.conn = self._open()
                    if not self.conn:
                        self.next_try = time.time() + 30   # Discord isn't running: look again later
                        st = ("can't reach Discord: " + self.last_err) if self.last_err else \
                            "Discord isn't running on this computer"
                        if st != self.status:
                            self.log(f"Discord Rich Presence: {st}")
                        self.status = st
                        continue
                    self._write(0, {"v": 1, "client_id": app})
                    op, msg = self._read()
                    if msg.get("evt") != "READY":
                        raise OSError(f"Discord said {msg.get('message') or msg}")
                    self.log("Discord Rich Presence: connected")
                self._write(1, {"cmd": "SET_ACTIVITY", "nonce": secrets.token_hex(8),
                                "args": {"pid": os.getpid(), "activity": want}})
                op, res = self._read()
                if res.get("evt") == "ERROR":
                    raise ValueError(f"Discord refused it: {(res.get('data') or {}).get('message') or res}")
                self.shown, self.last_send = key, time.time()
                if self.status != ("showing" if want else "off"):
                    self.log("Discord Rich Presence: " + ("showing " + json.dumps(want.get("details")) if want else "cleared"))
                self.status = "showing" if want else "off"
            except (OSError, ValueError, struct.error) as e:
                self.status = f"error: {e}"
                self.log(f"Discord Rich Presence: {e} - trying again in 30 s")
                self._close()
                self.next_try = time.time() + 30


def activity(project, doing, here, total, since, show_project=True, art=True, image=None):
    """What Rich Presence shows: 'Playing ReaSync / In Hound Dog / Recording (2 of 5)'. The picture is
    the 'reasync' art asset if the application has one, otherwise the application's icon."""
    act = {"details": (f"In {project}" if show_project and project else "In a session")[:120],
           "state": doing,
           "timestamps": {"start": int(since * 1000)}}
    pic = image or ("reasync" if art else "")
    if pic:
        act["assets"] = {"large_image": pic, "large_text": "ReaSync - live REAPER sessions together"}
    if here:
        act["party"] = {"id": hashlib.sha1(f"reasync:{project}".encode()).hexdigest()[:24],
                        "size": [int(here), int(max(here, total or 0))]}
    return act


# The ReaSync logo (512 px): set as the Discord application's icon (what Rich Presence shows) and the
# bot's avatar, if they have none - so nobody has to upload anything in the developer portal.
LOGO_PNG_B64 = (
    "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"
)
