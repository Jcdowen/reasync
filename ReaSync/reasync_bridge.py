#!/usr/bin/env python3
"""
ReaSync bridge - the networking half of ReaSync.

Run one copy on each computer, next to REAPER running ReaSync.lua.
One person hosts, the other joins:

    python3 reasync_bridge.py host
    python3 reasync_bridge.py join K3F9QA-W2M7XR-8TZP1D     <- pairing code the host printed

The host's bridge opens the port on the router via UPnP and prints a pairing
code (address + port + random secret). Classic --password and join <ip:port>
still work.

The bridge talks to ReaSync.lua through files in <REAPER resource path>/ReaSync
(inbox/, outbox/, status.json) and to the other bridge over a single TCP
connection carrying newline-delimited JSON. Audio files referenced by synced
items are transferred automatically (skipped if the peer already has an
identical copy).

Standard library only, Python 3.8+.
"""
import argparse
import asyncio
import ssl
import base64
import contextlib
import hashlib
import io
import re
import zipfile
import hmac
import ipaddress
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

VERSION = "1.4.11"   # bump on every release: updates only ever go to a HIGHER number
PROTO = 3
DEFAULT_PORT = 9340   # (0.3 and older used 9339)

# Set only in the copy of this file that reasync_migrate.py hands to 0.3 users: after the
# update, their bridge moves to the new server and project by itself.
MIGRATE_SERVER = ""
MIGRATE_PROJECT = ""
MIGRATE_PROJECT_NAME = ""
MIGRATING = False
CHUNK = 64 * 1024   # small pieces so edits can slip in between them
TEST_CHUNK_DELAY = float(os.environ.get("REASYNC_TEST_CHUNK_DELAY") or 0)   # (tests: slow transfers down)
LINE_LIMIT = 64 * 1024 * 1024
PING_EVERY = 5.0
PEER_TIMEOUT = 30.0


def default_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "REAPER"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "REAPER"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "REAPER"
    return base / "ReaSync"


# ---------- encryption (1.4.0+) ----------
# The server speaks TLS on its usual port (and plain text to older clients). Its certificate is its own
# (made with openssl when it starts), so it isn't checked against a CA. Instead every code proved over an
# encrypted connection is tied to the certificate this client saw ("channel binding": the nonce becomes
# nonce:sha256(cert)): someone in the middle with their own certificate can't pass our proof on.
# Once a server has said it can encrypt, this PC only ever talks to it encrypted (tls_servers.json).
def _tls_file(base=None) -> Path:
    return Path(base or default_dir()) / "tls_servers.json"


def tls_known(host, port, base=None) -> bool:
    try:
        return f"{host}:{port}".lower() in json.loads(_tls_file(base).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False


def tls_remember(host, port, base=None):
    try:
        known = json.loads(_tls_file(base).read_text(encoding="utf-8"))
        if not isinstance(known, dict):
            known = {}
    except (OSError, ValueError):
        known = {}
    known[f"{host}:{port}".lower()] = time.time()
    try:
        _tls_file(base).parent.mkdir(parents=True, exist_ok=True)
        tmp = _tls_file(base).with_suffix(".tmp")
        tmp.write_text(json.dumps(known), encoding="utf-8")
        os.replace(tmp, _tls_file(base))
    except OSError:
        pass


def tls_client_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE      # (the binding below is what stops a man in the middle)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def tls_binding(ssl_object) -> str:
    """sha256 of the certificate the other end showed (the same on both sides when nobody's in between)."""
    if ssl_object is None:
        return ""
    der = ssl_object.getpeercert(binary_form=True) or b""
    return hashlib.sha256(der).hexdigest() if der else ""


def bind_nonce(nonce, binding) -> str:
    return f"{nonce}:{binding}" if binding else str(nonce)


LOG_DIR = None   # set by Bridge: <ReaSync folder>/logs  (bridge-YYYY-MM-DD.log, kept 14 days)
LOG_NAME = "bridge"
LOG_QUIET = False   # True: log to the file only (the server's command-line tools)
_log_state = {"day": None, "fh": None}


def log(*a):
    line = time.strftime("%H:%M:%S") + " " + " ".join(str(x) for x in a)
    if not LOG_QUIET:
        try:
            print(line, flush=True)
        except (OSError, ValueError):
            pass
    if LOG_DIR is None:
        return
    try:
        day = time.strftime("%Y-%m-%d")
        if day != _log_state["day"]:
            if _log_state["fh"]:
                _log_state["fh"].close()
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            _log_state["fh"] = open(LOG_DIR / f"{LOG_NAME}-{day}.log", "a", encoding="utf-8")
            _log_state["day"] = day
            cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - 14 * 86400))
            for p in LOG_DIR.glob(f"{LOG_NAME}-*.log"):
                if p.stem[len(LOG_NAME) + 1:] < cutoff:
                    p.unlink(missing_ok=True)
        _log_state["fh"].write(line + "\n")
        _log_state["fh"].flush()
    except OSError:
        pass


def log_exception(where):
    log(f"ERROR in {where}:\n" + traceback.format_exc().rstrip())


def sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class UnreadableFile(Exception):
    """A file that's there but can't be read right now (not an OSError: those mean the connection broke)."""


@contextlib.contextmanager
def reading():
    """Around reading a file to send, so a file problem is never taken for a connection problem."""
    try:
        yield
    except FileNotFoundError:
        raise
    except OSError as e:
        raise UnreadableFile(str(e)) from e


def norm(p: str) -> str:
    return os.path.normcase(os.path.abspath(p))


EDIT_OPS = {"track", "item", "marker", "tempo", "loop", "track_del", "item_del", "marker_del"}


def op_key(op):
    """Which object an edit op touches (for ordering/conflict handling), or None."""
    if not isinstance(op, dict):
        return None
    k = op.get("op")
    if k not in EDIT_OPS:
        return None
    if k in ("tempo", "loop"):
        return k
    base = k[:-4] if k.endswith("_del") else k
    rec = op.get("rec") if isinstance(op.get("rec"), dict) else {}
    ident = op.get("key") or rec.get("guid") or rec.get("key")
    return f"{base}:{ident}" if ident else None


def item_recs(ops):
    """Yield every item record inside a list of ops (incl. 'full' snapshots)."""
    for op in ops:
        if not isinstance(op, dict):
            continue
        if op.get("op") == "item" and isinstance(op.get("rec"), dict):
            yield op["rec"]
        elif op.get("op") == "full":
            for it in op.get("items") or []:
                if isinstance(it, dict):
                    yield it


PLUGIN_DIR = "ReaSync Plugins"                       # (in the session folder: FXS.T3K.DIR in ReaSync.lua)
PLUGIN_FILE = re.compile(r"t3k-[0-9a-f]{16,64}\.bin")   # TONE3000's models, named after their contents


def plugin_files(ops):
    """Names of the plugin files (TONE3000 models) the tracks in these ops use."""
    out = []
    for op in ops:
        if not isinstance(op, dict):
            continue
        recs = [op.get("rec")] if op.get("op") == "track" else op.get("tracks") if op.get("op") == "full" else None
        for rec in recs or []:
            for e in (rec.get("fx") if isinstance(rec, dict) else None) or []:
                for f in (e.get("f") if isinstance(e, dict) else None) or []:
                    n = f.get("n") if isinstance(f, dict) else None
                    if isinstance(n, str) and PLUGIN_FILE.fullmatch(n) and n not in out:
                        out.append(n)
    return out


TONE3000_KEY = "TONE3000 (needs"     # how ReaSync.lua's tracks name TONE3000 (FXS.T3K.KEY)


def plugin_label(raw) -> str:
    """A plugin's name for people: 'VST3: Pro-Q 3 (FabFilter)' -> 'Pro-Q 3'. "" for ReaSync's own effect."""
    s = re.sub(r"[\x00-\x1f]", " ", str(raw or "")).strip()[:160]
    if not s or "reasync" in s.lower() and TONE3000_KEY not in s:
        return ""
    if s.startswith(TONE3000_KEY):
        return "TONE3000"
    if s.startswith("JS:"):
        return "JS: " + s[3:].strip().replace("\\", "/")
    s = re.sub(r"^(VST3?|CLAP|AUv?3?|LV2|DX)i?: *", "", s)
    return re.sub(r"(?<=\S) *\([^()]*\)$", "", re.sub(r" *\((\d+ out|mono|\d+ch)\)$", "", s)).strip()


def merge_plugins(synced, own) -> list:
    """[{n: name, synced: bool, who: [people]}]: the synced ones first. own: {person: [names]}."""
    out = {}
    for n in synced:
        if n:
            out.setdefault(n.lower(), {"n": n, "synced": True, "who": []})
    for who, names in own.items():
        for n in names:
            e = out.setdefault(n.lower(), {"n": n, "synced": False, "who": []}) if n else None
            if e and not e["synced"] and who not in e["who"]:
                e["who"].append(who)
    for e in out.values():
        e["who"].sort(key=str.lower)
    return sorted(out.values(), key=lambda e: (not e["synced"], e["n"].lower()))


# ---------------------------------------------------------------------------
# Pairing codes:  IPv4 (4 bytes) + port (2) + secret (5)  ->  18 Crockford
# base32 chars shown as XXXXXX-XXXXXX-XXXXXX. The secret doubles as the
# session password, so the joiner needs nothing else.
# ---------------------------------------------------------------------------
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
SECRET_LEN = 5


def b32(data: bytes) -> str:
    n, bits, out = 0, 0, []
    for b in data:
        n, bits = (n << 8) | b, bits + 8
        while bits >= 5:
            bits -= 5
            out.append(CROCKFORD[(n >> bits) & 31])
    if bits:
        out.append(CROCKFORD[(n << (5 - bits)) & 31])
    return "".join(out)


def unb32(text: str) -> bytes:
    t = text.upper().replace("O", "0").replace("I", "1").replace("L", "1")
    n, bits, out = 0, 0, bytearray()
    for ch in t:
        v = CROCKFORD.find(ch)
        if v < 0:
            raise ValueError("bad character in pairing code")
        n, bits = (n << 5) | v, bits + 5
        if bits >= 8:
            bits -= 8
            out.append((n >> bits) & 255)
    return bytes(out)


def make_code(ip: str, port: int, secret: bytes) -> str:
    raw = ipaddress.IPv4Address(ip).packed + port.to_bytes(2, "big") + secret
    c = b32(raw)
    return "-".join(c[i:i + 6] for i in range(0, len(c), 6))


def parse_code(text: str):
    """Return (ip, port, password-or-None) or None if text isn't a pairing code."""
    t = "".join(ch for ch in text if ch.isalnum())
    if len(t) != 18 or "." in text or ":" in text:
        return None
    try:
        raw = unb32(t)
    except ValueError:
        return None
    if len(raw) < 6 + SECRET_LEN:
        return None
    ip = str(ipaddress.IPv4Address(raw[:4]))
    port = int.from_bytes(raw[4:6], "big")
    secret = raw[6:6 + SECRET_LEN]
    return ip, port, (b32(secret) if any(secret) else None)


PID_LEN = 3          # project number: up to 16 million projects per server
SERVER_SECRET_LEN = 8


def _alnum(text):
    return "".join(ch for ch in str(text) if ch.isalnum()).upper()


def make_server_code(ip: str, port: int, secret: bytes) -> str:
    """Server address + port + server secret -> SRV-XXXXXX-XXXXXX-XXXXXX-XXXXX.
    Everyone sets this once in the launcher; it lets them use the server and create projects."""
    c = b32(ipaddress.IPv4Address(ip).packed + port.to_bytes(2, "big") + secret[:SERVER_SECRET_LEN])
    return "SRV-" + "-".join(c[i:i + 6] for i in range(0, len(c), 6))


def parse_server_code(text: str):
    """Return (ip, port, secret_hex) or None. Also finds it inside a longer invite text."""
    for word in str(text).replace(",", " ").split():
        t = _alnum(word)
        if t.startswith("SRV") and len(t) == 26:
            try:
                raw = unb32(t[3:])
            except ValueError:
                continue
            if len(raw) >= 6 + SERVER_SECRET_LEN:
                return (str(ipaddress.IPv4Address(raw[:4])), int.from_bytes(raw[4:6], "big"),
                        raw[6:6 + SERVER_SECRET_LEN].hex())
    return None


def make_project_code(pid: int, secret: bytes) -> str:
    """Project number + secret -> XXXX-XXXX-XXXXX (valid on the server it was made on)."""
    sec = secret[:SECRET_LEN]
    pad = hashlib.sha256(sec).digest()
    mixed = bytes(a ^ b for a, b in zip(pid.to_bytes(PID_LEN, "big"), pad))   # so codes don't end in 0000
    c = b32(sec + mixed)
    return f"{c[:4]}-{c[4:8]}-{c[8:]}"


def parse_project_code(text: str):
    """Return (project_number, password) or None. Also finds it inside a longer invite text."""
    words = str(text).replace(",", " ").split()
    for word in sorted(words, key=lambda w: "-" not in w):   # codes written with dashes first
        if "." in word or ":" in word:
            continue
        t = _alnum(word)
        if len(t) != 13:
            continue
        try:
            raw = unb32(t)
        except ValueError:
            continue
        if len(raw) >= PID_LEN + SECRET_LEN:
            sec = raw[:SECRET_LEN]
            pid = bytes(a ^ b for a, b in zip(raw[SECRET_LEN:SECRET_LEN + PID_LEN], hashlib.sha256(sec).digest()))
            return int.from_bytes(pid, "big"), b32(sec)
    return None


