# ReaSync

Live multi-user sync of REAPER projects between friends over the internet. Everyone keeps working in their own REAPER. Edits, audio files, mixes, chat and presence go through a small server you run at home.

```
  Your PC (REAPER + launcher) ─┐
  A friend's PC                ├──>  ReaSync server (Ubuntu, port 9340)  ── web dashboard :8080 (LAN only)
  Another friend's PC          ┘     projects, audio, history, chat, Discord bot
```

- **Sync:** tracks, items, FX and the mix stay in step live, with per-track versions and a history of every change.
- **Your own undo:** Ctrl+Z undoes only your changes, not your friends'.
- **Rehearsal mode** per track, and a **mixing mode** with a mix of its own.
- **Audio files** move automatically, but only from inside the session folder.
- **Chat and presence:** see who's in, who's recording, and the progress of file transfers.
- **Launcher (Windows):** a project list with online counts, join/new/import, settings and in-window updates.
- **Dashboard:** server stats, live connections with latency graphs, project management and one-drop updates.
- **Discord:** a forum post per project, request-to-join with approve/deny, and Rich Presence.
- **Updates:** drop a release zip on the dashboard. The server updates itself and offers that version to everyone; each PC downloads it from this repository's GitHub release, never from the server.

The full user manual is [`ReaSync/README.md`](ReaSync/README.md).

## Install

Download the latest zips from [Releases](../../releases):

| File | What it's for |
|---|---|
| `ReaSync-X.Y.Z.zip` | Everything. Use it to install a server, or drag it onto the dashboard's **Update ReaSync** box to update. |
| `ReaSync-X.Y.Z-client.zip` | Just what a Windows PC needs. Unzip it and run `ReaSync Setup.bat` with REAPER closed. |

**Server (Ubuntu):** unzip the full zip, then:

```sh
sudo sh ReaSync/server/install_server.sh                          # port 9340
sudo sh ReaSync/server/install_server.sh --advertise my.ddns.net  # with a DDNS name
```

It prints the server code to share with friends and the dashboard password. Forward TCP 9340 on your router. Don't forward 8080.

**Each PC (Windows):** run `ReaSync Setup.bat` from the client zip, open the ReaSync launcher, paste the server code, then join a project with its project code.

Requirements: REAPER, and Python 3 (the setup offers to install it). Everything uses only the Python standard library, with no pip installs.

## Repository layout

| Path | What's in it |
|---|---|
| `ReaSync/` | Exactly what ships: the REAPER script (`ReaSync.lua`), panels, bridge, launcher, server, dashboard, Discord bot and the server installer. |
| `launcher/` | The launcher window, `ReaSync.exe` (Rust, egui): Projects, Log and Settings tabs. Its logic runs in `reasync_launcher.py --serve`. |
| `test/` | Tests that run on Linux with no REAPER. `e2e.py` loads the Lua script into real Lua 5.4 states against a mock REAPER, with real bridge and server processes. |
| `tools/` | `bump.py`, `embed.py`, `embed_launcher.py`, `package.py`, and `make_logo.py` (draws the logo). |

## Development

```sh
sh test/run_all.sh          # all suites, about 15 minutes; needs lua5.4
python3 tools/embed.py      # after editing a panel script
python3 tools/embed_launcher.py   # after editing ReaSync/windows/*.ps1
cd launcher && cargo build --release   # the launcher window (Windows)
```

Release:

1. `python3 tools/bump.py X.Y.Z`
2. Run the embed tools.
3. `sh test/run_all.sh`
4. `python3 tools/package.py` (on Windows: it builds `ReaSync.exe` into the zips) writes `dist/ReaSync-X.Y.Z.zip` and `dist/ReaSync-X.Y.Z-client.zip`.
5. Tag `vX.Y.Z` and attach both zips to a GitHub release. PCs download updates from here, so the release must exist (and the repository must be public) before the next step.
6. Drag the full zip onto the dashboard's Update box.
