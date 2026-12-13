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
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(os.path.abspath(__file__)).parent
sys.path.insert(0, str(HERE))
import reasync_bridge as rb  # noqa: E402

PF_DIR = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "ReaSync"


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


# ----------------------------------------------------------------------------- server talk
def server_addr(cfg):
    """Where the server is: the address override if set, else the one in the server code."""
    if cfg.get("server"):
        return rb.server_address(cfg["server"])
    sc = rb.parse_server_code(cfg.get("server_code", ""))
    if not sc:
        raise ConnectionError("no server set - paste your server code in the settings at the bottom of the launcher")
    return sc[0], sc[1]


def _connect(cfg):
    host, port = server_addr(cfg)
    s = socket.create_connection((host, port), timeout=8)
    f = s.makefile("rwb")
    ch = json.loads(f.readline() or b"{}")
    if ch.get("type") != "challenge":
        s.close()
        raise ConnectionError(ch.get("error", "not a ReaSync server"))
    if ch.get("proto") != rb.PROTO:
        s.close()
        raise ConnectionError("the server runs a different ReaSync version")
    return s, f, ch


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
    return any(not (folder / n).is_file() for n in rb.UPDATE_FILES)


def check_update(cfg):
    """The server's ReaSync, if it's newer than this one (or this install is missing files)."""
    info, _ = _update_request(cfg, "update_info")
    theirs, mine = rb.version_tuple(info.get("version")), rb.version_tuple(rb.VERSION)
    if theirs > mine or (theirs == mine and files_missing()):
        return info
    return None


def download_update(cfg):
    """Fetch and check every file: only ReaSync's own files, each matching the list the server proved."""
    info, files = _update_request(cfg, "update_get")
    if rb.version_tuple(info.get("version")) < rb.version_tuple(rb.VERSION):
        raise ConnectionError("the server has an older ReaSync - not going back")
    want = {m["name"]: m for m in info.get("files", [])}
    if set(files) != set(want):
        raise ConnectionError("some files didn't arrive")
    # anything this version doesn't know is left out (never a reason to refuse the whole update):
    # the new version knows it, notices it's missing, and fetches it straight after
    files = {n: d for n, d in files.items() if n in rb.UPDATE_FILES and "/" not in n and "\\" not in n}
    for name, data in files.items():
        if hashlib.sha256(data).hexdigest() != want[name]["sha256"]:
            raise ConnectionError(f"{name} didn't arrive intact")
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
        tmp = folder / (name + ".new")
        tmp.write_bytes(data)
        os.replace(tmp, folder / name)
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


def presence(cfg, codes):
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
                asks.append({"id": prj[0], "mac": hmac.new(prj[1].encode(), ch["nonce"].encode(), hashlib.sha256).hexdigest()})
        f.write((json.dumps({"type": "admin", "action": "presence", "projects": asks,
                             "key_mac": hmac.new(sc[2].encode(), ch["nonce"].encode(), hashlib.sha256).hexdigest()})
                 + "\n").encode())
        f.flush()
        rep = json.loads(f.readline() or b"{}")
        if rep.get("type") != "presence":
            raise ConnectionError(rep.get("error", "this server doesn't report who's online yet"))
        return int(rep.get("online") or 0), {by_id[k]: v for k, v in (rep.get("projects") or {}).items() if k in by_id}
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


def create_project(cfg, name, by):
    rep = _admin(cfg, {"action": "new_project", "project_name": name, "by": by})
    if rep.get("type") != "project_created":
        raise ConnectionError("the server didn't create the project")
    return rep["name"], rep["code"]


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
            Copy-Item -LiteralPath $src -Destination (Join-Path $dest $f) -Force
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
    $sm = Join-Path $env:ProgramData 'Microsoft\Windows\Start Menu\Programs\ReaSync'
    New-Item -ItemType Directory -Force -Path $sm | Out-Null
    New-Shortcut (Join-Path $sm 'ReaSync.lnk') $c.pythonw $launcher 'Live-sync REAPER projects with your friends'
    $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    New-Shortcut (Join-Path $sm 'Uninstall ReaSync.lnk') $ps ('-NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $dest 'uninstall.ps1') + '"') 'Remove ReaSync'
    $readme = $ws.CreateShortcut((Join-Path $sm 'ReaSync help.lnk'))
    $readme.TargetPath = Join-Path $dest 'README.md'
    $readme.Save()
    New-Shortcut (Join-Path $env:Public 'Desktop\ReaSync.lnk') $c.pythonw $launcher 'Live-sync REAPER projects with your friends'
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
    return p if os.name == "nt" and p.exists() else None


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


def open_project(cfg, proj, reaper_path=""):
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
    if os.name == "nt":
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
            pname, code = create_project(cfg, name[:80], cfg["username"])
        except (OSError, ConnectionError, ValueError) as e:
            messagebox.showerror("ReaSync", f"Couldn't create the project:\n{e}")
            return
        proj = {"name": pname, "code": code, "last": 0}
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
                gone = [n for n in rb.UPDATE_FILES if not (HERE / n).is_file()]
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
    a = ap.parse_args()
    if a.newer_than:
        mine = file_version(HERE / "reasync_bridge.py")
        theirs = file_version(Path(a.newer_than) / "reasync_bridge.py")
        sys.exit(0 if mine >= theirs else 1)
    # an older copy started (old shortcut, old download): open the installed ReaSync instead
    if os.name == "nt" and not running_installed() and installed_launcher() and not a.install:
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
    run_gui(cfg, a.reaper, want_install=a.install, install_res=Path(a.res) if a.res else None)


if __name__ == "__main__":
    main()
