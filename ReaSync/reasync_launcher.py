#!/usr/bin/env python3
"""
ReaSync launcher - your name and colour, your server (set once with its server code)
and your projects (one project code each): "Join with code", "New project", "Open".
Opening a project starts the bridge and REAPER with ReaSync.

Started by ReaSync.bat. Standard library only (tkinter).
"""
import argparse
import hashlib
import hmac
import base64
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(os.path.abspath(__file__)).parent
sys.path.insert(0, str(HERE))
import reasync_bridge as rb  # noqa: E402

PF_DIR = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "ReaSync"
WINDOWS = os.name == "nt"   # (the tests turn it on to check the Program Files logic anywhere)


def _base():
    """<REAPER resource path>/ReaSync - found from where we're installed (portable REAPERs too)."""
    if HERE.parent.name.lower() == "scripts":
        return HERE.parent.parent / "ReaSync"
    try:   # installed in Program Files: the setup noted which REAPER folder
        res = json.loads((HERE / "install.json").read_text(encoding="utf-8-sig")).get("res")
        if res:
            return Path(res) / "ReaSync"
    except (OSError, ValueError, AttributeError):
        pass
    return rb.default_dir()


BASE = _base()
CONFIG = BASE / "launcher.json"
LAUNCH = BASE / "launch.json"
PIDFILE = BASE / "bridge.pid"
ALIVE = BASE / "reasync_alive.json"
PALETTE = ["#e65046", "#4696e6", "#5abe5a", "#f0aa32", "#aa64dc", "#32bebe", "#eb6eaa", "#a0c83c",
           "#e6823c", "#6e78e6", "#c8a06e", "#9696a0"]


def default_color(name):
    """Same rule as ReaSync.lua, so the launcher shows the colour you'll get."""
    h = 0
    for ch in (name or "").encode("utf-8"):
        h = (h * 31 + ch) % 1000003
    return PALETTE[h % len(PALETTE)]


def load_profile():
    try:
        v = json.loads((BASE / "profile.json").read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def save_color(hex_color):
    """Shared with ReaSync.lua (it recolours your tracks/items when this changes)."""
    v = load_profile()
    v["color"] = hex_color
    BASE.mkdir(parents=True, exist_ok=True)
    tmp = BASE / "profile.json.tmp"
    tmp.write_text(json.dumps(v), encoding="utf-8")
    os.replace(tmp, BASE / "profile.json")


# ----------------------------------------------------------------------------- log
def launcher_log(text):
    try:
        d = BASE / "logs"
        d.mkdir(parents=True, exist_ok=True)
        with open(d / time.strftime("launcher-%Y-%m-%d.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S ") + text.rstrip() + "\n")
    except OSError:
        pass


# ----------------------------------------------------------------------------- config
def load_config():
    try:
        c = json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        c = {}
    c.setdefault("username", os.environ.get("USERNAME") or os.environ.get("USER") or "")
    c.setdefault("projects", [])
    c.setdefault("server_code", "")   # SRV-...: everyone on the same server uses the same one
    c.setdefault("server", "")        # optional: host or host:port, if the server's address changed
    c.setdefault("reaper", "")
    return c


def save_config(c):
    BASE.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(c, indent=1), encoding="utf-8")
    os.replace(tmp, CONFIG)


def safe_name(s):
    """Same rule ReaSync.lua uses for session folder names."""
    out = "".join("_" if (ch in '<>:"/\\|?*' or ord(ch) < 32) else ch for ch in (s or ""))
    out = out.lstrip().rstrip(" .")
    return out or "Session"




def download_needed(name, media, full_res):
    """What opening this project would download, file by file against its session folder here:
    (to download now, to download for full-res). media: the server's [[name, size, proxy_size], ...]."""
    have, folder = {}, sessions_root() / safe_name(name)
    try:
        for f in folder.rglob("*"):
            if f.is_file():
                have[f.name.lower()] = f.stat().st_size
    except OSError:
        pass
    now = full = 0
    for entry in media:
        try:
            fname, size, psize = str(entry[0]), int(entry[1]), int(entry[2] or 0)
        except (TypeError, ValueError, IndexError):
            continue
        if fname.lower() in have:          # (the original is here)
            continue
        full += size
        if full_res or not psize:
            now += size
        elif (fname + ".proxy.opus").lower() not in have:
            now += psize
    return now, full


def write_transfer_settings(cfg):
    """transfer.json for the bridge (it reads it twice a second)."""
    try:
        BASE.mkdir(parents=True, exist_ok=True)
        tmp = BASE / "transfer.tmp"
        tmp.write_text(json.dumps({"paused": bool(cfg.get("transfers_paused")),
                                   "up_kbps": int(cfg.get("upload_limit_kbps") or 0)}), encoding="utf-8")
        os.replace(tmp, BASE / "transfer.json")
    except OSError:
        pass


def sessions_root():
    try:
        root = json.loads((BASE / "config.json").read_text(encoding="utf-8")).get("media_root")
        if root:
            return Path(root)
    except (OSError, ValueError):
        pass
    for base in (os.environ.get("OneDrive"), os.environ.get("USERPROFILE"), os.environ.get("HOME")):
        if base and os.path.isdir(os.path.join(base, "Documents")):
            return Path(base) / "Documents" / "REAPER Media" / "ReaSync Shared"
    return BASE / "Shared Media"


# ----------------------------------------------------------------------------- several servers
# launcher.json keeps "servers": [{"code", "name", "address"}] and each project's "server" (its server
# code). "server_code"/"server" stay the first server's, so older launchers keep working with it.
def server_key(code):
    """One spelling per server (codes can be pasted in other cases or with spaces)."""
    sc = rb.parse_server_code(code or "")
    return rb.make_server_code(sc[0], sc[1], bytes.fromhex(sc[2])) if sc else ""


def server_list(cfg):
    """The servers, moving an older single-server launcher.json over the first time. Changes cfg."""
    if not isinstance(cfg.get("servers"), list):
        cfg["servers"] = []
        if server_key(cfg.get("server_code")):
            sc = rb.parse_server_code(cfg["server_code"])
            cfg["servers"].append({"code": server_key(cfg["server_code"]), "name": sc[0],
                                   "address": cfg.get("server", "")})
    cfg["servers"] = [x for x in cfg["servers"] if isinstance(x, dict) and server_key(x.get("code"))]
    for x in cfg["servers"]:
        x["code"] = server_key(x["code"])   # (one spelling, so the window can match projects to servers)
    first = cfg["servers"][0]["code"] if cfg["servers"] else ""
    known = {x["code"] for x in cfg["servers"]}
    for p in cfg["projects"]:
        p["server"] = server_key(p.get("server"))
        if p["server"] not in known:
            p["server"] = first   # (from before there were several: it's on the one server)
    cfg["server_code"] = first
    cfg["server"] = cfg["servers"][0].get("address", "") if cfg["servers"] else ""
    return cfg["servers"]


def find_server(cfg, code):
    k = server_key(code)
    return next((x for x in server_list(cfg) if server_key(x["code"]) == k), None)


def for_server(cfg, code):
    """cfg as the server-talk functions expect it, for one server."""
    srv = find_server(cfg, code)
    if not srv:
        raise ConnectionError("that server isn't in your list any more - add it again in Settings")
    return dict(cfg, server_code=srv["code"], server=srv.get("address", ""))


def server_display(srv):
    sc = rb.parse_server_code(srv.get("code", ""))
    return srv.get("address") or (f"{sc[0]}:{sc[1]}" if sc else "")


# ----------------------------------------------------------------------------- server talk
def server_addr(cfg):
    """Where the server is: the address override if set, else the one in the server code."""
    if cfg.get("server"):
        return rb.server_address(cfg["server"])
    sc = rb.parse_server_code(cfg.get("server_code", ""))
    if not sc:
        raise ConnectionError("no server set - paste your server code in the settings at the bottom of the launcher")
    return sc[0], sc[1]


def _open(host, port, use_tls):
    s = socket.create_connection((host, port), timeout=8)
    binding = ""
    if use_tls:
        try:
            s = rb.tls_client_context().wrap_socket(s, server_hostname="reasync")
        except (ssl.SSLError, OSError):
            s.close()
            raise
        binding = rb.tls_binding(s)
        if not binding:
            s.close()
            raise ConnectionError("the encrypted connection showed no certificate")
    f = s.makefile("rwb")
    ch = json.loads(f.readline() or b"{}")
    return s, f, ch, binding


def _connect(cfg):
    """Connect and read the challenge - encrypted when the server can. The challenge's nonce comes back
    already bound to the server's certificate (rb.bind_nonce), so every proof made with it is too."""
    host, port = server_addr(cfg)
    use_tls = rb.tls_known(host, port)
    s, f, ch, binding = _open(host, port, use_tls)
    if not use_tls and ch.get("type") == "challenge" and ch.get("tls"):
        rb.tls_remember(host, port)   # (from now on, only encrypted)
        s.close()
        s, f, ch, binding = _open(host, port, True)
    if ch.get("type") != "challenge":
        s.close()
        raise ConnectionError(ch.get("error", "not a ReaSync server"))
    if ch.get("proto") != rb.PROTO:
        s.close()
        raise ConnectionError("the server runs a different ReaSync version")
    ch["nonce"] = rb.bind_nonce(ch["nonce"], binding)
    ch["encrypted"] = bool(binding)
    return s, f, ch


def test_connection(cfg):
    """Settings > Test connection: each step in plain words. Returns [{ok: True/False/None, text, hint}]."""
    out = []

    def step(ok, text, hint=""):
        out.append({"ok": ok, "text": text, "hint": hint})
        return ok

    try:
        host, port = server_addr(cfg)
    except (ConnectionError, ValueError) as e:
        step(False, str(e))
        return out
    try:
        t = time.monotonic()
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        ips = sorted({i[4][0] for i in infos})
        step(True, f"Found the address {host}" + (f" ({ips[0]})" if ips and ips[0] != host else ""))
    except OSError:
        step(False, f"Can't find {host}", "Check your internet connection. If the server's address changed, ask its owner "
                                         "for a new server code, or set the address override below.")
        return out
    times = []
    for _ in range(3):
        t = time.monotonic()
        try:
            c = socket.create_connection((host, port), timeout=6)
        except ConnectionRefusedError:
            step(False, f"{host} answered, but nothing is listening on port {port}",
                 "The ReaSync server isn't running, or it uses another port. Ask the owner to check it "
                 "(on the server: reasync status).")
            return out
        except (socket.timeout, TimeoutError):
            step(False, f"No answer from {host}:{port} (waited 6 seconds)",
                 "The server is off, or a firewall/router is blocking the port. The owner may need to forward "
                 f"port {port} on their router (or allow it in the firewall: sudo ufw allow {port}/tcp).")
            return out
        except OSError as e:
            step(False, f"Couldn't reach {host}:{port} ({e.strerror or e})",
                 "Check your internet connection, or whether a VPN or firewall on this PC is in the way.")
            return out
        times.append((time.monotonic() - t) * 1000)
        c.close()
    ms = sorted(times)[1]
    feel = "great" if ms < 40 else "fine" if ms < 120 else "slow - edits will take a moment to arrive"
    step(True, f"Reached the server - {ms:.0f} ms round trip ({feel})")
    try:
        s, f, ch = _connect(cfg)
        s.close()
    except ssl.SSLError as e:
        step(False, "The encrypted connection failed", f"The server used to encrypt but doesn't now ({e.reason or e}). "
                    "Ask its owner to check that openssl is installed there, or update ReaSync on the server.")
        return out
    except (ConnectionError, ValueError, OSError) as e:
        step(False, "It isn't answering like a ReaSync server", f"{e}. Something else may be using port {port}.")
        return out
    step(True, f"It's a ReaSync server: {ch.get('name') or 'ReaSync server'}")
    if ch.get("encrypted"):
        step(True, "The connection is encrypted")
    else:
        step(None, "The connection isn't encrypted", "This server runs an older ReaSync (or has no openssl). It works, "
                   "but people on the same network could read the traffic. Updating the server turns encryption on.")
    try:
        _admin(cfg, {"action": "check"})
        step(True, "Your server code is right")
    except ConnectionError as e:
        step(False, "The server code isn't right" if "code" in str(e) else f"The server said no: {e}",
             "Ask the server's owner for the server code again (on the server: reasync code).")
    return out


