<p align="center">
  <img src="docs/logo.png" alt="ReaSync logo" width="112">
</p>

<h1 align="center">ReaSync</h1>

<p align="center">
  <b>Make music together in REAPER, live, over the internet.</b><br>
  Everyone keeps working in their own REAPER. Edits, audio, the mix, chat and who's online stay in step through a small server you run at home.
</p>

<p align="center">
  <a href="../../releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/Jcdowen/reasync?style=flat-square&color=c9352e&label=release"></a>
  <img alt="REAPER" src="https://img.shields.io/badge/REAPER-Lua%205.4-2b2b2f?style=flat-square">
  <img alt="Python standard library only" src="https://img.shields.io/badge/Python-stdlib%20only-3776ab?style=flat-square">
  <img alt="Clients: Windows" src="https://img.shields.io/badge/clients-Windows-0078d4?style=flat-square">
  <img alt="Server: Ubuntu or Docker" src="https://img.shields.io/badge/server-Ubuntu%20%7C%20Docker-e95420?style=flat-square">
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="ReaSync/README.md">User manual</a> ·
  <a href="../../releases">Downloads</a> ·
  <a href="SECURITY.md">Security</a>
</p>

<p align="center">
  <img src="docs/launcher.png" alt="The ReaSync launcher: projects on a home server, with who's in each one" width="820">
</p>

## What it does

<table>
<tr>
<td width="50%" valign="top">

**🎚️ Live project sync**<br>
Tracks, items, FX, markers and the mix stay in step as you work, with a version per track and a history of every change.

</td>
<td width="50%" valign="top">

**↩️ Your own undo**<br>
In a session, Ctrl+Z undoes *your* last change, never a friend's. Restore points take the whole project back if you need to.

</td>
</tr>
<tr>
<td valign="top">

**🎙️ Audio moves by itself**<br>
Record a take and everyone gets the file. Big files get a light Opus proxy, and you can switch to full resolution whenever you like.

</td>
<td valign="top">

**🎧 Group listen and rehearsal**<br>
Play together with group listen mode, rehearse a track without changing it for anyone else, or mix with a mix of your own.

</td>
</tr>
<tr>
<td valign="top">

**💬 Chat and presence**<br>
See who's in, who's recording and how file transfers are going, and talk without leaving the launcher.

</td>
<td valign="top">

**🔒 Private by design**<br>
Your own server, TLS encryption, codes to get in, and only files from the session folder ever move. Updates come signed, from this repository.

</td>
</tr>
</table>

## How it works

<p align="center">
  <img src="docs/how-it-works.svg" alt="Each PC runs REAPER with ReaSync and talks to one ReaSync server at home, which also runs the web dashboard and the Discord bot" width="900">
</p>

Each PC runs the ReaSync script in REAPER, plus a small bridge that the launcher starts. The bridge talks to your server over one encrypted TCP port. The server keeps the true copy of every project, so whoever opens a project next gets it as it is now, audio included, even if nobody else is online.

## Discord

Connect a bot and every project gets its own post in a forum channel: who's in it right now, its tracks and items, a picture of the arrangement, and an **Open project** button. The server draws the picture itself and redraws it when the project changes.

<p align="center">
  <img src="docs/arrangement.png" alt="The arrangement picture on a project's Discord post: tracks with their colours and every item with its waveform" width="900">
</p>

Click **Open project** and your browser offers to open ReaSync, which joins the project and opens it in REAPER. Anyone who can see the channel can join the projects listed there, so keep it to your friends (or hide a project from Discord). Rich Presence shows what you're working on.

## The dashboard

The server has a password-protected web dashboard for your home network. It shows live connections with latency graphs, projects with who's in them, and server stats. You can create, rename, download and delete projects, and upgrade ReaSync with one click.

<p align="center">
  <img src="docs/dashboard.png" alt="The web dashboard: server stats, live connections with latency, and the project list" width="900">
</p>

