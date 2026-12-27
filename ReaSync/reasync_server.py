#!/usr/bin/env python3
"""
ReaSync server - keeps every project, its audio and per-track history, and is the
source of truth. Runs on Linux (e.g. an Ubuntu box at home); see install_server.sh.

    python3 reasync_server.py run            # serve (default port 9339)
    python3 reasync_server.py code           # the server code: everyone pastes it into their launcher once
    python3 reasync_server.py new "My song"  # make a project, print its project code
    python3 reasync_server.py list           # list projects and their codes

Data lives in --data (default ~/reasync-data):
    server.key                     the secret inside the server code (lets people create projects)
    projects/<n>/project.json      name, secret, created
    projects/<n>/state.json        the project as it is now (the truth)
    projects/<n>/history.jsonl     every change: who, when, what, which track
    projects/<n>/snapshots/        the state every 10 minutes (newest 144 = 1 day kept)
    projects/<n>/media/            all audio
    client/                        newer ReaSync client files to hand out (optional;
                                   otherwise the files next to this script are used)

Standard library only, Python 3.8+. Needs reasync_bridge.py next to it.
"""
import argparse
import asyncio
import zipfile
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import reasync_bridge as rb  # noqa: E402
from reasync_bridge import (  # noqa: E402
    Peer, log, log_exception, item_recs, op_key, norm, sha1_file, b32, version_tuple,
    package_manifest, build_id, make_project_code, make_server_code, UPnP, UPnPError, public_ip_problem,
    lookup_public_ip, lan_ip, CHUNK, LINE_LIMIT, PING_EVERY, PEER_TIMEOUT, PROTO, VERSION, SECRET_LEN,
    UPDATE_FILES, sha256_bytes,
)

DEFAULT_PORT = 9340
SNAPSHOT_EVERY, SNAPSHOT_KEEP = 600, 144
# Proxies (1.4.0+): every uncompressed audio file over PROXY_MIN gets a small Opus copy (ffmpeg, on the CPU at
# low priority), and clients that haven't switched on Full-res get that instead of the original.
PROXY_MIN = 50_000_000
PROXY_BITRATE = "128k"
PROXY_SOURCES = {".wav", ".wave", ".bwf", ".w64", ".aif", ".aiff", ".aifc", ".flac", ".caf", ".rf64"}
MAX_IMPORT = 8 * 1024 ** 3            # biggest project .zip the dashboard takes
TEST_CHUNK_DELAY = float(os.environ.get("REASYNC_TEST_CHUNK_DELAY") or 0)   # (tests: slow transfers down)
MAX_UPDATE_ZIP = 64 * 1024 ** 2       # biggest ReaSync update .zip the dashboard takes
# The dashboard's Upgrade button: the newest GitHub release, and its full zip (client + server files).
LATEST_URL = "https://api.github.com/repos/{repo}/releases/latest"
RELEASE_ZIP_URL = "https://github.com/{repo}/releases/download/v{version}/ReaSync-{version}.zip"
MAX_UPDATE_FILE = 32 * 1024 ** 2
PREAUTH_LIMIT = 1024 * 1024           # biggest message before someone has proved a code (sessions get LINE_LIMIT)
AUTH_FAIL_MAX, AUTH_FAIL_WINDOW = 20, 600   # wrong codes per address in that many seconds, then it's refused
PREAUTH_PER_IP = 10                   # connections per address still proving a code
MAX_MEDIA_FILE = 16 * 1024 ** 3       # biggest single file anyone may send
MIN_FREE_DISK = 2 * 1024 ** 3         # files are refused when they'd leave less than this free
MAX_INCOMING = 16                     # files one person may be sending at the same time
SERVER_FILES = ("reasync_server.py", "reasync_web.py", "reasync_bridge.py", "reasync_discord.py")   # what runs the server
HERE = Path(os.path.abspath(__file__)).parent
# what launchers before 1.3.0 accept in an update (they refuse the whole update if anything else is in it,
# and they don't say what they know): they get just these, update, notice the missing files, and fetch
# those as a second update with their new, longer list
LEGACY_LAUNCHER_FILES = {"ReaSync.lua", "reasync_bridge.py", "reasync_launcher.py",
                         "ReaSync - Toggle rehearsal on selected tracks.lua", "ReaSync - Undo my last change.lua",
                         "ReaSync - Redo my last change.lua", "ReaSync.bat", "README.md", "reasync_panel.lua",
                         "ReaSync - Chat & progress.lua", "ReaSync - Rehearsal.lua", "reasync_logo.png", "reasync.ico"}
# where the installer put the server (/opt/reasync); a newer copy uploaded from the dashboard runs from
# <data>/server instead, but the installed client files are still found here
INSTALL_DIR = Path(os.environ.get("REASYNC_INSTALL_DIR") or HERE)


def load_discord(data):
    """reasync_discord.py: next to this file, in the install, or (after an update from the dashboard by a
    server that didn't know about it yet) with the client files."""
    import importlib.util
    for d in (HERE, INSTALL_DIR, Path(data) / "client"):
        f = d / "reasync_discord.py"
        if f.is_file():
            spec = importlib.util.spec_from_file_location("reasync_discord", f)
            mod = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(mod)
                sys.modules["reasync_discord"] = mod
                return mod
            except Exception as e:   # (a broken copy must never stop the server)
                log(f"Discord support not loaded from {f}: {e!r}")
    return None


def text_version(text):
    """The VERSION in a ReaSync .py or .lua file's text (None if it has none)."""
    for line in text.splitlines():
        t = line.strip()
        if t.startswith("VERSION = ") or t.startswith("local VERSION = "):
            return t.split("=", 1)[1].split("#")[0].split("--")[0].strip().strip('"').strip("'")
    return None


def file_version(path):
    try:
        return text_version(Path(path).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None


def update_names(bridge_text):
    """UPDATE_FILES as written in a reasync_bridge.py (plain file names only)."""
    import ast
    names = set()
    try:
        for node in ast.walk(ast.parse(bridge_text)):
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "UPDATE_FILES" for t in node.targets):
                for n in ast.literal_eval(node.value):
                    if (isinstance(n, str) and 0 < len(n) < 100 and "/" not in n and "\\" not in n
                            and not n.startswith(".") and ".." not in n and ":" not in n):
                        names.add(n)
    except (SyntaxError, ValueError):
        pass
    return names
MAX_IMPORT_UNPACKED = 20 * 1024 ** 3
EDIT_KINDS = {"track", "item", "marker", "tempo", "loop", "track_del", "item_del", "marker_del", "mixmode", "full"}


def atomic_write(path: Path, text: str):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# A project: its state (the truth), per-track revisions, history and audio
# ---------------------------------------------------------------------------
def peer_addr(writer):
    """Who's connected: (ip, port), with an IPv4 address that came in over the IPv6 listener
    (::ffff:1.2.3.4) shown as plain IPv4, so the dashboard, home/internet and the wrong-code
    limit all see one address per computer."""
    addr = writer.get_extra_info("peername")
    if not addr:
        return None
    ip = str(addr[0])
    if ip.lower().startswith("::ffff:") and "." in ip:
        ip = ip[7:]
    return (ip,) + tuple(addr[1:2])