def _admin(cfg, req):
    sc = rb.parse_server_code(cfg.get("server_code", ""))
    if not sc:
        raise ConnectionError("that isn't a server code (they start with SRV-)")
    s, f, ch = _connect(cfg)
    try:
        req = dict(req, type="admin", key_mac=hmac.new(sc[2].encode(), ch["nonce"].encode(), hashlib.sha256).hexdigest())
        f.write((json.dumps(req) + "\n").encode())
        f.flush()
        rep = json.loads(f.readline() or b"{}")
        if rep.get("type") == "error":
            raise ConnectionError(rep.get("error", "the server said no"))
        return rep
    finally:
        s.close()


# ----------------------------------------------------------------------------- updates (from the server)
def _update_request(cfg, action):
    sc = rb.parse_server_code(cfg.get("server_code", ""))
    if not sc:
        raise ConnectionError("no server set")
    s, f, ch = _connect(cfg)
    try:
        cnonce = secrets.token_hex(16)
        f.write((json.dumps({"type": "admin", "action": action, "cnonce": cnonce,
                             "version": rb.VERSION, "knows": list(rb.UPDATE_FILES),   # (the files this launcher accepts)
                             "key_mac": hmac.new(sc[2].encode(), ch["nonce"].encode(), hashlib.sha256).hexdigest()})
                 + "\n").encode())
        f.flush()
        head = json.loads(f.readline() or b"{}")
        if head.get("type") == "error":
            raise ConnectionError(head.get("error", "the server said no"))
        want = hmac.new(sc[2].encode(), ("host:" + cnonce).encode(), hashlib.sha256).hexdigest()
        if head.get("type") != "update_info" or not hmac.compare_digest(str(head.get("proof", "")), want):
            raise ConnectionError("the server couldn't prove it's your server - not updating from it")
        if not rb.update_sig_ok(sc[2].encode(), cnonce, head):
            raise ConnectionError("the update list from the server wasn't signed - not updating from it")
        if action == "update_info":
            return head, None
        files = {}
        while True:
            msg = json.loads(f.readline() or b"{}")
            if msg.get("type") == "update_file":
                files[msg["name"]] = base64.b64decode(msg["data"])
            elif msg.get("type") == "update_done":
                return head, files
            else:
                raise ConnectionError("the update was cut off")
    finally:
        s.close()


def files_missing(folder=None):
    folder = folder or HERE
    return any(not (folder / n).is_file() for n in rb.platform_files())


def check_update(cfg):
    """The server's ReaSync, if it's newer than this one (or this install is missing files)."""
    info, _ = _update_request(cfg, "update_info")
    theirs, mine = rb.version_tuple(info.get("version")), rb.version_tuple(rb.VERSION)
    if theirs > mine or (theirs == mine and files_missing()):
        return info
    return None


def download_update(cfg):
    """The server (which proved it's ours, and signed its answer) says which version is current; the files
    themselves come from that version's GitHub release, never from the server."""
    info, _ = _update_request(cfg, "update_info")
    if rb.version_tuple(info.get("version")) < rb.version_tuple(rb.VERSION):
        raise ConnectionError("the server has an older ReaSync - not going back")
    files = rb.fetch_release(info.get("version"))
    return info["version"], files


def apply_update(files, folder=None):
    """Write the new files (Program Files: Windows asks for permission). Returns (ok, message)."""
    folder = folder or HERE
    stop_old_bridge()
    backup = BASE / ".reasync_backup"
    backup.mkdir(parents=True, exist_ok=True)
    for name in files:
        if (folder / name).exists():
            shutil.copy2(folder / name, backup / name)
    if os.name == "nt" and not rb.folder_writable(folder):
        stage = BASE / "update_staging"
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True)
        for name, data in files.items():
            (stage / name).write_bytes(data)
        ps1 = BASE / "update_install.ps1"
        ps1.write_text(rb.ELEVATED_COPY_PS1, encoding="utf-8")
        ver = files_version(files)
        code = rb.run_elevated("powershell.exe", f'-NoProfile -ExecutionPolicy Bypass -File "{ps1}" -Src "{stage}"'
                                                 f' -Dst "{str(folder).rstrip(os.sep)}" -Ver "{ver}"')
        shutil.rmtree(stage, ignore_errors=True)
        if code is None:
            return False, "Windows' permission prompt was declined, so nothing changed."
        if code != 0:
            return False, f"copying the files failed (code {code})"
        return True, ""
    for name, data in files.items():
        rb.replace_file(folder / name, data)
    return True, ""


def files_version(files):
    for line in files.get("reasync_bridge.py", b"").decode("utf-8", "replace").splitlines():
        if line.startswith("VERSION = "):
            return line.split("=", 1)[1].split("#")[0].strip().strip('"')
    return "?"


def check_server(cfg):
    """True if the server code is right (raises with the reason otherwise)."""
    return _admin(cfg, {"action": "check"}).get("type") == "ok"


def project_name_for(cfg, code):
    """Ask the server for a project's name (proves the project code works)."""
    prj = rb.parse_project_code(code)
    if not prj:
        raise ValueError("that isn't a project code (they look like ABCD-EFGH-JKLMN)")
    s, f, ch = _connect(cfg)
    try:
        pw = prj[1].encode()
        f.write((json.dumps({"type": "hello", "proto": rb.PROTO, "name": "launcher", "project": prj[0],
                             "mac": hmac.new(pw, ch["nonce"].encode(), hashlib.sha256).hexdigest()}) + "\n").encode())
        f.flush()
        wl = json.loads(f.readline() or b"{}")
        if wl.get("type") != "welcome":
            raise ConnectionError("the server doesn't know that project code" if "password" in str(wl.get("error"))
                                  else wl.get("error", "rejected"))
        return wl.get("project_name") or f"Project {prj[0]}"
    finally:
        s.close()


def owner_proof(token, nonce):
    """Proves we made a project (we hold its owner token) without sending the token."""
    return hmac.new(hashlib.sha256(token.encode()).hexdigest().encode(), nonce.encode(), hashlib.sha256).hexdigest()


_rpp_plugins = {}   # path -> ((mtime, size), names)


def rpp_plugins(path):
    """The plugins a saved REAPER project uses, by name (read again only when the file changed)."""
    try:
        s = os.stat(path)
        key = (s.st_mtime, s.st_size)
        if _rpp_plugins.get(str(path), (None,))[0] != key:
            names = set()
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    m = re.match(r"""\s*<(VST|JS|CLAP|AU|LV2|DX) (?:"([^"]*)"|'([^']*)'|`([^`]*)`|(\S+))""", line)
                    if m:
                        n = next((g for g in m.groups()[1:] if g), "")
                        names.add(rb.plugin_label("JS:" + n if m.group(1) == "JS" else n))
            _rpp_plugins[str(path)] = (key, sorted(names - {""}, key=str.lower))
        return _rpp_plugins[str(path)][1]
    except OSError:
        return []


def project_plugins(name, theirs, me):
    """What the song uses: what the server knows, plus what's in this computer's copy of it."""
    theirs = [e for e in theirs or [] if isinstance(e, dict) and e.get("n")]
    own = {}
    for e in theirs:
        for w in e.get("who") or []:
            own.setdefault(str(w), []).append(str(e["n"]))
    folder = sessions_root() / safe_name(name)
    mine = own.setdefault(me or "you", [])
    mine += [n for n in rpp_plugins(folder / (safe_name(name) + ".rpp")) if n not in mine]
    return rb.merge_plugins([str(e["n"]) for e in theirs if e.get("synced")], own)


def presence(cfg, codes, owners=None, by=""):
    """Who's online: (people on the server, {project code: {online, total, names}}). Counts for a project
    come back only for codes we really have (each is proven with its own password)."""
    sc = rb.parse_server_code(cfg.get("server_code", ""))
    if not sc:
        raise ConnectionError("no server set")
    s, f, ch = _connect(cfg)
    try:
        asks, by_id = [], {}
        for code in codes:
            prj = rb.parse_project_code(code)
            if prj:
                by_id[str(prj[0])] = code
                ask = {"id": prj[0], "mac": hmac.new(prj[1].encode(), ch["nonce"].encode(), hashlib.sha256).hexdigest()}
                if (owners or {}).get(code):
                    ask["owner"] = owner_proof(owners[code], ch["nonce"])
                asks.append(ask)
        f.write((json.dumps({"type": "admin", "action": "presence", "projects": asks, "by": by,
                             "key_mac": hmac.new(sc[2].encode(), ch["nonce"].encode(), hashlib.sha256).hexdigest()})
                 + "\n").encode())
        f.flush()
        rep = json.loads(f.readline() or b"{}")
        if rep.get("type") != "presence":
            raise ConnectionError(rep.get("error", "this server doesn't report who's online yet"))
        return int(rep.get("online") or 0), {by_id[k]: v for k, v in (rep.get("projects") or {}).items() if k in by_id}
    finally:
        s.close()


def project_admin(cfg, code, req, owner="", stream=None):
    """An admin request about one project, proven with that project's code (restore points, delete,
    backup). owner: our owner token for it, if we made it. stream(f, first_reply): reads a long answer."""
    sc = rb.parse_server_code(cfg.get("server_code", ""))
    prj = rb.parse_project_code(code)
    if not sc or not prj:
        raise ConnectionError("that project's codes aren't right")
    s, f, ch = _connect(cfg)
    try:
        req = dict(req, type="admin", key_mac=hmac.new(sc[2].encode(), ch["nonce"].encode(), hashlib.sha256).hexdigest(),
                   project={"id": prj[0], "mac": hmac.new(prj[1].encode(), ch["nonce"].encode(), hashlib.sha256).hexdigest()})
        if owner:
            req["project"]["owner"] = owner_proof(owner, ch["nonce"])
        f.write((json.dumps(req) + "\n").encode())
        f.flush()
        s.settimeout(30)
        rep = json.loads(f.readline() or b"{}")
        if rep.get("type") == "error":
            raise ConnectionError(rep.get("error", "the server said no"))
        if not rep:
            raise ConnectionError("this server doesn't do that yet - it needs a newer ReaSync")
        return stream(f, rep) if stream else rep
    finally:
        s.close()


def discord_link(cfg, code, name):
    """Tie the Discord account that typed /link to this ReaSync name. Returns their Discord name."""
    rep = _admin(cfg, {"action": "discord_link", "code": code, "name": name})
    if rep.get("type") != "ok":
        raise ConnectionError(rep.get("error", "the server didn't understand - is it up to date?"))
    return rep.get("user", "?")


def looks_like_code(text):
    """A server code, or something written like a project code (ABCD-EFGH-JKLMN), pasted as a 'title'."""
    import re
    m = re.search(r"(?<![A-Za-z0-9])[A-Za-z0-9]{4}-[A-Za-z0-9]{4}-[A-Za-z0-9]{5}(?![A-Za-z0-9])", text)
    return bool(rb.parse_server_code(text) or (m and rb.parse_project_code(m.group(0))))


def create_project(cfg, name, by, discord=True):
    """Returns (title, code, owner token). The token (from servers 1.4.3+) lets us delete it later."""
    rep = _admin(cfg, {"action": "new_project", "project_name": name, "by": by, "discord": bool(discord)})
    if rep.get("type") != "project_created":
        raise ConnectionError("the server didn't create the project")
    return rep["name"], rep["code"], str(rep.get("owner") or "")


