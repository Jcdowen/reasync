# ReaSync 1.0: live-sync REAPER projects with friends

Several people work on the same REAPER project at the same time, each in their own REAPER, over the internet. A small **server** on your Ubuntu box keeps every project, its audio and each track's history. It holds the real copy of every project: everyone syncs to it, and anyone can join or leave at any time.

```
  Your PC (REAPER + launcher) ─┐
  Bob's PC                     ├──>  ReaSync server (Ubuntu at home, port 9340)  ── web dashboard :8080
  Carol's PC                   ┘     projects, audio, history, chat
```

- **Server code** (`SRV-…`): you give it to the people you work with **once**. Everyone pastes it into their launcher, so everyone is on the same server. Anyone who has it can create projects.
- **Project codes** (`ABCD-EFGH-JKLMN`): each project has its own code. Send it (or the whole invite) to invite people into **that** project. Nobody sees a list of projects; you can only get in with a code.

---

## 1. The server (Ubuntu, once)

Copy the ReaSync folder to the Ubuntu machine, then:

```sh
sudo sh server/install_server.sh                       # port 9340
sudo sh server/install_server.sh --advertise my.ddns.net   # if you have a DDNS name
```

It installs to `/opt/reasync` and keeps data in `/var/lib/reasync`. It sets up a systemd service that starts on boot and restarts if it crashes, opens the port in `ufw`, and prints:
- the **server code**, for the people you work with
- the **dashboard** address and password

On your router, **forward TCP 9340 to the Ubuntu box**; the server also tries UPnP. Leave 9339 where it is: 9339 is the old 0.3 host on your PC (see section 6). **Don't** forward 8080, because the dashboard is for your home network only.

Server commands:

| | |
|---|---|
| `sudo reasync code` | show the server code |
| `sudo reasync new "Summer EP - vocals"` | make a project (prints its project code) |
| `sudo reasync list` | all projects with their codes |
| `sudo reasync web-password` | the dashboard password |
| `sudo reasync status` / `sudo reasync log` | is it running / live log |

Settings live in `/etc/default/reasync` (port, dashboard port, advertised address). Run `sudo systemctl restart reasync` after you change them. To update, copy the new ReaSync folder over and run the installer again; your projects are kept. Everyone's ReaSync then offers them the new version (see section 5).