def format_project_code(text: str) -> str:
    t = _alnum(text)
    return f"{t[:4]}-{t[4:8]}-{t[8:]}"


# "Open project" links (Discord, the dashboard): reasync://open/?p=<project code>&s=<server code>&n=<title>.
# Discord only takes https links, so its button goes to a small GitHub Pages page that passes the part
# after the # on to reasync:// (the # part never reaches GitHub). Clicking one opens the launcher.
OPEN_PAGE = "https://jcdowen.github.io/reasync/open/"


def open_link_query(project_code: str, server_code: str = "", name: str = "") -> str:
    q = [("p", project_code)] + ([("s", server_code)] if server_code else []) + ([("n", name[:80])] if name else [])
    return urllib.parse.urlencode(q, quote_via=urllib.parse.quote)


def open_link(project_code: str, server_code: str = "", name: str = "", web: bool = False) -> str:
    """reasync://open/?... (web=False), or the https page that opens it (web=True, for Discord)."""
    q = open_link_query(project_code, server_code, name)
    return (OPEN_PAGE + "#" + q) if web else ("reasync://open/?" + q)


def parse_open_link(url: str) -> dict:
    """{"project", "server", "name"} from a reasync:// link (or the https page's link). Raises ValueError."""
    u = urllib.parse.urlsplit(str(url or "").strip()[:2000])
    if u.scheme.lower() == "reasync" and u.netloc.lower() == "open":
        query = u.query
    elif (u.scheme.lower() == "https" and (u._replace(fragment="").geturl().rstrip("/") + "/") == OPEN_PAGE):
        query = u.fragment
    else:
        raise ValueError("that isn't a ReaSync link")
    q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items() if v}
    proj = q.get("p", "")
    if not parse_project_code(proj):
        raise ValueError("that ReaSync link has no project code in it")
    srv = q.get("s", "")
    if srv and not parse_server_code(srv):
        raise ValueError("that ReaSync link's server code is damaged")
    name = " ".join(str(q.get("n", "")).split())[:80]
    return {"project": format_project_code(proj), "server": srv.strip(), "name": name}


def server_address(text: str, default_port: int = 0):
    """A server code, or host / host:port -> (host, port)."""
    sc = parse_server_code(text)
    if sc:
        return sc[0], sc[1]
    h, sep, p = str(text).strip().rpartition(":")
    if sep and h and p.isdigit():
        return h, int(p)
    return str(text).strip(), default_port or DEFAULT_PORT


def lookup_public_ip(timeout=4.0):
    """Ask a public "what's my IP" service. Returns an IPv4 string or None."""
    for url in ("https://api.ipify.org", "https://ipv4.icanhazip.com", "https://checkip.amazonaws.com"):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                ip = resp.read().decode("ascii", "replace").strip()
            if isinstance(ipaddress.ip_address(ip), ipaddress.IPv4Address):
                return ip
        except (OSError, ValueError):
            continue
    return None


def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 53))   # no packet is sent; just picks the outgoing interface
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# ---------------------------------------------------------------------------
# UPnP IGD port mapping (standard library only)
# ---------------------------------------------------------------------------
class UPnPError(Exception):
    def __init__(self, code, desc):
        super().__init__(f"UPnP error {code}: {desc}")
        self.code = code


class UPnP:
    SEARCH_TARGETS = [
        "urn:schemas-upnp-org:device:InternetGatewayDevice:1",
        "urn:schemas-upnp-org:device:InternetGatewayDevice:2",
        "urn:schemas-upnp-org:service:WANIPConnection:1",
        "urn:schemas-upnp-org:service:WANIPConnection:2",
        "urn:schemas-upnp-org:service:WANPPPConnection:1",
    ]
    # LAN traffic must never go through an HTTP proxy from the environment
    _opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def __init__(self, gateway_url=None):
        self.gateway_url = gateway_url
        self.control = None
        self.service = None
        self.local_ip = None
        self.ext_port = None
        self.lease = 3600

    # --- discovery ---
    @classmethod
    def ssdp_discover(cls, timeout=3.0):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.settimeout(0.5)
        locations = []
        try:
            for st in cls.SEARCH_TARGETS:
                msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
                       f'MAN: "ssdp:discover"\r\nMX: 2\r\nST: {st}\r\n\r\n')
                sock.sendto(msg.encode(), ("239.255.255.250", 1900))
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                try:
                    data, _ = sock.recvfrom(4096)
                except socket.timeout:
                    continue
                for line in data.decode("latin-1").split("\r\n"):
                    k, _, v = line.partition(":")
                    if k.strip().lower() == "location":
                        loc = v.strip()
                        if loc and loc not in locations:
                            locations.append(loc)
        finally:
            sock.close()
        return locations

    def _http(self, url, data=None, headers=None, timeout=5):
        req = urllib.request.Request(url, data=data, headers=headers or {})
        with self._opener.open(req, timeout=timeout) as resp:
            return resp.read()

    def _find_service(self, location):
        root = ET.fromstring(self._http(location, timeout=4))
        base = location
        for el in root.iter():
            if el.tag.endswith("URLBase") and (el.text or "").strip():
                base = el.text.strip()
        found = {}
        for svc in root.iter():
            if not svc.tag.endswith("service"):
                continue
            stype = ctl = None
            for ch in svc:
                if ch.tag.endswith("serviceType"):
                    stype = (ch.text or "").strip()
                elif ch.tag.endswith("controlURL"):
                    ctl = (ch.text or "").strip()
            if stype and ctl and ("WANIPConnection" in stype or "WANPPPConnection" in stype):
                found[stype] = urllib.parse.urljoin(base, ctl)
        for pref in ("WANIPConnection:2", "WANIPConnection:1", "WANPPPConnection:1"):
            for stype, ctl in found.items():
                if stype.endswith(pref):
                    return stype, ctl
        return None

    def _local_ip_for(self, url):
        host = urllib.parse.urlparse(url).hostname
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((host, 1900))
            return s.getsockname()[0]
        finally:
            s.close()

    def connect(self):
        locations = [self.gateway_url] if self.gateway_url else self.ssdp_discover()
        if not locations:
            raise UPnPError("-", "no UPnP router found on the network (is UPnP enabled on the router?)")
        last_err = None
        for loc in locations:
            try:
                svc = self._find_service(loc)
            except (OSError, ET.ParseError, ValueError) as e:
                last_err = e
                continue
            if svc:
                self.service, self.control = svc
                self.local_ip = self._local_ip_for(self.control)
                return
        raise UPnPError("-", f"router found but it offers no port-mapping service ({last_err or 'no WAN service'})")

    # --- SOAP ---
    def soap(self, action, args=()):
        body = ('<?xml version="1.0"?>'
                '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
                f'<u:{action} xmlns:u="{self.service}">'
                + "".join(f"<{k}>{xml_escape(str(v))}</{k}>" for k, v in args)
                + f"</u:{action}></s:Body></s:Envelope>")
        headers = {"Content-Type": 'text/xml; charset="utf-8"',
                   "SOAPAction": f'"{self.service}#{action}"'}
        try:
            raw = self._http(self.control, body.encode("utf-8"), headers)
        except urllib.error.HTTPError as e:
            text = e.read()
            code = desc = None
            try:
                for el in ET.fromstring(text).iter():
                    if el.tag.endswith("errorCode"):
                        code = (el.text or "").strip()
                    elif el.tag.endswith("errorDescription"):
                        desc = (el.text or "").strip()
            except ET.ParseError:
                pass
            raise UPnPError(code or e.code, desc or e.reason)
        out = {}
        for el in ET.fromstring(raw).iter():
            tag = el.tag.split("}")[-1]
            if tag.startswith("New"):
                out[tag] = (el.text or "").strip()
        return out

    def external_ip(self):
        return self.soap("GetExternalIPAddress").get("NewExternalIPAddress", "")

    def _add(self, ext, internal, lease):
        self.soap("AddPortMapping", [
            ("NewRemoteHost", ""), ("NewExternalPort", ext), ("NewProtocol", "TCP"),
            ("NewInternalPort", internal), ("NewInternalClient", self.local_ip),
            ("NewEnabled", 1), ("NewPortMappingDescription", "ReaSync"),
            ("NewLeaseDuration", lease)])

    def _mapping_is_ours(self, ext, internal):
        try:
            e = self.soap("GetSpecificPortMappingEntry", [
                ("NewRemoteHost", ""), ("NewExternalPort", ext), ("NewProtocol", "TCP")])
        except UPnPError:
            return False
        return e.get("NewInternalClient") == self.local_ip and str(e.get("NewInternalPort")) == str(internal)

    def map_port(self, internal, tries=10):
        """Map an external TCP port to us. Returns the external port used."""
        for ext in range(internal, internal + tries):
            for lease in ((self.lease, 0) if self.lease else (0,)):
                try:
                    self._add(ext, internal, lease)
                    self.lease, self.ext_port = lease, ext
                    return ext
                except UPnPError as e:
                    if str(e.code) == "725":      # OnlyPermanentLeasesSupported
                        continue
                    if str(e.code) == "718":      # ConflictInMappingEntry
                        if self._mapping_is_ours(ext, internal):
                            self.lease, self.ext_port = lease, ext
                            if lease:
                                self._add(ext, internal, lease)   # refresh the lease
                            return ext
                        break                     # taken by another device: try next port
                    raise
        raise UPnPError("718", f"external ports {internal}-{internal + tries - 1} are all taken")

    def renew(self, internal):
        if self.ext_port is not None:
            self._add(self.ext_port, internal, self.lease)

    def unmap(self):
        if self.ext_port is None:
            return
        try:
            self.soap("DeletePortMapping", [
                ("NewRemoteHost", ""), ("NewExternalPort", self.ext_port), ("NewProtocol", "TCP")])
        except (UPnPError, OSError):
            pass
        self.ext_port = None


def public_ip_problem(ip: str):
    """Explain why an address handed out by the router is not reachable from the internet."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return "router did not report a public IP"
    if a in ipaddress.ip_network("100.64.0.0/10"):
        return "your ISP uses carrier-grade NAT (CGNAT)"
    if a.is_private or a.is_loopback or a.is_link_local or a.is_unspecified:
        return "your router is itself behind another router (double NAT)"
    return None


# ---------------------------------------------------------------------------
# Updates from the host: only these files, only to a host that proved it knows
# the pairing code, never to an older version, always checksummed.
# ---------------------------------------------------------------------------
UPDATE_FILES = ["ReaSync.lua", "reasync_bridge.py", "reasync_launcher.py",
                "ReaSync - Toggle rehearsal on selected tracks.lua", "ReaSync - Undo my last change.lua",
                "ReaSync - Redo my last change.lua", "ReaSync.bat", "README.md",
                "reasync_panel.lua", "ReaSync - Chat & progress.lua", "ReaSync - Rehearsal.lua",
                "reasync_logo.png", "reasync.ico", "reasync_discord.py", "ReaSync.exe"]


def _no_exe_marker(version):
    return default_dir() / f".no_exe_{version}"


def platform_files():
    """The UPDATE_FILES this computer needs. ReaSync.exe (the launcher window) only on Windows, and not
    if this version's release turned out not to have it (else every check would fetch it again)."""
    skip_exe = os.name != "nt" or _no_exe_marker(VERSION).exists()
    return [n for n in UPDATE_FILES if not (skip_exe and n.lower().endswith(".exe"))]


def replace_file(dst: Path, data: bytes):
    """Write a file in place. A running program (ReaSync.exe) can't be overwritten on Windows, but it can
    be renamed: then the old one is moved to <name>.old first (removed the next time it starts)."""
    tmp = dst.with_name(dst.name + ".new")
    tmp.write_bytes(data)
    try:
        os.replace(tmp, dst)
    except PermissionError:
        if not dst.name.lower().endswith(".exe"):
            raise
        old = dst.with_name(dst.name + ".old")
        try:
            old.unlink()
        except OSError:
            pass
        os.replace(dst, old)
        os.replace(tmp, dst)


# Where updates come from: the official GitHub release of the version the server names. The server
# only says which version; the files always come from GitHub over HTTPS, never from the server.
UPDATE_REPO = "Jcdowen/reasync"
UPDATE_URL = "https://github.com/{repo}/releases/download/v{version}/ReaSync-{version}-client.zip"
MAX_UPDATE_DOWNLOAD = 64 * 1024 * 1024


def update_url(version) -> str:
    v = str(version or "")
    if not re.fullmatch(r"\d{1,4}(\.\d{1,4}){1,3}", v):   # (it goes into a URL: numbers and dots only)
        raise ValueError(f"not a version number: {v[:20]!r}")
    return (os.environ.get("REASYNC_UPDATE_URL") or UPDATE_URL).format(repo=UPDATE_REPO, version=v)


