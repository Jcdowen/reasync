# Security

## Reporting a problem

Please report security problems privately through GitHub: **Security → Report a vulnerability** on this repository. Don't open a public issue. Include the version (see `VERSION` in `ReaSync/reasync_bridge.py`) and the steps to reproduce.

## Who is trusted

ReaSync is made for a group of people who know each other and share a server.

| Who | What they can do |
|---|---|
| Whoever runs the server | Everything. They see every project, its audio and chat, and they decide which ReaSync version is offered to everyone. |
| Anyone with the **server code** | Create projects on that server, and see how many people are online. |
| Anyone with a **project code** | Join that project and change it like any other member: edit, delete, send audio files, chat. Each person's changes can be undone per track. |
| Anyone else | Nothing. Wrong codes are refused, logged, and limited to 20 per internet address every 10 minutes. |

## What's protected

- **Codes never cross the network.** Clients and the server prove they know a code with HMAC-SHA256 challenge/response.
- **Updates can't be swapped.** The server proves it knows the server code, and the update's file list (with SHA-256 checksums) is signed for that one connection. Updates are only ever to a higher version, only ReaSync's own files (`UPDATE_FILES`), and each person approves them.
- **Files stay in the session folder.** ReaSync only sends and receives files inside the session folder, with symlinks resolved. Uploaded project zips are checked for unsafe paths, and programs and scripts in them are never unpacked.
- **Disks can't be filled.** A single file can be at most 16 GB. Nothing is received when it would leave less than 2 GB free, or when one person already has 16 files on the way.
- **Before a code is proved,** the server accepts messages of at most 1 MB and 10 connections per address.
- **The dashboard** is password-protected, uses HttpOnly SameSite=Strict cookies and a strict Content-Security-Policy, and is meant for the home network only (the installer's ufw rules allow private addresses only). Don't forward its port.
- **The Discord bot token** stays on the server (file mode 0600). Codes are never posted in Discord channels.
- **The server's systemd service** is sandboxed and can only write to `/var/lib/reasync`.

## Known limits

- **Session traffic is not encrypted.** Edits, chat and audio travel in plain TCP. Codes are safe, and updates are signed, but someone who can watch or change your network traffic could see a session or tamper with its edits. To avoid that, run the server on a VPN such as Tailscale or WireGuard.
- **Project members are trusted with the project.** A member can delete or change anything in it (the server keeps history and snapshots), and can send any kind of file into the session folder. ReaSync never runs those files.
