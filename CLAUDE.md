# ReaSync

Live multi-user sync of REAPER projects between friends over the internet. Everyone keeps working in
their own REAPER. Edits, audio files, mixes, chat and presence flow through a server the user runs on
an Ubuntu box at home. Current version: see `VERSION` in `ReaSync/reasync_bridge.py`. The user-facing
manual is `ReaSync/README.md`; keep it up to date with every change.

## Layout
- `ReaSync/`: exactly what ships (it's the folder inside the release zips).
  - `ReaSync.lua`: the REAPER script, Lua 5.4, ~4,000 lines. It's the sync engine (snapshots and
    diffs of tracks, items, FX and mix; per-person undo; rehearsal; one project at a time) plus the main
    window (the docked control strip and the per-track comparison pop-up).
  - `reasync_panel.lua`, `ReaSync - Chat & progress.lua`, `ReaSync - Rehearsal.lua`: separate docked
    windows. REAPER allows one gfx window per script, so each is its own script. They talk to the engine
    through files: the engine writes `ui_state.json`, panels drop commands in `ui_cmd/*.json`. They're
    also *embedded* in ReaSync.lua (`K.EMBED`, made by `tools/embed.py`) because old updaters can't
    deliver new files.
  - `reasync_bridge.py`: one per PC, started by the launcher. It moves the Lua script's outbox/inbox
    (JSON files) over TCP to the server, transfers files (only from the session folder), installs
    updates and runs Discord Rich Presence. Protocol: newline-delimited JSON with an HMAC
    challenge/response. Also has the code helpers (`make/parse_server_code`, `make/parse_project_code`)
    and `UPDATE_FILES`, the whitelist of what updates may write.
  - `reasync_launcher.py`: the launcher's logic: server talk, join/new/import, in-window updates, and
    the Program Files installer (the `SETUP_PS1` and `UNINSTALL_PS1` strings are generated from
    `windows/*.ps1` by `tools/embed_launcher.py`). `--serve` is the hidden JSON-lines helper that
    `ReaSync.exe` drives. If `ReaSync.exe` sits next to it, it hands over to it (`start_exe`); otherwise
    (or with `--tk`) it shows the classic tkinter window.
  - `ReaSync.exe`: the launcher window (Rust, egui), built from `launcher/` and not kept in git.
    Projects (grouped by server), Chat & progress (reads `ui_state.json` and drops commands in `ui_cmd/`
    like the REAPER panels; ReaSync.lua no longer opens its own chat window, but the panel script still
    ships and e2e drives the chat through it), Log (tails `logs/*.log`) and Settings tabs. Several servers:
    launcher.json has `servers` [{code, name, address}] and each project's `server`; `server_code`/`server`
    mirror the first one so older launchers still work (`server_list`, `for_server`). It reads the bridge's `status.json` for the
    LIVE bar and does everything else through the helper. It's in `UPDATE_FILES` but only counts on
    Windows (`platform_files`); a running exe is renamed to `.old` before being replaced (`replace_file`).
  - `reasync_server.py`: asyncio server. It holds the authoritative project state (per-track `trev`,
    `shared_mix`, history, snapshots, media, chat) and handles the admin channel (new project with an owner token whose proof lets its maker delete it, presence,
    update_info/update_get, discord_link). It installs updates from the dashboard's Upgrade button (`/api/upgrade`: `latest_release`, then
    `upgrade_from_github` downloads the full release zip; `/api/update` still takes a posted zip),
    restarts into newer uploaded server code (`run_newest`, with a boot guard that falls back), and keeps
    per-connection stats.
  - `reasync_web.py`: the dashboard (port 8080, LAN only, password). Stats, connections, projects
    (rename, delete any project, hide from Discord; 'backup first' is a POST ticket then a download that
    deletes only once it's all sent), project upload, the Update ReaSync section (Upgrade button), and the Discord
    setup.
  - `reasync_discord.py`: a stdlib-only Discord bot (hand-written gateway websocket plus REST) running
    inside the server. It keeps a forum post per project with an **Open project** link button,
    handles `/link`, `/projects`, `/unlink`, and sets the app icon. Each post has a PNG of the
    arrangement (`render_preview`: drawn by hand, a 5x7 font packed by `tools/make_font.py`, waveforms
    cached in `projects/<n>/peaks/`), attached by a multipart PATCH when `preview_key` changes. Also holds `RichPresence`
    (local IPC pipe) used by the bridge.
  - `server/install_server.sh`: installs to /opt/reasync with data in /var/lib/reasync, plus a systemd
    unit (sandboxed: it can only write /var/lib/reasync), the `reasync` CLI and ufw rules.
  - `server/Dockerfile`, `server/docker-compose.yml`, `server/reasync-docker.sh`: the server as a
    container (python slim + openssl + ffmpeg, uid 10001, data in the `/data` volume, host networking so
    UPnP and ufw still work). The script is both the entry point and the in-container `reasync` CLI;
    `test/test_docker.py` checks it, and builds the image where Docker is installed.
  - `reasync_migrate.py`, `ReaSync - move 0.3 users.bat`: one-off migration from the old 0.3 host.
- `launcher/`: the Rust source of `ReaSync.exe` (`cargo build --release`; `cargo test` for its unit tests).
- `test/`: everything runs here on Linux with no REAPER. `e2e.py` loads ReaSync.lua into real Lua 5.4
  states (via ctypes) against `mock_reaper.lua`, with real bridge and server processes.
- `tools/`: `bump.py`, `embed.py`, `embed_launcher.py`, `package.py`, `make_font.py` (the Discord picture's font), `make_logo.py` (draws the logo and
  writes every copy of it: PNG, .ico, dashboard, Discord; run `embed.py` after it).

## Rules that must not break
- **Encryption (1.4.0+):** the server makes `data/tls/` with openssl and speaks TLS and plain text on one port
  (`listen`/`sniff` peek for a TLS hello; old clients wait for the plain challenge). Every proof on a TLS connection uses
  `rb.bind_nonce(nonce, sha256(cert))`, so a relay with its own certificate fails. Clients remember servers that
  encrypt (`tls_servers.json`) and never go plain with them again. `--no-tls` turns it off.
- **TONE3000 (1.4.9+):** `FXS.T3K` in ReaSync.lua syncs its whole state (`vst_chunk`), not just knobs: knobs by name in
  `pm`, the small part of the state in `s`, a content id in `c`, and models (`BIG`+ bytes) as files `t3k-<hash>.bin` in
  `<session>/ReaSync Plugins/`, which the bridge sends (`plugin_files`) and always puts in the current project's folder, copying from another
  project that has it (`plugin_file_here`; before 1.4.10 a reused tone never arrived). **Never change `KEY`**: it's a name REAPER can't find,
  so older clients keep the entry untouched instead of adding or removing the plugin.
- **Plugins used in song (1.4.9+):** ReaSync.lua puts its plugin names in a presence op (`plug`), the server keeps them per
  person in `project.json` (`note_plugins`), and the launcher's helper merges in the local .rpp (`project_plugins`).
- **Same name isn't the same file:** outside the current project's folder a file only counts as "already here" when its
  contents match (`pick_local_name` compares sha1 and copies it into the project; `find_shared` and Lua's `find_media` never
  look by name in other songs). Before this, another song's `Kick.wav` was played and even uploaded. `test/test_same_name.py`.
- **Proxies (1.4.0+):** the server makes `projects/<n>/proxies/<file>.proxy.opus` with ffmpeg for audio over
  `PROXY_MIN` and `send_file` sends it (offer has `proxy_of`) to peers whose hello said `proxies` and not `full_res`.
  The bridge stores it in `<session>/ReaSync Proxies/` and never maps it in `recv_paths`; ReaSync.lua plays it
  with `P_EXT:reasync_proxy` = the original's path and reports that path in snapshots, so a proxy never syncs.
  Full-res is per project in the bridge's `full_res.json` (`_full_res` op, `prefs` message).
- **Security:** only files inside the session folder are ever sent or received. Updates only ever go to
  a strictly higher version (the same version only when the client reports `incomplete`, i.e. missing
  files). Only names in `UPDATE_FILES` are written. The server must prove it knows the server-code
  secret before a client accepts an update, and the update offer (version, build, file list with sha256) is
  signed for that connection with `update_sig` (`sig_server` with the server secret, `sig` with the project
  secret); clients refuse unsigned offers. Since 1.3.6 clients take only the version from the server
  and download the files from the GitHub release (`fetch_release`; when Python can't verify GitHub's certificate on
  Windows, `windows_download` uses System32's curl.exe, never an unchecked connection); the server still serves files
  for clients on 1.3.5 and older. Tests set `REASYNC_UPDATE_URL` to a local release zip. Users approve updates. Wrong codes are throttled per address
  (`AUTH_FAIL_MAX`), pre-auth lines are capped (`PREAUTH_LIMIT`), received files are capped
  (`receive_problem`). The Discord bot token stays on the server.
- **Open project links (1.4.6+):** `reasync://open/?p=<project code>&s=<server code>&n=<title>`
  (`rb.open_link` / `parse_open_link`). Discord buttons only take https, so they go to the GitHub Pages
  page `docs/open/index.html` (`OPEN_PAGE`) with the query after the `#` (never sent to GitHub), which
  passes on only p, s and n. The owner chose that anyone who can see the Discord channel may join (the
  codes are in the button's link); this replaced Request to join. The launcher's helper registers
  `reasync://` per user (`register_links`, HKCU, every start; not from the temp folder or with
  `REASYNC_NO_LINKS`). `ReaSync.exe` is single-window (`launcher/src/link.rs`: a lock file; a second
  one hands its link over in `open_link.txt` and quits); the helper's `open_link` opens a project you
  have, or the window asks to join first.
- **Old clients must keep working through an update.** Lessons learned:
  - Launchers before 1.3.0 reject any update containing an unknown file, so the server sends them only
    `LEGACY_LAUNCHER_FILES`.
  - A new file must go into `UPDATE_FILES` *and* be handled when it's missing (`files_missing()` →
    `incomplete` → second update).
  - Something the server needs that an older server's dashboard-update wouldn't copy (`SERVER_FILES`)
    can be found in `data/client` (see `load_discord`).
  - Test the path from the previous release (`test/fixtures/ReaSync-1.2.8.zip` is used for this).
- **The bridge leaves the session when REAPER closes** (`reaper_watch`: only after REAPER was seen running)
  **and the moment ReaSync stops** (ReaSync.lua writes a `_leave` op with its run id `K.RUN`; the bridge
  disconnects but keeps running, and `rejoin_watch` rejoins when `reasync_alive.json` shows a new run).
- **ReaSync must not affect REAPER when not in a multi-user session.** Never rebind Ctrl+Z (an old
  version did, and the launcher still removes that binding).
- **Lua:** at most 200 locals in the main chunk, so new helpers go in the `K`, `U` and `timers` tables.
  Globals are checked by `test/check_globals.sh`. Older REAPER needs `GetMediaSourceFileName(src, "")`.
- **Only standard library:** Python on the server and clients, no pip installs.

## Working on it
- Run the tests: `sh test/run_all.sh`. It takes about 15 minutes; `python3 test/e2e.py` alone is most of
  it. Each suite prints `N/M passed`. Needs `lua5.4` (liblua5.4.so and luac). The two dashboard browser
  checks need node with Playwright and Chrome (`REASYNC_PLAYWRIGHT`, `REASYNC_CHROME`); the rest don't.
  The Discord tests use a local mock of Discord's REST API, gateway and IPC.
- After editing a panel script: `python3 tools/embed.py`. After editing `windows/*.ps1`:
  `python3 tools/embed_launcher.py`.
- **Release:**
  1. `python3 tools/bump.py X.Y.Z`
  2. Run the embed tools.
  3. `sh test/run_all.sh`
  4. `python3 tools/package.py` writes `dist/ReaSync-X.Y.Z.zip` and `-client.zip`. Run it on Windows: it
     builds `ReaSync.exe` with cargo and puts it in both zips.
  5. Commit, push, and publish a GitHub release (`Jcdowen/reasync`) tagged `vX.Y.Z` with
     both zips attached: `gh release create vX.Y.Z dist/ReaSync-X.Y.Z.zip dist/ReaSync-X.Y.Z-client.zip`.
     This must come before step 6: clients (1.3.6+) download update files from this release
     (`fetch_release`, `UPDATE_URL`), so a missing release means nobody can update.
  6. The user clicks **Upgrade to X.Y.Z** on the dashboard (it downloads the full zip from the release). The server updates itself and offers
     the new version to everyone.
  7. The client zip is for setting up a new PC: unzip it and run `ReaSync Setup.bat`.
- Logs on Windows: `%APPDATA%\REAPER\ReaSync\logs` (bridge, launcher, ReaSync). Installed copy:
  `C:\Program Files\ReaSync`. On the server: `journalctl -u reasync` and `/var/lib/reasync/logs`.

Personal notes about the owner and their server live in `CLAUDE.local.md` (not committed).