def save_backup(cfg, proj, dest, progress=lambda t: None):
    """A backup zip of one project: its folder here (what REAPER opens, without proxies) and the
    server's copy (every original audio file, its history, restore points and chat) in 'Server copy'."""
    import zipfile
    name = safe_name(proj["name"])
    local = sessions_root() / name
    tmp = Path(str(dest) + ".part")
    have = {}
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
        if local.is_dir():
            for f in sorted(local.rglob("*")):
                rel = f.relative_to(local)
                if f.is_file() and rel.parts[0] != "ReaSync Proxies" and not f.name.endswith((".part", ".tmp")):
                    big = f.suffix.lower() in (".wav", ".flac", ".mp3", ".ogg", ".opus", ".aif", ".aiff", ".m4a")
                    z.write(f, f"{name}/{rel.as_posix()}", zipfile.ZIP_STORED if big else zipfile.ZIP_DEFLATED)
                    have[f.name.lower()] = f.stat().st_size
            progress(f"Saved your copy of \"{proj['name']}\" - now the server's...")

        def stream(f, rep):
            if rep.get("type") != "backup":
                raise ConnectionError(rep.get("error") or "the server didn't send a backup")
            total, done, out = int(rep.get("bytes") or 0), 0, None
            while True:
                msg = json.loads(f.readline() or b"{}")
                t = msg.get("type")
                if t == "backup_file":
                    if out:
                        out.close()
                    rel = str(msg.get("name") or "")
                    if not rel or rel.startswith("/") or ".." in rel.split("/"):
                        raise ConnectionError("the server sent a strange file name")
                    # (audio we already put in from here is the same file: skip it)
                    dup = rel.startswith("media/") and have.get(rel.rsplit("/", 1)[-1].lower()) == msg.get("size")
                    out = None if dup else z.open(f"{name}/Server copy/{rel}", "w", force_zip64=True)
                    if dup:
                        done += int(msg.get("size") or 0)
                elif t == "chunk":
                    b = base64.b64decode(msg["data"])
                    if out:
                        out.write(b)
                        done += len(b)
                    if total:
                        progress(f"Downloading the server's copy... {done * 100 // max(total, 1)}%")
                elif t == "backup_done":
                    if out:
                        out.close()
                    return {"ok": True}
                else:
                    raise ConnectionError(msg.get("error") or "the backup stopped halfway")
        project_admin(cfg, proj["code"], {"action": "backup"}, stream=stream)
    os.replace(tmp, dest)
    return dest


def invite_text(cfg, proj):
    t = f'Join my ReaSync project "{proj["name"]}" - project code: {proj["code"]}'
    if cfg.get("server_code"):
        t += f'  (server code, if you haven\'t set it yet: {cfg["server_code"]})'
    return t


# ----------------------------------------------------------------------------- start from a saved project
SKIP = (".rpp-bak", ".reapeaks", ".rpp-undo", ".rpl-bak")


def import_plan(rpp_path):
    """What copying this project's folder would take: (files, bytes)."""
    src = Path(rpp_path).parent
    n = size = 0
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d.lower() != "backups"]
        for f in files:
            if not f.lower().endswith(SKIP):
                n += 1
                try:
                    size += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
    return n, size


def import_project(rpp_path, title, progress=None):
    """Copy a (consolidated) project's folder into the new project's session folder, so its audio
    is inside the shared folder; the .rpp is named after the project. Returns the new .rpp path."""
    src_rpp = Path(rpp_path)
    if not src_rpp.is_file() or src_rpp.suffix.lower() != ".rpp":
        raise ValueError("pick a REAPER project (.rpp)")
    dest = sessions_root() / safe_name(title)
    if dest.exists() and any(dest.iterdir()):
        raise ValueError(f"{dest} already has files in it")
    src = src_rpp.parent
    done = 0
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d.lower() != "backups"]
        rel = Path(root).relative_to(src)
        for f in files:
            if f.lower().endswith(SKIP):
                continue
            a = Path(root) / f
            b = dest / rel / (safe_name(title) + ".rpp" if a == src_rpp else f)
            b.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(a, b)
            done += 1
            if progress:
                progress(done)
    return str(dest / (safe_name(title) + ".rpp"))


# ----------------------------------------------------------------------------- the Windows install
# BEGIN EMBEDDED SETUP (generated by tools/embed_launcher.py from windows/*.ps1)
SETUP_PS1 = r'''# ReaSync setup (runs elevated, started by the ReaSync launcher).
# Installs to Program Files, adds Start menu + desktop shortcuts and an entry in
# Settings > Apps (with an uninstaller), and points REAPER's ReaSync actions at the install.
param([string]$Config)
$ErrorActionPreference = 'Stop'
$c = Get-Content -Raw -LiteralPath $Config | ConvertFrom-Json
$result = @{ ok = $false; error = ''; dest = '' }
$utf8 = New-Object System.Text.UTF8Encoding($false)   # no BOM (REAPER reads these files)
try {
    $dest = Join-Path $env:ProgramFiles 'ReaSync'
    $result.dest = $dest
    New-Item -ItemType Directory -Force -Path $dest | Out-Null

    # 1. the program files
    foreach ($f in $c.files) {
        $src = Join-Path $c.source $f
        if (Test-Path -LiteralPath $src) {
            $to = Join-Path $dest $f
            if ($f -like '*.exe' -and (Test-Path -LiteralPath $to)) {   # (a running program can be renamed, not overwritten)
                Remove-Item -LiteralPath ($to + '.old') -Force -ErrorAction SilentlyContinue
                Move-Item -LiteralPath $to -Destination ($to + '.old') -Force
            }
            Copy-Item -LiteralPath $src -Destination $to -Force
        }
    }
    [System.IO.File]::WriteAllText((Join-Path $dest 'uninstall.ps1'), [string]$c.uninstall, $utf8)
    $info = @{ version = $c.version; pythonw = $c.pythonw; python = $c.python; res = $c.res; installed = (Get-Date).ToString('s') }
    [System.IO.File]::WriteAllText((Join-Path $dest 'install.json'), ($info | ConvertTo-Json), $utf8)

    # 2. REAPER: small stand-ins in REAPER's Scripts folder run the installed scripts
    if ($c.res -and (Test-Path -LiteralPath $c.res)) {
        $sd = Join-Path $c.res 'Scripts\ReaSync'
        New-Item -ItemType Directory -Force -Path $sd | Out-Null
        foreach ($old in (Get-ChildItem -LiteralPath $sd -File -ErrorAction SilentlyContinue)) {
            Remove-Item -LiteralPath $old.FullName -Force -ErrorAction SilentlyContinue   # the old copy
        }
        foreach ($s in @('ReaSync.lua', 'ReaSync - Toggle rehearsal on selected tracks.lua',
                         'ReaSync - Undo my last change.lua', 'ReaSync - Redo my last change.lua')) {
            $stub = "-- ReaSync is installed in Program Files: this runs it from there.`r`n" +
                    "dofile([[" + (Join-Path $dest $s) + "]])`r`n"
            [System.IO.File]::WriteAllText((Join-Path $sd $s), $stub, $utf8)
        }
        # the Actions list (only while REAPER is closed)
        $kb = Join-Path $c.res 'reaper-kb.ini'
        if (-not (Get-Process -Name reaper -ErrorAction SilentlyContinue)) {
            $lines = @()
            if (Test-Path -LiteralPath $kb) { $lines = @(Get-Content -LiteralPath $kb -Encoding UTF8) }
            $add = @()
            $want = @(
                @('RS_ReaSync_main', 'SCR 4 0 RS_ReaSync_main "Custom: ReaSync.lua" "ReaSync\ReaSync.lua"'),
                @('RS_ReaSync_rehearsal', 'SCR 4 0 RS_ReaSync_rehearsal "Custom: ReaSync - Toggle rehearsal on selected tracks.lua" "ReaSync\ReaSync - Toggle rehearsal on selected tracks.lua"'),
                @('RS_ReaSync_undo ', 'SCR 4 0 RS_ReaSync_undo "Custom: ReaSync - Undo my last change.lua" "ReaSync\ReaSync - Undo my last change.lua"'),
                @('RS_ReaSync_redo ', 'SCR 4 0 RS_ReaSync_redo "Custom: ReaSync - Redo my last change.lua" "ReaSync\ReaSync - Redo my last change.lua"'))
            foreach ($w in $want) {
                if (-not ($lines | Where-Object { $_.Contains($w[0]) })) { $add += $w[1] }
            }
            # Ctrl+Z stays REAPER's own (older versions bound it to ReaSync's undo: take that out)
            $before = $lines.Count
            $lines = @($lines | Where-Object { $_ -notmatch '^KEY .*_RS_ReaSync_(undo|redo)' })
            if ($add.Count -gt 0 -or $lines.Count -ne $before) {
                [System.IO.File]::WriteAllLines($kb, [string[]]($lines + $add), $utf8)
            }
            $result.kb = 'ok'
        } else {
            $result.kb = 'reaper running'
        }
    }

    # 3. shortcuts: Start menu (everyone) and desktop
    $ws = New-Object -ComObject WScript.Shell
    function New-Shortcut([string]$Path, [string]$Target, [string]$Arguments, [string]$Description) {
        $s = $ws.CreateShortcut($Path)
        $s.TargetPath = $Target
        $s.Arguments = $Arguments
        $s.WorkingDirectory = $dest
        $s.IconLocation = (Join-Path $dest 'reasync.ico') + ',0'
        $s.Description = $Description
        $s.Save()
    }
    $launcher = '"' + (Join-Path $dest 'reasync_launcher.py') + '"'
    $app, $appArgs = $c.pythonw, $launcher
    $exe = Join-Path $dest 'ReaSync.exe'
    if (Test-Path -LiteralPath $exe) { $app, $appArgs = $exe, '' }   # the launcher window (it finds Python in install.json)
    $sm = Join-Path $env:ProgramData 'Microsoft\Windows\Start Menu\Programs\ReaSync'
    New-Item -ItemType Directory -Force -Path $sm | Out-Null
    New-Shortcut (Join-Path $sm 'ReaSync.lnk') $app $appArgs 'Live-sync REAPER projects with your friends'
    $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    New-Shortcut (Join-Path $sm 'Uninstall ReaSync.lnk') $ps ('-NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $dest 'uninstall.ps1') + '"') 'Remove ReaSync'
    $readme = $ws.CreateShortcut((Join-Path $sm 'ReaSync help.lnk'))
    $readme.TargetPath = Join-Path $dest 'README.md'
    $readme.Save()
    New-Shortcut (Join-Path $env:Public 'Desktop\ReaSync.lnk') $app $appArgs 'Live-sync REAPER projects with your friends'
    # the old desktop shortcut (to ReaSync.bat) would start an old copy
    if ($c.user_desktop) {
        $oldlnk = Join-Path $c.user_desktop 'ReaSync.lnk'
        if (Test-Path -LiteralPath $oldlnk) {
            $t = $ws.CreateShortcut($oldlnk).TargetPath
            if ($t -like '*ReaSync.bat') { Remove-Item -LiteralPath $oldlnk -Force -ErrorAction SilentlyContinue }
        }
    }

    # 4. Settings > Apps (Add or remove programs)
    $key = 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\ReaSync'
    New-Item -Path $key -Force | Out-Null
    $kb_size = [int](((Get-ChildItem -LiteralPath $dest -Recurse -File | Measure-Object -Property Length -Sum).Sum) / 1024)
    New-ItemProperty -Path $key -Name DisplayName -Value 'ReaSync' -PropertyType String -Force | Out-Null
    New-ItemProperty -Path $key -Name DisplayVersion -Value ([string]$c.version) -PropertyType String -Force | Out-Null
    New-ItemProperty -Path $key -Name Publisher -Value 'ReaSync' -PropertyType String -Force | Out-Null
    New-ItemProperty -Path $key -Name DisplayIcon -Value (Join-Path $dest 'reasync.ico') -PropertyType String -Force | Out-Null
    New-ItemProperty -Path $key -Name InstallLocation -Value $dest -PropertyType String -Force | Out-Null
    New-ItemProperty -Path $key -Name UninstallString -Value ('"' + $ps + '" -NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $dest 'uninstall.ps1') + '"') -PropertyType String -Force | Out-Null
    New-ItemProperty -Path $key -Name NoModify -Value 1 -PropertyType DWord -Force | Out-Null
    New-ItemProperty -Path $key -Name NoRepair -Value 1 -PropertyType DWord -Force | Out-Null
    New-ItemProperty -Path $key -Name EstimatedSize -Value $kb_size -PropertyType DWord -Force | Out-Null

    $result.ok = $true
} catch {
    $result.error = $_.Exception.Message
}
[System.IO.File]::WriteAllText([string]$c.result, ($result | ConvertTo-Json), $utf8)
if ($result.ok) { exit 0 } else { exit 1 }
'''
UNINSTALL_PS1 = r'''# ReaSync uninstaller (Settings > Apps, or Start menu > ReaSync > Uninstall ReaSync).
# Your projects and session folders (your audio) are never touched.
$ErrorActionPreference = 'SilentlyContinue'
$me = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Start-Process -FilePath powershell.exe -Verb RunAs -ArgumentList ('-NoProfile -ExecutionPolicy Bypass -File "' + $PSCommandPath + '"')
    exit
}
Add-Type -AssemblyName System.Windows.Forms
$ok = [System.Windows.Forms.MessageBox]::Show("Remove ReaSync from this computer?`n`nYour projects and session folders (your audio) are kept.",
                                              'Uninstall ReaSync', 'YesNo', 'Question')
if ($ok -ne 'Yes') { exit }
$dest = Split-Path -Parent $PSCommandPath
$info = $null
try { $info = Get-Content -Raw -LiteralPath (Join-Path $dest 'install.json') | ConvertFrom-Json } catch {}

# stop the launcher / bridge
Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
    Where-Object { $_.CommandLine -like '*reasync_*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Get-Process -Name ReaSync -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -like (Join-Path $dest '*') } | Stop-Process -Force

# shortcuts and the Settings > Apps entry
Remove-Item -LiteralPath (Join-Path $env:ProgramData 'Microsoft\Windows\Start Menu\Programs\ReaSync') -Recurse -Force
Remove-Item -LiteralPath (Join-Path $env:Public 'Desktop\ReaSync.lnk') -Force
Remove-Item -LiteralPath 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\ReaSync' -Recurse -Force

# REAPER: the stand-in scripts (the actions stay in the list but do nothing harmful)
if ($info -and $info.res) {
    Remove-Item -LiteralPath (Join-Path $info.res 'Scripts\ReaSync') -Recurse -Force
    $wipe = [System.Windows.Forms.MessageBox]::Show("Also delete your ReaSync settings, logs and project list?`n`n(Session folders with your audio are kept either way.)",
                                                    'Uninstall ReaSync', 'YesNo', 'Question')
    if ($wipe -eq 'Yes') { Remove-Item -LiteralPath (Join-Path $info.res 'ReaSync') -Recurse -Force }
}

# the program folder (after this script has finished)
Start-Process -FilePath cmd.exe -WindowStyle Hidden -ArgumentList ('/c timeout /t 2 /nobreak >nul & rmdir /s /q "' + $dest + '"')
[System.Windows.Forms.MessageBox]::Show('ReaSync has been removed.', 'Uninstall ReaSync', 'OK', 'Information') | Out-Null
'''
# END EMBEDDED SETUP