def windows_download(url, limit, timeout=300) -> bytes:
    """Download over HTTPS with Windows' own curl.exe. It checks certificates just as strictly as Python,
    but the way Windows does: Windows only stores a root certificate once one of its own programs needs it,
    and fetches it then. Python only sees the ones already stored, so on some PCs it can't check GitHub's."""
    curl = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "curl.exe"
    r = subprocess.run([str(curl), "-q", "--silent", "--show-error", "--fail", "--location", "--max-redirs", "5",
                        "--proto", "=https", "--proto-redir", "=https", "--max-filesize", str(limit),
                        "--connect-timeout", "20", "--max-time", str(timeout),
                        "--user-agent", f"ReaSync/{VERSION} updater", "--url", url],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout + 15,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode:
        err = r.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ConnectionError(err[0][:300] if err else f"curl error {r.returncode}")
    return r.stdout


def fetch_release(version, wanted=None) -> dict:
    """Download ReaSync <version>'s client zip from its GitHub release and return {name: bytes} for
    ReaSync's own files in it (UPDATE_FILES), after checking it really is that version."""
    wanted = set(UPDATE_FILES if wanted is None else wanted)
    url = update_url(version)
    official = not os.environ.get("REASYNC_UPDATE_URL")   # (tests point it at a local copy)
    if official and not url.startswith("https://"):
        raise ValueError("updates only come over HTTPS")
    req = urllib.request.Request(url, headers={"User-Agent": f"ReaSync/{VERSION} updater"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            if official and not r.geturl().startswith("https://"):
                raise ValueError("GitHub redirected the download away from HTTPS")
            data = r.read(MAX_UPDATE_DOWNLOAD + 1)
    except urllib.error.HTTPError as e:
        raise ConnectionError(f"GitHub has no ReaSync {version} release ({e.code})" if e.code == 404
                              else f"GitHub said {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        why = getattr(e, "reason", e)
        if not (os.name == "nt" and official and isinstance(why, ssl.SSLCertVerificationError)):
            raise ConnectionError(f"couldn't reach GitHub: {why}") from None
        log(f"Python couldn't check GitHub's certificate ({why}); downloading with Windows instead")
        try:
            data = windows_download(url, MAX_UPDATE_DOWNLOAD)
        except (OSError, subprocess.SubprocessError) as e2:   # (ConnectionError is an OSError)
            raise ConnectionError("couldn't check GitHub's certificate. Check that this PC's date and time are right, "
                                  f"then try again. ({why}; Windows: {e2})") from None
    if len(data) > MAX_UPDATE_DOWNLOAD:
        raise ValueError("the download is too big")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        files = {}
        for info in z.infolist():
            name = info.filename[len("ReaSync/"):] if info.filename.startswith("ReaSync/") else None
            if name in wanted and info.file_size <= 32 * 1024 * 1024:
                files[name] = z.read(info)
    except zipfile.BadZipFile:
        raise ValueError("the download isn't a ReaSync release zip") from None
    bridge = files.get("reasync_bridge.py", b"").decode("utf-8", "replace")
    m = re.search(r'^VERSION = "([^"]+)"', bridge, re.M)
    if not m or m.group(1) != str(version):
        raise ValueError(f"the GitHub download isn't ReaSync {version}")
    if "ReaSync.exe" in wanted and "ReaSync.exe" not in files and os.name == "nt":
        try:   # (that release has no launcher window: don't count it as missing from now on)
            default_dir().mkdir(parents=True, exist_ok=True)
            _no_exe_marker(version).write_text("", encoding="utf-8")
        except OSError:
            pass
    return files


def install_dir() -> Path:
    return Path(os.path.abspath(__file__)).parent


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def package_manifest(folder: Path):
    out = []
    for name in UPDATE_FILES:
        p = folder / name
        if p.is_file():
            data = p.read_bytes()
            out.append({"name": name, "size": len(data), "sha256": sha256_bytes(data)})
    return out


def build_id(manifest) -> str:
    h = hashlib.sha256()
    for f in manifest:
        h.update(f["name"].encode() + b"\0" + f["sha256"].encode())
    return h.hexdigest()[:12]


REAPER_CHECK_EVERY, REAPER_GONE_AFTER = 2, 2   # seconds: how the bridge notices REAPER was closed (or crashed)
MAX_RECEIVE_FILE = 16 * 1024 ** 3   # biggest single file this computer takes from anyone
MIN_FREE_DISK = 2 * 1024 ** 3       # never fill the disk below this
MAX_INCOMING = 16


def receive_problem(folder, size, receiving, max_size=MAX_RECEIVE_FILE, min_free=MIN_FREE_DISK,
                    max_incoming=MAX_INCOMING):
    """Why a file offer must be refused (None if it's fine): too big, too many at once, or the disk is full."""
    if size < 0 or size > max_size:
        return f"too big ({size / 1e9:.1f} GB)"
    if receiving >= max_incoming:
        return "too many files at once"
    try:
        free = shutil.disk_usage(str(folder)).free
    except OSError:
        return None
    if free - size < min_free:
        return f"not enough free disk space ({free / 1e9:.1f} GB free)"
    return None


def reaper_process_running():
    """True/False: is REAPER running on this computer? None when it can't be told."""
    try:
        if os.name == "nt":
            out = subprocess.run(["tasklist", "/fi", "imagename eq reaper.exe", "/nh"], capture_output=True,
                                 timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            return b"reaper.exe" in out.lower()
        name = "REAPER" if sys.platform == "darwin" else "reaper"
        return subprocess.run(["pgrep", "-x", name], capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return None


def update_sig(key: bytes, cnonce, version, build, files) -> str:
    """Signs an update offer for one connection (the client's cnonce), so nobody on the network path
    can swap the file list: the files themselves are then checked against its sha256s."""
    body = json.dumps({"v": str(version), "b": str(build),
                       "f": [[str(f.get("name")), int(f.get("size") or 0), str(f.get("sha256"))]
                             for f in files if isinstance(f, dict)]}, separators=(",", ":"), sort_keys=True)
    return hmac.new(key, ("update:" + str(cnonce) + ":" + body).encode(), hashlib.sha256).hexdigest()


def update_sig_ok(key: bytes, cnonce, msg, sig_field="sig") -> bool:
    try:
        want = update_sig(key, cnonce, msg.get("version"), msg.get("build"), msg.get("files") or [])
    except (TypeError, ValueError):
        return False
    return bool(cnonce) and hmac.compare_digest(str(msg.get(sig_field, "")), want)


def version_tuple(v) -> tuple:
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return (0,)


def run_elevated(file, params, cwd=None):
    """Windows: run a program as administrator (Windows shows its permission prompt) and wait.
    Returns its exit code, or None if the prompt was declined."""
    import ctypes
    from ctypes import wintypes

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
                    ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                    ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                    ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                    ("dwHotKey", wintypes.DWORD), ("hIconOrMonitor", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]
    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = 0x40   # SEE_MASK_NOCLOSEPROCESS: so we can wait for it
    info.lpVerb, info.lpFile, info.lpParameters, info.lpDirectory = "runas", file, params, cwd
    info.nShow = 0      # hidden window
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info)):
        return None     # declined (or couldn't start)
    ctypes.windll.kernel32.WaitForSingleObject(info.hProcess, 0xFFFFFFFF)
    code = wintypes.DWORD()
    ctypes.windll.kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
    ctypes.windll.kernel32.CloseHandle(info.hProcess)
    return code.value


ELEVATED_COPY_PS1 = r"""param([string]$Src, [string]$Dst, [string]$Ver)
$ErrorActionPreference = 'Stop'
Get-ChildItem -LiteralPath $Src -File | ForEach-Object {
    $to = Join-Path $Dst $_.Name
    if ($_.Name -like '*.exe' -and (Test-Path -LiteralPath $to)) {   # (a running program can be renamed, not overwritten)
        Remove-Item -LiteralPath ($to + '.old') -Force -ErrorAction SilentlyContinue
        Move-Item -LiteralPath $to -Destination ($to + '.old') -Force
    }
    Copy-Item -LiteralPath $_.FullName -Destination $to -Force
}
$k = 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\ReaSync'
if (Test-Path $k) { Set-ItemProperty -Path $k -Name DisplayVersion -Value $Ver }
exit 0
"""


def folder_writable(folder: Path) -> bool:
    probe = folder / f".write_test_{os.getpid()}"
    try:
        probe.write_bytes(b"")
        probe.unlink()
        return True
    except OSError:
        return False


def restart_self():
    """Start the (new) bridge with the same arguments and end this one."""
    args = [sys.executable, os.path.abspath(sys.argv[0])] + sys.argv[1:]
    sys.stdout.flush()
    if os.name == "nt":
        subprocess.Popen(args)   # same console window
        os._exit(0)
    os.execv(sys.executable, args)


def file_key(path) -> str:
    return os.path.normcase(Path(str(path).replace("\\", "/")).name)


class FileUse:
    """Which audio files the project's items use (by file name), followed from the edits going past.
    A file whose every item was deleted (e.g. its track) is 'dropped': sending it stops. If an undo
    brings an item back, the file is used again and goes out as normal."""
    def __init__(self):
        self.by_item, self.users, self.seen = {}, {}, set()

    def apply(self, ops):
        for op in ops or []:
            if not isinstance(op, dict):
                continue
            k = op.get("op")
            if k == "full":
                self.by_item.clear()
                self.users.clear()
                for it in op.get("items") or []:
                    if isinstance(it, dict):
                        self._set(it)
            elif k == "item" and isinstance(op.get("rec"), dict):
                self._set(op["rec"])
            elif k == "item_del" and op.get("key"):
                self._drop(str(op["key"]))

    def _set(self, rec):
        g = rec.get("guid")
        if not g:
            return
        self._drop(g)
        if rec.get("kind") == "audio" and rec.get("path"):
            n = file_key(rec["path"])
            self.by_item[g] = n
            self.users.setdefault(n, set()).add(g)
            self.seen.add(n)

    def _drop(self, g):
        n = self.by_item.pop(g, None)
        if n:
            u = self.users.get(n)
            if u is not None:
                u.discard(g)
                if not u:
                    del self.users[n]

    def dropped(self, path) -> bool:
        n = file_key(path)
        return n in self.seen and n not in self.users


class Peer:
    """One connected person. On the host there can be many; a joiner has one (the host)."""

    def __init__(self, pid, name, reader, writer):
        self.pid, self.name = pid, name
        self.reader, self.writer = reader, writer
        self.queue = asyncio.Queue()   # edit lane: ops lists waiting to be sent to this peer
        self.file_queue = asyncio.Queue()  # file lane: paths waiting to be sent (never blocks edits)
        self.out_xfer = None           # file being sent right now: {name, size, done, t0}
        self.lock = asyncio.Lock()
        self.sent_files = set()        # (path, size, mtime) already offered to this peer
        self.recv_paths = {}           # their path -> our local copy
        self.incoming = {}             # transfer id -> dict
        self.offer_waiters = {}        # transfer id -> Future[bool]
        self.latency_ms = None
        self.last_rx = time.monotonic()
        self.alive = True
        self.in_flight = set()         # file names queued or being sent to this peer

    async def send(self, msg):
        if not self.alive:
            raise ConnectionError("peer gone")
        data = (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        async with self.lock:
            self.writer.write(data)
            await self.writer.drain()
        self.tx_bytes = getattr(self, "tx_bytes", 0) + len(data)
        self.tx_msgs = getattr(self, "tx_msgs", 0) + 1


class Bridge:
    def __init__(self, args):
        self.args = args
        self.dir = (Path(args.dir).expanduser() if args.dir else default_dir()).resolve()
        self.inbox = self.dir / "inbox"
        self.outbox = self.dir / "outbox"
        self.media = self.dir / "media"
        self.status_file = self.dir / "status.json"
        for d in (self.dir, self.inbox, self.outbox, self.media):
            d.mkdir(parents=True, exist_ok=True)
        global LOG_DIR
        LOG_DIR = self.dir / "logs"
        for d in (self.inbox, self.outbox):
            for p in d.iterdir():
                try:
                    p.unlink()
                except OSError:
                    pass

        self.role = args.mode
        self.name = args.name or socket.gethostname()
        self.code = None
        self.code_secret = bytes(SECRET_LEN)
        if self.role == "host" and not args.password:
            key = self.dir / "pairing.key"
            try:
                sec = bytes.fromhex(key.read_text().strip())
                assert len(sec) == SECRET_LEN and any(sec)
            except (OSError, ValueError, AssertionError):
                sec = secrets.token_bytes(SECRET_LEN)
                key.write_text(sec.hex())
            self.code_secret = sec
            args.password = b32(sec)
        self.password = (args.password or "").encode()
        self.max_file = int(args.max_file_mb * 1024 * 1024)
        self.send_media = not args.no_media
        self.max_peers = getattr(args, "max_peers", 1) or 1

        self.peers = {}            # pid -> Peer, in join order
        self.next_pid = 0
        self.session = 0
        self.file_origin = {}      # norm(local path) -> pid it was received from (never send back)
        self.file_use = FileUse()  # which files the items use: a file nobody uses any more isn't sent
        self.my_pid = None         # joiner: our id on the host (to spot our own echoes)
        self.delivered = []        # host: (inbox seq, keys) of peer edits our REAPER may not have applied yet
        self.lua_seen = 0
        self.blocked_logged = set()
        self.wanted = {}           # host: file name -> set of peer ids waiting for it
        self.need_seen = {}        # (who, name) -> last time we acted on a request
        self.in_seq = 0
        self.public = None
        self.upnp_state = "off"
        self.upnp = None
        self.manifest = package_manifest(install_dir())
        self.build = build_id(self.manifest)
        self.host_verified = False     # joiner: the host proved it knows the pairing code
        self.project_name = None
        self.error = None
        self.display_name = None
        # Discord Rich Presence: what this person is doing, shown in their Discord
        self.discord_app, self.members, self.joined_at = "", 0, time.time()
        self.my_pres, self.my_act_at, self.others_seen = {}, 0.0, {}
        self.rpc, self.rpc_next, self.rpc_prefs = None, 0.0, (None, {})
        self.update = None             # joiner: {"state", "version", "from", ...}
        self.update_files = {}
        self.peer_hello = {}           # host: pid -> the joiner's hello (version/build)

    # ---------- status for the Lua side ----------
    def write_status(self):
        peers = list(self.peers.values())
        lat = [p.latency_ms for p in peers if p.latency_ms is not None]
        st = {
            "t": time.time(), "version": VERSION, "role": self.role,
            "rich_presence": getattr(self, "rpc_status", ""),
            "connected": bool(peers), "peer": ", ".join(p.name for p in peers) or None,
            "peers": len(peers), "max_peers": self.max_peers,
            "session": self.session, "latency_ms": max(lat) if lat else None,
            "port": self.args.port,
            "target": f"{self.args.address}:{self.args.port}" if self.role == "join" else None,
            "public": self.public, "upnp": self.upnp_state, "code": self.code, "you": self.my_pid,
            "build": self.build,
            "project_code": getattr(self.args, "code", None), "project_name": self.project_name,
            "server_code": (getattr(self.args, "server", "") if parse_server_code(getattr(self.args, "server", "") or "") else None),
            "server": getattr(self.args, "project", None) is not None, "error": self.error, "project_id": getattr(self.args, "project", None),
            "name": self.display_name or self.name,
            "update": ({k: v for k, v in self.update.items() if k != "manifest"} if self.update else None),
            "left": bool(getattr(self, "left", None)), "pid": os.getpid(),
            "encrypted": bool(getattr(self, "_said_tls", False)),
            "transfers_paused": bool(getattr(self, "xfer_paused", False)),
            "full_res": self.full_res(),
            "transfers": self.transfers(), "backlog": {p.name: {"files": p.file_queue.qsize(), "edits": p.queue.qsize()}
                                                       for p in peers},
        }
        tmp = self.status_file.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(st), encoding="utf-8")
            os.replace(tmp, self.status_file)
        except OSError:
            pass

    def transfers(self):
        """Files moving right now, with progress and speed, for the ReaSync window."""
        now, out = time.monotonic(), []
        for p in self.peers.values():
            x = p.out_xfer
            if x:
                el = max(now - x["t0"], 0.05)
                out.append({"dir": "out", "peer": p.name, "name": x["name"], "size": x["size"],
                            "done": x["done"], "rate": 0 if x.get("waiting") or x.get("paused") else x["done"] / el,
                            "paused": bool(x.get("paused")),
                            "queued": p.file_queue.qsize(), "waiting": bool(x.get("waiting"))})
            elif p.file_queue.qsize():
                out.append({"dir": "out", "peer": p.name, "name": "", "size": 0, "done": 0, "rate": 0,
                            "queued": p.file_queue.qsize()})
            for inc in p.incoming.values():
                el = max(now - inc["t0"], 0.05)
                out.append({"dir": "in", "peer": p.name, "name": inc["final"].name, "size": inc["size"],
                            "done": inc["done"], "rate": inc["done"] / el})
        return out

    async def status_loop(self):
        # Only ONE bridge per REAPER: the newest one takes over and any older one stops. (Two at once
        # both answer REAPER - e.g. two different projects - and everything flickers between them.)
        owner = self.dir / "bridge_owner.json"
        me = f"{os.getpid()}-{time.time_ns()}"
        tmp = owner.with_suffix(".tmp")
        tmp.write_text(json.dumps({"id": me, "pid": os.getpid(), "project": getattr(self.args, "code", None)}), encoding="utf-8")
        os.replace(tmp, owner)
        while True:
            try:
                cur = json.loads(owner.read_text(encoding="utf-8")).get("id")
            except (OSError, ValueError):
                cur = me
            if cur != me:
                log("another ReaSync bridge has started (the launcher opened a project) - this one stops")
                for p in list(self.peers.values()):
                    try:
                        p.writer.close()
                    except OSError:
                        pass
                os._exit(0)
            await self.read_transfer_settings()
            self.write_status()
            try:
                self.update_rich_presence()
            except Exception as e:   # (Rich Presence is a nicety: never let it stop the bridge)
                log(f"Rich Presence: {e!r}")
                self.rpc_next = time.time() + 60
            await asyncio.sleep(0.5)

    async def read_transfer_settings(self):
        """transfer.json, written by the launcher: {"paused": bool, "up_kbps": KB/s (0 = no limit)}."""
        try:
            t = json.loads((self.dir / "transfer.json").read_text(encoding="utf-8"))
            paused, up = bool(t.get("paused")), max(0, int(t.get("up_kbps") or 0))
        except (OSError, ValueError, TypeError, AttributeError):
            paused, up = False, 0
        self.up_limit = up * 1024
        if paused != getattr(self, "xfer_paused", False):
            self.xfer_paused = paused
            log("transfers paused" if paused else "transfers resumed")
            self.need_seen.clear()   # (so REAPER's next request after resuming goes straight out)
            if paused:   # stop what's coming in (it starts again from the beginning on resume)
                for peer in list(self.peers.values()):
                    for fid, inc in list(peer.incoming.items()):
                        peer.incoming.pop(fid, None)
                        try:
                            inc["fh"].close()
                        except OSError:
                            pass
                        inc["part"].unlink(missing_ok=True)
                        log(f"paused: stopped downloading {inc['final'].name} ({inc['done'] / 1e6:.1f} MB had arrived)")
                        try:
                            await peer.send({"type": "file_stop", "id": fid})
                        except (ConnectionError, OSError):
                            pass

    def update_rich_presence(self):
        now = time.time()
        if now < self.rpc_next:
            return
        self.rpc_next = now + 2
        try:
            import reasync_discord as rd
        except ImportError:
            self.rpc_next = now + 3600
            return
        # the launcher's switches (launcher.json, next to this bridge's files)
        cfgf = self.dir / "launcher.json"
        try:
            mt = cfgf.stat().st_mtime
            if mt != self.rpc_prefs[0]:
                self.rpc_prefs = (mt, json.loads(cfgf.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
        prefs = self.rpc_prefs[1]
        why = ("switched off" if not prefs.get("discord_presence", True)
               else "waiting for the server" if not self.peers
               else "the server has no Discord bot set up (dashboard > Discord)" if not self.discord_app
               else "" if self.role == "join" else "only with a ReaSync server")
        if why:
            if why != getattr(self, "rpc_status", ""):
                log(f"Discord Rich Presence: {why}")
            self.rpc_status = why
            if self.rpc:
                self.rpc.set(self.discord_app, None)
            return
        if self.rpc is None:
            self.rpc = rd.RichPresence(log)
        p = self.my_pres
        doing = ("Recording" if p.get("rec") else "Playing back" if p.get("play")
                 else "Editing" if now - self.my_act_at < 90 else "In the session")
        here = 1 + sum(1 for t in self.others_seen.values() if now - t < 30)
        self.rpc.set(self.discord_app, rd.activity(self.project_name, doing, here, self.members, self.joined_at,
                                                   prefs.get("discord_show_project", True),
                                                   getattr(self, "discord_art", False), getattr(self, "discord_image", "")))
        self.rpc_status = self.rpc.status

    # ---------- wire helpers ----------
    @staticmethod
    async def send_raw(writer, msg):
        writer.write((json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8"))
        await writer.drain()

    @staticmethod
    async def recv_raw(reader, timeout=10.0):
        line = await asyncio.wait_for(reader.readline(), timeout)
        if not line:
            raise ConnectionError("connection closed")
        return json.loads(line)

    def mac(self, nonce: str) -> str:
        return hmac.new(self.password, nonce.encode(), hashlib.sha256).hexdigest()

    # ---------- Lua -> peers ----------
    def route(self, ops, to=None, origin=None):
        """Queue ops for the right peers.

        The host orders every edit: it relays each joiner's edits to all the others
        and echoes the edit ops back to the sender, so everyone applies the same
        edits in the same order."""
        peers = list(self.peers.values())
        if to and to != "*":
            targets = [self.peers[to]] if to in self.peers else peers[:1] if self.role == "join" else []
            for p in targets:
                p.queue.put_nowait((ops, origin))
            return
        if self.role == "host" and any(isinstance(op, dict) and op.get("op") == "request_full" for op in ops):
            if peers:
                peers[0].queue.put_nowait((ops, origin))  # host pulling: ask the longest-connected peer
            return
        for p in peers:
            if p.pid == origin:
                echo = [op for op in ops if op_key(op)]
                if echo:
                    p.queue.put_nowait((echo, origin))
            else:
                p.queue.put_nowait((ops, origin))

    async def pump_outbox(self):
        while True:
            await asyncio.sleep(0.03)
            try:
                files = sorted(p for p in self.outbox.iterdir() if p.suffix == ".json")
            except OSError:
                continue
            for p in files:
                try:
                    data = p.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    break  # probably still being renamed; retry next pass
                try:
                    p.unlink()
                except OSError:
                    pass
                if not self.peers:
                    continue  # nobody connected: drop, a full sync happens on connect
                try:
                    msg = json.loads(data)
                    ops = msg.get("ops", [])
                except (json.JSONDecodeError, AttributeError):
                    log("ignoring malformed outbox file", p.name)
                    continue
                for op in ops:
                    if isinstance(op, dict) and op.get("op") in ("rec", "presence", "mixmode", "error_report", "chat"):
                        op["user"] = self.name
                    if isinstance(op, dict) and op.get("op") == "presence":
                        if op.get("actn") != self.my_pres.get("actn"):
                            self.my_act_at = time.time()
                        self.my_pres = op
                leave = next((op for op in ops if isinstance(op, dict) and op.get("op") == "_leave"), None)
                if leave is not None:
                    await self.leave_session(leave)
                    ops = [op for op in ops if not (isinstance(op, dict) and op.get("op") == "_leave")]
                    if not ops:
                        continue
                fr = next((op for op in ops if isinstance(op, dict) and op.get("op") == "_full_res"), None)
                if fr is not None:
                    await self.set_full_res(bool(fr.get("on")))
                    ops = [op for op in ops if not (isinstance(op, dict) and op.get("op") == "_full_res")]
                    if not ops:
                        continue
                if any(isinstance(op, dict) and op.get("op") == "_update" for op in ops):
                    self.start_update()
                    ops = [op for op in ops if not (isinstance(op, dict) and op.get("op") == "_update")]
                    if not ops:
                        continue
                need = [n for op in ops if isinstance(op, dict) and op.get("op") == "need_media"
                        for n in (op.get("names") or [])]
                if need:
                    if not getattr(self, "xfer_paused", False):
                        self.handle_need(need, None)
                    ops = [op for op in ops if not (isinstance(op, dict) and op.get("op") == "need_media")]
                    if not ops:
                        continue
                self.scrub_paths(ops)
                self.file_use.apply(ops)
                if self.role == "host":
                    ops = self.drop_lost_races(ops, msg.get("seen"))
                    if not ops:
                        continue
                self.route(ops, to=msg.get("to"), origin="host" if self.role == "host" else self.my_pid)

    def drop_lost_races(self, ops, seen):
        """Host only. Our REAPER made these edits having applied peer messages up to
        `seen`. A peer edit to the same object delivered after that was already
        relayed to everyone and will also overwrite ours locally, so ours lost the
        race: drop it, and everyone ends up with the peer's version."""
        try:
            seen = int(seen)
        except (TypeError, ValueError):
            return ops
        if seen < self.lua_seen:      # ReaSync.lua restarted
            self.delivered.clear()
        self.lua_seen = seen
        self.delivered = [(q, k) for q, k in self.delivered if q > seen]
        if not self.delivered:
            return ops
        newer = set().union(*(k for _, k in self.delivered))
        return [op for op in ops if op_key(op) not in newer]

    async def ops_sender(self, peer: Peer):
        """Edit lane: never waits for files, only ever for this one peer's connection."""
        try:
            while True:
                ops, origin = await peer.queue.get()
                if self.send_media:
                    self.queue_media_for(peer, ops)
                await peer.send({"type": "ops", "ops": ops, "origin": origin})
        except (ConnectionError, OSError) as e:
            if peer.alive:
                log(f"send to {peer.name} failed: {e}")
                peer.writer.close()

    async def file_sender(self, peer: Peer):
        """File lane: sends files in small chunks; edits interleave between chunks."""
        try:
            while True:
                path_s = await peer.file_queue.get()
                p = Path(path_s)
                try:
                    with reading():
                        size = p.stat().st_size
                    await self.send_file(peer, p, path_s, size)
                except FileNotFoundError:
                    pass
                except UnreadableFile as e:   # (in use, or a bad disk: that file waits, the connection doesn't care)
                    if path_s not in self.blocked_logged:
                        self.blocked_logged.add(path_s)
                        log(f"couldn't read {p.name}: {e} - trying again every now and then")
                    peer.sent_files = {k for k in peer.sent_files if k[0] != path_s}
                    asyncio.get_running_loop().call_later(
                        15, lambda s=path_s: self.queue_file(peer, s) if peer.alive else None)
                finally:
                    peer.in_flight.discard(p.name)
        except (ConnectionError, OSError) as e:
            if peer.alive:
                log(f"file send to {peer.name} failed: {e}")
                peer.writer.close()

    def queue_file(self, peer: Peer, path_s: str):
        name = Path(path_s).name
        if name in peer.in_flight:
            return
        peer.in_flight.add(name)
        peer.file_queue.put_nowait(path_s)

    def scrub_paths(self, ops, quiet=False):
        """Never reveal or offer files outside the shared folder: their path becomes a bare name.
        (quiet: ops from a peer carry *their* paths, which don't exist here - nothing to report.)"""
        for rec in item_recs(ops):
            p = rec.get("path")
            if isinstance(p, str) and p and not self.may_send(p):
                if not quiet and p not in self.blocked_logged:
                    self.blocked_logged.add(p)
                    log(f"not sharing {Path(p).name}: it's outside the shared folder")
                rec["path"] = Path(p.replace("\\", "/")).name

    def queue_media_for(self, peer: Peer, ops):
        """Put the audio files (and TONE3000 models) these ops refer to on the peer's file lane."""
        paths = [rec["path"] for rec in item_recs(ops) if rec.get("kind") == "audio" and rec.get("path")]
        for path_s in paths + [str(self.media_dir() / PLUGIN_DIR / n) for n in plugin_files(ops)]:
            if not self.may_send(path_s):
                continue
            if self.file_origin.get(norm(path_s)) == peer.pid:
                continue  # they sent us this file
            p = Path(path_s)
            try:
                stt = p.stat()
            except OSError:
                continue
            key = (path_s, stt.st_size, int(stt.st_mtime))
            if key in peer.sent_files:
                continue
            peer.sent_files.add(key)
            if stt.st_size > self.max_file:
                log(f"not sending {p.name}: {stt.st_size / 1e6:.0f} MB > --max-file-mb")
                continue
            self.queue_file(peer, path_s)

    def send_dropped(self, peer: Peer, path_s: str) -> bool:
        """True if nobody's items use this file any more (its track/items were deleted): stop sending.
        It's forgotten as 'sent', so if an undo brings the item back the file goes out again."""
        if not self.file_use.dropped(path_s):
            return False
        peer.sent_files = {k for k in peer.sent_files if k[0] != path_s}
        return True

    async def send_file(self, peer: Peer, p: Path, path_s: str, size: int):
        loop = asyncio.get_running_loop()
        if self.send_dropped(peer, path_s):
            log(f"not sending {p.name} to {peer.name}: its track/items were deleted")
            return
        # a take that was just recorded may still be being finalised: wait until it stops changing
        # (TONE3000 models are written in one go, so they needn't wait)
        for _ in range(0 if PLUGIN_FILE.fullmatch(p.name) else 30):
            if self.send_dropped(peer, path_s):
                return
            with reading():
                a = p.stat()
                await asyncio.sleep(0.7)
                b = p.stat()
            if (a.st_size, a.st_mtime) == (b.st_size, b.st_mtime):
                break
        with reading():
            size = p.stat().st_size
            digest = await loop.run_in_executor(None, sha1_file, p)
        fid = secrets.token_hex(8)
        fut = loop.create_future()
        peer.offer_waiters[fid] = fut
        peer.out_xfer = {"name": p.name, "size": size, "done": 0, "t0": time.monotonic(), "waiting": True}
        timed_out = False
        try:
            await peer.send({"type": "file_offer", "id": fid, "path": path_s, "name": p.name,
                             "size": size, "sha1": digest})
            want = await asyncio.wait_for(fut, 60.0)
        except asyncio.TimeoutError:
            want, timed_out = False, True
        finally:
            peer.offer_waiters.pop(fid, None)
            peer.out_xfer = None
        if timed_out and peer.alive:
            log(f"{peer.name} didn't answer about {p.name} - will try again")
            peer.sent_files.discard((path_s, size, int(p.stat().st_mtime)))
            loop.call_later(5, lambda: self.queue_file(peer, path_s) if peer.alive else None)
            return
        if not want:
            return
        log(f"sending {p.name} ({size / 1e6:.1f} MB) to {peer.name}")
        t0 = time.monotonic()
        peer.out_xfer = {"name": p.name, "size": size, "done": 0, "t0": t0}
        with reading():
            f = open(p, "rb")
        try:
            with f:
                while True:
                    if self.send_dropped(peer, path_s):
                        await peer.send({"type": "file_cancel", "id": fid})
                        log(f"stopped sending {p.name} to {peer.name}: its track/items were deleted "
                            f"({peer.out_xfer['done'] / 1e6:.1f} of {size / 1e6:.1f} MB sent)")
                        return
                    if getattr(self, "xfer_paused", False):   # (the server keeps the half file meanwhile)
                        p0 = time.monotonic()
                        peer.out_xfer["paused"] = True
                        while getattr(self, "xfer_paused", False) and peer.alive:
                            await asyncio.sleep(0.3)
                        peer.out_xfer.pop("paused", None)
                        t0 += time.monotonic() - p0            # (the pause doesn't count in speed or limit)
                        peer.out_xfer["t0"] += time.monotonic() - p0
                    try:
                        with reading():
                            chunk = f.read(CHUNK)
                    except UnreadableFile:
                        await peer.send({"type": "file_cancel", "id": fid})
                        raise
                    if not chunk:
                        break
                    await peer.send({"type": "file_chunk", "id": fid,
                                     "data": base64.b64encode(chunk).decode("ascii")})
                    peer.out_xfer["done"] += len(chunk)
                    limit = getattr(self, "up_limit", 0)
                    if limit:   # upload speed limit: wait until we're back under it
                        el = time.monotonic() - t0
                        ahead = peer.out_xfer["done"] / limit - el
                        if ahead > 0:
                            await asyncio.sleep(min(ahead, 2.0))
                    if TEST_CHUNK_DELAY:
                        await asyncio.sleep(TEST_CHUNK_DELAY)
            await peer.send({"type": "file_end", "id": fid})
        finally:
            peer.out_xfer = None
        log(f"sent {p.name} to {peer.name} in {time.monotonic() - t0:.1f}s")

    # ---------- peers -> Lua (and relay) ----------
    def deliver(self, ops, frm=None, origin=None, trev=None):
        self.in_seq += 1
        if self.role == "host":
            keys = {k for k in map(op_key, ops) if k}
            if keys:
                self.delivered.append((self.in_seq, keys))
        name = f"{time.time_ns():020d}_{self.in_seq:06d}.json"
        tmp = self.inbox / (name + ".tmp")
        msg = {"ops": ops, "from": frm, "origin": origin, "seq": self.in_seq}
        if trev:
            msg["trev"] = trev
        tmp.write_text(json.dumps(msg, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.inbox / name)

    def shared_roots(self):
        """Folders whose files may be sent. Fails closed: without ReaSync.lua's config
        only the received-files folder is allowed."""
        roots = [os.path.realpath(self.media)]
        try:
            cfg = json.loads((self.dir / "config.json").read_text(encoding="utf-8"))
            for key in ("media_root", "media_dir"):
                if cfg.get(key):
                    roots.append(os.path.realpath(cfg[key]))
        except (OSError, ValueError, AttributeError):
            pass
        return [os.path.normcase(r) for r in roots]

    def may_send(self, path_s: str) -> bool:
        """Only files physically inside the shared folder (symlinks resolved) may leave this computer."""
        try:
            real = os.path.normcase(os.path.realpath(path_s))
        except (OSError, ValueError):
            return False
        for root in self.shared_roots():
            try:
                if os.path.commonpath([real, root]) == root and real != root:
                    return True
            except ValueError:  # different drives on Windows
                continue
        return False

    def find_shared(self, name: str):
        """Find a file by bare name, in this project's own folder only: a file with the same name in
        another project is most likely a different one (every song has its Kick.wav). Only TONE3000 models
        are looked for in all of them - their names come from their contents."""
        name = Path(str(name).replace("\\", "/")).name
        if not name or name.startswith("."):
            return None
        want = os.path.normcase(name)
        roots = [self.media_dir()]
        if PLUGIN_FILE.fullmatch(name):
            roots += [Path(r) for r in self.shared_roots()]
        for root in roots:
            try:
                direct = root / name
                if direct.is_file() and self.may_send(str(direct)):
                    return str(direct)
                for dirpath, dirs, files in os.walk(root):
                    if dirpath.count(os.sep) - str(root).count(os.sep) >= 2:
                        dirs[:] = []
                    for f in files:
                        if os.path.normcase(f) == want:
                            p = os.path.join(dirpath, f)
                            if self.may_send(p):
                                return p
            except OSError:
                continue
        return None

    def plugin_file_here(self, name: str, size=None, digest="") -> Path:
        """Where a TONE3000 model belongs: this project's own ReaSync Plugins (ReaSync.lua looks nowhere else).
        If another project here has the same one, it's copied over instead of downloaded again."""
        folder = self.media_dir() / PLUGIN_DIR
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / name

        def good(p):
            try:
                return p.is_file() and (size is None or p.stat().st_size == size) and (not digest or sha1_file(p) == digest)
            except OSError:
                return False
        if good(dest):
            return dest
        for root in self.shared_roots():
            try:
                others = [d / PLUGIN_DIR / name for d in Path(root).iterdir()]
            except OSError:
                continue
            for p in others:
                if p != dest and good(p) and self.may_send(str(p)):
                    tmp = dest.with_name(dest.name + ".copy")
                    try:
                        shutil.copyfile(p, tmp)
                        os.replace(tmp, dest)
                        log(f"{name}: already here, in {p.parent.parent.name}")
                        return dest
                    except OSError:
                        tmp.unlink(missing_ok=True)
        return dest

    def handle_need(self, names, requester=None):
        """Someone is missing these files: send the ones we have, ask around for the rest."""
        now = time.monotonic()
        ask_others = []
        for name in names[:50]:
            if not isinstance(name, str):
                continue
            # already on its way to them / to us? then just wait
            if requester in self.peers and name in self.peers[requester].in_flight:
                continue
            if any(inc["final"].name == name for p in self.peers.values() for inc in p.incoming.values()):
                continue
            key = (requester or "me", name)
            if now - self.need_seen.get(key, 0) < 4:
                continue
            self.need_seen[key] = now
            if requester is None and PLUGIN_FILE.fullmatch(name):
                # (my own project needs this model: if it's in the folder already, that copy is no good)
                dest = self.media_dir() / PLUGIN_DIR / name
                path = None if dest.exists() or not self.plugin_file_here(name).exists() else str(dest)
            else:
                path = self.find_shared(name)
            if path and requester and requester in self.peers:
                log(f"re-sending {name} to {self.peers[requester].name} (they're missing it)")
                self.queue_file(self.peers[requester], path)
            elif not path:
                if self.role == "host":
                    self.wanted.setdefault(name, set()).add(requester or "host")
                ask_others.append(name)
        if ask_others:
            op = [{"op": "need_media", "names": ask_others}]
            for p in self.peers.values():
                if p.pid != requester:
                    p.queue.put_nowait((op, None))

    def report_error(self, text):
        """A joiner's bridge tells the host about its errors, so nothing goes unreported."""
        if self.role == "join" and "host" in self.peers:
            op = {"op": "error_report", "user": self.name, "source": f"bridge {VERSION}", "text": text[:500],
                  "trace": traceback.format_exc()[-2000:]}
            asyncio.ensure_future(self.peers["host"].send({"type": "ops", "ops": [op], "origin": self.my_pid}))

    def sync_launcher_name(self, name):
        """Keep the launcher's list showing the project's real (current) title."""
        p = self.dir / "launcher.json"
        try:
            cfg = json.loads(p.read_text(encoding="utf-8"))
            changed = False
            for pr in cfg.get("projects", []):
                if isinstance(pr, dict) and pr.get("code") == self.args.code and pr.get("name") != name:
                    pr["name"], changed = name, True
            if changed:
                tmp = p.with_suffix(".tmp")
                tmp.write_text(json.dumps(cfg, indent=1), encoding="utf-8")
                os.replace(tmp, p)
        except (OSError, ValueError, AttributeError):
            pass

    def files_missing(self):
        """Some of ReaSync's files aren't installed (e.g. right after moving from 0.3): then the
        server's copy of the SAME version may fill them in."""
        return any(not (install_dir() / n).is_file() for n in platform_files())

    def refresh_stale_copies(self):
        """Other copies of ReaSync on this computer (the unzipped download in Downloads, Desktop,
        Documents) with an OLDER version get the current files - otherwise running their ReaSync.bat
        copies the old version back over the installed one."""
        if MIGRATE_SERVER:
            return
        mine = install_dir()
        home = Path.home()
        roots = {home / "Downloads", home / "Desktop", home / "Documents"}
        if os.environ.get("OneDrive"):
            roots |= {Path(os.environ["OneDrive"]) / "Desktop", Path(os.environ["OneDrive"]) / "Documents"}
        seen = 0
        for root in roots:
            if not root.is_dir():
                continue
            for dirpath, dirs, files in os.walk(root):
                seen += 1
                if seen > 4000:
                    return
                depth = len(Path(dirpath).relative_to(root).parts)
                dirs[:] = [] if depth >= 3 else [d for d in dirs if not d.startswith(".")]
                if "reasync_bridge.py" not in files or "ReaSync.lua" not in files:
                    continue
                folder = Path(dirpath)
                try:
                    if os.path.samefile(folder, mine):
                        continue
                    old = "0"
                    for line in (folder / "reasync_bridge.py").read_text(encoding="utf-8", errors="replace").splitlines():
                        if line.startswith("VERSION = "):
                            old = line.split("=", 1)[1].split("#")[0].strip().strip('"')
                            break
                    if version_tuple(old) >= version_tuple(VERSION):
                        continue
                    backup = folder / ".reasync_backup"
                    backup.mkdir(exist_ok=True)
                    for name in UPDATE_FILES:
                        src = mine / name
                        if src.is_file():
                            dst = folder / name
                            if dst.exists():
                                shutil.copy2(dst, backup / name)
                            shutil.copy2(src, dst)
                    log(f"updated an old copy of ReaSync ({old}) in {folder} to {VERSION}, so its ReaSync.bat can't put old files back")
                except (OSError, ValueError):
                    continue

    def start_update(self):
        if self.update and self.update.get("state") in ("available", "failed"):
            self.update.update(state="downloading", progress=0)
            self.update_files = {}
            log(f"downloading ReaSync {self.update['version']} from GitHub ({update_url(self.update['version'])})...")
            asyncio.ensure_future(self.download_update())
            self.write_status()

    async def download_update(self):
        """The server only said which version: the files come from that version's GitHub release."""
        up = self.update
        try:
            files = await asyncio.get_running_loop().run_in_executor(None, fetch_release, up["version"])
        except (ConnectionError, ValueError, OSError) as e:
            up["state"], up["error"] = "failed", f"couldn't download ReaSync {up['version']} from GitHub: {e}"
            log(up["error"])
            self.write_status()
            return
        if up is not self.update or up.get("state") != "downloading":
            return
        self.update_files = files
        up["manifest"] = [{"name": n, "size": len(d), "sha256": sha256_bytes(d)} for n, d in files.items()]
        up["progress"] = 100
        self.install_update()

    def install_update(self):
        up = self.update
        if not up or up.get("state") != "downloading":
            return
        want = {f["name"] for f in up["manifest"]}
        if set(self.update_files) != want:
            up["state"], up["error"] = "failed", "some files didn't arrive"
            self.write_status()
            return
        # the bridge's own folder, plus the folder ReaSync.lua runs from (if different)
        targets = [install_dir()]
        try:
            sd = json.loads((self.dir / "config.json").read_text(encoding="utf-8")).get("script_dir")
            if sd and os.path.isdir(sd) and os.path.realpath(sd) != os.path.realpath(targets[0]):
                targets.append(Path(sd))
        except (OSError, ValueError, AttributeError):
            pass
        if os.name == "nt" and not folder_writable(targets[0]):
            # installed in Program Files: Windows asks for permission to put the new files there
            asyncio.ensure_future(self.install_elevated(targets[0]))
            return
        try:
            for folder in targets:
                backup = folder / ".reasync_backup"
                backup.mkdir(exist_ok=True)
                for name, data in self.update_files.items():
                    dst = folder / name
                    if dst.exists():
                        backup.joinpath(name).write_bytes(dst.read_bytes())
                    replace_file(dst, data)
        except OSError as e:
            up["state"], up["error"] = "failed", f"couldn't write the files: {e}"
            self.write_status()
            log(f"update failed: {e}")
            return
        up["state"] = "installed"
        log(f"installed ReaSync {up['version']} (old files kept in .reasync_backup) - restarting")
        self.write_status()
        asyncio.get_running_loop().call_later(2.5, restart_self)

    async def install_elevated(self, target: Path):
        up = self.update
        stage = self.dir / "update_staging"
        try:
            shutil.rmtree(stage, ignore_errors=True)
            stage.mkdir(parents=True)
            backup = self.dir / ".reasync_backup"
            backup.mkdir(exist_ok=True)
            for name, data in self.update_files.items():
                if (target / name).exists():
                    shutil.copy2(target / name, backup / name)
                (stage / name).write_bytes(data)
            ps1 = self.dir / "update_install.ps1"
            ps1.write_text(ELEVATED_COPY_PS1, encoding="utf-8")
        except OSError as e:
            up["state"], up["error"] = "failed", f"couldn't prepare the update: {e}"
            self.write_status()
            return
        up["state"] = "permission"
        self.write_status()
        log("asking Windows for permission to update ReaSync in Program Files...")
        params = (f'-NoProfile -ExecutionPolicy Bypass -File "{ps1}" -Src "{stage}" -Dst "{str(target).rstrip(os.sep)}"'
                  f' -Ver "{up["version"]}"')
        code = await asyncio.get_running_loop().run_in_executor(None, run_elevated, "powershell.exe", params)
        shutil.rmtree(stage, ignore_errors=True)
        if code is None:
            up["state"], up["error"] = "failed", "Windows didn't get permission (the prompt was declined)"
        elif code != 0:
            up["state"], up["error"] = "failed", f"copying into {target} failed (code {code})"
        else:
            up["state"] = "installed"
            log(f"installed ReaSync {up['version']} into {target} (old files kept in {backup}) - restarting")
            self.write_status()
            asyncio.get_running_loop().call_later(2.5, restart_self)
            return
        log(f"update failed: {up['error']}")
        self.write_status()

    def unpack_import(self, zpath: Path, rpp_name: str) -> str:
        """Unpack into this project's session folder: only the .rpp's folder (and below), safe names
        only, no programs. Returns the .rpp's new path."""
        dest = self.media_dir()
        if dest == self.media:
            raise ValueError("the session folder isn't known yet")
        base = rpp_name.replace("\\", "/").rpartition("/")[0]
        base = base + "/" if base else ""
        bad = (".exe", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".dll", ".lua", ".py", ".eel", ".scr", ".com", ".msi")
        root = os.path.realpath(dest)
        out_rpp = None
        with zipfile.ZipFile(zpath) as z:
            for info in z.infolist():
                n = info.filename.replace("\\", "/")
                if info.is_dir() or not n.startswith(base) or n.lower().endswith(bad):
                    continue
                rel = n[len(base):]
                if not rel or rel.startswith("/") or ":" in rel or ".." in rel.split("/"):
                    continue
                if n == rpp_name.replace("\\", "/"):
                    rel = Path(rel).name   # the project file goes in the folder itself
                target = Path(os.path.realpath(dest / rel))
                if os.path.commonpath([str(target), root]) != root:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                if n == rpp_name.replace("\\", "/"):
                    out_rpp = target
        if not out_rpp:
            raise ValueError("no project file in the upload")
        want = dest / (dest.name + ".rpp")   # named like the session, so the launcher opens it next time
        if out_rpp != want and not want.exists():
            os.replace(out_rpp, want)
            out_rpp = want
        return str(out_rpp)

    def media_dir(self) -> Path:
        """Where received audio goes: the shared session folder chosen by ReaSync.lua."""
        try:
            d = json.loads((self.dir / "config.json").read_text(encoding="utf-8")).get("media_dir")
            if d:
                p = Path(d)
                p.mkdir(parents=True, exist_ok=True)
                return p
        except (OSError, ValueError, AttributeError):
            pass
        return self.media

    def pick_local_name(self, name: str, size: int, digest: str):
        """Return (path, already_have)."""
        safe = Path(str(name).replace("\\", "/")).name
        if not safe or safe.startswith(".") or safe.endswith(".part"):
            safe = "file_" + digest[:8]
        if PLUGIN_FILE.fullmatch(safe):   # (named after its contents: never "name_2.bin")
            dest = self.plugin_file_here(safe, size, digest)
            return dest, dest.is_file() and dest.stat().st_size == size and sha1_file(dest) == digest
        # the name it gets in this project's folder (or it's there already)
        stem, suf = os.path.splitext(safe)
        folder = self.media_dir()
        n = 1
        while True:
            cand = folder / (safe if n == 1 else f"{stem}_{n}{suf}")
            if not cand.exists():
                break
            try:
                if cand.stat().st_size == size and sha1_file(cand) == digest:
                    return cand, True
            except OSError:
                pass
            n += 1
        # an identical copy anywhere else in the sessions folder? use that, don't download again
        # (ReaSync.lua only looks in this project's folder, so another project's copy is copied over)
        want, here = os.path.normcase(safe), os.path.normcase(os.path.realpath(folder)) + os.sep
        for root in self.shared_roots():
            for dirpath, dirs, files in os.walk(root):
                if dirpath.count(os.sep) - root.count(os.sep) >= 2:
                    dirs[:] = []
                for f in files:
                    if os.path.normcase(f) == want:
                        p = os.path.join(dirpath, f)
                        try:
                            if os.path.getsize(p) != size or not self.may_send(p) or sha1_file(Path(p)) != digest:
                                continue
                            if n == 1 and os.path.normcase(os.path.realpath(p)).startswith(here):
                                return Path(p), True
                        except OSError:
                            continue
                        tmp = cand.with_name(cand.name + ".part")
                        try:
                            shutil.copyfile(p, tmp)
                            os.replace(tmp, cand)
                            log(f"{cand.name}: already here, in {Path(p).parent.name} - copied into this project")
                            return cand, True
                        except OSError:   # (disk full, or in use: download it after all)
                            tmp.unlink(missing_ok=True)
        return cand, False

    async def handle(self, peer: Peer, msg):
        t = msg.get("type")
        if t == "ops":
            ops = msg.get("ops") or []
            need = [n for op in ops if isinstance(op, dict) and op.get("op") == "need_media"
                    for n in (op.get("names") or [])]
            if need:
                # host: the requester is this peer. joiner: the host asks on someone's behalf.
                self.handle_need(need, peer.pid)
                ops = [op for op in ops if not (isinstance(op, dict) and op.get("op") == "need_media")]
                if not ops:
                    return
            for rec in item_recs(ops):
                rp = rec.get("path")
                if rp and rp in peer.recv_paths:
                    rec["path"] = peer.recv_paths[rp]
            self.file_use.apply(ops)
            for op in ops:
                if isinstance(op, dict) and op.get("op") == "presence" and op.get("user"):
                    self.others_seen[str(op["user"])] = time.time()
            if self.role == "host":
                for op in ops:
                    if isinstance(op, dict) and op.get("op") == "error_report":
                        log(f"ERROR REPORT from {peer.name} ({op.get('source', '?')}): {op.get('text')}\n"
                            f"{op.get('trace', '')}".rstrip())
                self.scrub_paths(ops, quiet=True)
                self.deliver(ops, frm=peer.pid, origin=peer.pid)
                fwd = [op for op in ops if not (isinstance(op, dict) and op.get("op") == "request_full")]
                if fwd:
                    self.route(fwd, origin=peer.pid)
            else:
                # ReaSync.lua spots echoes of its own edits via "origin" == status "you"
                self.deliver(ops, frm=peer.pid, origin=msg.get("origin"), trev=msg.get("trev"))
        elif t == "ping":
            await peer.send({"type": "pong", "t": msg.get("t")})
        elif t == "pong":
            try:
                peer.latency_ms = (time.monotonic() - float(msg["t"])) * 1000.0
            except (KeyError, TypeError, ValueError):
                pass
        elif t == "file_offer":
            fid, size, digest = msg["id"], int(msg["size"]), str(msg.get("sha1", ""))
            problem = receive_problem(self.media_dir(), size, len(peer.incoming))
            if not problem and getattr(self, "xfer_paused", False):
                problem = "transfers are paused (it comes when you resume)"
            if problem:
                log(f"not taking {str(msg.get('name', 'a file'))[:80]} from {peer.name}: {problem}")
                await peer.send({"type": "file_reply", "id": fid, "want": False})
                return
            if msg.get("proxy_of"):   # a proxy: it has its own folder, and REAPER plays it in the original's place
                try:
                    local = self.proxy_path(msg["proxy_of"])
                except (ValueError, OSError):
                    await peer.send({"type": "file_reply", "id": fid, "want": False})
                    return
                have = local.exists() and local.stat().st_size == size
            else:
                # checksums / folder search run on a worker thread so nobody else waits
                try:
                    local, have = await asyncio.get_running_loop().run_in_executor(
                        None, self.pick_local_name, msg.get("name", "file"), size, digest)
                except OSError as e:   # (say so: without an answer the server waits a minute for every file)
                    log(f"can't put {str(msg.get('name', 'a file'))[:80]} into the session folder: {e}")
                    await peer.send({"type": "file_reply", "id": fid, "want": False})
                    return
            if not msg.get("proxy_of"):   # (items keep the original's path; a proxy is never sent on)
                peer.recv_paths[msg["path"]] = str(local)
                self.file_origin.setdefault(norm(str(local)), peer.pid)
            if have:
                await peer.send({"type": "file_reply", "id": fid, "want": False})
                return
            part = local.with_name(local.name + ".part")
            try:
                fh = open(part, "wb")
            except OSError as e:
                log(f"can't write {local.name}: {e}")
                await peer.send({"type": "file_reply", "id": fid, "want": False})
                return
            peer.incoming[fid] = {"fh": fh, "part": part, "final": local,
                                  "sha1": digest, "h": hashlib.sha1(), "size": size,
                                  "done": 0, "t0": time.monotonic()}
            log(f"receiving {local.name} ({size / 1e6:.1f} MB) from {peer.name}")
            await peer.send({"type": "file_reply", "id": fid, "want": True})
        elif t == "file_reply":
            fut = peer.offer_waiters.get(msg.get("id"))
            if fut and not fut.done():
                fut.set_result(bool(msg.get("want")))
        elif t == "file_chunk":
            inc = peer.incoming.get(msg.get("id"))
            if inc:
                data = base64.b64decode(msg["data"])
                if inc["done"] + len(data) > inc["size"]:   # more than announced: stop it
                    peer.incoming.pop(msg.get("id"), None)
                    inc["fh"].close()
                    inc["part"].unlink(missing_ok=True)
                    log(f"{peer.name} sent more of {inc['final'].name} than its size - dropped it")
                    return
                inc["fh"].write(data)
                inc["h"].update(data)
                inc["done"] += len(data)
        elif t == "file_cancel":
            inc = peer.incoming.pop(msg.get("id"), None)
            if inc:
                inc["fh"].close()
                inc["part"].unlink(missing_ok=True)
                log(f"{peer.name} stopped sending {inc['final'].name} (deleted on their side)")
        elif t == "file_end":
            inc = peer.incoming.pop(msg.get("id"), None)
            if inc:
                inc["fh"].close()
                if inc["sha1"] and inc["h"].hexdigest() != inc["sha1"]:
                    log(f"checksum mismatch for {inc['final'].name} - discarded, it will be requested again")
                    inc["part"].unlink(missing_ok=True)
                else:
                    os.replace(inc["part"], inc["final"])
                    log(f"received {inc['final'].name}")
                    for pid in self.wanted.pop(inc["final"].name, set()):
                        if pid in self.peers and pid != peer.pid:
                            self.queue_file(self.peers[pid], str(inc["final"]))
        elif t == "update_available" and self.role == "join":
            sc = parse_server_code(getattr(self.args, "server", "") or "")
            if sc:   # a ReaSync server: the offer must be signed with the server code's secret
                signed = update_sig_ok(sc[2].encode(), getattr(self, "cnonce", ""), msg, "sig_server")
            else:    # an old-style host: signed with the pairing code
                signed = bool(self.password) and update_sig_ok(self.password, getattr(self, "cnonce", ""), msg)
            if not self.host_verified:
                log("the host offered an update, but it couldn't prove it knows the pairing code - ignored")
            elif not signed:
                log("an update offer arrived without a valid signature from the server - ignored")
            elif not re.fullmatch(r"\d{1,4}(\.\d{1,4}){1,3}", str(msg.get("version") or "")):
                log("an update offer named an odd version - ignored")
            elif (version_tuple(msg.get("version")) < version_tuple(VERSION) or
                  (version_tuple(msg.get("version")) == version_tuple(VERSION) and not self.files_missing())):
                log(f"the server has ReaSync {msg.get('version')} - not newer than mine ({VERSION}), keeping mine")
            elif msg.get("build") != self.build:
                files = [f for f in (msg.get("files") or []) if isinstance(f, dict) and f.get("name") in UPDATE_FILES]
                self.update = {"state": "available", "version": msg.get("version"), "build": msg.get("build"),
                               "from": msg.get("from") or peer.name, "manifest": files}
                if MIGRATING:   # moving from 0.3: finish installing the full set of files (launcher etc.)
                    log(f"getting the rest of ReaSync {msg.get('version')} from GitHub")
                    self.start_update()
                else:
                    log(f"update available from {self.update['from']}: ReaSync {msg.get('version')} - "
                        "accept it in the ReaSync window")
                self.write_status()
        elif t == "update_request" and self.role == "host":
            folder = install_dir()
            for f in self.manifest:
                data = (folder / f["name"]).read_bytes()
                await peer.send({"type": "update_file", "name": f["name"],
                                 "data": base64.b64encode(data).decode("ascii")})
            await peer.send({"type": "update_done"})
            log(f"sent ReaSync {VERSION} to {peer.name}")
        # ("update_file"/"update_done" from a server are ignored: update files only come from GitHub)
        elif t == "import_offer" and self.role == "join" and getattr(self.args, "project", None) is not None:
            # a new project someone uploaded as a .zip: we're the first to open it, so we unpack and upload it
            problem = receive_problem(self.dir, int(msg.get("size", 0)), 0, max_size=8 * 1024 ** 3)
            if problem:
                log(f"not getting the uploaded project: {problem}")
                return
            (self.dir / "imports").mkdir(exist_ok=True)
            part = self.dir / "imports" / f"project-{self.args.project}.zip.part"
            self.import_in = {"fh": open(part, "wb"), "part": part, "h": hashlib.sha1(), "size": int(msg.get("size", 0)),
                              "done": 0, "sha1": msg.get("sha1", ""), "rpp": str(msg.get("rpp", "")), "t0": time.monotonic()}
            log(f"getting the uploaded project ({self.import_in['size'] / 1e6:.1f} MB) from the server...")
            await peer.send({"type": "import_request"})
        elif t == "import_chunk" and getattr(self, "import_in", None):
            data = base64.b64decode(msg.get("data", ""))
            if self.import_in["done"] + len(data) > self.import_in["size"]:
                imp, self.import_in = self.import_in, None
                imp["fh"].close()
                imp["part"].unlink(missing_ok=True)
                log("the uploaded project was bigger than announced - dropped it")
                return
            self.import_in["fh"].write(data)
            self.import_in["h"].update(data)
            self.import_in["done"] += len(data)
        elif t == "import_end" and getattr(self, "import_in", None):
            imp, self.import_in = self.import_in, None
            imp["fh"].close()
            if imp["sha1"] and imp["h"].hexdigest() != imp["sha1"]:
                log("the uploaded project didn't arrive intact - it'll be offered again next time")
                imp["part"].unlink(missing_ok=True)
                return
            try:
                rpp = await asyncio.get_running_loop().run_in_executor(None, self.unpack_import, imp["part"], imp["rpp"])
            except (OSError, ValueError, zipfile.BadZipFile) as e:
                log(f"couldn't unpack the uploaded project: {e}")
                return
            finally:
                imp["part"].unlink(missing_ok=True)
            tmp = self.dir / "import.json.tmp"
            tmp.write_text(json.dumps({"project_id": self.args.project, "rpp": rpp, "t": time.time()}), encoding="utf-8")
            os.replace(tmp, self.dir / "import.json")
            log(f"unpacked the uploaded project into {Path(rpp).parent} - REAPER opens it and uploads it")
        elif t == "bye":
            raise ConnectionError("peer closed the session")

    async def ping_loop(self, peer: Peer):
        while peer.alive:
            await asyncio.sleep(PING_EVERY)
            if time.monotonic() - peer.last_rx > PEER_TIMEOUT:
                log(f"{peer.name} timed out")
                peer.writer.close()
                return
            try:
                await peer.send({"type": "ping", "t": time.monotonic()})
            except (ConnectionError, OSError):
                return

    async def run_session(self, reader, writer, peer_name, pid=None):
        if pid is None:
            self.next_pid += 1
            pid = f"p{self.next_pid}"
        peer = Peer(pid, peer_name, reader, writer)
        self.peers[peer.pid] = peer
        self.session += 1
        self.write_status()
        log(f"connected: {peer_name}" + (f"  ({len(self.peers)} people connected)" if self.role == "host" else ""))
        if self.role == "host":
            # ask our REAPER for a full project snapshot for the newcomer only
            self.deliver([{"op": "request_full"}], frm=peer.pid)
            hello = self.peer_hello.pop(peer.pid, {})
            if (hello.get("build") and hello.get("build") != self.build and self.manifest
                    and version_tuple(VERSION) >= version_tuple(hello.get("version", "0"))):
                log(f"{peer_name} runs ReaSync {hello.get('version', '?')} ({hello.get('build')}); "
                    f"offering this computer's {VERSION} ({self.build})")
                offer = {"type": "update_available", "version": VERSION, "build": self.build,
                         "from": self.name, "files": self.manifest}
                if self.password:
                    offer["sig"] = update_sig(self.password, hello.get("cnonce"), VERSION, self.build, self.manifest)
                asyncio.ensure_future(peer.send(offer))
        tasks = [asyncio.ensure_future(self.ping_loop(peer)), asyncio.ensure_future(self.ops_sender(peer)),
                 asyncio.ensure_future(self.file_sender(peer))]
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                peer.last_rx = time.monotonic()
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                try:
                    await self.handle(peer, msg)
                except ConnectionError:
                    raise
                except Exception as e:  # one bad message (or a disk error) must never drop the connection
                    log(f"problem handling a '{msg.get('type')}' message from {peer_name}: "
                        f"{type(e).__name__}: {e} - carrying on")
                    log_exception(f"handling '{msg.get('type')}' from {peer_name}")
                    self.report_error(f"{type(e).__name__}: {e} (handling '{msg.get('type')}')")
        except (ConnectionError, OSError, asyncio.IncompleteReadError, ValueError) as e:
            log(f"connection error ({peer_name}):", e)
        finally:
            peer.alive = False
            for t in tasks:
                t.cancel()
            for inc in peer.incoming.values():
                inc["fh"].close()
                inc["part"].unlink(missing_ok=True)
            for fut in peer.offer_waiters.values():
                if not fut.done():
                    fut.set_result(False)
            self.peers.pop(peer.pid, None)
            self.write_status()
            try:
                writer.close()
            except OSError:
                pass
            log(f"disconnected: {peer_name}" + (f"  ({len(self.peers)} still connected)" if self.role == "host" else ""))

    # ---------- host ----------
    async def on_client(self, reader, writer):
        addr = writer.get_extra_info("peername")
        if len(self.peers) >= self.max_peers:
            await self.send_raw(writer, {"type": "error", "error": f"host is full ({self.max_peers} people)"})
            writer.close()
            return
        try:
            nonce = secrets.token_hex(16)
            await self.send_raw(writer, {"type": "challenge", "nonce": nonce, "proto": PROTO, "name": self.name})
            hello = await self.recv_raw(reader)
            if hello.get("type") != "hello" or hello.get("proto") != PROTO:
                raise ConnectionError("bad hello / protocol mismatch")
            if self.password and not hmac.compare_digest(hello.get("mac", ""), self.mac(nonce)):
                await self.send_raw(writer, {"type": "error", "error": "wrong password"})
                raise ConnectionError(f"wrong password from {addr}")
            self.next_pid += 1
            pid = f"p{self.next_pid}"
            welcome = {"type": "welcome", "name": self.name, "you": pid, "version": VERSION, "build": self.build}
            if hello.get("cnonce"):   # prove to the joiner that we know the pairing code too
                welcome["proof"] = self.mac("host:" + str(hello["cnonce"]))
            self.peer_hello[pid] = hello
            await self.send_raw(writer, welcome)
        except (ConnectionError, OSError, asyncio.TimeoutError, ValueError) as e:
            log("rejected", addr, "-", e)
            writer.close()
            return
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        name = hello.get("name") or str(addr)
        taken = {p.name for p in self.peers.values()} | {self.name}
        base, n = name, 2
        while name in taken:
            name, n = f"{base} ({n})", n + 1
        await self.run_session(reader, writer, name, pid)

    def setup_upnp(self):
        """Blocking: open the port on the router. Runs in a worker thread."""
        port = self.args.port
        self.upnp_state = "working"
        try:
            u = UPnP(self.args.upnp_gateway or None)
            u.connect()
            ext = u.map_port(port)
            self.upnp = u
            try:
                ip = u.external_ip()
            except (UPnPError, OSError):
                ip = ""
            problem = public_ip_problem(ip)
            if problem:
                self.upnp_state = "blocked"
                log(f"UPnP: opened port {ext} on the router, but {problem}, so the internet")
                log("       still can't reach you. Use Tailscale/ZeroTier instead (see README),")
                log("       or let the other person host.")
                return
            self.upnp_state = "ok"
            self.public = f"{ip}:{ext}"
            lease = f"{u.lease // 60} min lease, auto-renewed" if u.lease else "until the bridge exits"
            log(f"UPnP: router forwarded port {ext} -> {u.local_ip}:{port} ({lease})")
        except (UPnPError, OSError, ET.ParseError, ValueError) as e:
            self.upnp_state = "failed"
            log(f"UPnP failed: {e}")
            log("   Turn on UPnP in your router settings, forward the port by hand,")
            log("   or use Tailscale/ZeroTier (see README).")

    async def upnp_renew_loop(self):
        loop = asyncio.get_running_loop()
        while True:
            u = self.upnp
            if not u or not u.lease:
                return
            await asyncio.sleep(max(60, u.lease // 2))
            try:
                await loop.run_in_executor(None, u.renew, self.args.port)
            except (UPnPError, OSError) as e:
                log(f"UPnP renew failed: {e}")

    def make_pairing_code(self):
        if self.args.advertise:
            ip, port = self.args.advertise, self.args.port
            where = "the address you set with --advertise"
        elif self.public:
            ip, port = self.public.rsplit(":", 1)
            port = int(port)
            where = "your public internet address"
        else:
            port = self.args.port
            ip = lookup_public_ip()
            if ip:
                where = (f"your public IP - works if TCP port {port} is forwarded to "
                         f"{lan_ip()} on your router")
                log(f"UPnP didn't open the port, so the code uses your public IP {ip}.")
                log(f"If you forwarded the port by hand: TCP {port} -> {lan_ip()}:{port}, and allow")
                log("Python through Windows Firewall. Using Tailscale? Add --advertise <100.x IP>.")
            else:
                ip = lan_ip()
                where = "your LOCAL network address - it only works on the same Wi-Fi/LAN"
                log("Couldn't find your public IP. Add  --advertise <your public or VPN IP>  to fix the code.")
        try:
            self.code = make_code(ip, port, self.code_secret)
        except (ValueError, OverflowError):
            log(f"can't make a pairing code for {ip} (IPv4 only); give your peer {ip}:{port} and the password")
            return
        bar = "=" * 44
        log(bar)
        log(f"  PAIRING CODE:   {self.code}")
        log(bar)
        log(f"  (contains {where})")
        if any(self.code_secret):
            log(f"  Everyone joining (up to {self.max_peers}) pastes it into ReaSync.bat, or runs:")
            log(f"    python3 reasync_bridge.py join {self.code}")
        else:
            log("  You set --password, so your peer needs the code AND the password.")

    async def run_host(self):
        server = await asyncio.start_server(self.on_client, self.args.bind, self.args.port, limit=LINE_LIMIT)
        log(f"listening on {self.args.bind}:{self.args.port}")
        try:
            if not self.args.no_upnp:
                await asyncio.get_running_loop().run_in_executor(None, self.setup_upnp)
                if self.upnp and self.upnp.lease:
                    asyncio.ensure_future(self.upnp_renew_loop())
            self.make_pairing_code()
            self.write_status()
            async with server:
                await server.serve_forever()
        finally:
            if self.upnp:
                self.upnp.unmap()
                log("UPnP: port mapping removed")

    # ---------- proxies (1.4.0+) ----------
    def full_res(self) -> bool:
        """Full-res for this project? (off: big audio arrives as the server's small proxies)"""
        try:
            d = json.loads((self.dir / "full_res.json").read_text(encoding="utf-8"))
            return bool(d.get(str(getattr(self.args, "project", "")))) if isinstance(d, dict) else False
        except (OSError, ValueError):
            return False

    async def set_full_res(self, on: bool):
        f = self.dir / "full_res.json"
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(d, dict):
                d = {}
        except (OSError, ValueError):
            d = {}
        d[str(getattr(self.args, "project", ""))] = bool(on)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(d), encoding="utf-8")
        os.replace(tmp, f)
        log("full-res on: downloading the original audio" if on else "full-res off: big files come as proxies")
        self.need_seen.clear()   # (so REAPER's next request for the originals goes straight out)
        for peer in list(self.peers.values()):
            try:
                await peer.send({"type": "prefs", "full_res": bool(on)})
            except (ConnectionError, OSError):
                pass

    def proxy_path(self, original: str) -> Path:
        name = Path(str(original).replace("\\", "/")).name
        if not name or name.startswith(".") or "/" in name:
            raise ValueError("bad proxy name")
        d = self.media_dir() / "ReaSync Proxies"
        d.mkdir(parents=True, exist_ok=True)
        return d / (name + ".proxy.opus")

    # ---------- join ----------
    async def open_server(self):
        """Connect and read the challenge: encrypted if this server can (see tls_known), else plain.
        Returns reader, writer, the challenge and the certificate binding ("" when plain)."""
        host, port = self.args.address, self.args.port
        use_tls = tls_known(host, port, self.dir)
        for _ in range(2):
            if use_tls:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(
                    host, port, limit=LINE_LIMIT, ssl=tls_client_context(), server_hostname="reasync"), 15)
            else:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port, limit=LINE_LIMIT), 10)
            ch = await self.recv_raw(reader)
            if ch.get("type") == "error":
                raise ConnectionError(ch.get("error"))
            if ch.get("type") != "challenge" or ch.get("proto") != PROTO:
                raise ConnectionError("host speaks a different protocol version")
            if not use_tls and ch.get("tls") and getattr(self.args, "project", None) is not None:
                # the server can encrypt: from now on that's the only way this PC talks to it
                tls_remember(host, port, self.dir)
                log("the server supports encryption - reconnecting encrypted")
                writer.close()
                use_tls = True
                continue
            binding = tls_binding(writer.get_extra_info("ssl_object")) if use_tls else ""
            if use_tls and not binding:
                raise ConnectionError("the encrypted connection showed no certificate")
            if use_tls and not getattr(self, "_said_tls", False):
                self._said_tls = True
                log("connected encrypted (TLS)")
            return reader, writer, ch, binding
        raise ConnectionError("couldn't set up the encrypted connection")

    async def run_join(self):
        while True:
            while getattr(self, "left", None):   # ReaSync stopped in REAPER: stay out until it starts again
                await asyncio.sleep(0.25)
            try:
                reader, writer, ch, binding = await self.open_server()
                cnonce = secrets.token_hex(16)
                await self.send_raw(writer, {"type": "hello", "proto": PROTO, "name": self.name,
                                             "mac": self.mac(bind_nonce(ch["nonce"], binding)), "version": VERSION,
                                             "build": self.build, "cnonce": cnonce,
                                             "project": getattr(self.args, "project", None),
                                             "incomplete": self.files_missing(),
                                             "proxies": True, "full_res": self.full_res()})
                wl = await self.recv_raw(reader)
                if wl.get("type") != "welcome":
                    raise ConnectionError(wl.get("error", "rejected"))
                self.host_verified = bool(self.password) and hmac.compare_digest(
                    str(wl.get("proof", "")), self.mac("host:" + cnonce))
                self.cnonce = cnonce   # update offers on this connection are signed with it
                sock = writer.get_extra_info("socket")
                if sock is not None:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.my_pid = wl.get("you")
                self.error = None
                if wl.get("project_name") and getattr(self.args, "code", None):
                    self.sync_launcher_name(wl["project_name"])
                if wl.get("project_name"):
                    self.project_name = wl["project_name"]
                self.discord_app = str(wl.get("discord_app") or "")
                self.discord_art = bool(wl.get("discord_art"))
                self.discord_image = str(wl.get("discord_image") or "")
                self.members = int(wl.get("members") or 0)
                self.joined_at = time.time()
                self.display_name = wl.get("your_name") or self.name
                if wl.get("your_name") and wl["your_name"] != self.name:
                    log(f"the name '{self.name}' is taken in this project - you're '{wl['your_name']}'")
                await self.run_session(reader, writer, wl.get("name") or self.args.address, "host")
            except asyncio.TimeoutError:
                log(f"could not connect to {self.args.address}:{self.args.port} - timed out: nothing answered.")
                log("   Is the host's bridge running? Is their port forwarded and open? (README > Troubleshooting)")
            except ConnectionRefusedError:
                log(f"could not connect to {self.args.address}:{self.args.port} - refused: reached the host's router,")
                log("   but nothing is listening there. Check the port forward points at the host's PC.")
            except (ConnectionError, OSError, ValueError) as e:
                log(f"could not connect to {self.args.address}:{self.args.port} - {e or type(e).__name__}")
                if "wrong password" in str(e):
                    if getattr(self.args, "project", None) is not None:
                        self.error = "The server doesn't know this project code (mistyped, or the project was deleted)"
                        log(self.error)
                        await asyncio.sleep(30)   # keep running so REAPER can show why
                        continue
                    log("check the password and restart")
                    return
            await asyncio.sleep(3)

    async def leave_session(self, op):
        """ReaSync stopped in REAPER (its project was closed, the script ended, or REAPER is closing):
        leave the server's session right away, so everyone sees us go. If ReaSync starts again (a new
        run id in reasync_alive.json), rejoin_watch comes back in."""
        if self.role != "join" or getattr(self, "left", None):
            return
        self.left = {"run": str(op.get("run") or ""), "t": time.time()}
        log(f"ReaSync stopped in REAPER ({op.get('why') or 'stopped'}) - leaving the session")
        for p in list(self.peers.values()):
            try:
                await asyncio.wait_for(p.send({"type": "bye"}), 3)
            except (ConnectionError, OSError, asyncio.TimeoutError):
                pass
            try:
                p.writer.close()
            except OSError:
                pass
        self.write_status()

    async def rejoin_watch(self):
        """After a leave: rejoin as soon as ReaSync runs again in REAPER (a different run than the one
        that stopped)."""
        alive = self.dir / "reasync_alive.json"
        while True:
            await asyncio.sleep(0.3)
            left = getattr(self, "left", None)
            if not left:
                continue
            try:
                a = json.loads(alive.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(a, dict) and a.get("run") and str(a["run"]) != left["run"] and float(a.get("t") or 0) > 0:
                log("ReaSync is running in REAPER again - rejoining the session")
                self.left = None
                self.write_status()

    async def reaper_watch(self):
        """Leave the session when REAPER closes: once REAPER has been seen running, and it's then gone
        for REAPER_GONE_AFTER seconds, say goodbye to the server and stop. (Never before REAPER was seen,
        so a slow REAPER start doesn't end the session.)"""
        loop = asyncio.get_running_loop()
        seen, gone_since = False, None
        while True:
            await asyncio.sleep(REAPER_CHECK_EVERY)
            running = await loop.run_in_executor(None, reaper_process_running)
            if running is None:
                continue
            if running:
                seen, gone_since = True, None
                continue
            if not seen:
                continue
            gone_since = gone_since or time.monotonic()
            if time.monotonic() - gone_since < REAPER_GONE_AFTER:
                continue
            log("REAPER was closed - leaving the session")
            for p in list(self.peers.values()):
                try:
                    await asyncio.wait_for(p.send({"type": "bye"}), 3)
                    p.writer.close()
                except (ConnectionError, OSError, asyncio.TimeoutError):
                    pass
            os._exit(0)

    async def main(self):
        def on_loop_error(loop, ctx):
            exc = ctx.get("exception")
            log(f"ERROR (background task): {ctx.get('message')}: {exc!r}")
            if exc:
                log("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip())
        asyncio.get_running_loop().set_exception_handler(on_loop_error)
        log(f"ReaSync bridge {VERSION} | folder: {self.dir}")
        log(f"build {self.build} | python {sys.version.split()[0]} on {sys.platform} | role {self.role} | "
            f"installed in {install_dir()}")
        asyncio.ensure_future(self.status_loop())
        asyncio.ensure_future(self.pump_outbox())
        asyncio.ensure_future(self.reaper_watch())
        asyncio.ensure_future(self.rejoin_watch())
        asyncio.get_running_loop().run_in_executor(None, self.refresh_stale_copies)
        if self.role == "host":
            await self.run_host()
        else:
            await self.run_join()


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="ReaSync network bridge")
    sub = ap.add_subparsers(dest="mode", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"TCP port (default {DEFAULT_PORT})")
    common.add_argument("--password", default="", help="shared password (strongly recommended)")
    common.add_argument("--name", default="", help="name shown to your peer (default: hostname)")
    common.add_argument("--dir", default="", help="ReaSync folder (default: <REAPER resource path>/ReaSync)")
    common.add_argument("--max-file-mb", type=float, default=500, help="largest audio file to send (default 500)")
    common.add_argument("--no-media", action="store_true", help="don't transfer audio files")
    h = sub.add_parser("host", parents=[common], help="let others connect to you")
    h.add_argument("--bind", default="0.0.0.0", help="address to listen on (default 0.0.0.0)")
    h.add_argument("--max-peers", type=int, default=8, help="how many people can join (default 8)")
    h.add_argument("--no-upnp", action="store_true", help="don't ask the router to open the port")
    h.add_argument("--advertise", default="", help="IP to put in the pairing code (e.g. your Tailscale 100.x IP)")
    h.add_argument("--upnp-gateway", default="", help=argparse.SUPPRESS)  # description URL, skips discovery
    j = sub.add_parser("join", parents=[common], help="connect to a host")
    j.add_argument("address", help="project code (with --server), or a host pairing code / address like 203.0.113.7:9339")
    j.add_argument("--server", default="", help="the server: its server code (SRV-...), or host / host:port")
    j.add_argument("--server-address", default="", help="reach the server here instead (host or host:port), "
                                                         "e.g. if its address changed since the server code was made")
    return ap.parse_args(argv)


def migrate_argv():
    """In the copy handed out by reasync_migrate.py: a 0.3 bridge restarted after its update
    still has its old arguments (join <pairing code>). Swap them for the new server and project,
    and remember both for the launcher."""
    global MIGRATING
    if not (MIGRATE_SERVER and MIGRATE_PROJECT) or len(sys.argv) < 3 or sys.argv[1] != "join" or "--server" in sys.argv:
        return

    def opt(flag):
        if flag in sys.argv:
            i = sys.argv.index(flag)
            return sys.argv[i + 1] if i + 1 < len(sys.argv) else ""
        return ""
    d, name = opt("--dir"), opt("--name")
    new = [sys.argv[0], "join", MIGRATE_PROJECT, "--server", MIGRATE_SERVER]
    if d:
        new += ["--dir", d]
    if name:
        new += ["--name", name]
    sys.argv[:] = new
    MIGRATING = True
    base = Path(d) if d else default_dir()
    cfgp = base / "launcher.json"
    try:
        cfg = json.loads(cfgp.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            cfg = {}
    except (OSError, ValueError):
        cfg = {}
    cfg.setdefault("username", name or "")
    cfg["server_code"] = cfg.get("server_code") or MIGRATE_SERVER
    projs = cfg.setdefault("projects", [])
    if not any(isinstance(p, dict) and p.get("code") == MIGRATE_PROJECT for p in projs):
        projs.append({"name": MIGRATE_PROJECT_NAME or "Project", "code": MIGRATE_PROJECT, "last": time.time()})
    try:
        base.mkdir(parents=True, exist_ok=True)
        tmp = cfgp.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=1), encoding="utf-8")
        os.replace(tmp, cfgp)
    except OSError:
        pass


if __name__ == "__main__":
    migrate_argv()
    args = parse_args()
    if args.mode == "join":
        args.bind = None
        args.project, args.code = None, None
        prj = parse_project_code(args.address) if args.server else None
        if args.server and not prj:
            sys.exit("that isn't a project code (they look like ABCD-EFGH-JKLMN)")
        if prj:
            args.code = format_project_code(args.address)
            args.project, code_pw = prj
            if not args.password:
                args.password = code_pw
            args.address, args.port = server_address(args.server_address or args.server, args.port)
        pc = None if prj else parse_code(args.address)
        if pc:
            args.address, args.port, code_pw = pc
            if code_pw and not args.password:
                args.password = code_pw
        host, sep, port = args.address.rpartition(":")
        if sep and host and port.isdigit() and ":" not in host:
            args.address, args.port = host, int(port)
    else:
        args.address = None
    def excepthook(t, v, tb):
        log("CRASH:\n" + "".join(traceback.format_exception(t, v, tb)).rstrip())
    sys.excepthook = excepthook
    try:
        asyncio.run(Bridge(args).main())
    except KeyboardInterrupt:
        log("bridge stopped (Ctrl+C)")
    except SystemExit:
        raise
    except BaseException:
        log("CRASH - the bridge stopped:\n" + traceback.format_exc().rstrip())
        raise
    else:
        log("bridge stopped")
