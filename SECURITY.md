# Security

## Reporting a problem

Please report security problems privately through GitHub: **Security → Report a vulnerability** on this repository. Don't open a public issue. Include the version (see `VERSION` in `ReaSync/reasync_bridge.py`) and the steps to reproduce.

## Who is trusted

ReaSync is made for a group of people who know each other and share a server.

| Who | What they can do |
|---|---|
| Whoever runs the server | Everything in their projects: they see every project, its audio and chat. They choose which official ReaSync release is offered, but can't supply the files. |
| Whoever publishes the GitHub releases | The code everyone runs. |
| Anyone with the **server code** | Create projects on that server, and see how many people are online. |
| Anyone with a **project code** | Join that project and change it like any other member: edit, delete, send audio files, chat. Each person's changes can be undone per track. |
| Anyone who can see the **Discord channel** (if the bot is set up) | The same as both codes, for every project listed there: each post's **Open project** button links to the project with its project code and the server code. Hide a project from Discord to keep it out. |
| Anyone else | Nothing. Wrong codes are refused, logged, and limited to 20 per internet address every 10 minutes. |

## What's protected

- **Codes never cross the network.** Clients and the server prove they know a code with HMAC-SHA256 challenge/response.
- **Update files come from GitHub, not the server.** The server only names the version it's on, signed for that one connection with the server code's secret. Each PC downloads that version's release zip from `github.com/Jcdowen/reasync` over HTTPS, takes only ReaSync's own files (`UPDATE_FILES`), and checks that the version inside matches. Updates are only ever to a higher version, and each person approves them. A server can't hand anyone code; at most it can offer a newer official release. (PCs on 1.3.5 or older still get one last update from the server.)
- **Files stay in the session folder.** ReaSync only sends and receives files inside the session folder, with symlinks resolved. Uploaded project zips are checked for unsafe paths, and programs and scripts in them are never unpacked.
- **Disks can't be filled.** A single file can be at most 16 GB. Nothing is received when it would leave less than 2 GB free, or when one person already has 16 files on the way.
- **Before a code is proved,** the server accepts messages of at most 1 MB and 10 connections per address.
- **The dashboard** is password-protected, uses HttpOnly SameSite=Strict cookies and a strict Content-Security-Policy, and is meant for the home network only (the installer's ufw rules allow private addresses only). Don't forward its port.
- **The Discord bot token** stays on the server (file mode 0600). Codes are never posted in Discord channels.
- **The server's systemd service** is sandboxed and can only write to `/var/lib/reasync`.

## Known limits

- **Encryption uses the server's own certificate (1.4.0+).** Traffic is TLS, but the certificate is self-made, not checked against a CA. A man in the middle is stopped by channel binding: every code proof is bound to the sha256 of the certificate the client saw, so a relay with its own certificate can't use it. A client that has seen a server encrypt never falls back to plain text for it. An active attacker on your very first connection to a new server could keep that one connection unencrypted; after that the client insists on TLS. Clients before 1.4.0 still talk plain text.
- **Project members are trusted with the project.** A member can delete or change anything in it (the server keeps history and snapshots), and can send any kind of file into the session folder. ReaSync never runs those files.