def running_installed():
    try:
        return os.name == "nt" and os.path.samefile(HERE, PF_DIR)
    except OSError:
        return False


def installed_launcher():
    p = PF_DIR / "reasync_launcher.py"
    return p if WINDOWS and p.exists() else None


def installed_version():
    """The Program Files copy's version ((0,) when there's none)."""
    return file_version(PF_DIR / "reasync_bridge.py") if installed_launcher() else (0,)


def stale_install():
    """The Program Files copy's version when it's older than this copy (its shortcuts would open an old
    ReaSync), else ""."""
    if not WINDOWS or running_installed() or not installed_launcher():
        return ""
    theirs = installed_version()
    if theirs >= rb.version_tuple(rb.VERSION):
        return ""
    return ".".join(str(x) for x in theirs)


def update_installed(files=None):
    """Bring the Program Files copy up to this one (Windows asks for permission). Returns (ok, message)."""
    if files is None:
        files = {n: (HERE / n).read_bytes() for n in rb.platform_files() if (HERE / n).is_file()}
    launcher_log(f"updating the installed copy in {PF_DIR} to {files_version(files)}")
    return apply_update(files, PF_DIR)


SWEEP_EXTRA = ["ReaSync - move 0.3 users.bat", "ReaSync.exe.old", "reasync_migrate.py"]


def sweepable(folder):
    """True for an old copy of ReaSync that may be removed: one that ran (or took the links) before, isn't
    the installed one or this one, isn't in REAPER's Scripts, the temp folder or a git checkout (the
    developer's), and isn't newer than the installed copy."""
    try:
        folder = Path(folder).resolve()
        if not (folder / "reasync_bridge.py").is_file() or not (folder / "reasync_launcher.py").is_file():
            return False
        if os.path.samefile(folder, HERE) or (PF_DIR.exists() and os.path.samefile(folder, PF_DIR)):
            return False
    except OSError:
        return False
    if folder.parent.name.lower() == "scripts" or (folder / "install.json").exists():
        return False
    try:
        folder.relative_to(Path(tempfile.gettempdir()).resolve())
        return False
    except ValueError:
        pass
    if any((d / ".git").exists() for d in [folder, *folder.parents]):
        return False
    return file_version(folder / "reasync_bridge.py") <= installed_version()


def sweep_copy(folder):
    """Remove an old copy's ReaSync files (and the folder, once empty). True when it's gone."""
    folder = Path(folder)
    ok = True
    for name in list(rb.UPDATE_FILES) + SWEEP_EXTRA:
        f = folder / name
        try:
            if f.is_file():
                f.unlink()
        except OSError:
            ok = False   # (a ReaSync.exe that's still running: next time)
    for d in (".reasync_backup", "__pycache__"):
        if (folder / d).is_dir():
            shutil.rmtree(folder / d, ignore_errors=True)
    try:
        if not any(folder.iterdir()):
            folder.rmdir()
    except OSError:
        pass
    launcher_log(f"removed the old ReaSync copy in {folder}" if ok else f"couldn't remove all of {folder} yet")
    return ok


def remember_copy(cfg):
    """Note where this (not installed) copy is, so the installed one can tidy it away later."""
    if not WINDOWS or running_installed():
        return False
    here = str(HERE)
    copies = cfg.setdefault("copies", [])
    if here in copies:
        return False
    copies.append(here)
    del copies[:-20]
    return True


def sweep_copies(cfg):
    """Run by the installed copy: remove the old copies that ran before. Returns the folders removed."""
    if not WINDOWS or not running_installed():
        return []
    gone, keep = [], []
    for c in cfg.get("copies", []):
        if not Path(c).exists():
            continue
        if sweepable(c) and sweep_copy(c):
            gone.append(c)
        elif Path(c, "reasync_bridge.py").exists():
            keep.append(c)
    cfg["copies"] = keep
    return gone


def pythonw_path():
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


def user_desktop():
    if os.name == "nt":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(260)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf) == 0:   # CSIDL_DESKTOPDIRECTORY
                return buf.value
        except (OSError, AttributeError):
            pass
    return str(Path.home() / "Desktop")


def reaper_running():
    return os.name == "nt" and "reaper.exe" in _tasklist("imagename eq reaper.exe")


def prepare_setup(work: Path, res, reaper=""):
    """The setup script and what it should do (testable without Windows)."""
    work.mkdir(parents=True, exist_ok=True)
    ps1 = work / "setup.ps1"
    ps1.write_text(SETUP_PS1, encoding="utf-8-sig")
    cfgp = work / "setup.json"
    cfgp.write_text(json.dumps({
        "source": str(HERE), "files": [f for f in rb.UPDATE_FILES if (HERE / f).is_file()],
        "version": rb.VERSION, "pythonw": pythonw_path(), "python": python_for_bridge(),
        "res": str(res), "reaper": reaper or "", "user_desktop": user_desktop(),
        "uninstall": UNINSTALL_PS1, "result": str(work / "result.json")}, indent=1), encoding="utf-8")
    return ps1, cfgp