## Quick start

Download the newest zips from [**Releases**](../../releases/latest):

| File | What it's for |
|---|---|
| `ReaSync-X.Y.Z.zip` | Everything. Use it to set up the server. |
| `ReaSync-X.Y.Z-client.zip` | What each Windows PC needs. |

### 1. The server (once)

On any Linux box with Docker, unzip the full zip and:

```sh
cd ReaSync/server
docker compose up -d --build
docker exec reasync reasync code           # the server code to give your friends
docker exec reasync reasync web-password   # the dashboard password
```

Or, on Ubuntu without Docker:

```sh
sudo sh ReaSync/server/install_server.sh                          # port 9340
sudo sh ReaSync/server/install_server.sh --advertise my.ddns.net  # with a DDNS name
```

Forward TCP **9340** on your router (UPnP does it for you if your router allows it). Don't forward the dashboard's port, 8080.

### 2. Each PC

1. Unzip the client zip and run **`ReaSync Setup.bat`** with REAPER closed. It offers to install Python if needed.
2. Open the **ReaSync** launcher and paste the server code.
3. Click **New project**, or **Join with a code** with a project code from a friend. ReaSync opens REAPER with the project and you're live.

### 3. Updates

When a new version is out, click **Upgrade** on the dashboard. The server updates itself and offers the new version to everyone. Each person clicks **Update** in their launcher, and the files come straight from this repository's GitHub release.

The full manual, covering every window, setting and option, is [`ReaSync/README.md`](ReaSync/README.md).

## Requirements

- **Each PC:** Windows, [REAPER](https://www.reaper.fm/) and Python 3 (the setup offers to install it).
- **Server:** Linux with Docker, or Ubuntu. ffmpeg (included in the Docker image) makes the proxies.
- **Nothing else:** everything uses only the Python standard library. There's nothing to `pip install`.

## Security

ReaSync is made for friends who share a server. Connections are encrypted with TLS and tied to the server's certificate. Wrong codes are refused and rate-limited. Only files inside the session folder are ever sent or received, and updates must be a higher version, signed by your server and downloaded from this repository. See [SECURITY.md](SECURITY.md) for the full model and how to report a problem privately.

<details>
<summary><b>Repository layout</b></summary>

| Path | What's in it |
|---|---|
| `ReaSync/` | Exactly what ships: the REAPER script (`ReaSync.lua`), panels, bridge, launcher logic, server, dashboard, Discord bot, the server installer and the Docker files. |
| `launcher/` | The launcher window, `ReaSync.exe` (Rust, egui). Its logic runs in `reasync_launcher.py --serve`. |
| `test/` | Tests that run on Linux with no REAPER. `e2e.py` loads the Lua script into real Lua 5.4 states against a mock REAPER, with real bridge and server processes. |
| `tools/` | `bump.py`, `embed.py`, `embed_launcher.py`, `package.py`, `make_logo.py` (draws the logo) and `make_font.py` (the Discord picture's font). |
| `docs/` | The pictures in this README. |

</details>

<details>
<summary><b>Development</b></summary>

```sh
sh test/run_all.sh                 # all suites, about 15 minutes; needs lua5.4
python3 tools/embed.py             # after editing a panel script
python3 tools/embed_launcher.py    # after editing ReaSync/windows/*.ps1
cd launcher && cargo build --release   # the launcher window (Windows)
```

Release:

1. `python3 tools/bump.py X.Y.Z`
2. Run the embed tools.
3. `sh test/run_all.sh`
4. `python3 tools/package.py` (on Windows: it builds `ReaSync.exe` into the zips) writes `dist/ReaSync-X.Y.Z.zip` and `dist/ReaSync-X.Y.Z-client.zip`.
5. Tag `vX.Y.Z` and attach both zips to a GitHub release. PCs and the server download updates from here, so the release must exist before the next step.
6. Click **Upgrade to X.Y.Z** on the dashboard.

</details>