class Project:
    def __init__(self, folder: Path):
        self.folder = folder
        self.meta = json.loads((folder / "project.json").read_text(encoding="utf-8"))
        self.id = int(self.meta["id"])
        self.name = self.meta["name"]
        self.secret = bytes.fromhex(self.meta["secret"])
        self.password = b32(self.secret).encode()
        self.media = folder / "media"
        self.snapshots = folder / "snapshots"
        for d in (self.media, self.snapshots):
            d.mkdir(parents=True, exist_ok=True)
        try:
            self.state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.state = {}
        for k, v in (("tracks", {}), ("items", {}), ("markers", {}), ("trev", {}), ("tempo", None),
                     ("loop", None), ("mix", False), ("shared_mix", {})):
            self.state.setdefault(k, v)
        self.peers = {}            # connection id -> Peer
        self.dirty = False
        self.last_save = 0.0
        self.last_snapshot_dirty = False
        self.file_origin = {}      # norm(media path) -> connection id it came from
        self.wanted = {}           # file name -> connection ids waiting for it
        self.need_seen = {}
        self.last_change, self.last_by = None, None
        self.importing = None      # connection id that is unpacking the uploaded project
        try:
            self.last_change = (folder / "state.json").stat().st_mtime
        except OSError:
            pass
        self.chat = []
        try:
            with open(folder / "chat.jsonl", encoding="utf-8") as f:
                for line in f.readlines()[-200:]:
                    try:
                        self.chat.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            pass

    @staticmethod
    def create(root: Path, pid: int, name: str, by: str = "") -> "Project":
        folder = root / str(pid)
        folder.mkdir(parents=True)
        meta = {"id": pid, "name": name, "secret": secrets.token_bytes(SECRET_LEN).hex(),
                "created": time.time(), "created_by": by}
        atomic_write(folder / "project.json", json.dumps(meta, indent=1))
        return Project(folder)

    # ----- persistence -----
    def save(self, force=False):
        if not self.dirty:
            return
        if not force and time.time() - self.last_save < 1.0:
            return
        atomic_write(self.folder / "state.json", json.dumps(self.state, ensure_ascii=False))
        self.dirty, self.last_save, self.last_snapshot_dirty = False, time.time(), True

    def snapshot(self):
        if not self.last_snapshot_dirty:
            return
        self.save(force=True)
        name = time.strftime("state-%Y%m%d-%H%M%S.json")
        shutil.copyfile(self.folder / "state.json", self.snapshots / name)
        snaps = sorted(self.snapshots.glob("state-*.json"))
        for p in snaps[:-SNAPSHOT_KEEP]:
            p.unlink(missing_ok=True)
        self.last_snapshot_dirty = False
        log(f"[{self.name}] snapshot saved")

    # ----- restore points (the snapshots) -----
    def restore_points(self):
        """Newest first: [{name, t, tracks, items, names}] - a summary of each snapshot (cached by file name)."""
        cache = self.__dict__.setdefault("snap_info", {})
        out = []
        for f in sorted(self.snapshots.glob("state-*.json"), reverse=True):
            if f.name not in cache:
                try:
                    st = json.loads(f.read_text(encoding="utf-8"))
                    tracks = sorted((st.get("tracks") or {}).values(), key=lambda t: t.get("idx", 0))
                    cache[f.name] = {"tracks": len(tracks), "items": len(st.get("items") or {}),
                                     "names": [str(t.get("name") or "")[:40] for t in tracks[:8]]}
                except (OSError, ValueError, AttributeError):
                    continue
            try:
                t = time.mktime(time.strptime(f.name[6:21], "%Y%m%d-%H%M%S"))
            except ValueError:
                t = f.stat().st_mtime
            out.append(dict(cache[f.name], name=f.name, t=t))
        return out

    def restore_op(self, name):
        """The 'full' op that puts a snapshot back (only a file in snapshots/, by its plain name)."""
        if not isinstance(name, str) or "/" in name or "\\" in name or not name.startswith("state-") or not name.endswith(".json"):
            raise ValueError("no such restore point")
        f = self.snapshots / name
        if not f.is_file():
            raise ValueError("that restore point is gone (only the last day is kept)")
        st = json.loads(f.read_text(encoding="utf-8"))
        tracks = sorted((st.get("tracks") or {}).values(), key=lambda t: t.get("idx", 0))
        return {"op": "full", "tracks": tracks, "items": list((st.get("items") or {}).values()),
                "markers": list((st.get("markers") or {}).values()), "tempo": st.get("tempo"),
                "loop": st.get("loop"), "mix": bool(st.get("mix")), "session": self.name, "project": self.id}

    def proxy_path(self, name) -> Path:
        return self.folder / "proxies" / (Path(name).name + ".proxy.opus")

    @staticmethod
    def proxy_worthy(f: Path, size=None) -> bool:
        try:
            return f.suffix.lower() in PROXY_SOURCES and (size if size is not None else f.stat().st_size) > PROXY_MIN
        except OSError:
            return False

    def proxy_ready(self, f: Path):
        """The proxy of this media file if it's made and up to date, else None."""
        px = self.proxy_path(f.name)
        try:
            if px.stat().st_mtime >= f.stat().st_mtime:
                return px
        except OSError:
            pass
        return None

    def media_size(self):
        """The audio the project's items use (files of deleted takes don't count: nobody downloads them):
        (bytes, files, start_bytes, [[name, size, proxy_size or 0], ...]). start_bytes is what joining
        downloads with proxies. Cached for a minute, or until the project changes."""
        now = time.monotonic()
        got = getattr(self, "_media_size", None)
        if got and now - got[0] < 60 and got[2] == self.last_change:
            return got[1]
        names = {Path(str(it.get("path")).replace("\\", "/")).name for it in self.state["items"].values()
                 if isinstance(it, dict) and it.get("kind") == "audio" and it.get("path")}
        total = start = 0
        files = []
        for name in sorted(names):
            fp = self.find_media(name)
            if not fp:
                continue
            f = Path(fp)
            try:
                size = f.stat().st_size
                px = self.proxy_ready(f) if self.proxy_worthy(f, size) else None
                psize = px.stat().st_size if px else 0
            except OSError:
                continue
            total += size
            start += psize or size
            files.append([name, size, psize])
        self._media_size = (now, (total, len(files), start, files[:2000]), self.last_change)
        return total, len(files), start, files[:2000]

    def add_chat(self, m):
        self.chat.append(m)
        del self.chat[:-200]
        with open(self.folder / "chat.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(m, ensure_ascii=False) + "\n")

    def history(self, user, op, tracks):
        line = {"t": time.time(), "by": user, "op": op.get("op"), "tracks": sorted(tracks)}
        if op.get("op") != "full":
            line["data"] = op
        with open(self.folder / "history.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")

    # ----- which audio files the project's items use -----
    def file_used(self, name) -> bool:
        """Is this file used by any item? (Also remembers which files have ever been used.)"""
        n = rb.file_key(name)
        seen = self.__dict__.setdefault("files_seen", set())
        used = any(rb.file_key(it.get("path") or "") == n for it in self.state["items"].values()
                   if isinstance(it, dict) and it.get("kind") == "audio" and it.get("path"))
        if used:
            seen.add(n)
        return used

    def file_dropped(self, name) -> bool:
        """Was used, isn't any more: its track/items were deleted. (Undo brings it back.)"""
        if self.file_used(name):
            return False
        return rb.file_key(name) in self.__dict__.get("files_seen", ())

    # ----- who's in this project (everyone who has ever joined it) -----
    def members(self):
        if "members" not in self.meta:   # projects from before 1.2.2: whoever made tracks, items or chat
            seen = {}
            for rec in list(self.state["tracks"].values()) + list(self.state["items"].values()) + self.chat:
                n = str((rec or {}).get("owner") or (rec or {}).get("user") or "").strip()
                if n and n.lower() != "launcher":
                    seen.setdefault(n.lower(), n)
            self.meta["members"] = sorted(seen.values(), key=str.lower)
        return self.meta["members"]

    def add_member(self, name):
        name = str(name or "").strip()
        if not name or name.lower() == "launcher":
            return
        mem = self.members()
        if name.lower() not in (m.lower() for m in mem):
            mem.append(name)
            atomic_write(self.folder / "project.json", json.dumps(self.meta, indent=1))

    # ----- the plugins the song uses -----
    def note_plugins(self, name, names):
        """Someone's ReaSync says which plugins their copy uses (their own ones aren't synced, only named)."""
        if not isinstance(names, list):
            return
        mine = sorted({x for x in (rb.plugin_label(n) for n in names[:300] if isinstance(n, str)) if x}, key=str.lower)
        have = self.meta.get("plugins")
        if not isinstance(have, dict):
            have = self.meta["plugins"] = {}
        if have.get(name) != mine and (name in have or len(have) < 100):
            have[name] = mine
            atomic_write(self.folder / "project.json", json.dumps(self.meta, indent=1))

    def plugins(self):
        synced = [rb.plugin_label(e.get("k")) for t in self.state["tracks"].values() if isinstance(t, dict)
                  for e in (t.get("fx") or []) if isinstance(e, dict)]
        own = self.meta.get("plugins")
        return rb.merge_plugins(synced, own if isinstance(own, dict) else {})

    def online(self):
        return sorted({x.name for x in self.peers.values() if x.name.lower() != "launcher"}, key=str.lower)

    # ----- an uploaded (consolidated) project waiting for its first opener -----
    def is_empty(self):
        return not self.state["tracks"] and not self.state["items"]

    def pending_import(self):
        try:
            meta = json.loads((self.folder / "import.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return meta if (self.folder / "import.zip").exists() else None

    def finish_import(self):
        if self.pending_import() and not self.is_empty():
            for n in ("import.zip", "import.json"):
                (self.folder / n).unlink(missing_ok=True)
            self.importing = None
            log(f"[{self.name}] the uploaded project is in - removed the upload")

    # ----- the authoritative model -----
    LEVELS = ("vol", "pan", "mute", "solo")

    def keep_track(self, rec):
        """Store a track; its levels (sent only in Mixing mode) go to the shared mix."""
        rec = dict(rec)
        lv = {k: rec.pop(k) for k in self.LEVELS if k in rec}
        if lv:
            self.state["shared_mix"][rec["guid"]] = lv
        self.state["tracks"][rec["guid"]] = rec

    def seed_shared_mix(self, levels):
        """Mixing mode switched on: tracks the shared mix doesn't cover yet start from the switcher's levels."""
        sm = self.state["shared_mix"]
        for g in self.state["tracks"]:
            if g not in sm and isinstance(levels, dict) and isinstance(levels.get(g), dict):
                sm[g] = {k: levels[g][k] for k in self.LEVELS if k in levels[g]}
        self.dirty = True
        return {g: lv for g, lv in sm.items() if g in self.state["tracks"]}

    def apply(self, ops, user):
        """Apply edits in arrival order. Returns {track guid: {rev, mtime, by}} for touched tracks."""
        st = self.state
        changes = {}
        now = time.time()

        def bump(g):
            if not g:
                return
            r = st["trev"].get(g) or {"rev": 0}
            r = {"rev": int(r.get("rev", 0)) + 1, "mtime": now, "by": user}
            st["trev"][g] = r
            changes[g] = r

        for op in ops:
            if not isinstance(op, dict):
                continue
            k = op.get("op")
            if k not in EDIT_KINDS:
                continue
            touched = set()
            rec = op.get("rec") if isinstance(op.get("rec"), dict) else None
            if k == "track" and rec and rec.get("guid"):
                self.keep_track(rec)
                touched.add(rec["guid"])
            elif k == "track_del" and op.get("key"):
                g = op["key"]
                st["tracks"].pop(g, None)
                st["shared_mix"].pop(g, None)
                for ig in [ig for ig, it in st["items"].items() if it.get("track") == g]:
                    st["items"].pop(ig, None)
                touched.add(g)
            elif k == "item" and rec and rec.get("guid"):
                old = st["items"].get(rec["guid"])
                st["items"][rec["guid"]] = rec
                if rec.get("kind") == "audio" and rec.get("path"):
                    self.__dict__.setdefault("files_seen", set()).add(rb.file_key(rec["path"]))
                touched.add(rec.get("track"))
                if old and old.get("track") != rec.get("track"):
                    touched.add(old.get("track"))
            elif k == "item_del" and op.get("key"):
                old = st["items"].pop(op["key"], None)
                if old:
                    touched.add(old.get("track"))
            elif k == "marker" and rec and rec.get("key"):
                st["markers"][rec["key"]] = rec
            elif k == "marker_del" and op.get("key"):
                st["markers"].pop(op["key"], None)
            elif k == "tempo" and rec:
                st["tempo"] = rec
            elif k == "loop" and rec:
                st["loop"] = rec
            elif k == "mixmode":
                st["mix"] = bool(op.get("on"))
            elif k == "full":
                before = set(st["tracks"])
                st["tracks"] = {}
                for t in (op.get("tracks") or []):
                    if isinstance(t, dict) and t.get("guid"):
                        self.keep_track(t)
                st["items"] = {i["guid"]: i for i in (op.get("items") or []) if isinstance(i, dict) and i.get("guid")}
                st["markers"] = {m["key"]: m for m in (op.get("markers") or []) if isinstance(m, dict) and m.get("key")}
                if op.get("tempo"):
                    st["tempo"] = op["tempo"]
                if op.get("loop"):
                    st["loop"] = op["loop"]
                if op.get("mix") is not None:
                    st["mix"] = bool(op["mix"])
                touched |= before | set(st["tracks"])
            for g in touched:
                bump(g)
            self.history(user, op, {g for g in touched if g})
            self.dirty = True
            self.last_change, self.last_by = now, user
        return changes

    def full_op(self):
        """A snapshot copy (never shares data with the live state, which keeps changing)."""
        return json.loads(json.dumps(self._full_op()))

    def _full_op(self):
        st = self.state
        tracks = sorted(st["tracks"].values(), key=lambda t: t.get("idx", 0))
        if st["mix"]:   # in Mixing mode a joiner gets the shared mix with the tracks
            tracks = [dict(t, **st["shared_mix"].get(t["guid"], {})) for t in tracks]
        return {"op": "full",
                "tracks": tracks,
                "items": list(st["items"].values()),
                "markers": list(st["markers"].values()),
                "tempo": st["tempo"], "loop": st["loop"], "mix": st["mix"],
                "session": self.name, "trev": st["trev"], "project": self.id}

    # ----- media -----
    def in_media(self, p: str) -> bool:
        try:
            real = os.path.realpath(p)
            root = os.path.realpath(self.media)
            return os.path.commonpath([real, root]) == root and real != root
        except (OSError, ValueError):
            return False

    def find_media(self, name: str):
        name = Path(str(name).replace("\\", "/")).name
        if not name or name.startswith("."):
            return None
        p = self.media / name
        return str(p) if p.is_file() else None

    def pick_local_name(self, name, size, digest):
        safe = Path(str(name).replace("\\", "/")).name
        if not safe or safe.startswith(".") or safe.endswith(".part"):
            safe = "file_" + digest[:8]
        stem, suf = os.path.splitext(safe)
        n = 1
        while True:
            cand = self.media / (safe if n == 1 else f"{stem}_{n}{suf}")
            if not cand.exists():
                return cand, False
            try:
                if cand.stat().st_size == size and sha1_file(cand) == digest:
                    return cand, True
            except OSError:
                pass
            n += 1


# ---------------------------------------------------------------------------
# The server
# ---------------------------------------------------------------------------
class Server:
    def __init__(self, args):
        self.args = args
        self.data = Path(args.data).expanduser().resolve()
        self.root = self.data / "projects"
        self.root.mkdir(parents=True, exist_ok=True)
        rb.LOG_DIR, rb.LOG_NAME = self.data / "logs", "server"
        key_file = self.data / "server.key"   # the secret inside the server code
        try:
            key = key_file.read_text().strip()
            bytes.fromhex(key)
            if len(key) != 2 * rb.SERVER_SECRET_LEN:
                raise ValueError
        except (OSError, ValueError):
            key = secrets.token_hex(rb.SERVER_SECRET_LEN)
            key_file.write_text(key)
            os.chmod(key_file, 0o600)
        self.admin_key = key
        self.tls, self.cert_hash = None, ""   # (loaded by main(), so the CLI commands never make files as root)
        self.name = args.name or "ReaSync server"
        self.projects = {}
        for f in sorted(self.root.iterdir()):
            if (f / "project.json").exists():
                try:
                    p = Project(f)
                    self.projects[p.id] = p
                except (OSError, ValueError, KeyError) as e:
                    log(f"couldn't load project in {f}: {e}")
        self.next_conn = 0
        self.auth_fails = {}       # address -> times of wrong codes (guessing protection)
        self.preauth = {}          # address -> connections still proving a code
        self.joins = {}            # (project, name) -> times connected since the server started
        self.discord = None        # the Discord bot (set up on the dashboard)
        self.started = time.time()
        self.counters = {"ops": 0, "files_in": 0, "files_out": 0, "bytes_in": 0, "bytes_out": 0}
        self.public = None
        self.upnp = None
        self.upnp_state = "off"
        self.load_client()

    def load_client(self):
        """The client files offered as updates: the newest of <data>/client (uploaded) and the install."""
        best = None
        for d in (self.data / "client", INSTALL_DIR):
            if (d / "ReaSync.lua").exists() and (d / "reasync_bridge.py").exists():
                v = version_tuple(file_version(d / "reasync_bridge.py") or "0")
                if best is None or v > best[0]:
                    best = (v, d)
        self.client_dir = best[1] if best else INSTALL_DIR
        self.manifest = package_manifest(self.client_dir)
        self.client_version = self.read_client_version()
        self.build = build_id(self.manifest)

    def read_client_version(self):
        try:
            for line in (self.client_dir / "reasync_bridge.py").read_text(encoding="utf-8").splitlines():
                if line.startswith("VERSION = "):
                    return line.split("=", 1)[1].split("#")[0].strip().strip('"')
        except OSError:
            pass
        return VERSION

    # ----- a new ReaSync, uploaded from the dashboard as the release .zip -----
    def latest_release(self):
        """The newest ReaSync version on GitHub (its latest release), e.g. "1.4.6". Raises ConnectionError."""
        import urllib.request, urllib.error
        url = os.environ.get("REASYNC_LATEST_URL") or LATEST_URL.format(repo=rb.UPDATE_REPO)
        req = urllib.request.Request(url, headers={"User-Agent": f"ReaSync/{VERSION} server",
                                                   "Accept": "application/vnd.github+json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                tag = str(json.loads(r.read(1 << 20)).get("tag_name") or "")
        except urllib.error.HTTPError as e:
            raise ConnectionError(f"GitHub said {e.code}") from None
        except (urllib.error.URLError, OSError, ValueError, AttributeError) as e:
            raise ConnectionError(f"couldn't reach GitHub: {getattr(e, 'reason', e)}") from None
        v = tag[1:] if tag.startswith("v") else tag
        if not re.fullmatch(r"\d{1,4}(\.\d{1,4}){1,3}", v):
            raise ConnectionError("GitHub's latest release has no version number")
        return v

    def upgrade_from_github(self, version, by="web dashboard"):
        """Download ReaSync <version>'s full release zip from GitHub and install it like a dropped zip."""
        import urllib.request, urllib.error
        if not re.fullmatch(r"\d{1,4}(\.\d{1,4}){1,3}", str(version or "")):
            raise ValueError("not a version number")
        if version_tuple(version) <= version_tuple(VERSION):
            raise ValueError(f"the server already has ReaSync {VERSION}")
        url = (os.environ.get("REASYNC_RELEASE_ZIP_URL") or RELEASE_ZIP_URL).format(repo=rb.UPDATE_REPO, version=version)
        official = not os.environ.get("REASYNC_RELEASE_ZIP_URL")   # (tests point it at a local copy)
        if official and not url.startswith("https://"):
            raise ValueError("updates only come over HTTPS")
        part = self.data / "update.zip.part"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": f"ReaSync/{VERSION} server"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
                    if official and not r.geturl().startswith("https://"):
                        raise ValueError("GitHub redirected the download away from HTTPS")
                    got = 0
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        got += len(chunk)
                        if got > MAX_UPDATE_ZIP:
                            raise ValueError("the download is too big for a ReaSync release")
                        f.write(chunk)
            except urllib.error.HTTPError as e:
                raise ValueError(f"GitHub has no ReaSync {version} release zip ({e.code})" if e.code == 404
                                 else f"GitHub said {e.code}") from None
            except (urllib.error.URLError, OSError) as e:
                raise ValueError(f"couldn't download from GitHub: {getattr(e, 'reason', e)}") from None
            try:   # (checked before anything is installed)
                with zipfile.ZipFile(part) as zf:
                    names = [n for n in zf.namelist() if n.replace("\\", "/").rsplit("/", 1)[-1] == "reasync_bridge.py"]
                    inside = text_version(zf.read(names[0]).decode("utf-8", "replace")) if len(names) == 1 else None
            except (zipfile.BadZipFile, KeyError, OSError):
                raise ValueError("the download from GitHub isn't a ReaSync release zip") from None
            if inside != version:
                raise ValueError(f"the download from GitHub isn't ReaSync {version}")
            return self.install_update_zip(part, by)
        finally:
            part.unlink(missing_ok=True)

    def install_update_zip(self, zpath, by="web dashboard"):
        """Check and install a ReaSync release zip: the client files people are offered, and (if it has
        them) the server's own files, which take over after a restart. Raises ValueError if unsuitable."""
        try:
            zf = zipfile.ZipFile(zpath)
        except zipfile.BadZipFile:
            raise ValueError("that isn't a .zip file")
        with zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            # the folder holding ReaSync.lua (the zip's top folder, or the zip itself)
            homes = sorted((i.filename.replace("\\", "/").rsplit("/", 1)[0] if "/" in i.filename.replace("\\", "/") else "")
                           for i in infos if i.filename.replace("\\", "/").rsplit("/", 1)[-1] == "ReaSync.lua")
            if not homes:
                raise ValueError("that zip has no ReaSync.lua in it - drop the ReaSync-x.y.z.zip release")
            home = min(homes, key=len)
            pre = home + "/" if home else ""
            files = {}
            for i in infos:
                n = i.filename.replace("\\", "/")
                if not n.startswith(pre):
                    continue
                rest = n[len(pre):]
                if "/" in rest or not rest or rest.startswith("."):
                    continue   # only the files right in that folder (no paths: nothing can land elsewhere)
                if i.file_size > MAX_UPDATE_FILE:
                    raise ValueError(f"{rest} is too big for a ReaSync file")
                files[rest] = i
            if "reasync_bridge.py" not in files:
                raise ValueError("that zip has no reasync_bridge.py in it")
            data = {}
            bridge = zf.read(files["reasync_bridge.py"]).decode("utf-8", "replace")
            allowed = set(rb.UPDATE_FILES) | update_names(bridge)
            for name in allowed:
                if name in files:
                    data[name] = zf.read(files[name])
            server_new = {n: zf.read(files[n]) for n in SERVER_FILES if n in files}
        ver = text_version(bridge)
        lua_ver = text_version(data["ReaSync.lua"].decode("utf-8", "replace"))
        if not ver or ver != lua_ver:
            raise ValueError(f"the versions inside don't match (bridge {ver}, ReaSync.lua {lua_ver})")
        if version_tuple(ver) <= version_tuple(self.client_version):
            raise ValueError(f"that's ReaSync {ver} - the server already has {self.client_version}. "
                             "Updates only go forwards.")
        for name, b in list(data.items()) + list(server_new.items()):
            if name.endswith(".py"):
                try:
                    compile(b, name, "exec")
                except SyntaxError as e:
                    raise ValueError(f"{name} is broken (line {e.lineno}): {e.msg}")
        if len(server_new) != len(SERVER_FILES):
            server_new = {}   # (a client-only package: the server keeps running what it has)

        def put(folder, contents):
            tmp, old = folder.with_name(folder.name + ".new"), folder.with_name(folder.name + ".old")
            shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir(parents=True)
            for name, b in contents.items():
                (tmp / name).write_bytes(b)
            shutil.rmtree(old, ignore_errors=True)
            if folder.exists():
                folder.rename(old)
            tmp.rename(folder)

        put(self.data / "client", data)
        if server_new:
            put(self.data / "server", server_new)
            (self.data / "server" / ".from").write_text(json.dumps({"version": ver, "by": by, "t": time.time()}))
        self.load_client()
        log(f"ReaSync {ver} installed from {by}: {len(data)} client file(s)"
            + (" + the server (restarting into it)" if server_new else ""))
        return {"version": ver, "files": len(data), "server": bool(server_new)}

    def update_offer(self, p, peer):
        """An update offer, signed for this connection with the project's and the server's secret
        (clients that know the server code check the second one)."""
        cn = getattr(peer, "cnonce", "")
        return {"type": "update_available", "version": self.client_version, "build": self.build,
                "from": self.name, "files": self.manifest,
                "sig": rb.update_sig(p.password, cn, self.client_version, self.build, self.manifest),
                "sig_server": rb.update_sig(self.admin_key.encode(), cn, self.client_version, self.build,
                                            self.manifest)}

    async def offer_update_to_all(self):
        """Tell everyone connected that a newer ReaSync is here (each person still says yes first)."""
        n = 0
        for p in self.projects.values():
            for peer in list(p.peers.values()):
                v = getattr(peer, "version", "0")
                if version_tuple(self.client_version) > version_tuple(v) and peer.name.lower() != "launcher":
                    n += 1
                    asyncio.ensure_future(peer.send(self.update_offer(p, peer)))
        if n:
            log(f"offered ReaSync {self.client_version} to {n} connected person(s)")
        return n

    def restart_self(self):
        """Restart in place (same process, so systemd doesn't mind) - the newest server code takes over."""
        log("restarting the server for the update...")
        for p in self.projects.values():
            try:
                p.save(force=True)
            except OSError:
                pass
        if self.upnp:
            try:
                self.upnp.unmap()
            except Exception:
                pass
        entry = INSTALL_DIR / "reasync_server.py"
        env = dict(os.environ, REASYNC_INSTALL_DIR=str(INSTALL_DIR))
        sys.stdout.flush()
        sys.stderr.flush()
        os.execve(sys.executable, [sys.executable, str(entry)] + sys.argv[1:], env)

    # ----- addresses & codes -----
    def advertised_ip(self):
        if self.args.advertise:
            try:   # a DDNS name is fine: codes hold its current IP
                return socket.gethostbyname(self.args.advertise)
            except OSError:
                log(f"couldn't look up {self.args.advertise} - using it as given")
                return self.args.advertise
        if self.public:
            return self.public.rsplit(":", 1)[0]
        return lookup_public_ip() or lan_ip()

    def code_for(self, p: Project):
        return make_project_code(p.id, p.secret)

    def server_code(self):
        return make_server_code(self.advertised_ip(), self.ext_port(), bytes.fromhex(self.admin_key))

    def ext_port(self):
        if self.public:
            return int(self.public.rsplit(":", 1)[1])
        return self.args.port

    def title_problem(self, title):
        """A project title that's really a code someone meant to JOIN with (pasted into 'New project')."""
        prj = rb.parse_project_code(title)
        p = self.projects.get(prj[0]) if prj else None
        real = p is not None and hmac.compare_digest(prj[1].encode(), p.password)
        import re
        looks = re.search(r"(?<![A-Za-z0-9])[A-Za-z0-9]{4}-[A-Za-z0-9]{4}-[A-Za-z0-9]{5}(?![A-Za-z0-9])", title)
        if rb.parse_server_code(title) or real or (looks and rb.parse_project_code(looks.group(0))):
            return ("that's a project/server code, not a title - to get into an existing project, "
                    "use 'Join with code...' in the launcher")
        same = " ".join(title.split())[:80].lower()
        if any(p.name.lower() == same for p in self.projects.values()):
            # (pressing New project twice made two projects with one title, and two Discord posts)
            return (f"there's already a project called '{' '.join(title.split())[:80]}' - open it from your "
                    "project list, or join it with its invite; or give the new one another title")
        return None

    def deleted_root(self):
        return self.data / "projects-deleted"

    def deleted_ids(self):
        root = self.deleted_root()
        return {int(d.name.split("-")[0]) for d in root.glob("*") if d.name.split("-")[0].isdigit()} \
            if root.exists() else set()

    def new_project(self, name, by="", discord=True, owner=""):
        """owner: the sha256 of a token only the launcher that made it has (it may delete the project)."""
        pid = max(list(self.projects) + list(self.deleted_ids()), default=0) + 1   # (a deleted project's number is never reused)
        p = Project.create(self.root, pid, " ".join(name.split())[:80] or f"Project {pid}", by)
        if owner or not discord:
            if owner:
                p.meta["owner"] = owner
            if not discord:
                p.meta["discord"] = False
            atomic_write(p.folder / "project.json", json.dumps(p.meta, indent=1))
        self.projects[pid] = p
        log(f"new project #{pid} '{p.name}'" + (f" (by {by})" if by else ""))
        return p

    def is_owner(self, p: Project, proof="", name="", nonce=""):
        """Who made it: the launcher holding its owner token (projects from 1.4.3 on; it proves it like a
        code, hmac(sha256(token), nonce), so the token never travels), or, for older ones, whoever has
        its code and the name it was made under."""
        own = p.meta.get("owner")
        if own:
            return bool(proof) and hmac.compare_digest(str(proof), self.mac(own.encode(), nonce))
        made_by = " ".join(str(p.meta.get("created_by") or "").split()).lower()
        return bool(made_by) and made_by not in ("web dashboard", "command line") and made_by == " ".join(str(name or "").split()).lower()

    @staticmethod
    def delete_check(p: Project, confirm=None):
        """Raises ValueError unless this project may be deleted with this typed title."""
        if not (p.is_empty() and not p.pending_import() and not any(p.media.iterdir())):
            if " ".join(str(confirm or "").split()).lower() != " ".join(p.name.split()).lower():
                raise ValueError(f"'{p.name}' has work in it - type its title to delete it")

    def delete_project(self, p: Project, by="", confirm=None):
        """Deleting from the dashboard (the admin) or by the person who made it. One with anything in it
        needs its title typed (confirm). Anyone in it is disconnected. It's kept in projects-deleted, not
        erased (put it back in projects/ and restart to undo)."""
        self.delete_check(p, confirm)
        self.deleted_root().mkdir(parents=True, exist_ok=True)
        dest = self.deleted_root() / f"{p.id}-{time.strftime('%Y%m%d-%H%M%S')}"
        p.save(force=True)
        p.folder.rename(dest)
        p.folder, p.media, p.snapshots = dest, dest / "media", dest / "snapshots"   # (a late save lands there)
        self.projects.pop(p.id, None)
        for peer in list(p.peers.values()):   # (they're told why, then disconnected)
            msg = {"user": "ReaSync", "text": f"'{p.name}' was deleted from the server" + (f" by {by}" if by else ""),
                   "t": time.time()}
            try:
                peer.writer.write((json.dumps({"type": "ops", "ops": [{"op": "chat", **msg}], "origin": None}) + "\n").encode())
            except (OSError, AttributeError):
                pass
            try:
                peer.writer.close()
            except (OSError, AttributeError):
                pass
        log(f"project #{p.id} '{p.name}' deleted" + (f" by {by}" if by else "") + f" (kept in {dest})")

    def rename_project(self, p: Project, name):
        p.name = p.meta["name"] = name
        atomic_write(p.folder / "project.json", json.dumps(p.meta, indent=1))
        log(f"project #{p.id} renamed to '{name}'")

    @staticmethod
    def log_web(text):
        log(text)

    @staticmethod
    def mac(key: bytes, nonce: str) -> str:
        return hmac.new(key, nonce.encode(), hashlib.sha256).hexdigest()

    # ----- wire -----
    @staticmethod
    def backup_files(p: Project):
        """The project's files on the server, for a backup: its state, history, restore points, chat and
        every audio file (originals; not the proxies, which can be made again)."""
        out = []
        for f in sorted(p.folder.rglob("*")):
            rel = f.relative_to(p.folder).as_posix()
            if f.is_file() and not rel.startswith(("proxies/", "peaks/")) and not f.name.endswith((".part", ".tmp")):
                out.append((rel, f))
        return out

    async def send_backup(self, writer, p: Project):
        p.save(force=True)
        files = await asyncio.get_running_loop().run_in_executor(None, self.backup_files, p)
        sizes = [f.stat().st_size for _, f in files]
        await self.send_raw(writer, {"type": "backup", "name": p.name, "files": len(files), "bytes": sum(sizes)})
        for (rel, f), size in zip(files, sizes):
            await self.send_raw(writer, {"type": "backup_file", "name": rel, "size": size})
            with open(f, "rb") as fh:
                while True:
                    b = fh.read(CHUNK)
                    if not b:
                        break
                    await self.send_raw(writer, {"type": "chunk", "data": base64.b64encode(b).decode()})
        await self.send_raw(writer, {"type": "backup_done"})
        log(f"[{p.name}] sent a backup ({len(files)} files, {sum(sizes) // 1_000_000} MB)")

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

    # ----- guessing protection -----
    def auth_blocked(self, ip) -> bool:
        now = time.monotonic()
        fails = [t for t in self.auth_fails.get(ip, ()) if now - t < AUTH_FAIL_WINDOW]
        if fails:
            self.auth_fails[ip] = fails
        else:
            self.auth_fails.pop(ip, None)
        return len(fails) >= AUTH_FAIL_MAX

    def auth_failed(self, ip, n=1):
        self.auth_fails.setdefault(ip, []).extend([time.monotonic()] * n)
        if len(self.auth_fails) > 10000:   # (keep memory bounded under a flood of addresses)
            for k in list(self.auth_fails)[:5000]:
                self.auth_fails.pop(k, None)
        if self.auth_blocked(ip):
            log(f"{ip} got {AUTH_FAIL_MAX} codes wrong - refusing it for a while")

    # ----- encryption -----
    def load_tls(self):
        """The server's TLS certificate (data/tls/), made with openssl the first time. Without openssl the
        server still runs, unencrypted, as before. Returns (SSLContext or None, sha256 of the certificate)."""
        if getattr(self.args, "no_tls", False):
            return None, ""
        d = self.data / "tls"
        cert, key = d / "cert.pem", d / "key.pem"
        if not (cert.exists() and key.exists()):
            try:
                d.mkdir(parents=True, exist_ok=True)
                subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                                "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "36500", "-subj", "/CN=reasync"],
                               check=True, capture_output=True, timeout=60)
                os.chmod(key, 0o600)
                log("made the server's encryption certificate (data/tls)")
            except (OSError, subprocess.SubprocessError) as e:
                log(f"no encryption: couldn't make a certificate with openssl ({e}) - install openssl and restart")
                return None, ""
        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(str(cert), str(key))
            der = ssl.PEM_cert_to_DER_cert(cert.read_text())
            return ctx, hashlib.sha256(der).hexdigest()
        except (OSError, ssl.SSLError, ValueError) as e:
            log(f"no encryption: the certificate in {d} doesn't load ({e}) - delete that folder and restart")
            return None, ""

    async def listen(self, host, port):
        """One port for both: a client that speaks first with a TLS hello gets TLS; one that waits for us
        (every ReaSync before 1.4.0) gets the plain challenge as always."""
        loop = asyncio.get_running_loop()
        if host in ("", "0.0.0.0", None) and socket.has_dualstack_ipv6():
            lsock = socket.create_server(("", port), family=socket.AF_INET6, dualstack_ipv6=True, backlog=128)
        else:
            lsock = socket.create_server((host or "", port), backlog=128)
        lsock.setblocking(False)
        self.listen_sock = lsock

        async def accept_loop():
            while True:
                try:
                    conn, _ = await loop.sock_accept(lsock)
                except OSError as e:
                    log(f"accept failed: {e}")
                    await asyncio.sleep(0.5)
                    continue
                asyncio.ensure_future(self.sniff(conn))
        asyncio.ensure_future(accept_loop())

    async def sniff(self, conn):
        loop = asyncio.get_running_loop()
        conn.setblocking(False)
        tls = False
        if self.tls is not None:
            end = time.monotonic() + 0.35   # (a TLS client sends its hello at once; old clients wait for us)
            while time.monotonic() < end:
                try:
                    first = conn.recv(1, socket.MSG_PEEK)
                    tls = first == b"\x16"
                    if not first:
                        conn.close()
                        return
                    break
                except (BlockingIOError, InterruptedError):
                    await asyncio.sleep(0.02)
                except OSError:
                    conn.close()
                    return
        reader = asyncio.StreamReader(limit=LINE_LIMIT)
        protocol = asyncio.StreamReaderProtocol(reader)
        try:
            if tls:
                transport, _ = await loop.connect_accepted_socket(lambda: protocol, conn, ssl=self.tls,
                                                                  ssl_handshake_timeout=15)
            else:
                transport, _ = await loop.connect_accepted_socket(lambda: protocol, conn)
        except (OSError, ssl.SSLError, asyncio.TimeoutError, ConnectionError) as e:
            log(f"a connection failed to start{' encrypted' if tls else ''}: {e}")
            try:
                conn.close()
            except OSError:
                pass
            return
        writer = asyncio.StreamWriter(transport, protocol, reader, loop)
        await self.on_client(reader, writer)

    # ----- connections -----
    async def on_client(self, reader, writer):
        addr = peer_addr(writer)
        ip = (addr or ("?",))[0]
        if self.auth_blocked(ip) or self.preauth.get(ip, 0) >= PREAUTH_PER_IP:
            try:
                await asyncio.sleep(1)
                await self.send_raw(writer, {"type": "error",
                                             "error": "too many wrong codes from your address - try again in 10 minutes"})
            except (ConnectionError, OSError):
                pass
            writer.close()
            return
        self.preauth[ip] = self.preauth.get(ip, 0) + 1
        try:
            reader._limit = PREAUTH_LIMIT   # (asyncio has no public setter; restored once a code is proved)
            ok = await self.authenticate(reader, writer, addr, ip)
        finally:
            self.preauth[ip] -= 1
            if self.preauth[ip] <= 0:
                self.preauth.pop(ip, None)
        if ok:
            reader._limit = LINE_LIMIT
            await self.run_session(*ok)

    async def authenticate(self, reader, writer, addr, ip):
        """The challenge/response. Returns run_session's arguments for a project member, else None."""
        try:
            nonce = secrets.token_hex(16)
            encrypted = writer.get_extra_info("ssl_object") is not None
            ch = {"type": "challenge", "nonce": nonce, "proto": PROTO, "name": self.name, "server": True}
            if self.tls is not None:
                ch["tls"] = True   # (tells a plain 1.4.0+ client to come back encrypted)
            await self.send_raw(writer, ch)
            # every code proved on an encrypted connection is tied to our certificate (see rb.bind_nonce)
            nonce = rb.bind_nonce(nonce, self.cert_hash if encrypted else "")
            hello = await self.recv_raw(reader)
            if not isinstance(hello, dict):
                raise ValueError("not a hello")
            if hello.get("type") == "admin":
                await self.admin(reader, writer, hello, nonce)
                return None
            if hello.get("type") != "hello" or hello.get("proto") != PROTO:
                await self.send_raw(writer, {"type": "error", "error": "different ReaSync version - update your client"})
                raise ConnectionError("protocol mismatch")
            p = self.projects.get(hello.get("project"))
            if p is None and isinstance(hello.get("project"), int) and hello["project"] in self.deleted_ids():
                await self.send_raw(writer, {"type": "error", "error": "wrong password: that project was deleted from the server"})
                raise ConnectionError(f"{addr} asked for deleted project #{hello['project']}")
            if p is None or not hmac.compare_digest(str(hello.get("mac", "")), self.mac(p.password, nonce)):
                self.auth_failed(ip)
                await asyncio.sleep(0.5)
                await self.send_raw(writer, {"type": "error", "error": "wrong password"})  # unknown project looks the same
                raise ConnectionError(f"bad project code from {addr}")
            self.next_conn += 1
            cid = f"c{self.next_conn}"
            name = (str(hello.get("name") or "")[:40] or f"guest{self.next_conn}").strip()
            taken = {x.name for x in p.peers.values()}
            base, n = name, 2
            while name in taken:
                name, n = f"{base} ({n})", n + 1
            welcome = {"type": "welcome", "name": self.name, "you": cid, "version": self.client_version,
                       "build": self.build, "project_name": p.name, "your_name": name,
                       "members": len(p.members()), "project_id": p.id,
                       "discord_app": (self.discord.app_id if self.discord and self.discord.configured() else ""),
                       "discord_art": bool(self.discord and getattr(self.discord, "art", False)),
                       "discord_image": (getattr(self.discord, "image", "") if self.discord else "")}
            if hello.get("cnonce"):
                welcome["proof"] = self.mac(p.password, "host:" + str(hello["cnonce"]))
            await self.send_raw(writer, welcome)
        except (ConnectionError, OSError, asyncio.TimeoutError, ValueError) as e:
            log("rejected", addr, "-", e)
            writer.close()
            return None
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return p, reader, writer, name, cid, hello

    async def admin(self, reader, writer, hello, nonce):
        """The launcher's 'New project': anyone with the server code may create one."""
        if not hmac.compare_digest(str(hello.get("key_mac", "")), self.mac(self.admin_key.encode(), nonce)):
            self.auth_failed((peer_addr(writer) or ("?",))[0])
            await self.send_raw(writer, {"type": "error", "error": "wrong server code"})
            log("rejected a request with a wrong server code from", peer_addr(writer))
            await asyncio.sleep(1)   # slow down guessing
            writer.close()
            return
        if hello.get("action") == "new_project":
            title = " ".join(str(hello.get("project_name") or "").split())
            problem = "give the project a title" if not title else self.title_problem(title)
            if problem:
                await self.send_raw(writer, {"type": "error", "error": problem})
                writer.close()
                return
            token = secrets.token_hex(16)    # (only this launcher gets it: it lets that person delete the project)
            p = self.new_project(title, str(hello.get("by") or ""), discord=hello.get("discord") is not False,
                                 owner=hashlib.sha256(token.encode()).hexdigest())
            await self.send_raw(writer, {"type": "project_created", "name": p.name, "id": p.id, "code": self.code_for(p),
                                         "owner": token})
        elif hello.get("action") == "check":
            await self.send_raw(writer, {"type": "ok", "name": self.name})
        elif hello.get("action") == "discord_link":
            try:
                if not (self.discord and self.discord.configured()):
                    raise ValueError("this server isn't connected to Discord (set it up on the dashboard)")
                user = self.discord.complete_link(hello.get("code", ""), hello.get("name", ""))
                await self.send_raw(writer, {"type": "ok", "user": user})
            except ValueError as e:
                await self.send_raw(writer, {"type": "error", "error": str(e)})
        elif hello.get("action") == "presence":
            # who's online: on the whole server (a count), and per project for the project codes you have
            everyone = set()
            for p in self.projects.values():
                everyone.update(n.lower() for n in p.online())
            out, wrong = {}, 0
            for q in list(hello.get("projects") or [])[:500]:
                p = self.projects.get(q.get("id")) if isinstance(q, dict) else None
                if p and hmac.compare_digest(str(q.get("mac", "")), self.mac(p.password, nonce)):
                    on = p.online()
                    size, nfiles, start, files = await asyncio.get_running_loop().run_in_executor(None, p.media_size)
                    out[str(p.id)] = {"online": len(on), "names": on, "total": len(p.members()), "name": p.name,
                                      "bytes": size, "files": nfiles, "proxy_bytes": start, "media": files,
                                      "plugins": p.plugins(),
                                      "mine": self.is_owner(p, q.get("owner", ""), hello.get("by", ""), nonce)}
                elif p:
                    wrong += 1     # (each one is a guess at that project's code)
            if wrong:
                self.auth_failed((peer_addr(writer) or ("?",))[0], wrong)
            await self.send_raw(writer, {"type": "presence", "online": len(everyone), "projects": out})
        elif hello.get("action") in ("delete_project", "backup"):
            q = hello.get("project") if isinstance(hello.get("project"), dict) else {}
            p = self.projects.get(q.get("id"))
            if not (p and hmac.compare_digest(str(q.get("mac", "")), self.mac(p.password, nonce))):
                self.auth_failed((peer_addr(writer) or ("?",))[0])
                await self.send_raw(writer, {"type": "error", "error": "wrong project code"})
            elif hello["action"] == "backup":
                await self.send_backup(writer, p)     # (anyone with the code gets these files anyway)
            elif not self.is_owner(p, q.get("owner", ""), hello.get("by", ""), nonce):
                await self.send_raw(writer, {"type": "error", "error": "only the person who made this project "
                                             "(or the server's owner, on the dashboard) can delete it"})
            else:
                who = " ".join(str(hello.get("by") or "its owner").split())[:40]
                try:
                    self.delete_project(p, who, hello.get("confirm"))
                except (ValueError, OSError) as e:
                    await self.send_raw(writer, {"type": "error", "error": str(e)})
                else:
                    await self.send_raw(writer, {"type": "ok"})
        elif hello.get("action") in ("restore_points", "restore"):
            q = hello.get("project") if isinstance(hello.get("project"), dict) else {}
            p = self.projects.get(q.get("id"))
            if not (p and hmac.compare_digest(str(q.get("mac", "")), self.mac(p.password, nonce))):
                self.auth_failed((peer_addr(writer) or ("?",))[0])
                await self.send_raw(writer, {"type": "error", "error": "wrong project code"})
            elif hello["action"] == "restore_points":
                pts = await asyncio.get_running_loop().run_in_executor(None, p.restore_points)
                await self.send_raw(writer, {"type": "restore_points", "points": pts, "every": SNAPSHOT_EVERY})
            else:
                try:
                    op = p.restore_op(hello.get("name"))
                except (ValueError, OSError) as e:
                    await self.send_raw(writer, {"type": "error", "error": str(e)})
                else:
                    who = " ".join(str(hello.get("by") or "someone").split())[:40] or "someone"
                    p.dirty = p.last_snapshot_dirty = True
                    p.snapshot()                      # (so the restore itself can be undone)
                    trev = p.apply([op], who)
                    p.save(force=True)
                    self.route(p, [op], origin=None, trev=trev)
                    when = hello.get("name", "")[6:21]
                    log(f"[{p.name}] {who} restored the project to {when} ({len(op['tracks'])} tracks)")
                    msg = {"user": "ReaSync", "text": f"{who} put the project back to how it was at "
                           f"{when[9:11]}:{when[11:13]} on {when[6:8]}/{when[4:6]}", "t": time.time()}
                    try:
                        p.add_chat(msg)
                        self.route(p, [{"op": "chat", **msg}], origin=None)
                    except OSError:
                        pass
                    await self.send_raw(writer, {"type": "ok"})
        elif hello.get("action") in ("update_info", "update_get") and hello.get("cnonce"):
            # the launcher's own updates: prove we're the real server first (we know the server secret)
            proof = self.mac(self.admin_key.encode(), "host:" + str(hello["cnonce"]))
            knows = hello.get("knows")
            knows = {str(n) for n in knows} if isinstance(knows, list) else LEGACY_LAUNCHER_FILES
            files = [f for f in self.manifest if f["name"] in knows]   # only what that launcher accepts
            head = {"type": "update_info", "proof": proof, "version": self.client_version, "build": self.build,
                    "files": files,
                    "sig": rb.update_sig(self.admin_key.encode(), str(hello["cnonce"]), self.client_version,
                                         self.build, files)}
            await self.send_raw(writer, head)
            if hello["action"] == "update_get":
                for f in files:
                    data = (self.client_dir / f["name"]).read_bytes()
                    await self.send_raw(writer, {"type": "update_file", "name": f["name"],
                                                 "data": base64.b64encode(data).decode("ascii")})
                await self.send_raw(writer, {"type": "update_done"})
                log(f"sent ReaSync {self.client_version} to a launcher at {peer_addr(writer)}")
        writer.close()

    async def run_session(self, p: Project, reader, writer, name, cid, hello):
        peer = Peer(cid, name, reader, writer)
        peer.project = p
        peer.joined = time.time()
        peer.presence = {}
        # connection stats for the dashboard
        import collections
        addr = peer_addr(writer) or ("?", 0)
        peer.addr = f"{addr[0]}:{addr[1]}"
        try:
            import ipaddress
            ip = ipaddress.ip_address(addr[0])
            peer.net = "this machine" if ip.is_loopback else ("home network" if ip.is_private else "internet")
        except ValueError:
            peer.net = "?"
        peer.rtts = collections.deque(maxlen=60)        # last minutes of round trips (ms)
        peer.rates = collections.deque(maxlen=6)        # (t, rx, tx) once a second
        peer.rx_bytes = peer.rx_msgs = peer.tx_bytes = peer.tx_msgs = 0
        peer.ops_in = peer.ops_out = peer.files_in = peer.files_out = 0
        peer.pings_sent = peer.pongs = 0
        key = (p.id, name.lower())
        self.joins[key] = self.joins.get(key, 0) + 1
        peer.joins = self.joins[key]
        peer.version, peer.incomplete, peer.build = str(hello.get("version") or "0"), bool(hello.get("incomplete")), hello.get("build")
        peer.cnonce = str(hello.get("cnonce") or "")[:64]
        peer.proxies, peer.full_res = bool(hello.get("proxies")), bool(hello.get("full_res"))
        p.peers[cid] = peer
        p.add_member(name)
        log(f"[{p.name}] {name} joined ({len(p.peers)} in the project)")
        if (hello.get("build") and hello.get("build") != self.build and self.manifest
                and (version_tuple(self.client_version) > version_tuple(hello.get("version", "0"))
                     or (version_tuple(self.client_version) == version_tuple(hello.get("version", "0"))
                         and hello.get("incomplete")))):
            log(f"[{p.name}] {name} runs ReaSync {hello.get('version', '?')}; offering {self.client_version}")
            asyncio.ensure_future(peer.send(self.update_offer(p, peer)))
        tasks = [asyncio.ensure_future(self.ping_loop(peer)), asyncio.ensure_future(self.ops_sender(peer)),
                 asyncio.ensure_future(self.file_sender(peer))]
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                peer.last_rx = time.monotonic()
                peer.rx_bytes += len(line)
                peer.rx_msgs += 1
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                try:
                    await self.handle(p, peer, msg)
                except ConnectionError:
                    raise
                except Exception as e:
                    log(f"[{p.name}] problem handling a '{msg.get('type')}' message from {name}: "
                        f"{type(e).__name__}: {e} - carrying on")
                    log_exception(f"handling '{msg.get('type')}' from {name}")
        except (ConnectionError, OSError, asyncio.IncompleteReadError, ValueError) as e:
            log(f"[{p.name}] connection error ({name}):", e)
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
            p.peers.pop(cid, None)
            p.save(force=True)
            try:
                writer.close()
            except OSError:
                pass
            log(f"[{p.name}] {name} left ({len(p.peers)} still in the project)")

    async def ping_loop(self, peer):
        while peer.alive:
            await asyncio.sleep(min(PING_EVERY, 2.0))
            if time.monotonic() - peer.last_rx > PEER_TIMEOUT:
                log(f"{peer.name} timed out")
                peer.writer.close()
                return
            try:
                await peer.send({"type": "ping", "t": time.monotonic()})
                peer.pings_sent += 1
            except (ConnectionError, OSError):
                return

    # ----- messages -----
    def route(self, p: Project, ops, origin=None, trev=None, only=None):
        """Edits go to everyone else; the sender gets the edit ops echoed (the server's order is final)."""
        for peer in list(p.peers.values()):
            if only is not None and peer.pid != only:
                continue
            if peer.pid == origin:
                echo = [op for op in ops if op_key(op)]
                if echo or trev:
                    peer.queue.put_nowait((echo, origin, trev))
            else:
                peer.queue.put_nowait((ops, origin, trev))

    async def handle(self, p: Project, peer: Peer, msg):
        t = msg.get("type")
        if t == "ops":
            ops = [op for op in (msg.get("ops") or []) if isinstance(op, dict)]
            peer.ops_in += len(ops)
            for rec in item_recs(ops):
                rp = rec.get("path")
                if rp and rp in peer.recv_paths:
                    rec["path"] = peer.recv_paths[rp]
                elif isinstance(rp, str) and rp and not p.in_media(rp):
                    rec["path"] = Path(rp.replace("\\", "/")).name   # never keep someone's local paths
            for op in ops:
                if op.get("op") in ("rec", "presence", "mixmode", "error_report", "chat"):
                    op["user"] = peer.name          # the server says who sent it; nobody can pretend
                if op.get("op") == "presence":
                    if "plug" in op:
                        p.note_plugins(peer.name, op.pop("plug"))
                    peer.presence = op
                if op.get("op") == "chat":
                    op["text"] = str(op.get("text", ""))[:500]
                    op["t"] = time.time()
                    p.add_chat({"user": peer.name, "text": op["text"], "t": op["t"], "color": str(op.get("color", ""))[:9]})
                if op.get("op") == "error_report":
                    log(f"[{p.name}] ERROR REPORT from {peer.name} ({op.get('source', '?')}): {op.get('text')}\n"
                        f"{op.get('trace', '')}".rstrip())
            need = [n for op in ops if op.get("op") == "need_media" for n in (op.get("names") or [])]
            if need:
                self.handle_need(p, need, peer)
            if any(op.get("op") == "request_full" for op in ops):
                peer.queue.put_nowait(([p.full_op(), {"op": "chat_history", "msgs": p.chat[-50:]}], None, None))
                log(f"[{p.name}] sent the project to {peer.name}")
                imp = p.pending_import()
                if imp and p.is_empty() and (p.importing is None or p.importing not in p.peers):
                    p.importing = peer.pid   # one person unpacks it and uploads; the rest get it from the server
                    asyncio.ensure_future(peer.send({"type": "import_offer", "name": imp.get("name", "project.zip"),
                                                     "size": imp["size"], "sha1": imp["sha1"], "rpp": imp["rpp"]}))
                    log(f"[{p.name}] offering the uploaded project to {peer.name}")
            ops = [op for op in ops if op.get("op") not in ("need_media", "request_full")]
            if not ops:
                return
            self.counters["ops"] += sum(1 for op in ops if op.get("op") in EDIT_KINDS)
            for op in [o for o in ops if o.get("op") in ("mix_request", "mix_reply")]:   # person to person
                target = next((x for x in p.peers.values() if x.name == op.get("to")), None)
                if target and target is not peer:
                    op["user"] = peer.name
                    target.queue.put_nowait(([op], peer.pid, None))
            ops = [o for o in ops if o.get("op") not in ("mix_request", "mix_reply")]
            if not ops:
                return
            for op in [o for o in ops if o.get("op") == "mix_push"]:   # "my mix becomes the group mix"
                lv = op.get("levels") if isinstance(op.get("levels"), dict) else {}
                sm = p.state["shared_mix"]
                for g, l in lv.items():
                    if g in p.state["tracks"] and isinstance(l, dict):
                        sm[g] = {k: l[k] for k in p.LEVELS if k in l}
                p.dirty = True
                p.save()
                shared = {g: x for g, x in sm.items() if g in p.state["tracks"]}
                self.route(p, [{"op": "shared_mix", "levels": shared}], origin=None)
                log(f"[{p.name}] {peer.name} made their mix the group mix ({len(lv)} track(s))")
            ops = [o for o in ops if o.get("op") != "mix_push"]
            if not ops:
                return
            seed = None
            for op in ops:
                if op.get("op") == "mixmode":
                    levels = op.pop("levels", None)
                    if op.get("on"):
                        seed = levels or {}
            trev = p.apply(ops, peer.name)
            p.save()
            if any(op.get("op") == "full" for op in ops):
                p.finish_import()
            self.route(p, ops, origin=peer.pid, trev=trev)
            if seed is not None:   # everyone (the switcher too) gets the shared mix
                shared = p.seed_shared_mix(seed)
                self.route(p, [{"op": "shared_mix", "levels": shared}], origin=None)
                log(f"[{p.name}] {peer.name} switched Mixing mode on - shared mix for {len(shared)} track(s)")
        elif t == "ping":
            await peer.send({"type": "pong", "t": msg.get("t")})
        elif t == "pong":
            try:
                peer.latency_ms = (time.monotonic() - float(msg["t"])) * 1000.0
                peer.rtts.append(round(peer.latency_ms, 1))
                peer.pongs += 1
            except (KeyError, TypeError, ValueError):
                pass
        elif t == "file_offer":
            fid, size, digest = msg["id"], int(msg["size"]), str(msg.get("sha1", ""))
            problem = rb.receive_problem(p.media, size, len(peer.incoming), MAX_MEDIA_FILE, MIN_FREE_DISK, MAX_INCOMING)
            if problem:
                log(f"[{p.name}] not taking {str(msg.get('name', 'a file'))[:80]} from {peer.name}: {problem}")
                await peer.send({"type": "file_reply", "id": fid, "want": False})
                return
            local, have = await asyncio.get_running_loop().run_in_executor(
                None, p.pick_local_name, msg.get("name", "file"), size, digest)
            peer.recv_paths[msg["path"]] = str(local)
            p.file_origin.setdefault(norm(str(local)), peer.pid)
            if have:
                await peer.send({"type": "file_reply", "id": fid, "want": False})
                return
            part = local.with_name(local.name + ".part")
            peer.incoming[fid] = {"fh": open(part, "wb"), "part": part, "final": local, "sha1": digest,
                                  "h": hashlib.sha1(), "size": size, "done": 0, "t0": time.monotonic()}
            log(f"[{p.name}] receiving {local.name} ({size / 1e6:.1f} MB) from {peer.name}")
            await peer.send({"type": "file_reply", "id": fid, "want": True})
        elif t == "file_reply":
            fut = peer.offer_waiters.get(msg.get("id"))
            if fut and not fut.done():
                fut.set_result(bool(msg.get("want")))
        elif t == "prefs":   # (1.4.0+) Full-res switched on or off
            peer.full_res = bool(msg.get("full_res"))
            for k in [k for k in p.need_seen if k[0] == peer.pid]:
                p.need_seen.pop(k, None)   # (their next request for the originals is answered at once)
            log(f"[{p.name}] {peer.name} switched Full-res {'on' if peer.full_res else 'off'}")
        elif t == "file_stop":   # (1.4.0+) they paused their downloads: stop sending that file
            stops = getattr(peer, "stops", None)
            if stops is None:
                stops = peer.stops = set()
            if len(stops) < 1000:
                stops.add(str(msg.get("id")))
            for k in [k for k in p.need_seen if k[0] == peer.pid]:
                p.need_seen.pop(k, None)   # (what they ask for after resuming is answered at once)
        elif t == "file_chunk":
            inc = peer.incoming.get(msg.get("id"))
            if inc:
                data = base64.b64decode(msg["data"])
                if inc["done"] + len(data) > inc["size"]:   # more than they said: stop it
                    peer.incoming.pop(msg.get("id"), None)
                    inc["fh"].close()
                    inc["part"].unlink(missing_ok=True)
                    log(f"[{p.name}] {peer.name} sent more of {inc['final'].name} than its size - dropped it")
                    return
                inc["fh"].write(data)
                inc["h"].update(data)
                inc["done"] += len(data)
        elif t == "file_cancel":
            inc = peer.incoming.pop(msg.get("id"), None)
            if inc:
                inc["fh"].close()
                inc["part"].unlink(missing_ok=True)
                log(f"[{p.name}] {peer.name} stopped sending {inc['final'].name} (deleted on their side)")
        elif t == "file_end":
            inc = peer.incoming.pop(msg.get("id"), None)
            if inc:
                inc["fh"].close()
                if inc["sha1"] and inc["h"].hexdigest() != inc["sha1"]:
                    log(f"[{p.name}] checksum mismatch for {inc['final'].name}, discarding")
                    inc["part"].unlink(missing_ok=True)
                else:
                    os.replace(inc["part"], inc["final"])
                    self.counters["files_in"] += 1
                    peer.files_in += 1
                    self.counters["bytes_in"] += inc["size"]
                    log(f"[{p.name}] stored {inc['final'].name}")
                    if p.proxy_worthy(inc["final"]):
                        self.want_proxy(p, inc["final"])
                    # everyone else gets it now (they skip it if they have it already)
                    p.wanted.pop(inc["final"].name, None)
                    for x in list(p.peers.values()):
                        if x.pid != peer.pid:
                            stt = inc["final"].stat()
                            x.sent_files.add((str(inc["final"]), stt.st_size, int(stt.st_mtime)))
                            self.queue_file(x, str(inc["final"]))
        elif t == "import_request" and p.importing == peer.pid and p.pending_import():
            asyncio.ensure_future(self.send_import(p, peer))
        elif t == "update_request":
            for f in self.manifest:
                data = (self.client_dir / f["name"]).read_bytes()
                await peer.send({"type": "update_file", "name": f["name"],
                                 "data": base64.b64encode(data).decode("ascii")})
            await peer.send({"type": "update_done"})
            log(f"sent ReaSync {self.client_version} to {peer.name}")
        elif t == "bye":
            raise ConnectionError("left")

    def handle_need(self, p: Project, names, requester: Peer):
        now = time.monotonic()
        ask = []
        for name in names[:50]:
            if not isinstance(name, str) or name in requester.in_flight:
                continue
            if any(inc["final"].name == name for x in p.peers.values() for inc in x.incoming.values()):
                continue
            key = (requester.pid, name)
            if now - p.need_seen.get(key, 0) < 4:
                continue
            p.need_seen[key] = now
            path = p.find_media(name)
            if path:
                log(f"[{p.name}] re-sending {name} to {requester.name}")
                self.queue_file(requester, path)
            else:
                p.wanted.setdefault(name, set()).add(requester.pid)
                ask.append(name)
        if ask:  # someone online may still have it: ask them to upload it
            op = [{"op": "need_media", "names": ask}]
            for x in p.peers.values():
                if x.pid != requester.pid:
                    x.queue.put_nowait((op, None, None))

    # ----- sending (an edit lane and a file lane per person) -----
    async def send_import(self, p, peer):
        path = p.folder / "import.zip"
        size = path.stat().st_size
        t0 = time.monotonic()
        peer.out_xfer = {"name": "uploaded project", "size": size, "done": 0, "t0": t0}
        try:
            with open(path, "rb") as f:
                while True:
                    chunk = await asyncio.get_running_loop().run_in_executor(None, f.read, CHUNK)
                    if not chunk:
                        break
                    await peer.send({"type": "import_chunk", "data": base64.b64encode(chunk).decode("ascii")})
                    peer.out_xfer["done"] += len(chunk)
            await peer.send({"type": "import_end"})
            self.counters["bytes_out"] += size
            log(f"[{p.name}] sent the uploaded project to {peer.name} in {time.monotonic() - t0:.1f}s")
        except (ConnectionError, OSError) as e:
            log(f"[{p.name}] sending the uploaded project to {peer.name} failed: {e}")
            p.importing = None
        finally:
            peer.out_xfer = None

    def store_import(self, p, part: Path, by):
        """Check an uploaded .zip (a consolidated project folder) and keep it for the first opener."""
        BAD = (".exe", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".dll", ".lua", ".py", ".eel", ".scr", ".com", ".msi")
        try:
            with zipfile.ZipFile(part) as z:
                names = z.namelist()
                if len(names) > 20000:
                    raise ValueError("too many files in the zip")
                total = sum(i.file_size for i in z.infolist())
                if total > MAX_IMPORT_UNPACKED:
                    raise ValueError("the project is too big unpacked")
                for n in names:
                    pp = n.replace("\\", "/")
                    if pp.startswith("/") or ":" in pp or ".." in pp.split("/"):
                        raise ValueError(f"unsafe file name in the zip: {n}")
                rpps = sorted((n for n in names if n.lower().endswith(".rpp")), key=lambda n: (n.count("/"), n))
                if not rpps:
                    raise ValueError("there's no .rpp project file in the zip")
                rpp = rpps[0]
                media = [n for n in names if not n.endswith("/") and not n.lower().endswith(BAD)]
        except zipfile.BadZipFile:
            raise ValueError("that isn't a .zip file")
        digest = sha1_file(part)
        os.replace(part, p.folder / "import.zip")
        meta = {"name": f"{p.name}.zip", "size": (p.folder / "import.zip").stat().st_size, "sha1": digest, "rpp": rpp,
                "files": len(media), "by": by, "t": time.time()}
        atomic_write(p.folder / "import.json", json.dumps(meta))
        log(f"[{p.name}] project uploaded ({meta['size'] / 1e6:.1f} MB, {rpp}) - the first person to open it unpacks it")
        return meta

    async def ops_sender(self, peer):
        try:
            while True:
                ops, origin, trev = await peer.queue.get()
                peer.ops_out += len(ops)
                self.queue_media_for(peer, ops)
                msg = {"type": "ops", "ops": ops, "origin": origin}
                if trev:
                    msg["trev"] = trev
                await peer.send(msg)
        except (ConnectionError, OSError):
            if peer.alive:
                peer.writer.close()

    async def file_sender(self, peer):
        try:
            while True:
                path_s = await peer.file_queue.get()
                fp = Path(path_s)
                try:
                    await self.send_file(peer, fp, path_s)
                except FileNotFoundError:
                    pass
                except rb.UnreadableFile as e:   # (a bad disk or permissions: don't cut everyone off over it)
                    log(f"[{peer.project.name}] couldn't read {fp.name}: {e}")
                finally:
                    peer.in_flight.discard(fp.name)
        except (ConnectionError, OSError):
            if peer.alive:
                peer.writer.close()

    # ----- proxies -----
    def want_proxy(self, p, fp: Path) -> bool:
        """Queue making this file's proxy. False when there won't be one (no ffmpeg, or it failed)."""
        if not getattr(self, "ffmpeg", None):
            return False
        key = str(fp)
        if key in self.proxy_failed:
            return False
        if key not in self.proxy_pending:
            self.proxy_pending.add(key)
            self.proxy_q.put_nowait((p, fp))
        return True

    async def proxy_worker(self):
        while True:
            p, fp = await self.proxy_q.get()
            key = str(fp)
            try:
                if p.proxy_ready(fp) or not fp.exists():
                    continue
                px = p.proxy_path(fp.name)
                px.parent.mkdir(parents=True, exist_ok=True)
                tmp = px.with_name(px.name + ".part")
                cmd = [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(fp),
                       "-map", "0:a:0", "-vn", "-c:a", "libopus", "-b:a", PROXY_BITRATE, "-f", "ogg", str(tmp)]
                kw = {"preexec_fn": lambda: os.nice(15)} if os.name == "posix" else {}
                t0 = time.monotonic()
                proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL,
                                                            stdout=asyncio.subprocess.DEVNULL,
                                                            stderr=asyncio.subprocess.PIPE, **kw)
                try:
                    _, err = await asyncio.wait_for(proc.communicate(), 3600)
                except asyncio.TimeoutError:
                    proc.kill()
                    err = b"took over an hour"
                if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
                    os.replace(tmp, px)
                    p._media_size = None
                    log(f"[{p.name}] made a proxy of {fp.name}: {fp.stat().st_size / 1e6:.0f} MB -> "
                        f"{px.stat().st_size / 1e6:.1f} MB in {time.monotonic() - t0:.1f}s")
                else:
                    tmp.unlink(missing_ok=True)
                    self.proxy_failed.add(key)
                    log(f"[{p.name}] couldn't make a proxy of {fp.name} (the original is sent instead): "
                        f"{(err or b'').decode('utf-8', 'replace').strip()[:300]}")
            except (OSError, ValueError) as e:
                self.proxy_failed.add(key)
                log(f"[{p.name}] couldn't make a proxy of {fp.name}: {e}")
            finally:
                self.proxy_pending.discard(key)

    def proxy_scan(self):
        """Every big file without an up-to-date proxy (at start, and every few minutes). Runs on a worker
        thread; the caller queues them."""
        out = []
        for p in list(self.projects.values()):
            try:
                for f in p.media.rglob("*"):
                    if f.is_file() and p.proxy_worthy(f) and not p.proxy_ready(f):
                        out.append((p, f))
            except OSError:
                pass
        return out

    def queue_file(self, peer, path_s):
        name = Path(path_s).name
        if name in peer.in_flight:
            return
        peer.in_flight.add(name)
        peer.file_queue.put_nowait(path_s)

    def queue_media_for(self, peer, ops):
        p = peer.project
        for rec in item_recs(ops):
            path_s = rec.get("path")
            if rec.get("kind") != "audio" or not path_s or not p.in_media(path_s):
                continue
            if p.file_origin.get(norm(path_s)) == peer.pid:
                continue
            try:
                stt = os.stat(path_s)
            except OSError:
                continue
            key = (path_s, stt.st_size, int(stt.st_mtime))
            if key in peer.sent_files:
                continue
            peer.sent_files.add(key)
            self.queue_file(peer, path_s)

    def send_dropped(self, peer, path_s) -> bool:
        if not peer.project.file_dropped(path_s):
            return False
        peer.sent_files = {k for k in peer.sent_files if k[0] != path_s}   # (an undo sends it again)
        return True

    async def send_file(self, peer, fp: Path, path_s: str):
        loop = asyncio.get_running_loop()
        if self.send_dropped(peer, path_s):
            log(f"[{peer.project.name}] not sending {fp.name} to {peer.name}: its track/items were deleted")
            return
        proxy_of = None
        if getattr(peer, "proxies", False) and not getattr(peer, "full_res", False) and peer.project.proxy_worthy(fp):
            px = peer.project.proxy_ready(fp)
            if px:
                proxy_of, fp = fp.name, px
            elif self.want_proxy(peer.project, fp):   # being made: send it when it's ready (seconds)
                loop.call_later(3, lambda: self.queue_file(peer, path_s) if peer.alive else None)
                return
        with rb.reading():
            size = fp.stat().st_size
            digest = await loop.run_in_executor(None, sha1_file, fp)
        fid = secrets.token_hex(8)
        fut = loop.create_future()
        peer.offer_waiters[fid] = fut
        peer.out_xfer = {"name": fp.name, "size": size, "done": 0, "t0": time.monotonic(), "waiting": True}
        try:
            offer = {"type": "file_offer", "id": fid, "path": path_s, "name": fp.name, "size": size, "sha1": digest}
            if proxy_of:
                offer["proxy_of"] = proxy_of
            await peer.send(offer)
            want = await asyncio.wait_for(fut, 60.0)
        except asyncio.TimeoutError:
            want = False
            if peer.alive:
                peer.sent_files.discard((path_s, size, int(fp.stat().st_mtime)))
                loop.call_later(5, lambda: self.queue_file(peer, path_s) if peer.alive else None)
        finally:
            peer.offer_waiters.pop(fid, None)
            peer.out_xfer = None
        if not want:
            return
        t0 = time.monotonic()
        peer.out_xfer = {"name": fp.name, "size": size, "done": 0, "t0": t0}
        try:
            next_check = 0.0
            with open(fp, "rb") as f:
                while True:
                    if time.monotonic() >= next_check:
                        next_check = time.monotonic() + 0.3
                        if self.send_dropped(peer, path_s):
                            await peer.send({"type": "file_cancel", "id": fid})
                            log(f"[{peer.project.name}] stopped sending {fp.name} to {peer.name}: "
                                "its track/items were deleted")
                            return
                        if fid in getattr(peer, "stops", ()):
                            peer.stops.discard(fid)
                            log(f"[{peer.project.name}] {peer.name} paused downloads - stopped sending {fp.name}")
                            return
                    chunk = f.read(CHUNK)
                    if not chunk:
                        break
                    await peer.send({"type": "file_chunk", "id": fid,
                                     "data": base64.b64encode(chunk).decode("ascii")})
                    peer.out_xfer["done"] += len(chunk)
                    if TEST_CHUNK_DELAY:
                        await asyncio.sleep(TEST_CHUNK_DELAY)
            await peer.send({"type": "file_end", "id": fid})
            self.counters["files_out"] += 1
            peer.files_out += 1
            self.counters["bytes_out"] += size
        finally:
            peer.out_xfer = None
        log(f"[{peer.project.name}] sent {fp.name} to {peer.name} in {time.monotonic() - t0:.1f}s")

    # ----- housekeeping -----
    async def housekeeping(self):
        last_snap = time.time()
        while True:
            await asyncio.sleep(1.0)
            now_m = time.monotonic()
            for p in self.projects.values():
                for peer in list(p.peers.values()):
                    if hasattr(peer, "rates"):
                        peer.rates.append((now_m, peer.rx_bytes, peer.tx_bytes))
            for p in self.projects.values():
                try:
                    p.save()
                except OSError as e:
                    log(f"[{p.name}] couldn't save: {e}")
            if self.ffmpeg and time.time() - getattr(self, "last_proxy_scan", time.time()) >= 300:
                self.last_proxy_scan = time.time()
                for p, f in await asyncio.get_running_loop().run_in_executor(None, self.proxy_scan):
                    self.want_proxy(p, f)
            if not hasattr(self, "last_proxy_scan"):
                self.last_proxy_scan = time.time()
            if time.time() - last_snap >= SNAPSHOT_EVERY:
                last_snap = time.time()
                for p in self.projects.values():
                    try:
                        p.snapshot()
                    except OSError as e:
                        log(f"[{p.name}] couldn't snapshot: {e}")
            st = {"t": time.time(), "version": VERSION, "public": self.public, "upnp": self.upnp_state,
                  "projects": [{"id": p.id, "name": p.name, "people": [x.name for x in p.peers.values()],
                                "transfers": [{"to": x.name, **(x.out_xfer or {})} for x in p.peers.values() if x.out_xfer]}
                               for p in self.projects.values()]}
            try:
                atomic_write(self.data / "status.json", json.dumps(st))
            except OSError:
                pass

    def setup_upnp(self):
        port = self.args.port
        try:
            u = UPnP(None)
            u.connect()
            ext = u.map_port(port)
            self.upnp = u
            ip = ""
            try:
                ip = u.external_ip()
            except (UPnPError, OSError):
                pass
            problem = public_ip_problem(ip)
            if problem:
                self.upnp_state = "blocked"
                log(f"UPnP: opened port {ext}, but {problem} - use Tailscale/ZeroTier or forward the port on the outer router")
                return
            self.upnp_state = "ok"
            self.public = f"{ip}:{ext}"
            log(f"UPnP: router forwarded port {ext} -> {u.local_ip}:{port}")
        except (UPnPError, OSError, ValueError) as e:
            self.upnp_state = "failed"
            log(f"UPnP not used: {e}  (fine if you forwarded TCP {port} by hand)")

    async def main(self):
        def on_loop_error(loop, ctx):
            exc = ctx.get("exception")
            log(f"ERROR (background task): {ctx.get('message')}: {exc!r}")
            if exc:
                log("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip())
        asyncio.get_running_loop().set_exception_handler(on_loop_error)
        mod = load_discord(self.data)      # (before anyone connects: their welcome says which Discord app)
        if mod:
            self.discord = mod.DiscordBot(self, log)
            await self.discord.restart()
        self.tls, self.cert_hash = self.load_tls()
        await self.listen(self.args.bind, self.args.port)
        log(f"ReaSync server {VERSION} | data: {self.data} | listening on {self.args.bind}:{self.args.port}"
            + (" (encrypted, and plain for clients before 1.4.0)" if self.tls else " (NOT encrypted)")
            + (f" | running the uploaded copy in {HERE}" if HERE != INSTALL_DIR else ""))
        log(f"client files offered as updates: ReaSync {self.client_version} ({self.build}) from {self.client_dir}")
        if not self.args.no_upnp:
            await asyncio.get_running_loop().run_in_executor(None, self.setup_upnp)
        log(f"projects: {len(self.projects)} | the server code points at {self.advertised_ip()}:{self.ext_port()}"
            "  (print it with: reasync code)")
        self.proxy_q, self.proxy_pending, self.proxy_failed = asyncio.Queue(), set(), set()
        self.ffmpeg = None if getattr(self.args, "no_proxies", False) else shutil.which("ffmpeg")
        if self.ffmpeg:
            asyncio.ensure_future(self.proxy_worker())
            for p, f in await asyncio.get_running_loop().run_in_executor(None, self.proxy_scan):
                self.want_proxy(p, f)
            log(f"proxies: files over {PROXY_MIN // 1_000_000} MB get an Opus {PROXY_BITRATE} copy (ffmpeg: {self.ffmpeg})"
                + (f" - {self.proxy_q.qsize()} to make" if self.proxy_q.qsize() else ""))
        elif getattr(self.args, "no_proxies", False):
            log("proxies: off (--no-proxies): everyone gets the original files")
        else:
            log("proxies: off - install ffmpeg (sudo apt install ffmpeg) and restart to send small copies of big files")
        asyncio.ensure_future(self.housekeeping())

        async def booted_ok():
            await asyncio.sleep(10)
            (self.data / "server" / ".booting").unlink(missing_ok=True)
        asyncio.ensure_future(booted_ok())
        if self.args.web_port:
            try:
                from reasync_web import WebUI
                await WebUI(self, self.args.web_port, self.args.web_bind).start()
            except OSError as e:
                log(f"web dashboard not started (port {self.args.web_port}): {e}")
        try:
            await asyncio.Event().wait()   # (serve until stopped)
        finally:
            for p in self.projects.values():
                p.save(force=True)
            if self.upnp:
                self.upnp.unmap()


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="ReaSync server")
    ap.add_argument("--data", default=os.environ.get("REASYNC_DATA", "~/reasync-data"), help="data folder")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--advertise", default="", help="IP put in project codes (public IP, DDNS-resolved IP or Tailscale 100.x)")
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="serve")
    r.add_argument("--bind", default="0.0.0.0")
    r.add_argument("--no-tls", action="store_true", help="don't encrypt (no certificate, plain connections only)")
    r.add_argument("--no-proxies", action="store_true", help="never make or send proxies (everyone gets the originals)")
    r.add_argument("--name", default="")
    r.add_argument("--no-upnp", action="store_true")
    r.add_argument("--web-port", type=int, default=8080, help="dashboard port (0 = off)")
    r.add_argument("--web-bind", default="0.0.0.0", help="dashboard address (127.0.0.1 = this machine only)")
    n = sub.add_parser("new", help="create a project and print its code")
    n.add_argument("name")
    sub.add_parser("list", help="list projects and codes")
    sub.add_parser("code", help="print the server code (give it to the people using this server)")
    sub.add_parser("web-password", help="print the dashboard password")
    a = ap.parse_args(argv)
    if a.cmd is None:
        a.cmd = "run"
    for k, v in (("bind", "0.0.0.0"), ("name", ""), ("no_upnp", False), ("web_port", 0), ("web_bind", "0.0.0.0")):
        if not hasattr(a, k):
            setattr(a, k, v)
    return a


def run_newest(args):
    """If a newer server was uploaded (into <data>/server), run that instead. If it failed to start
    last time (its boot marker is still there), set it aside, go back to the one before it, if that
    one is still newer than this install, and otherwise keep running this one."""
    data = Path(args.data).expanduser()
    alt = data / "server"
    if HERE == alt.resolve():
        return
    for _ in range(2):
        if not all((alt / n).is_file() for n in SERVER_FILES):
            return
        theirs = file_version(alt / "reasync_bridge.py") or "0"
        if version_tuple(theirs) <= version_tuple(VERSION):
            return   # (this install is as new: e.g. updated with the installer since)
        marker = alt / ".booting"
        if not marker.exists():
            break
        bad = data / f"server.failed-{theirs}"
        shutil.rmtree(bad, ignore_errors=True)
        try:
            alt.rename(bad)
        except OSError:
            return
        log(f"the uploaded server {theirs} didn't start - set it aside ({bad})")
        prev = data / "server.old"
        if prev.is_dir():
            try:
                prev.rename(alt)   # the one that ran before it
            except OSError:
                return
            (alt / ".booting").unlink(missing_ok=True)
    else:
        return
    try:
        marker.write_text(str(time.time()))
    except OSError:
        return
    log(f"starting the uploaded server {theirs} (from {alt})")
    env = dict(os.environ, REASYNC_INSTALL_DIR=str(INSTALL_DIR))
    sys.stdout.flush()
    os.execve(sys.executable, [sys.executable, str(alt / "reasync_server.py")] + sys.argv[1:], env)


def main(argv=None):
    args = parse_args(argv)
    if args.cmd == "run" and argv is None:
        run_newest(args)
    if args.cmd == "run":
        def excepthook(t, v, tb):
            log("CRASH:\n" + "".join(traceback.format_exception(t, v, tb)).rstrip())
        sys.excepthook = excepthook
        srv = Server(args)
        try:
            asyncio.run(srv.main())
        except KeyboardInterrupt:
            log("server stopped (Ctrl+C)")
        return
    args.no_upnp = True
    rb.LOG_QUIET = True
    srv = Server(args)
    if args.cmd == "new":
        if not args.name.strip():
            sys.exit("give the project a title, e.g.  reasync new \"Summer EP - vocals\"")
        if srv.title_problem(args.name):
            sys.exit(srv.title_problem(args.name))
        p = srv.new_project(args.name, "command line")
        print(f"{p.name}: {srv.code_for(p)}")
    elif args.cmd == "list":
        for p in srv.projects.values():
            print(f"#{p.id:<4} {p.name:<30} {srv.code_for(p)}")
    elif args.cmd == "code":
        print(srv.server_code())
    elif args.cmd == "web-password":
        from reasync_web import WebUI
        print(WebUI(srv, 0).password)


if __name__ == "__main__":
    main()