def install_windows(res, reaper=""):
    """Install into Program Files (Windows asks for permission). Returns (ok, message)."""
    stop_old_bridge()
    work = Path(tempfile.mkdtemp(prefix="ReaSyncSetup-"))
    ps1, cfgp = prepare_setup(work, res, reaper)
    launcher_log(f"installing into {PF_DIR} (setup in {work})")
    code = rb.run_elevated("powershell.exe", f'-NoProfile -ExecutionPolicy Bypass -File "{ps1}" -Config "{cfgp}"')
    if code is None:
        return False, "Windows' permission prompt was declined, so nothing was installed."
    try:
        res_ = json.loads((work / "result.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        res_ = {"ok": False, "error": f"the setup didn't finish (code {code})"}
    launcher_log(f"setup result: {res_}")
    if res_.get("ok") and res_.get("kb") == "reaper running":
        return True, "Installed. (Ctrl+Z for 'undo only mine' gets set up next time you install with REAPER closed.)"
    return bool(res_.get("ok")), res_.get("error") or ""


def unbind_ctrl_z(res):
    """Older versions bound Ctrl+Z / Ctrl+Shift+Z to ReaSync's undo, which changed plain REAPER too.
    Put REAPER's own back (only possible while REAPER is closed). Returns True if something changed."""
    kb = Path(res) / "reaper-kb.ini"
    try:
        lines = kb.read_text(encoding="utf-8", errors="surrogateescape").splitlines(keepends=True)
    except OSError:
        return False
    keep = [ln for ln in lines if not (ln.startswith("KEY ") and ("_RS_ReaSync_undo" in ln or "_RS_ReaSync_redo" in ln))]
    if len(keep) == len(lines) or reaper_running():
        return False
    tmp = kb.with_suffix(".ini.reasync_tmp")
    tmp.write_text("".join(keep), encoding="utf-8", errors="surrogateescape")
    os.replace(tmp, kb)
    launcher_log("Ctrl+Z / Ctrl+Shift+Z are REAPER's own again (removed ReaSync's key bindings)")
    return True


def start_installed(reaper=""):
    args = [pythonw_path(), str(PF_DIR / "reasync_launcher.py")] + (["--reaper", reaper] if reaper else [])
    subprocess.Popen(args, cwd=str(PF_DIR))


# ----------------------------------------------------------------------------- open a project
def reasync_running():
    try:
        a = json.loads(ALIVE.read_text(encoding="utf-8"))
        return time.time() - float(a.get("t", 0)) < 6
    except (OSError, ValueError):
        return False


def _quiet():
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def _tasklist(filt):
    """tasklist's output as lower-case text. Read as bytes: its code page varies by Windows language
    (and Python 3.15+ decodes text as UTF-8), so decoding it strictly can fail."""
    out = subprocess.run(["tasklist", "/fi", filt], capture_output=True, **_quiet()).stdout
    return out.decode("ascii", "replace").lower()


def stop_old_bridge():
    try:
        pid = int(PIDFILE.read_text().strip())
    except (OSError, ValueError):
        return
    try:
        if os.name == "nt":
            if "python" not in _tasklist(f"PID eq {pid}"):   # that number may belong to something else by now
                return
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, **_quiet())
        else:
            os.kill(pid, 15)
    except OSError:
        pass


def python_for_bridge():
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":   # the bridge wants a console window (minimised)
        cand = exe.with_name("python.exe")
        if cand.exists():
            return str(cand)
    return str(exe)


def open_project(cfg, proj, reaper_path="", hidden=False):
    name = proj["name"]
    folder = sessions_root() / safe_name(name)
    rpp = folder / (safe_name(name) + ".rpp")
    prj = rb.parse_project_code(proj["code"])
    launch = {"seq": time.time_ns(), "project_id": prj[0] if prj else None, "project_name": name,
              "code": proj["code"], "rpp": str(rpp) if rpp.exists() else "",
              "use_current": bool(proj.pop("use_current", False))}
    BASE.mkdir(parents=True, exist_ok=True)
    tmp = LAUNCH.with_suffix(".tmp")
    tmp.write_text(json.dumps(launch), encoding="utf-8")
    os.replace(tmp, LAUNCH)

    stop_old_bridge()
    srv = cfg.get("server_code") or cfg.get("server")
    if not srv:
        raise ConnectionError("no server set - paste your server code in the settings at the bottom of the launcher")
    args = [python_for_bridge(), str(HERE / "reasync_bridge.py"), "join", proj["code"],
            "--name", cfg["username"] or "guest", "--dir", str(BASE), "--server", srv]
    if cfg.get("server") and cfg.get("server_code"):
        args += ["--server-address", cfg["server"]]
    kw = {}
    if os.name == "nt" and hidden:   # the new launcher window shows the bridge's log in its Log tab
        kw = {"creationflags": subprocess.CREATE_NO_WINDOW, "stdout": subprocess.DEVNULL,
              "stderr": subprocess.DEVNULL, "stdin": subprocess.DEVNULL}
    elif os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 7   # SW_SHOWMINNOACTIVE
        kw = {"creationflags": subprocess.CREATE_NEW_CONSOLE, "startupinfo": si}
    p = subprocess.Popen(args, **kw)
    PIDFILE.write_text(str(p.pid))
    launcher_log(f"opened \"{name}\" - bridge pid {p.pid}")

    if reasync_running():
        return "ReaSync is switching to this project"
    script = HERE / "ReaSync.lua"
    reaper = reaper_path or cfg.get("reaper") or ""
    if not reaper or not os.path.exists(reaper):
        return "Bridge started - now run ReaSync from REAPER's Actions list"
    running = os.name == "nt" and "reaper.exe" in _tasklist("imagename eq reaper.exe")
    if not running:
        unbind_ctrl_z(BASE.parent)
    subprocess.Popen([reaper, "-nonewinst", str(script)] if running else [reaper, str(script)])
    launcher_log(f"started REAPER ({'already running' if running else 'new'}): {reaper}")
    return "Opening REAPER..." if not running else "Sent to your open REAPER - the ReaSync window opens there"


# ----------------------------------------------------------------------------- window
def run_gui(cfg, reaper_path, want_install=False, install_res=None):
    import tkinter as tk
    from tkinter import ttk, messagebox, simpledialog, colorchooser, filedialog

    root = tk.Tk()
    root.title(f"ReaSync {rb.VERSION}")

    def on_error(exc, val, tb):
        import traceback
        text = "".join(traceback.format_exception(exc, val, tb))
        launcher_log("ERROR\n" + text)
        messagebox.showerror("ReaSync", f"Something went wrong:\n{val}\n\n(details in {BASE / 'logs'})")
        status.set("")
    root.report_callback_exception = on_error
    try:
        root.tk.call("tk", "scaling", max(1.0, root.winfo_fpixels("1i") / 72.0))
    except tk.TclError:
        pass
    root.geometry("820x640")
    logo = None
    try:   # the ReaSync logo: window/taskbar icon, and at the top of the window
        if (HERE / "reasync_logo.png").exists():
            logo = tk.PhotoImage(file=str(HERE / "reasync_logo.png"))
            root.iconphoto(True, logo)
        if os.name == "nt" and (HERE / "reasync.ico").exists():
            root.iconbitmap(default=str(HERE / "reasync.ico"))
    except Exception:   # (no image support: just no logo)
        logo = None
    status = tk.StringVar(value="")

    top = ttk.Frame(root, padding=10)
    top.pack(fill="x")
    if logo is not None:
        try:
            small = logo.subsample(max(1, logo.width() // 40))
            lbl = tk.Label(top, image=small)
            lbl.image = small
            lbl.pack(side="left", padx=(0, 10))
        except Exception:
            pass
    ttk.Label(top, text="Your name:").pack(side="left")
    name_var = tk.StringVar(value=cfg["username"])
    ent = ttk.Entry(top, textvariable=name_var, width=24)
    ent.pack(side="left", padx=6)

    def save_name(*_):
        cfg["username"] = name_var.get().strip()[:40]
        save_config(cfg)
    ttk.Label(top, text="(what others see)").pack(side="left")
    swatch = tk.Label(top, text="      ", relief="groove")
    swatch.pack(side="left", padx=(16, 4))

    def show_color(*_):
        swatch.configure(bg=load_profile().get("color") or default_color(name_var.get().strip()))
    name_var.trace_add("write", save_name)
    name_var.trace_add("write", show_color)

    def pick_color():
        cur = load_profile().get("color") or default_color(name_var.get().strip())
        _, hx = colorchooser.askcolor(color=cur, title="Your colour (your tracks and items get it)", parent=root)
        if hx:
            save_color(hx.lower())
            show_color()
            status.set("Colour saved - your tracks and items will use it")
    ttk.Button(top, text="Your colour...", command=pick_color).pack(side="left")
    show_color()
    online_var = tk.StringVar(value="")
    ttk.Label(top, textvariable=online_var, font=("Segoe UI", 11, "bold")).pack(side="right")

    mid = ttk.Frame(root, padding=(10, 0))
    mid.pack(fill="both", expand=True)
    tree = ttk.Treeview(mid, columns=("name", "online", "code", "last"), show="headings", selectmode="browse")
    for col, title, w in (("name", "Project", 220), ("online", "Online", 110), ("code", "Project code", 240),
                          ("last", "Last opened", 150)):
        tree.heading(col, text=title)
        tree.column(col, width=w)
    tree.pack(fill="both", expand=True, side="left")
    sb = ttk.Scrollbar(mid, orient="vertical", command=tree.yview)
    sb.pack(side="left", fill="y")
    tree.configure(yscrollcommand=sb.set)

    live = {"projects": {}}

    def online_text(code):
        x = live["projects"].get(code)
        return f"{x['online']}/{x['total']} online" if x else ""

    def refresh():
        sel = tree.selection()
        tree.delete(*tree.get_children())
        for i, p in enumerate(sorted(cfg["projects"], key=lambda x: -x.get("last", 0))):
            last = time.strftime("%d %b %Y %H:%M", time.localtime(p["last"])) if p.get("last") else "-"
            tree.insert("", "end", iid=p["code"], values=(p["name"], online_text(p["code"]), p["code"], last))
        if sel and sel[0] in tree.get_children():
            tree.selection_set(sel[0])

    def poll_online():
        """Every 15 s (in the background): who's online on the server and in each of my projects."""
        if not rb.parse_server_code(cfg.get("server_code", "")) or live.get("busy"):
            return
        live["busy"] = True
        result = {}

        def work():
            try:
                result["v"] = presence(cfg, [p["code"] for p in cfg["projects"]])
            except (OSError, ConnectionError, ValueError) as e:
                result["error"] = str(e)

        import threading
        th = threading.Thread(target=work, daemon=True)
        th.start()

        def done():
            if th.is_alive():
                root.after(200, done)
                return
            live["busy"] = False
            if "v" in result:
                n, live["projects"] = result["v"]
                online_var.set(f"\u25cf {n} user{'s' if n != 1 else ''} online")
            else:
                online_var.set("server offline" if "timed out" in result.get("error", "") or "refused" in
                               result.get("error", "") else "")
                live["projects"] = {}
            refresh()
        root.after(200, done)

    def poll_loop():
        poll_online()
        root.after(15000, poll_loop)

    def selected():
        sel = tree.selection()
        return next((p for p in cfg["projects"] if p["code"] == sel[0]), None) if sel else None

    def do_open(*_):
        p = selected()
        if not p:
            status.set("Pick a project first")
            return
        if not cfg["username"]:
            messagebox.showinfo("ReaSync", "Pick a name first - it's what others see.")
            ent.focus_set()
            return
        p["last"] = time.time()
        save_config(cfg)
        refresh()
        if not need_server():
            return
        status.set("Starting...")
        root.update()
        try:
            status.set(open_project(cfg, p, reaper_path))
        except (OSError, ConnectionError) as e:
            messagebox.showerror("ReaSync", f"Couldn't start: {e}")
            status.set("")

    def ask_server(first=False):
        """Paste the server code (once). Returns True if a working server is set."""
        msg = ("Paste the SERVER CODE (starts with SRV-).\n\nEveryone working together uses the same one -\n"
               "whoever runs the server gets it with:  sudo reasync code")
        code = simpledialog.askstring("Your ReaSync server", msg, parent=root,
                                      initialvalue=cfg.get("server_code", ""))
        if not code:
            return False
        if not rb.parse_server_code(code):
            messagebox.showerror("ReaSync", "That isn't a server code - they start with SRV-.")
            return False
        return set_server(code)

    def set_server(code):
        sc = rb.parse_server_code(code)
        trial = dict(cfg, server_code=rb.make_server_code(sc[0], sc[1], bytes.fromhex(sc[2])))
        status.set("Checking the server code...")
        root.update()
        try:
            check_server(trial)
        except (OSError, ConnectionError, ValueError) as e:
            messagebox.showerror("ReaSync", f"Couldn't use that server:\n{e}\n\n"
                                 "If the server's address changed, set the address override\n"
                                 "in the settings at the bottom of the window.")
            status.set("")
            return False
        cfg["server_code"] = trial["server_code"]
        save_config(cfg)
        show_server()
        settings_from_cfg()
        status.set("Server set")
        poll_online()
        return True

    def need_server():
        return bool(rb.parse_server_code(cfg.get("server_code", ""))) or ask_server()

    def do_join(text=None):
        if text is None:
            text = simpledialog.askstring("Join a project", "Paste the project code (or the whole invite) you were sent:",
                                          parent=root)
        if not text:
            return
        if rb.parse_server_code(text) and (not cfg.get("server_code") or
                                           rb.parse_server_code(text) != rb.parse_server_code(cfg["server_code"])):
            if not set_server(text):
                return
        prj = rb.parse_project_code(text)
        if not prj:
            if not rb.parse_server_code(text):
                messagebox.showerror("ReaSync", "That doesn't look like a project code (ABCD-EFGH-JKLMN).")
            return
        if not need_server():
            return
        code = None
        for word in sorted(text.replace(",", " ").split(), key=lambda w: "-" not in w):
            if rb.parse_project_code(word) == prj:
                code = rb.format_project_code(word)
                break
        status.set("Checking the code with the server...")
        root.update()
        try:
            name = project_name_for(cfg, code)
        except (OSError, ConnectionError, ValueError) as e:
            messagebox.showerror("ReaSync", f"Couldn't join:\n{e}")
            status.set("")
            return
        if not any(p["code"] == code for p in cfg["projects"]):
            cfg["projects"].append({"name": name, "code": code, "last": 0})
            save_config(cfg)
        refresh()
        tree.selection_set(code)
        status.set(f"Added \"{name}\" - press Open")

    def do_new():
        if not need_server():
            return
        name = ""
        while not name:
            name = simpledialog.askstring("New project", "Give the project a title\n"
                                          "(this is what everyone sees in their list):", parent=root)
            if name is None:
                return
            name = name.strip()
            if looks_like_code(name):
                # a code pasted here means "get me into that project": join it, don't make a new one
                messagebox.showinfo("ReaSync", "That's a project code, not a title - joining that project instead.\n\n"
                                    "(To get into a project someone shared, use 'Join with code...'.)", parent=root)
                return do_join(name)
        try:
            pname, code, owner = create_project(cfg, name[:80], cfg["username"])
        except (OSError, ConnectionError, ValueError) as e:
            messagebox.showerror("ReaSync", f"Couldn't create the project:\n{e}")
            return
        proj = {"name": pname, "code": code, "last": 0}
        if owner:
            proj["owner"] = owner
        if messagebox.askyesno("New project", f"Start \"{pname}\" from a saved project file (.rpp)?\n\n"
                               "Yes: pick it - best one saved with 'Copy all media into project directory'\n"
                               "(its whole folder is copied in, audio included).\n"
                               "No: a completely blank project.", parent=root):
            rpp = filedialog.askopenfilename(parent=root, title="The project to start from",
                                             filetypes=[("REAPER project", "*.rpp"), ("All files", "*.*")])
            if rpp:
                n, size = import_plan(rpp)
                if size > 4 * 1024 ** 3 and not messagebox.askyesno(
                        "ReaSync", f"That folder holds {n} files, {size / 1024 ** 3:.1f} GB. Copy it all?", parent=root):
                    rpp = ""
            if rpp:
                try:
                    import_project(rpp, pname, lambda k: (status.set(f"Copying the project... {k}/{n} files"), root.update()))
                except (OSError, ValueError) as e:
                    messagebox.showerror("ReaSync", f"Couldn't copy the project:\n{e}", parent=root)
                status.set(f"Copied - press Open: \"{pname}\" opens in REAPER and goes up to the server")
        cfg["projects"].append(proj)
        save_config(cfg)
        refresh()
        tree.selection_set(code)
        root.clipboard_clear()
        root.clipboard_append(invite_text(cfg, proj))
        if not status.get().startswith("Copied"):
            status.set(f"Created \"{pname}\" - invite copied; send it to the people you want in it")

    def do_copy():
        p = selected()
        if p:
            root.clipboard_clear()
            root.clipboard_append(invite_text(cfg, p))
            status.set(f"Invite for \"{p['name']}\" copied - paste it to someone (it has both codes)")

    def do_remove():
        p = selected()
        if p and messagebox.askyesno("ReaSync", f"Remove \"{p['name']}\" from this list?\n"
                                     "(The project stays on the server; you can join again with its code.)"):
            cfg["projects"] = [x for x in cfg["projects"] if x["code"] != p["code"]]
            save_config(cfg)
            refresh()

    sets = ttk.Frame(root, padding=(10, 4, 10, 0))
    sets.pack(fill="x")
    fields = (("server_code", "Server code", "SRV-... - the same for everyone on your server"),
              ("server", "Address override", "optional: host or host:port, e.g. 192.168.1.50:9340 on the server's own network"),
              ("reaper", "reaper.exe", ""))
    set_vars = {}
    for i, (k, label, hint) in enumerate(fields):
        ttk.Label(sets, text=label).grid(row=i * 2, column=0, sticky="w", pady=(4, 0))
        v = tk.StringVar(value=cfg.get(k, ""))
        ttk.Entry(sets, textvariable=v, width=62).grid(row=i * 2, column=1, sticky="we", padx=8, pady=(4, 0))
        if hint:
            ttk.Label(sets, text=hint, foreground="#777").grid(row=i * 2 + 1, column=1, sticky="w", padx=8)
        set_vars[k] = v

    def do_settings():
        """Save the settings typed into the main window."""
        new_code = set_vars["server_code"].get().strip()
        if new_code and not rb.parse_server_code(new_code):
            messagebox.showerror("ReaSync", "The server code should start with SRV-.")
            return
        for k, v in set_vars.items():
            cfg[k] = v.get().strip()
        save_config(cfg)
        show_server()
        status.set("Settings saved")
        poll_online()
        check_updates(True)
    ttk.Button(sets, text="Save settings", command=do_settings).grid(row=0, column=2, rowspan=2, sticky="n", pady=(2, 0))

    # Discord: link your account (for join requests) and Rich Presence
    drow = ttk.Frame(sets)
    drow.grid(row=len(fields) * 2, column=0, columnspan=3, sticky="w", pady=(6, 0))
    ttk.Label(drow, text="Discord").pack(side="left", padx=(0, 18))
    rp_var = tk.BooleanVar(value=cfg.get("discord_presence", True))
    rpp_var = tk.BooleanVar(value=cfg.get("discord_show_project", True))

    def save_rp(*_):
        cfg["discord_presence"], cfg["discord_show_project"] = bool(rp_var.get()), bool(rpp_var.get())
        save_config(cfg)
    rp_var.trace_add("write", save_rp)
    rpp_var.trace_add("write", save_rp)

    def do_link():
        if not need_server():
            return
        if not cfg.get("username"):
            messagebox.showinfo("ReaSync", "Pick your name first.")
            return
        code = simpledialog.askstring("Link Discord", "In your Discord server, type  /link  and paste the code it gives you:",
                                      parent=root)
        if not code:
            return
        try:
            who = discord_link(cfg, code.strip(), cfg["username"])
        except (OSError, ConnectionError, ValueError) as e:
            messagebox.showerror("ReaSync", f"Couldn't link:\n{e}")
            return
        cfg["discord_user"] = who
        save_config(cfg)
        status.set(f"Discord linked: {cfg['username']} = @{who}")
    ttk.Button(drow, text="Link Discord...", command=do_link).pack(side="left")
    ttk.Checkbutton(drow, text="Show what I'm doing (Rich Presence)", variable=rp_var).pack(side="left", padx=(12, 0))
    ttk.Checkbutton(drow, text="...with the project's name", variable=rpp_var).pack(side="left", padx=(8, 0))
    rp_state = tk.StringVar(value="")
    ttk.Label(drow, textvariable=rp_state, foreground="#777").pack(side="left", padx=(10, 0))

    def show_rp_state():
        """What Rich Presence is doing right now (from the running bridge)."""
        try:
            stt = json.loads((BASE / "status.json").read_text(encoding="utf-8"))
            fresh = time.time() - float(stt.get("t") or 0) < 10
            v = stt.get("rich_presence") or ""
        except (OSError, ValueError):
            fresh, v = False, ""
        rp_state.set(("Discord: " + ("showing" if v == "showing" else v)) if fresh and v else "")
        root.after(3000, show_rp_state)
    root.after(1500, show_rp_state)

    def settings_from_cfg():
        for k, v in set_vars.items():
            v.set(cfg.get(k, ""))

    srvbar = ttk.Frame(root, padding=(10, 6, 10, 0))
    srvbar.pack(fill="x", before=mid)
    srv_var = tk.StringVar()
    ttk.Label(srvbar, textvariable=srv_var).pack(side="left")
    ttk.Button(srvbar, text="Set server...", command=ask_server).pack(side="left", padx=8)

    upd = ttk.Frame(root, padding=(10, 6, 10, 0))
    upd.pack(fill="x", before=mid)
    upd_var = tk.StringVar(value="")
    ttk.Label(upd, textvariable=upd_var).pack(side="left")
    upd_btn = ttk.Button(upd, text="Update now")
    pending = {"info": None, "checking": False}

    def check_updates(quiet=True):
        if pending["checking"] or not rb.parse_server_code(cfg.get("server_code", "")):
            return
        pending["checking"] = True
        if not quiet:
            upd_var.set("Checking for updates...")
        result = {}

        def work():
            try:
                result["info"] = check_update(cfg)
            except (OSError, ConnectionError, ValueError) as e:
                result["error"] = str(e)

        import threading
        th = threading.Thread(target=work, daemon=True)
        th.start()

        def done():
            if th.is_alive():
                root.after(200, done)
                return
            pending["checking"] = False
            info = result.get("info")
            pending["info"] = info
            if info and rb.version_tuple(info["version"]) == rb.version_tuple(rb.VERSION):
                gone = [n for n in rb.platform_files() if not (HERE / n).is_file()]
                upd_var.set(f"ReaSync {rb.VERSION} is missing {'a file' if len(gone) == 1 else 'some files'} "
                            f"({', '.join(gone[:3])}) - the server has {'it' if len(gone) == 1 else 'them'}")
                upd_btn.configure(text="Fetch now")
                upd_btn.pack(side="left", padx=8)
            elif info:
                upd_var.set(f"Update available: ReaSync {info['version']} (you have {rb.VERSION})")
                upd_btn.configure(text="Update now")
                upd_btn.pack(side="left", padx=8)
            else:
                upd_btn.pack_forget()
                if result.get("error"):
                    upd_var.set("" if quiet else f"Couldn't check for updates: {result['error']}")
                else:
                    upd_var.set("" if quiet else f"ReaSync {rb.VERSION} is up to date")
        root.after(200, done)

    def do_update():
        if not pending["info"]:
            return
        if reasync_running() and not messagebox.askokcancel(
                "Update ReaSync", "ReaSync is running in REAPER - it restarts on the new version (your project stays open).",
                parent=root):
            return
        upd_var.set("Downloading the update...")
        root.update()
        try:
            ver, files = download_update(cfg)
            upd_var.set("Installing..." + (" Windows will ask for permission." if running_installed() else ""))
            root.update()
            ok, msg = apply_update(files)
        except (OSError, ConnectionError, ValueError) as e:
            ok, msg, ver = False, str(e), "?"
        if not ok:
            messagebox.showerror("Update ReaSync", f"The update didn't install:\n{msg}", parent=root)
            upd_var.set("")
            return
        launcher_log(f"updated to ReaSync {ver} from the launcher")
        # ReaSync in REAPER: reopen the current project, so it restarts on the new version
        last = max(cfg["projects"], key=lambda p: p.get("last", 0), default=None)
        if reasync_running() and last:
            try:
                open_project(cfg, last, reaper_path)
            except (OSError, ConnectionError):
                pass
        subprocess.Popen([pythonw_path(), str(HERE / "reasync_launcher.py")] + (["--reaper", reaper_path] if reaper_path else []),
                         cwd=str(HERE))
        root.destroy()

    upd_btn.configure(command=do_update)
    ttk.Button(srvbar, text="Check for updates", command=lambda: check_updates(False)).pack(side="left", padx=8)

    def every_while():
        check_updates(True)
        root.after(10 * 60 * 1000, every_while)
    root.after(800, every_while)
    root.after(300, poll_loop)

    def show_who(*_):
        sel = tree.selection()
        x = live["projects"].get(sel[0]) if sel else None
        if x:
            status.set("Online now: " + ", ".join(x.get("names") or []) if x.get("names") else
                       f"Nobody's in it right now ({x['total']} {'person has' if x['total'] == 1 else 'people have'} worked on it)")
    tree.bind("<<TreeviewSelect>>", show_who)

    def show_server():
        sc = rb.parse_server_code(cfg.get("server_code", ""))
        where = cfg.get("server") or (f"{sc[0]}:{sc[1]}" if sc else "")
        srv_var.set(f"Server: {where}" if where else "Server: not set yet - paste the server code you were given")
    show_server()

    btns = ttk.Frame(root, padding=10)
    btns.pack(fill="x")
    for text, cmd in (("Open", do_open), ("Join with code...", do_join), ("New project...", do_new),
                      ("Copy invite", do_copy), ("Remove", do_remove)):
        ttk.Button(btns, text=text, command=cmd).pack(side="left", padx=(0, 6))
    ttk.Label(root, textvariable=status, padding=(10, 0, 10, 10)).pack(fill="x")
    tree.bind("<Double-1>", do_open)
    refresh()
    if not cfg["projects"]:
        status.set("No projects yet: Join with code (if someone sent you one) or New project.")
    def offer_install():
        if not messagebox.askyesno("Install ReaSync", "Install ReaSync properly?\n\n"
                                   "- into Program Files\n- Start menu and desktop shortcuts\n"
                                   "- listed in Settings > Apps, with an uninstaller\n\n"
                                   "Windows will ask for permission. Your projects and settings stay as they are.",
                                   parent=root):
            cfg["install_declined"] = rb.VERSION
            save_config(cfg)
            return
        while reaper_running():
            if not messagebox.askretrycancel("Install ReaSync", "Please close REAPER first (save your project),"
                                             " then press Retry.", parent=root):
                return
        status.set("Installing... Windows will ask for permission.")
        root.update()
        ok, msg = install_windows(install_res or BASE.parent, cfg.get("reaper", ""))
        if not ok:
            messagebox.showerror("Install ReaSync", f"ReaSync wasn't installed:\n{msg}", parent=root)
            status.set("")
            return
        messagebox.showinfo("Install ReaSync", "ReaSync is installed.\n\nFrom now on open it from the Start menu or the"
                            " desktop shortcut." + (f"\n\n{msg}" if msg else ""), parent=root)
        start_installed(cfg.get("reaper", ""))
        root.destroy()

    if os.name == "nt" and not running_installed() and not installed_launcher() and \
            (want_install or cfg.get("install_declined") != rb.VERSION):
        root.after(400, offer_install)
    if not cfg.get("server_code"):
        root.after(300, ask_server)
    root.mainloop()


# ----------------------------------------------------------------------------- helper for ReaSync.exe
EXE = HERE / "ReaSync.exe"


def linked_folder():
    """The folder whose ReaSync.exe reasync:// links open now (an older copy's, perhaps), or ""."""
    if os.name != "nt":
        return ""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\reasync\shell\open\command") as k:
            cmd = winreg.QueryValueEx(k, "")[0]
    except OSError:
        return ""
    exe = cmd.split('"')[1] if cmd.startswith('"') else cmd.split(" ")[0]
    return str(Path(exe).parent) if exe else ""


def register_links(exe=None):
    """Makes reasync:// links (Open project on Discord and the dashboard) open this ReaSync.exe (the
    installed one's, when that's at least as new). Per user (HKCU), so no admin rights; done each time the
    launcher starts, so it follows the install."""
    if exe is None and not running_installed() and (PF_DIR / "ReaSync.exe").is_file() \
            and installed_version() >= rb.version_tuple(rb.VERSION):
        exe = PF_DIR / "ReaSync.exe"
    exe = Path(exe or EXE)
    if os.name != "nt" or not exe.is_file() or os.environ.get("REASYNC_NO_LINKS"):   # (tests set it)
        return False
    try:   # (a copy in the temp folder - the tests' - never takes the links over)
        exe.resolve().relative_to(Path(tempfile.gettempdir()).resolve())
        return False
    except ValueError:
        pass
    import winreg
    cmd = f'"{exe}" "%1"'
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\reasync") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "URL:ReaSync")
            winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\reasync\DefaultIcon") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, f'"{exe}",0')
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\reasync\shell\open\command") as k:
            try:
                if winreg.QueryValueEx(k, "")[0] == cmd:
                    return True
            except OSError:
                pass
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, cmd)
        launcher_log(f"reasync:// links now open {exe}")
        return True
    except OSError as e:
        launcher_log(f"couldn't register reasync:// links: {e}")
        return False


def serve():
    """ReaSync.exe (the launcher window) runs this as a hidden helper: one JSON request per line on stdin,
    {"id", "cmd", "args"}; one answer per line on stdout, {"id", "ok", "result"|"error"}, plus
    {"event": "progress", "id", "text"} while a long job runs. The window does the looks; everything that
    talks to the server, updates or installs stays here, shared with the bridge."""
    import threading
    out_lock, cfg_lock = threading.Lock(), threading.RLock()
    cfg = load_config()
    server_list(cfg)
    write_transfer_settings(cfg)   # (so a bridge started from here goes by the saved settings)
    stdout = sys.stdout

    def send(obj):
        with out_lock:
            stdout.write(json.dumps(obj) + "\n")
            stdout.flush()

    def project(code):
        p = next((x for x in cfg["projects"] if x["code"] == code), None)
        if not p:
            raise ValueError("that project isn't in your list")
        return p

    def state(a, progress):
        prof = load_profile()
        with cfg_lock:
            srvs = server_list(cfg)
        return {"version": rb.VERSION, "base": str(BASE), "logs": str(BASE / "logs"), "here": str(HERE),
                "username": cfg.get("username", ""), "projects": cfg["projects"],
                "servers": [dict(x, display=server_display(x)) for x in srvs],
                "reaper": cfg.get("reaper", ""), "server_set": bool(srvs),
                "discord_presence": cfg.get("discord_presence", True),
                "discord_show_project": cfg.get("discord_show_project", True),
                "discord_user": cfg.get("discord_user", ""),
                "color": prof.get("color") or default_color(cfg.get("username", "")),
                "offer_install": os.name == "nt" and not running_installed() and not installed_launcher()
                and cfg.get("install_declined") != rb.VERSION,
                "reasync_running": reasync_running(),
                "stale_install": stale_install(),
                "transfers_paused": bool(cfg.get("transfers_paused")),
                "upload_limit_kbps": int(cfg.get("upload_limit_kbps") or 0)}

    def transfers(a, progress):
        with cfg_lock:
            if "paused" in a:
                cfg["transfers_paused"] = bool(a["paused"])
            if "up_kbps" in a:
                cfg["upload_limit_kbps"] = max(0, min(int(a["up_kbps"] or 0), 1_000_000))
            save_config(cfg)
            write_transfer_settings(cfg)
        return state({}, progress)

    def save(a, progress):
        with cfg_lock:
            for k in ("username", "reaper", "discord_presence", "discord_show_project"):
                if k in a:
                    cfg[k] = a[k].strip()[:200] if isinstance(a[k], str) else bool(a[k])
            cfg["username"] = cfg.get("username", "")[:40]
            if a.get("install_declined"):
                cfg["install_declined"] = rb.VERSION
            save_config(cfg)
        return state({}, progress)

    def set_color(a, progress):
        save_color(str(a["hex"]).lower())
        return True

    def add_server(a, progress):
        """Add a server (or, for one already in the list, check it again). Returns its code."""
        code = server_key(a.get("code", ""))
        if not code:
            raise ValueError("that isn't a server code - they start with SRV-")
        known = find_server(cfg, code)
        trial = dict(cfg, server_code=code, server=(known or {}).get("address", ""))
        try:
            check_server(trial)
        except (OSError, ConnectionError, ValueError) as e:
            raise ConnectionError(f"couldn't reach that server: {e}. If its address changed, add it and set "
                                  "its address in Settings.")
        if not known:
            with cfg_lock:
                sc = rb.parse_server_code(code)
                name = " ".join(str(a.get("name") or "").split())[:60] or sc[0]
                cfg["servers"].append({"code": code, "name": name, "address": ""})
                server_list(cfg)
                save_config(cfg)
        return code

    def set_server(a, progress):   # (the first-run screen)
        add_server(a, progress)
        return state({}, progress)

    def edit_server(a, progress):
        with cfg_lock:
            srv = find_server(cfg, a.get("code"))
            if not srv:
                raise ValueError("that server isn't in your list")
            if "name" in a:
                srv["name"] = " ".join(str(a["name"]).split())[:60] or srv["name"]
            if "address" in a:
                addr = str(a["address"]).strip()[:200]
                if addr:
                    host, port = rb.server_address(addr)
                    if not host or any(c.isspace() for c in host) or not 0 < port < 65536:
                        raise ValueError("the address override is a host name or IP, optionally with :port "
                                         "(e.g. 192.168.1.50 or myserver.example.org:9340)")
                srv["address"] = addr
            if a.get("first"):
                cfg["servers"].remove(srv)
                cfg["servers"].insert(0, srv)
            server_list(cfg)
            save_config(cfg)
        return state({}, progress)

    def remove_server(a, progress):
        with cfg_lock:
            k = server_key(a.get("code"))
            cfg["servers"] = [x for x in server_list(cfg) if server_key(x["code"]) != k]
            cfg["projects"] = [p for p in cfg["projects"] if server_key(p.get("server")) != k]
            server_list(cfg)
            save_config(cfg)
        return state({}, progress)

    def join(a, progress):
        text = str(a.get("text") or "")
        srv_code = add_server({"code": text}, progress) if rb.parse_server_code(text) else ""
        prj = rb.parse_project_code(text)
        if not prj:
            if srv_code:
                return {"server_only": True}
            raise ValueError("that doesn't look like a project code (ABCD-EFGH-JKLMN)")
        if not server_list(cfg):
            raise ConnectionError("add your server first: paste the server code you were given")
        code = next((rb.format_project_code(w) for w in sorted(text.replace(",", " ").split(), key=lambda w: "-" not in w)
                     if rb.parse_project_code(w) == prj), None)
        # the invite's server, or whichever of yours knows this project
        tries = [srv_code] if srv_code else [x["code"] for x in server_list(cfg)]
        name, where, why = None, None, ""
        for sc in tries:
            try:
                name, where = project_name_for(for_server(cfg, sc), code), sc
                break
            except (OSError, ConnectionError, ValueError) as e:
                why = str(e)
        if name is None:
            raise ConnectionError(why if len(tries) == 1 else
                                  "none of your servers knows that project code (mistyped, or it's on a server "
                                  "you haven't added: paste the whole invite, it has the server code)")
        with cfg_lock:
            old = next((p for p in cfg["projects"] if p["code"] == code), None)
            if old:
                old["server"] = where
            else:
                cfg["projects"].append({"name": name, "code": code, "last": 0, "server": where})
            save_config(cfg)
        return {"name": name, "code": code}

    def new_project(a, progress):
        name = " ".join(str(a.get("name") or "").split())[:80]
        if not name:
            raise ValueError("give the project a title")
        if looks_like_code(name):
            return {"is_code": True, **join({"text": name}, progress)}
        srvs = server_list(cfg)
        if not srvs:
            raise ConnectionError("add your server first: paste the server code you were given")
        where = server_key(a.get("server")) or srvs[0]["code"]
        scfg = for_server(cfg, where)
        pname, code, owner = create_project(scfg, name, cfg.get("username", ""), a.get("discord") is not False)
        proj = {"name": pname, "code": code, "last": 0, "server": where}
        if owner:
            proj["owner"] = owner     # (lets you delete it from the server later)
        # (on your list the moment the server has it: before, a copy that went wrong left the project on the
        # server but not on your list, and trying again made the same project a second and third time)
        with cfg_lock:
            cfg["projects"].append(proj)
            save_config(cfg)
        rpp = a.get("rpp") or ""
        if rpp:
            try:
                n, _ = import_plan(rpp)
                import_project(rpp, pname, lambda k: progress(f"Copying the project... {k}/{n} files"))
            except (OSError, ValueError) as e:
                raise ValueError(f'"{pname}" was made and is in your list, but copying the saved project into it '
                                 f"didn't work: {e}. You can open it as an empty project, or delete it "
                                 "on the dashboard") from e
        return {"name": pname, "code": code, "invite": invite_text(scfg, proj), "imported": bool(rpp)}

    def plan(a, progress):
        n, size = import_plan(a["rpp"])
        return {"files": n, "bytes": size}

    def remove(a, progress):
        with cfg_lock:
            cfg["projects"] = [x for x in cfg["projects"] if x["code"] != a["code"]]
            save_config(cfg)
        return True

    def backup(a, progress):
        proj, c = proj_and_cfg(a)
        dest = Path(str(a.get("path") or ""))
        if not dest.name:
            raise ValueError("pick where to save the backup")
        save_backup(c, proj, dest, progress)
        launcher_log(f"saved a backup of \"{proj['name']}\" to {dest}")
        return {"path": str(dest)}

    def delete(a, progress):
        """Delete a project you made from the server (it's kept there in projects-deleted) and from your list.
        Your own folder of it stays where it is."""
        proj, c = proj_and_cfg(a)
        progress("Deleting...")
        project_admin(c, proj["code"], {"action": "delete_project", "confirm": str(a.get("confirm") or ""),
                                        "by": cfg.get("username", "")}, owner=proj.get("owner", ""))
        with cfg_lock:
            cfg["projects"] = [x for x in cfg["projects"] if x["code"] != proj["code"]]
            save_config(cfg)
        launcher_log(f"deleted \"{proj['name']}\" from the server")
        return {"ok": True, "folder": str(sessions_root() / safe_name(proj["name"]))}

    def invite(a, progress):
        p = project(a["code"])
        return invite_text(for_server(cfg, p.get("server")), p)

    def open_(a, progress):
        if not cfg.get("username"):
            raise ValueError("pick your name first - it's what others see")
        with cfg_lock:
            p = project(a["code"])
            scfg = for_server(cfg, p.get("server"))
            p["last"] = time.time()
            save_config(cfg)
        return open_project(scfg, p, cfg.get("reaper", ""), hidden=True)

    def presence_(a, progress):
        """Every server at once (one that's down doesn't hold up the others)."""
        import concurrent.futures as cf
        srvs = server_list(cfg)

        def one(srv):
            codes = [p["code"] for p in cfg["projects"] if server_key(p.get("server")) == server_key(srv["code"])]
            try:
                n, projects = presence(for_server(cfg, srv["code"]), codes,
                                       {p["code"]: p["owner"] for p in cfg["projects"] if p.get("owner")},
                                       cfg.get("username", ""))
                return srv["code"], {"online": n, "projects": projects, "error": ""}
            except (OSError, ConnectionError, ValueError) as e:
                return srv["code"], {"online": None, "projects": {}, "error": str(e) or type(e).__name__}
        with cf.ThreadPoolExecutor(max_workers=max(1, len(srvs))) as ex:
            by = dict(ex.map(one, srvs))
        merged = {}
        for v in by.values():
            merged.update(v["projects"])
        names = {p["code"]: p["name"] for p in cfg["projects"]}
        try:
            fr = json.loads((BASE / "full_res.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            fr = {}
        for code, v in merged.items():   # (what's already here, to tell what joining would download)
            if "bytes" in v and code in names:
                prj = rb.parse_project_code(code)
                v["full_res"] = bool(isinstance(fr, dict) and prj and fr.get(str(prj[0])))
                if isinstance(v.get("media"), list):   # (servers 1.4.1+: exact, file by file)
                    v["todo"], v["full_todo"] = download_needed(names[code], v["media"], v["full_res"])
                    v["proxied"] = any(isinstance(e, list) and len(e) > 2 and e[2] for e in v["media"])
                    del v["media"]
        plugins = {c: project_plugins(n, merged.get(c, {}).pop("plugins", None), cfg.get("username", ""))
                   for c, n in names.items()}
        return {"online": sum(v["online"] or 0 for v in by.values()), "projects": merged, "servers": by,
                "plugins": plugins}

    upd = {"from": None}

    def check_update_(a, progress):
        """Asks every server (each signs its answer) and goes by the newest; the files come from GitHub."""
        info, why, reached = None, None, False
        for srv in server_list(cfg):
            try:
                got = check_update(for_server(cfg, srv["code"]))
                reached = True
            except (OSError, ConnectionError, ValueError) as e:
                why = e
                continue
            if got and (not info or rb.version_tuple(got["version"]) > rb.version_tuple(info["version"])):
                info, upd["from"] = got, srv["code"]
        if not reached and why is not None:
            raise why
        if not info:
            return None
        gone = [n for n in rb.platform_files() if not (HERE / n).is_file()]
        same = rb.version_tuple(info["version"]) == rb.version_tuple(rb.VERSION)
        return {"version": info["version"], "missing": gone if same else []}

    def update(a, progress):
        progress("Downloading the update from GitHub...")
        srvs = server_list(cfg)
        where = upd["from"] if upd["from"] and find_server(cfg, upd["from"]) else (srvs[0]["code"] if srvs else "")
        ver, files = download_update(for_server(cfg, where))
        progress("Installing..." + (" Windows will ask for permission." if running_installed() else ""))
        ok, msg = apply_update(files)
        if not ok:
            raise ConnectionError(msg)
        launcher_log(f"updated to ReaSync {ver} from the launcher")
        if os.name == "nt" and not running_installed() and installed_launcher():
            # the Start menu and desktop open the installed copy: it gets the same version (no old ones left)
            progress("Updating the installed copy too... Windows will ask for permission.")
            ok2, msg2 = update_installed(files)
            if not ok2:
                launcher_log(f"the installed copy wasn't updated: {msg2}")
        last = max(cfg["projects"], key=lambda p: p.get("last", 0), default=None)
        if reasync_running() and last:   # ReaSync in REAPER restarts on the new version
            try:
                open_project(for_server(cfg, last.get("server")), last, cfg.get("reaper", ""), hidden=True)
            except (OSError, ConnectionError):
                pass
        return {"version": ver}

    def link(a, progress):
        if not cfg.get("username"):
            raise ValueError("pick your name first")
        srvs = server_list(cfg)
        where = server_key(a.get("server")) or (srvs[0]["code"] if srvs else "")
        who = discord_link(for_server(cfg, where), str(a.get("code") or "").strip(), cfg["username"])
        with cfg_lock:
            cfg["discord_user"] = who
            save_config(cfg)
        return who

    def install(a, progress):
        if reaper_running():
            raise ConnectionError("please close REAPER first (save your project), then try again")
        progress("Installing... Windows will ask for permission.")
        ok, msg = install_windows(BASE.parent, cfg.get("reaper", ""))
        if not ok:
            raise ConnectionError(msg or "the install didn't finish")
        exe = PF_DIR / "ReaSync.exe"
        if not exe.is_file():   # (no launcher window in this copy: the classic one opens instead)
            start_installed(cfg.get("reaper", ""))
            return {"message": msg, "exe": ""}
        return {"message": msg, "exe": str(exe)}

    def update_install(a, progress):
        """The Program Files copy is older than this one: bring it up to date, then open it instead."""
        with cfg_lock:
            if remember_copy(cfg):   # (so the installed copy tidies this one away)
                save_config(cfg)
        if not stale_install():
            return {"message": "", "exe": str(PF_DIR / "ReaSync.exe")}
        progress("Updating the installed ReaSync... Windows will ask for permission.")
        ok, msg = update_installed()
        if not ok:
            raise ConnectionError(msg or "the installed copy wasn't updated")
        exe = PF_DIR / "ReaSync.exe"
        return {"message": msg, "exe": str(exe) if exe.is_file() else ""}

    def test_server(a, progress):
        code = server_key(a.get("server"))
        if not find_server(cfg, code):
            raise ValueError("that server isn't in your list")
        progress("Testing the connection...")
        return test_connection(for_server(cfg, code))

    def proj_and_cfg(a):
        code = str(a.get("code") or "")
        proj = next((p for p in cfg["projects"] if p["code"] == code), None)
        if not proj:
            raise ValueError("that project isn't in your list")
        return proj, for_server(cfg, proj.get("server"))

    def restore_points(a, progress):
        proj, c = proj_and_cfg(a)
        rep = project_admin(c, proj["code"], {"action": "restore_points"})
        return {"points": rep.get("points") or [], "every": rep.get("every") or 600}

    def restore(a, progress):
        proj, c = proj_and_cfg(a)
        progress("Restoring...")
        project_admin(c, proj["code"], {"action": "restore", "name": str(a.get("name") or ""),
                                        "by": cfg.get("username") or "someone"})
        launcher_log(f"restored \"{proj['name']}\" to {a.get('name')}")
        return {"ok": True}

    def open_link(a, progress):
        """A reasync:// link was clicked: the project if it's in the list ({"known": True}), or what joining
        it would take ({"known": False}: the launcher asks first, then calls join and open)."""
        link = rb.parse_open_link(a.get("url"))
        proj = next((p for p in cfg["projects"] if p["code"] == link["project"]), None)
        if proj:
            return {"known": True, "code": proj["code"], "name": proj["name"]}
        return {"known": False, "name": link["name"], "text": (link["server"] + " " + link["project"]).strip()}

    def is_code(a, progress):
        return looks_like_code(str(a.get("text") or ""))

    cmds = {"state": state, "save": save, "set_color": set_color, "set_server": set_server, "add_server": add_server,
            "edit_server": edit_server, "remove_server": remove_server, "join": join,
            "new_project": new_project, "import_plan": plan, "remove": remove, "invite": invite, "open": open_,
            "presence": presence_, "check_update": check_update_, "update": update, "discord_link": link,
            "install": install, "looks_like_code": is_code, "test_server": test_server,
            "transfers": transfers, "restore_points": restore_points, "restore": restore,
            "backup": backup, "delete": delete, "open_link": open_link,
            "update_install": update_install}

    def run(req):
        rid = req.get("id")
        fn = cmds.get(req.get("cmd"))

        def progress(text):
            send({"event": "progress", "id": rid, "text": text})
        try:
            if not fn:
                raise ValueError(f"unknown command {req.get('cmd')!r}")
            send({"id": rid, "ok": True, "result": fn(req.get("args") or {}, progress)})
        except (OSError, ConnectionError, ValueError, KeyError) as e:
            send({"id": rid, "ok": False, "error": str(e) or type(e).__name__})
        except Exception as e:   # (never let one request take the helper down)
            import traceback
            launcher_log("ERROR in " + str(req.get("cmd")) + "\n" + traceback.format_exc())
            send({"id": rid, "ok": False, "error": f"{type(e).__name__}: {e}"})

    launcher_log(f"helper for ReaSync.exe started (ReaSync {rb.VERSION})")
    threading.Thread(target=register_links, daemon=True).start()

    def tidy():
        time.sleep(5)   # (an old copy that handed over to this one is still closing)
        with cfg_lock:
            changed = remember_copy(cfg)
            linked = linked_folder()
            if linked and running_installed() and linked not in cfg.setdefault("copies", []):
                cfg["copies"].append(linked)
            before = list(cfg.get("copies", []))
            sweep_copies(cfg)
            if changed or cfg.get("copies", []) != before:
                save_config(cfg)
    threading.Thread(target=tidy, daemon=True).start()
    for line in sys.stdin:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        if isinstance(req, dict):
            threading.Thread(target=run, args=(req,), daemon=True).start()


def start_exe(a):
    """Hand over to the launcher window (ReaSync.exe) if it's here. False if it isn't (or won't start)."""
    if os.name != "nt" or not EXE.is_file() or a.tk:
        return False
    args = [str(EXE), "--python", python_for_bridge()]
    if a.reaper:
        args += ["--reaper", a.reaper]
    if a.install:
        args += ["--install"]
    try:
        subprocess.Popen(args, cwd=str(HERE))
        return True
    except OSError as e:
        launcher_log(f"couldn't start ReaSync.exe ({e}) - using the classic window")
        return False


def file_version(path):
    try:
        for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("VERSION = "):
                return rb.version_tuple(line.split("=", 1)[1].split("#")[0].strip().strip('"'))
    except OSError:
        pass
    return (0,)


def main():
    ap = argparse.ArgumentParser(description="ReaSync launcher")
    ap.add_argument("--reaper", default="", help="path to reaper.exe (ReaSync.bat passes it)")
    ap.add_argument("--newer-than", default="", help=argparse.SUPPRESS)  # ReaSync.bat: exit 0 if our files may replace that folder's
    ap.add_argument("--install", action="store_true", help="offer to install into Program Files right away")
    ap.add_argument("--res", default="", help="REAPER's resource folder (ReaSync.bat passes it)")
    ap.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)   # the helper ReaSync.exe runs
    ap.add_argument("--tk", action="store_true", help="use the classic window instead of ReaSync.exe")
    a = ap.parse_args()
    if a.serve:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")
        serve()
        return
    if a.newer_than:
        mine = file_version(HERE / "reasync_bridge.py")
        theirs = file_version(Path(a.newer_than) / "reasync_bridge.py")
        sys.exit(0 if mine >= theirs else 1)
    # an older copy started (old shortcut, old download): open the installed ReaSync instead
    if os.name == "nt" and not running_installed() and installed_launcher() and not a.install \
            and installed_version() >= rb.version_tuple(rb.VERSION):
        start_installed(a.reaper)
        return
    try:
        unbind_ctrl_z(Path(a.res) if a.res else BASE.parent)
    except OSError:
        pass
    cfg = load_config()
    if a.reaper and os.path.exists(a.reaper):
        cfg["reaper"] = a.reaper
        save_config(cfg)
    if start_exe(a):
        return
    run_gui(cfg, a.reaper, want_install=a.install, install_res=Path(a.res) if a.res else None)


if __name__ == "__main__":
    main()