### The dashboard (http://your-server:8080)
It needs the password, because it shows every project code. It shows:
- **Server stats:** people online, projects, stored size, uptime, edits relayed, files and traffic in and out, CPU load, memory and free disk.
- **Every project:** its **title**, **code** (with a copy-invite button), size, tracks, items, audio files, chat messages, when it last changed and who changed it.
- **Who's in each project right now:** their colour, whether they're recording, playing or editing, their ping, and any file they're receiving. Projects being worked on show a red **LIVE** badge.
- **New project:** you have to give it a title, and you can rename projects later. A project code pasted as a title is refused (the launcher joins that project instead). An empty project nobody is in can be **deleted** (it's kept on the server in `projects-deleted`, and its number is never reused). You can also **start it from a consolidated project**. In REAPER, use *File → Save project as…* with *Copy all media into project directory*, zip that folder and pick the `.zip`. The first person to open the project gets it unpacked into their session folder, and their REAPER opens it and sends it up. Everyone else then gets it from the server. Uploads only go into new, empty projects. The server checks the zip: the paths have to be safe and it has to contain a `.rpp`. Programs and scripts in the zip are never unpacked.

It refreshes every 3 seconds.

**Connections** (one row per person connected):
- **Connection:** their address (this machine / home network / internet), ReaSync version, how long they've been connected, how often they've reconnected, and when the server last heard from them.
- **Latency (round trip):** now, plus average, min, max, 95th percentile and jitter, and how many pings were lost. Green is under 60 ms, amber under 150 ms, red above. There's a graph of the last 60 seconds.
- **Traffic:** current speed down and up, totals, and message counts.
- **Edits and files:** edits in and out, files in and out, and anything waiting in the queue.
- **Transfer now:** the file coming in or going out, with progress and speed.

### What the server keeps
For each project, in `/var/lib/reasync/projects/<n>/`:

| | |
|---|---|
| `state.json` | the project as it is now, which is the real copy |
| `history.jsonl` | every change: who made it, when, what it was and which track |
| `snapshots/` | the whole state every 10 minutes (a day's worth is kept) |
| `media/` | all the audio |
| `chat.jsonl` | the chat |

It also keeps per-track revisions: a number for each track, plus who changed it last and when.

---

## 2. Everyone: install and the launcher

Unzip ReaSync and run **`ReaSync Setup.bat`**, with REAPER closed. It finds REAPER and Python (and offers to install Python), then installs ReaSync like any other program. Windows asks for permission once. You get:
- ReaSync in **`C:\Program Files\ReaSync`**
- **Start menu** shortcuts (ReaSync, ReaSync help, Uninstall ReaSync) and a **desktop** shortcut, with the ReaSync logo
- an entry in **Settings → Apps**, so you can uninstall it from there. Uninstalling keeps your projects, and asks before removing your settings.
- REAPER's *ReaSync* actions

From then on, open ReaSync from the **Start menu** or the **desktop**. Updates still arrive through the server. Because the files live in Program Files, Windows asks for permission when you click **Update & restart**.

If you already have an older ReaSync, the launcher offers to install it properly the next time you open it.

In the launcher:
- **Your name**: what others see. If it's taken in a project, you get "Name (2)".
- **Your colour**: tracks and items you make take it.
- **Server**: paste the **server code** once.
- **Join with code…**: paste the project code, or the whole invite text you were sent. It picks out both codes, so the invite even sets the server for you.
- **New project…**: give it a **title** (that's what everyone sees in their list). Then choose how it starts:
  - **from a saved project file**: pick the `.rpp`, ideally one saved with *Copy all media into project directory*. Its whole folder, audio included, is copied into the new project's session folder.
  - **completely blank**

  It's created and the invite is copied to your clipboard. Paste it to whoever you want in. When you press **Open**, your copy goes up to the server as the shared version.
- **Open** (or double-click): starts everything and opens the project in REAPER, in its own tab if REAPER is already open. A brand-new project is saved into its session folder, so it opens straight away next time.
- **Copy invite**, **Remove** (from your list only).
- At the top right, **● N users online** on the server. The **Online** column shows each project's *people working on it now / everyone who has ever joined it* (e.g. *1/5 online*); click a project to see who's in it.
- The settings are at the bottom of the window: server code, an address override if your server's IP changes, and where reaper.exe is. Press **Save settings**.

The bridge (the network part) runs in a minimised window. Closing it disconnects you.

**One project at a time.** While ReaSync runs, REAPER has just the session open:
- Opening a project from the launcher replaces what's open, and REAPER asks to save it first if it has changes.
- Any other project tab is closed (REAPER asks first if it's unsaved). If you keep it open, ReaSync keeps its own tab in front and never syncs the other one.
- If a different project gets opened in ReaSync's tab, ReaSync stops instead of sending it to everyone. Saving the session under another name is fine.

To work on another project, open it from the launcher; ReaSync switches over.

---

## 3. In REAPER

ReaSync opens **three windows**, all **docked by default** at the bottom next to the Mixer. Drag their tabs anywhere you like; each one remembers where you put it.

| Window | What's in it |
|---|---|
| **ReaSync** (the main one) | The red **LIVE** banner, connection, Transport sync, Mixing mode, **Push my mix to the group mix**, Push/Pull, Pause, Copy invite, folders, your name and colour, updates. It never scrolls: the buttons spread into columns when it's wide, and everything shrinks to fit when it's short (**A-**/**A+** set the size you'd like). |
| **ReaSync chat** (Chat & progress) | Every file transfer with progress, who's recording, People (with **Copy mix** next to each person), recent actions on the left; the **chat** on the right. When it's a hidden tab and a message comes in, **its tab flashes** (*● 2 NEW - ReaSync chat*) until you look at it. |
| **ReaSync rehearsal** | A Rehearsal switch for every track, record-armed tracks first. It scrolls, and spreads into columns when it's wide. |

Closed one by accident? The **Chat & progress** and **Rehearsal** buttons in the main window bring it back. REAPER's timeline and transport also turn red while you're live, so you can always tell a live session from working alone.

**Closing REAPER ends your session.** About 15 seconds after REAPER closes (or crashes), ReaSync leaves the project, and the others see you go offline. Your work is already on the server. To continue, open the project from the launcher again.

### What syncs

| Always | Only in **Mixing mode** | Each person's own |
|---|---|---|
| Tracks: add/delete, order, folders, name, colour | Volume, pan, mute, solo (the shared mix) | Your own mix (outside Mixing mode) |
| Items: add/delete/move/trim, volume, mute, take name, rate, offset, colour | Time selection, loop, repeat | Folder collapsed/expanded, hidden tracks |
| **MIDI** notes and CC | Play / stop / cursor | Selection, zoom, record-arm, scroll |
| **Audio**: files go through the server automatically | | Plug-ins that aren't REAPER's own |
| Markers, regions, tempo, time signature | | Envelopes, sends, master track |
| **REAPER's own plug-ins** (see below) | | |

### Colours and who made what
Every person has a colour (pick it in the launcher, or with **My colour…** in the ReaSync window). New tracks and items you make get your colour automatically on everyone's screen, and everyone can see they're yours. Change your colour later and your tracks and items follow it, except any you recoloured by hand. You can turn this off with **Colour my new stuff: off**.

Colours stick to whoever made the thing. Only something brand new that has no colour yet takes yours. Split, cut and paste, or copy someone's item and it stays theirs, in their colour. Paste something that already has a colour and it keeps that colour. **Colour my uncoloured stuff** gives your colour to your tracks and items that have none yet (made with colouring off, say).

### Chat
The chat is at the bottom of the ReaSync window. Click the box, type and press Enter. New messages show in the red banner ("2 new messages"). The server keeps the chat, so people who join later see what was said.

### Mixing mode: a mix of its own
- **Off** (the default): everyone has their own faders, pans, mutes and solos. Solo your part without bothering anyone.
- **On**: everyone hears **the shared mix**, and anyone can change it. The server keeps it, so next time Mixing mode is switched on, the shared mix comes back as it was. The very first time, it starts from the mix of whoever switches it on.
- **Off again**: everyone gets **their own mix back**, exactly as they left it.
- **Push my mix to the group mix** (main window): your own mix becomes the group mix. In Mixing mode, "your own mix" means the one you had before switching it on. It asks first. If Mixing mode is on, everyone hears it at once; otherwise they hear it next time it's on.
- **Copy mix** (next to a person in the Chat & progress window): their own faders, pans, mutes and solos replace yours. It asks first, it's one undo step, and it only changes your mix. In Mixing mode it becomes the mix you get back when Mixing mode is switched off.

Transport sync (play/stop) and the shared loop come on with Mixing mode.

### Plug-ins (REAPER's own, for now)
REAPER's own plug-ins (ReaEQ, ReaComp, ReaDelay, ReaVerbate, ReaGate, ReaXcomp, ReaPitch, ReaSynth and the rest of the Cockos ones) and the JS effects that come with REAPER are synced. That covers adding, removing, reordering, bypassing and every knob. Other plug-ins (FabFilter, Waves, …) stay on your computer and are never sent or removed. If someone uses a JS effect you don't have, ReaSync notes it in the log. It never removes that effect for everyone else just because you don't have it.

Plug-ins sync by their knobs. Settings that aren't knobs (ReaVerb's impulse file, ReaSamplOmatic's sample, ReaEQ's band count) aren't synced yet.

### Ctrl+Z: undoes only YOUR changes
Ctrl+Z and Ctrl+Shift+Z are REAPER's own, and ReaSync doesn't change them. Outside a ReaSync session, REAPER works exactly as normal.

In a live session, if Ctrl+Z would take back someone else's edit that arrived after your last action, ReaSync puts their edit straight back. It undoes your own last change instead, before anything is sent. If someone has changed one of the same things since, that one is left alone, and the window tells you.

The undo or redo syncs to everyone like any other edit. The actions *ReaSync - Undo/Redo my last change* are also in the Actions list.

(Versions 1.0 to 1.2 bound Ctrl+Z to ReaSync. The launcher removes that binding the next time it runs while REAPER is closed.)

### Per-track versions: after a crash or working offline
ReaSync remembers, for every track, which version you have and whether you've changed it without the server confirming (*unsent*). This is saved on disk, so it survives a crash. When you reconnect, or after a crash, ReaSync compares every track with the server's copy. If any differ, it pops up a **comparison** window in the middle of the screen (*Mine: 4 items, 14:22 (unsent)* vs *Server: 5 items, 14:30 by Bob*) and lets you pick per track. It scrolls when there are many tracks, and the buttons stay at the bottom. If you close it before choosing, it comes back, because nothing syncs until it's settled. Afterwards the ReaSync window goes back to where it was. Your newer unsent edits are pre-selected as *mine*, and tracks only someone else changed as *the server's*. Nothing changes until you press **Apply my choices** (or **Use the server's for all**). Other people's edits wait meanwhile.

The first person into an empty project uploads their open project, which becomes the shared version.

### Rehearsal mode (per track)
Want to practise without everyone hearing every attempt? Switch **Rehearsal** on for that track. Anything you record or change on it stays on your computer; everyone else sees *"Bob is rehearsing on Bass (2 held)"*. Switch it off and the takes go out, audio included.

You can switch it in four places:
- the **ReaSync Rehearsal** switch in the track panel (drag right or scroll up)
- the armed-track list at the top of the ReaSync window
- the Tracks list in the ReaSync window
- the action *ReaSync - Toggle rehearsal on selected tracks*

### Recording
Recording works exactly like when you're alone. Incoming edits wait until you stop, then your take and its audio go out. Others see *● Bob is recording on Bass*, and those tracks pulse red on their screens only.

### Deleted while it's being sent

Delete a track (or its items) while its audio is still going out, and the send stops. That holds for your upload to the server and for the server passing it on to others. Nobody keeps a half file. Undo it, and the file goes out again in full. If another item still uses the same file, it keeps going.

### Files: only the session folder is ever shared
Each project has a session folder inside your sessions folder (chosen once, the first time). Your project records into it while ReaSync runs.

ReaSync never sends files from anywhere else, never opens a path someone else sent, and only writes received files into that folder. Audio you drag in from elsewhere is copied into the session folder first.

Files that go missing are requested again automatically. A track waiting for a file **flashes orange** on your screen. The window shows every transfer with progress and speed. Every 10 minutes a backup copy of your project goes into `<session>\Backups\`.

---

## 3b. Discord

### The project channel
The ReaSync server can run a Discord bot. Each project gets its own thread in a channel you pick. A **Forum** channel works best, where each project is a post; in a normal text channel they're threads. The thread's first message shows the title, a **LIVE** badge when someone's in it, who's there (recording, playing or just in it), tracks and items, the last change, and a **Request to join** button. Codes never appear in the channel.

- **Request to join:** inside the project's thread, the bot pings the project's people (everyone who has linked their Discord) with **Approve** and **Deny**. People with *Manage Server* can answer too, which matters when nobody in the project has linked. If it's approved, the requester is pinged with a **Get my invite** button. Only they can see what it shows: the project code and server code, ready to paste into the launcher's **Join with code...**.
- **`/link`** gives you a code. Type it into the launcher's **Link Discord...** and the bot knows which Discord account goes with which ReaSync name. That's who gets pinged, and who may approve.
- **`/projects`** lists the projects (only you see the answer). **`/unlink`** undoes `/link`.
- To keep a project off the channel, use **hide from Discord** next to it on the dashboard.

**Setting it up (once):**
1. Go to <https://discord.com/developers/applications>, choose **New Application** and call it *ReaSync*.
2. On the **Bot** page, choose **Reset Token** and copy the token.
3. In Discord, make the channel (a **Forum** channel is best). Turn on *User Settings → Advanced → Developer Mode*, right-click the channel and choose **Copy Channel ID**.
4. On the ReaSync dashboard's **Discord** section, paste both and press **Save**. Then use the **Add the bot to your server** link.
The bot gives your Discord application and itself the ReaSync logo, if they have no picture yet. Rich Presence shows that picture. To use a different picture in Rich Presence, add it in the developer portal under **Rich Presence → Art Assets** with the name `reasync`.

The bot token is kept on the server only (`/var/lib/reasync/discord.json`, readable by ReaSync alone). The server needs to be able to reach discord.com; nothing has to be port-forwarded for this.

### Rich Presence
While you're in a project, your Discord shows *Playing ReaSync · In Hound Dog · Recording (2 of 5)*, with how long you've been in it. Discord has to be running on the same computer. In the launcher you can turn it off, or hide the project's name (*In a session*). Next to those switches, the launcher says what Rich Presence is doing (showing, switched off, Discord isn't running, or an error). It only works once the server has the Discord bot set up, because it uses that application.

## 4. Security

- The server code holds the server's address and a secret. Without it, you can't create projects.
- Without a project's code, you can't join that project or even see that it exists. Wrong codes are refused and logged. After 20 wrong codes in 10 minutes from one internet address, the server refuses that address for 10 minutes, so codes can't be guessed.
- The server says who sent each edit and each chat message, so nobody can post under someone else's name.
- Updates are only accepted from a server that proves it knows your server code (or project code), and the list of files is signed for your connection, so nobody on the network in between can swap in other files. They're never older than what you have, they only contain ReaSync's own files, and you approve each one.
- Only files inside the session folder are ever sent or received. A single file can be at most 16 GB, and nothing is received when it would leave less than 2 GB free on the disk.
- The dashboard needs a password and is opened to your home network only.
- **Not encrypted:** edits, chat and audio travel unencrypted between your PC and the server. Codes are never sent (only proofs of them), but someone who can watch your network traffic could see or change what's in a session. If that matters to you, run the server on a VPN such as Tailscale or WireGuard.

---

## 5. Updates

Every ReaSync version is published as a release on GitHub (https://github.com/Jcdowen/reasync/releases). To update, **drag that release's `ReaSync-x.y.z.zip` onto the web dashboard** (the *Update ReaSync* box), or click the box and choose the file. The server:
- checks it: only a higher version, the versions inside must match, the Python files must be valid, and only ReaSync's own file names are taken (nothing else in the zip is written anywhere);
- installs it, restarts itself on the new version (if the zip has the server files), and offers it at once to everyone connected.

If a new server version won't start, the next restart sets it aside (`/var/lib/reasync/server.failed-x.y.z`) and goes back to the one before. Running the installer again still works too. A newer installed version always wins over an uploaded one.

People get updates in two places:
- **The launcher window:** *Update available: ReaSync 1.x* with an **Update now** button. It checks when it opens, every 10 minutes, and when you click **Check for updates**. This works even if ReaSync in REAPER can't start. If ReaSync is running in REAPER, it restarts on the new version and your project stays open.
- **The ReaSync window in REAPER:** **Update & restart**.

**The files always come from GitHub, never from the server.** The server only tells everyone which version it's on (signed, so nobody in between can change it). Each PC then downloads that version's official release from GitHub over HTTPS, takes only ReaSync's own files out of it, and checks that it really is that version. So publish the GitHub release *before* you drop the zip on the dashboard. Updates only ever go to a higher version number. Old files are kept in `.reasync_backup`. In Program Files, Windows asks for permission.

---

## 6. Moving from ReaSync 0.3 (the old host/join version)

Your friends' 0.3 still connects to your PC on port 9339. To move everyone over without them typing anything:
1. Set up the server (section 1) and forward **9340** to it.
2. On your PC: install 1.0 (`ReaSync.bat`). With your current song open in REAPER, make the project in the launcher (**New project…**) and answer **Yes** to *"Start from the song that's open in REAPER?"*. Then press **Open**, and the server gets your copy first.
3. Close your old 0.3 bridge window. Run **`ReaSync - move 0.3 users.bat`** and paste the server code and that project code. It listens on 9339 like the old host did.
4. Your friends' 0.3 reconnects by itself, or they run their old `ReaSync.bat` and choose Join. Their ReaSync window offers **Update available… ReaSync 1.0**, and they click it. ReaSync installs 1.0, connects to the new server on 9340, goes straight into the project, and saves the server code and project into their launcher for next time.
5. When everyone's moved (it prints each person as they go), close it.

---

## Logs and crash reports
Everything is logged daily, and logs are kept for 14 days.
- **Your PC** (`<REAPER resource path>\ReaSync\logs\`): `reasync-*.log` for the REAPER side and `bridge-*.log` for the network side.
- **The server** (`/var/lib/reasync/logs/`): its own log, also available through `sudo reasync log`.

Errors don't stop ReaSync. They're logged with full details and reported to the server log, and everyone in the project sees *"Bob hit an error…"*.

## Troubleshooting
- **"The server doesn't know this project code"**: the code was mistyped, or the project was made on a different server. Check the server code in the launcher.
- **Can't connect from outside**: check that TCP 9340 is forwarded to the Ubuntu box. Inside your home network, the server's LAN IP works: put it in the launcher's *Address override* setting.
- **Your public IP changed**: everyone can keep their codes. Put your DDNS name or new IP in the launcher's *Address override* setting, or reinstall the server with `--advertise` and hand out the new server code.
- **"Bridge not running"** in REAPER: open the project from the launcher, which starts the bridge.
