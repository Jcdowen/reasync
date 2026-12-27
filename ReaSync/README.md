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

### Or with Docker

Instead of the installer, you can run the server in a container (any Linux with Docker and the compose plugin). Copy the ReaSync folder over, then:

```sh
cd ReaSync/server
docker compose up -d --build
```

The image has Python, openssl (for the encryption certificate) and ffmpeg (for proxies). The server runs as a normal user, not root, and everything it keeps (projects, audio, codes, the certificate, updates installed from the dashboard) is in the `reasync-data` volume, so rebuilding or recreating the container keeps it all.

| | |
|---|---|
| `docker exec reasync reasync code` | show the server code |
| `docker exec reasync reasync new "Summer EP - vocals"` | make a project |
| `docker exec reasync reasync list` | all projects with their codes |
| `docker exec reasync reasync web-password` | the dashboard password |
| `docker logs -f reasync` | live log |

Settings are in `server/docker-compose.yml`: `PORT` (9340), `WEB_PORT` (8080, 0 = off), `ADVERTISE` (a DDNS name, if you have one) and `EXTRA` for any other option (e.g. `--no-upnp`). Run `docker compose up -d` after you change them.

- **Networking:** it uses host networking, so UPnP can still open the port on your router and `ufw` still guards the dashboard. Ports that Docker publishes skip `ufw`, so a plain `ports: 8080:8080` would put the dashboard on the internet. If you can't use host networking, the compose file shows how to publish the dashboard on your LAN address only. Then forward 9340 on your router yourself.
- **Updates:** click **Upgrade** on the dashboard as usual. The server keeps the update in its data and restarts into it. Rebuilding the image from a newer ReaSync folder works too: the newer of the two runs.
- **Moving from the installer:** stop the old service (`sudo systemctl disable --now reasync`), run `sudo chown -R 10001:10001 /var/lib/reasync`, and in the compose file change the volume to `/var/lib/reasync:/data`. Your projects and codes stay the same, so nobody has to change anything. The `ufw` rules the installer made still apply.

### The dashboard (http://your-server:8080)
It needs the password, because it shows every project code. It shows:
- **Server stats:** people online, projects, stored size, uptime, edits relayed, files and traffic in and out, CPU load, memory and free disk.
- **Every project:** its **title**, an **Open** button (opens it in ReaSync on the PC you're looking at the dashboard on; your browser asks first), its **code** (with a copy-invite button), size, tracks, items, audio files, chat messages, when it last changed and who changed it. **download** saves the project's whole folder on the server as a zip: its state, history, restore points, chat and all its audio (not the proxies, which the server can make again). It streams as it's made, so even a big project needs no extra space on the server.
- **Who's in each project right now:** their colour, whether they're recording, playing or editing, their ping, and any file they're receiving. Projects being worked on show a red **LIVE** badge.
- **New project:** you have to give it a title, and you can rename projects later. A project code pasted as a title is refused (the launcher joins that project instead). So is a title another project already has (capitals and spaces don't count), here and in the launcher, so pressing New project twice can't make two projects with one name. You can **delete** any project. One with anything in it needs its title typed. Tick **Download a backup first** to get a zip of everything; the project is deleted only once that download has finished, so a broken download deletes nothing. Anyone in the project is disconnected and told why, its code stops working (coming back with it says it was deleted, and doesn't count as a wrong code), and its Discord post goes. It's moved to `projects-deleted` on the server, not erased: move its folder back into `projects/` and restart the server to undo. Its number is never reused. You can also **start it from a consolidated project**. In REAPER, use *File → Save project as…* with *Copy all media into project directory*, zip that folder and pick the `.zip`. The first person to open the project gets it unpacked into their session folder, and their REAPER opens it and sends it up. Everyone else then gets it from the server. Uploads only go into new, empty projects. The server checks the zip: the paths have to be safe and it has to contain a `.rpp`. Programs and scripts in the zip are never unpacked.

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
| `snapshots/` | the whole state every 10 minutes (a day's worth is kept): the **restore points** |
| `media/` | all the audio |
| `proxies/` | small Opus copies of the big audio files (see *Proxies* below) |
| `chat.jsonl` | the chat |

It also keeps per-track revisions: a number for each track, plus who changed it last and when.

**Proxies:** every uncompressed audio file over 50 MB (WAV, AIFF, FLAC...) gets a small copy, Opus at 128 kbps, about 20 times smaller. The server makes them with `ffmpeg` on the CPU at low priority, a few seconds per file, as files arrive (and for files already there when it starts). The installer installs ffmpeg. On a server that was installed before 1.4.0, run `sudo apt install ffmpeg` once and restart it (`sudo systemctl restart reasync`); without ffmpeg everyone simply gets the originals, as before. `--no-proxies` turns proxies off.

Its encryption certificate is in `/var/lib/reasync/tls/`. It's made with `openssl` the first time the server starts (the installer installs openssl). Delete that folder and restart to make a new one.

---

## 2. Everyone: install and the launcher

Unzip ReaSync and run **`ReaSync Setup.bat`**, with REAPER closed. It finds REAPER and Python (and offers to install Python), then installs ReaSync like any other program. Windows asks for permission once. You get:
- ReaSync in **`C:\Program Files\ReaSync`**
- **Start menu** shortcuts (ReaSync, ReaSync help, Uninstall ReaSync) and a **desktop** shortcut, with the ReaSync logo
- an entry in **Settings → Apps**, so you can uninstall it from there. Uninstalling keeps your projects, and asks before removing your settings.
- REAPER's *ReaSync* actions

From then on, open ReaSync from the **Start menu** or the **desktop**. Updates are announced by the server and downloaded from GitHub. Because the files live in Program Files, Windows asks for permission when you click **Update now** (or **Update & restart** in REAPER).

There's only ever one ReaSync in use: the one in Program Files. If you start an old copy (an unzipped download, an old shortcut), it opens the installed one instead. If the installed one is the older of the two, the launcher says so and **Update it** brings it up to date (an update from an old copy updates the installed one too). Once the installed one runs, it removes the old copies that were used before: only ReaSync's own files, and the folder only if nothing else is in it.

If you already have an older ReaSync, the launcher offers to install it properly the next time you open it.

The ReaSync window has four tabs:

**Projects**
- At the top: **Your name** (what others see; if it's taken in a project you get "Name (2)") and **your colour** (tracks and items you make take it). On the right, how many people are **online** on your server.
- The first time, it asks for the **server code**. Paste it once.
- **Several servers:** each project belongs to one server, and the list is grouped by server (each with its own *N online*, or *can't reach it*). Join a project with an invite from another server and that server is added for you. You can also add one in **Settings**.
- **Join with a code**: paste the project code, or the whole invite text you were sent. It picks out both codes, so the invite even sets the server for you.
- **New project**: give it a **title** (that's what everyone sees in their list), pick the server if you have more than one, then start it **blank** or **from a saved project file** (pick the `.rpp`, ideally one saved with *Copy all media into project directory*; its whole folder, audio included, is copied into the new project's session folder). It's on your list as soon as the server makes it, even if copying the saved project then goes wrong (so trying again never makes a second copy of it), and the invite is copied to your clipboard. A title another project already has is refused. **Discord: Show / Hide** decides whether it gets a post in your Discord channel (Show is the default; the dashboard can change it later). Paste the invite to whoever you want in. When you press **Open**, your copy goes up to the server as the shared version.
- Each project is a card with one short line: who's in it right now (*Alice, Bob here*, only when someone is), what opening it would download (*16 MB to download*, only when there's something: it checks each file the project uses against your session folder, and counts proxies unless Full-res is on), and when you last opened it (*today 08:26*). Hover over the line for more: how many people have worked on it, how much audio it has, and what Full-res would add. Hover over **Plugins used in song** to see which plugins it uses: the ones ReaSync syncs for everyone, and the ones it doesn't, with who has them (you need those yourself to hear them). The list covers your own saved copy too, and fills in as people open the project with ReaSync 1.4.9 or newer. Then **Open**, **Copy invite** and **More** (its code, **Restore points...**, **Remove from my list** and, on projects you made, **Delete from the server...**).
- **Delete from the server...** is only there for projects you made in this launcher (from 1.4.3 on: the server gives the launcher that made a project a secret token, and only proof of that token deletes it; for projects made before, the name you made it under counts). Type the title to confirm. **Download a backup first** is ticked: you pick where to save a zip with your folder of the project (the `.rpp` and your audio, without proxies) plus, in *Server copy*, the server's copy of every original audio file you don't have, its history, restore points and chat. The project is only deleted once the backup is saved. Everyone in it is disconnected, its code stops working, and your own folder of it stays on your PC. The server's owner can still undo it (see the dashboard). Most recently opened first.
- **Restore points**: the server saves each project every 10 minutes while people work on it and keeps the last day. **More › Restore points...** lists them (time, tracks and items) and puts the project back to one, for everyone in it. The audio stays, and the version you replace is saved as a restore point first, so a restore can be undone the same way. A note in the chat says who restored it.
- **Open** starts everything and opens the project in REAPER, in its own tab if REAPER is already open. A brand-new project is saved into its session folder, so it opens straight away next time.
- While you're in a project, a green **LIVE in "Song"** bar shows it, with the delay to the server. If ReaSync is stopped in REAPER, the bar says you've left.
- When there's an update, a yellow bar offers **Update now**.

**Chat & progress**: the project's chat, file transfers and who's doing what (see *Chat* below). It opens by itself when you open a project, and is greyed out while no project is open in REAPER. At the top, **Sync**: **Push my project** (yours becomes everyone's version), **Pull the server's project** (replace your copy with the server's; both ask first) and **Pause sync** (your edits aren't sent until you press **Resume sync**, which turns amber while paused). **Full-res audio** (off by default, kept per project): with it off, big recordings arrive as the server's small **proxies**, so you can start working in minutes. They play in the original's place, and everyone else still sees the original file, so your edits are exactly the same. Turn it on to download the originals in the background (each take switches over as it arrives), and always before a final mix or a render: a render made on proxies is lossy. While takes play proxies, an amber line says how many. Your own recordings are never proxies. Under the progress, **Pause transfers** stops audio going up and down (edits still sync): an upload waits where it is, a download stops and starts again from the beginning when you press **Resume transfers**.

**Log**: what the connection is doing, live (the bridge's log). You can also switch to *ReaSync in REAPER* or *Launcher*, **Copy** it to send to someone, or **Open logs folder**.

**Settings**: your **servers** (rename them, set an address override if a server's IP changes, put one at the top to make it the default for new projects, add or remove one; removing a server only takes it and its projects off your list). **Test connection** checks a server step by step: the address, whether the port answers and how long a round trip takes, that it's really a ReaSync server, whether the connection is encrypted and whether your server code is right, saying in plain words what to fix if a step fails. **Upload speed limit** (Transfers) keeps big recordings from swamping your internet. Also where reaper.exe is, Discord (link, Rich Presence), **Check for updates**, and where your settings and logs are.

The network part (the bridge) runs hidden; its messages are in the **Log** tab. (If the window can't start, the classic window still works: `reasync_launcher.py --tk`.)

**One project at a time.** While ReaSync runs, REAPER has just the session open:
- Opening a project from the launcher replaces what's open, and REAPER asks to save it first if it has changes.
- Any other project tab is closed (REAPER asks first if it's unsaved). If you keep it open, ReaSync keeps its own tab in front and never syncs the other one.
- If a different project gets opened in ReaSync's tab, ReaSync stops instead of sending it to everyone. Saving the session under another name is fine.

To work on another project, open it from the launcher; ReaSync switches over.

---

## 3. In REAPER

ReaSync opens **two windows** in REAPER, both **docked by default** at the bottom next to the Mixer. Drag their tabs anywhere you like; each one remembers where you put it.

| Window | What's in it |
|---|---|
| **ReaSync** (the main one) | The red **LIVE** banner, the sync state, and the buttons in six small groups: **Mix** (Group listen mode, Mixing mode, **Push my mix to the group mix**), **Audio** (**Full-res audio**, as in the launcher), **Colours**, **Recording** (Record here, Save project here), **Folders** and **Windows** (Rehearsal, Dock). A green button means that setting is ON. Updates show here too. The connection shows only when something's wrong, and an amber line says when sync is paused, and when takes are playing proxies (*a render would use them*: turn on Full-res audio before rendering). Your name, colour, invites, the chat and the sync buttons (Push, Pull, Pause) are in the launcher. It never scrolls: the buttons spread into columns when it's wide, and everything shrinks to fit when it's short (**A-**/**A+** set the size you'd like). |
| **ReaSync rehearsal** | A Rehearsal switch for every track, record-armed tracks first. It scrolls, and spreads into columns when it's wide. |

Closed the Rehearsal window by accident? The **Rehearsal** button in the main window brings it back. **Chat & progress** is a tab in the launcher (see below). REAPER's timeline and transport also turn red while you're live, so you can always tell a live session from working alone.

**Closing the project ends your session, right away.** Close the project, stop the ReaSync script, or close REAPER, and you leave the session at once: the others see you go offline. If REAPER crashes, it takes about 4 seconds. Your work is already on the server. Start ReaSync again in REAPER (or open the project from the launcher) and you're back in.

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
Every person has a colour (pick it at the top of the launcher). New tracks and items you make get your colour automatically on everyone's screen, and everyone can see they're yours. Change your colour later and your tracks and items follow it, except any you recoloured by hand. You can turn this off with **Colour my new stuff: off**.

Colours stick to whoever made the thing. Only something brand new that has no colour yet takes yours. Split, cut and paste, or copy someone's item and it stays theirs, in their colour. Paste something that already has a colour and it keeps that colour. **Colour my uncoloured stuff** gives your colour to your tracks and items that have none yet (made with colouring off, say).

### Chat
The chat is the launcher's **Chat & progress** tab. On the right, the messages: type at the bottom and press Enter. On the left: every file transfer with its progress, who's recording, the people in the project (what each is doing, whether they're in sync, with **Copy mix** next to each), and recent actions. A new message makes the tab say *Chat & progress (2)*, flashes the launcher in the taskbar if you're in another window, and shows in REAPER's red banner (*2 new messages*). Looking at the tab marks them read. It works while ReaSync is running in REAPER. The server keeps the chat, so people who join later see what was said.

### Mixing mode: a mix of its own
- **Off** (the default): everyone has their own faders, pans, mutes and solos. Solo your part without bothering anyone.
- **On**: everyone hears **the shared mix**, and anyone can change it. The server keeps it, so next time Mixing mode is switched on, the shared mix comes back as it was. The very first time, it starts from the mix of whoever switches it on.
- **Off again**: everyone gets **their own mix back**, exactly as they left it.
- **Push my mix to the group mix** (main window): your own mix becomes the group mix. In Mixing mode, "your own mix" means the one you had before switching it on. It asks first. If Mixing mode is on, everyone hears it at once; otherwise they hear it next time it's on.
- **Copy mix** (next to a person in the launcher's Chat & progress tab; REAPER asks you to confirm): their own faders, pans, mutes and solos replace yours. It asks first, it's one undo step, and it only changes your mix. In Mixing mode it becomes the mix you get back when Mixing mode is switched off.

Group listen mode (everyone plays and stops together) and the shared loop come on with Mixing mode.

### Plug-ins (REAPER's own, and TONE3000)
REAPER's own plug-ins (ReaEQ, ReaComp, ReaDelay, ReaVerbate, ReaGate, ReaXcomp, ReaPitch, ReaSynth and the rest of the Cockos ones) and the JS effects that come with REAPER are synced. That covers adding, removing, reordering, bypassing and every knob. Other plug-ins (FabFilter, Waves, …) stay on your computer and are never sent or removed. If someone uses a JS effect you don't have, ReaSync notes it in the log. It never removes that effect for everyone else just because you don't have it.

Plug-ins sync by their knobs. Settings that aren't knobs (ReaVerb's impulse file, ReaSamplOmatic's sample, ReaEQ's band count) aren't synced yet.

**TONE3000** syncs completely: the tones and models it has loaded, its blocks, its settings and every knob. Nobody needs to download the tones themselves: the models travel with the project, in the session folder's `ReaSync Plugins` (each one is sent once, and a tone you already have from another song is copied from there). The size of its window stays your own. It has to be the **VST3** version, installed on every computer that should hear it, and everyone needs ReaSync 1.4.10 or newer (in 1.4.9, a tone you had already used in another song could fail to load). For someone without the plugin, or with an older ReaSync, the track just plays without it, and it stays safe for everybody else. A big setup takes a few seconds to arrive.

### Ctrl+Z: undoes only YOUR changes
Ctrl+Z and Ctrl+Shift+Z are REAPER's own, and ReaSync doesn't change them. Outside a ReaSync session, REAPER works exactly as normal.

In a live session, if Ctrl+Z would take back someone else's edit that arrived after your last action, ReaSync puts their edit straight back. It undoes your own last change instead, before anything is sent. If someone has changed one of the same things since, that one is left alone, and the window tells you.

The undo or redo syncs to everyone like any other edit. The actions *ReaSync - Undo/Redo my last change* are also in the Actions list.

(Versions 1.0 to 1.2 bound Ctrl+Z to ReaSync. The launcher removes that binding the next time it runs while REAPER is closed.)

### Per-track versions: after a crash or working offline
ReaSync remembers, for every track, which version you have and whether you've changed it without the server confirming (*unsent*). This is saved on disk, so it survives a crash. When you reconnect, or after a crash, ReaSync compares every track with the server's copy. If any differ, it pops up a **comparison** window in the middle of the screen (*Mine: 4 items, 14:22 (unsent)* vs *Server: 5 items, 14:30 by Bob*) and lets you pick per track. It scrolls when there are many tracks, and the buttons stay at the bottom. If you close it before choosing, it comes back, because nothing syncs until it's settled. Afterwards the ReaSync window goes back to where it was. Your newer unsent edits are pre-selected as *mine*, and tracks only someone else changed as *the server's*. Nothing changes until you press **Apply my choices** (or **Use the server's for all**). Other people's edits wait meanwhile, and the launcher's Chat & progress tab says *Waiting for you* so the window can't be missed behind REAPER. If none of the tracks that differ has an edit of yours (only other people changed them), there's nothing of yours to keep: ReaSync loads the server's version without asking.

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

ReaSync never sends files from anywhere else, never opens a path someone else sent, and only writes received files into that folder. Audio you drag in from elsewhere is copied into the session folder first. If a different file with that name is already there, yours gets a number (`Kick_2.wav`). Songs never mix up files that happen to share a name: a file from another song is only used when its contents are exactly the same, and then it's copied over instead of downloaded again.

Files that go missing are requested again automatically. A track waiting for a file **flashes orange** on your screen. The window shows every transfer with progress and speed. Every 10 minutes a backup copy of your project goes into `<session>\Backups\`.

---

## 3b. Discord

### The project channel
The ReaSync server can run a Discord bot. Each project gets its own thread in a channel you pick. A **Forum** channel works best, where each project is a post; in a normal text channel they're threads. There's exactly one per project: the bot finds its posts again after a restart, including ones Discord archived after a quiet day, by the project on their Open project button, and deletes any second post it made for the same project. Posts people make are never touched. The thread's first message shows the title, a **LIVE** badge when someone's in it, who's there (recording, playing or just in it), tracks and items, the last change, and an **Open project** button.

Each post also has a **picture of the arrangement**, like REAPER's arrange view: the tracks with their names and colours, every item with its waveform (drawn from the server's copy of the audio), MIDI items, markers and regions, and a time ruler. The server draws it itself and redraws it when the tracks or items change. It waits until nobody has changed anything for 20 seconds, and redraws each project at most every 2 minutes, so a busy session doesn't flood Discord. Up to 40 tracks are shown. The waveforms are kept in a `peaks` folder in each project on the server; they're left out of backups and downloads, because they're made again whenever they're needed.

- **Open project:** opens the project in ReaSync on your PC. Your browser asks *Open ReaSync?* first; say yes (tick *Always allow* and it won't ask again). If the project is already in your launcher, REAPER opens it. If not, the launcher asks **Join "title" and open it?**, adds the server and the project, and opens it. The button goes through a small page (`jcdowen.github.io/reasync/open`) because Discord only allows web links. The codes sit after the `#` in its address, which browsers never send to the website. It needs ReaSync 1.4.6 or newer on that PC.
- **Anyone who can see the channel can join** the projects listed in it: the button's link has the project code and the server code in it (the server code also lets them make projects on your server). So only list projects in a channel your friends can see, and keep a project off it with **hide from Discord**.
- **`/link`** gives you a code. Type it into the launcher's **Link Discord...** and the bot knows which Discord account goes with which ReaSync name.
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
While you're in a project, your Discord shows *Playing ReaSync · In Hound Dog · Recording (2 of 5)*, with how long you've been in it. Discord has to be running on the same computer. In the launcher's **Settings** you can turn it off, or hide the project's name (*In a session*). Next to those switches, the launcher says what Rich Presence is doing (showing, switched off, Discord isn't running, or an error). It only works once the server has the Discord bot set up, because it uses that application.

## 4. Security

- The server code holds the server's address and a secret. Without it, you can't create projects.
- Without a project's code, you can't join that project or even see that it exists. Wrong codes are refused and logged. After 20 wrong codes in 10 minutes from one internet address, the server refuses that address for 10 minutes, so codes can't be guessed.
- The server says who sent each edit and each chat message, so nobody can post under someone else's name.
- Updates are only accepted from a server that proves it knows your server code (or project code), and the list of files is signed for your connection, so nobody on the network in between can swap in other files. They're never older than what you have, they only contain ReaSync's own files, and you approve each one.
- Only files inside the session folder are ever sent or received. A single file can be at most 16 GB, and nothing is received when it would leave less than 2 GB free on the disk.
- The dashboard needs a password and is opened to your home network only.
- **Encrypted (1.4.0+):** edits, chat, audio and updates travel over TLS between your PC and the server. The server makes its own certificate, so there's nothing to set up or buy. It isn't checked against a certificate authority. Instead, every code you prove is tied to the certificate your PC saw, so someone in the middle with their own certificate can't log in with your proof and gets nothing. Once your PC has seen that a server encrypts, it only ever talks to that server encrypted. Older clients still connect unencrypted until they update. **Test connection** in Settings says whether your connection is encrypted.

---

## 5. Updates

Every ReaSync version is published as a release on GitHub (https://github.com/Jcdowen/reasync/releases). The web dashboard's *Update ReaSync* section shows the version the server runs and checks GitHub for a newer one. When there is one, click **Upgrade to x.y.z**. The server:
- downloads that release's `ReaSync-x.y.z.zip` from GitHub over HTTPS, and checks it: only a higher version, the versions inside must match, the Python files must be valid, and only ReaSync's own file names are taken (nothing else in the zip is written anywhere);
- installs it, restarts itself on the new version (if the zip has the server files), and offers it at once to everyone connected.

If a new server version won't start, the next restart sets it aside (`/var/lib/reasync/server.failed-x.y.z`) and goes back to the one before. Running the installer again still works too. A newer installed version always wins over an uploaded one.

People get updates in two places:
- **The launcher window:** *Update available: ReaSync 1.x* with an **Update now** button. It checks when it opens, every 10 minutes, and when you click **Check for updates**. This works even if ReaSync in REAPER can't start. If ReaSync is running in REAPER, it restarts on the new version and your project stays open.
- **The ReaSync window in REAPER:** **Update & restart**.

**The files always come from GitHub, never from the server.** The server only tells everyone which version it's on (signed, so nobody in between can change it). Each PC then downloads that version's official release from GitHub over HTTPS, takes only ReaSync's own files out of it, and checks that it really is that version. So the release must be on GitHub before anyone can update. If Python on your PC can't check GitHub's certificate (*certificate verify failed*), ReaSync downloads it with Windows' own curl instead, which checks it too. Updates only ever go to a higher version number. Old files are kept in `.reasync_backup`. In Program Files, Windows asks for permission.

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
- **Your PC** (`<REAPER resource path>\ReaSync\logs\`): `reasync-*.log` for the REAPER side, `bridge-*.log` for the network side and `launcher-*.log`. The launcher's **Log** tab shows all three.
- **The server** (`/var/lib/reasync/logs/`): its own log, also available through `sudo reasync log`.

Errors don't stop ReaSync. They're logged with full details and reported to the server log, and everyone in the project sees *"Bob hit an error…"*.

## Troubleshooting
- **"The server doesn't know this project code"**: the code was mistyped, or the project was made on a different server. Check the server code in the launcher.
- **Can't connect**: press **Test connection** for that server in the launcher's Settings: it says which step fails and what to do.
- **Can't connect from outside**: check that TCP 9340 is forwarded to the Ubuntu box. Inside your home network, the server's LAN IP works: put it in the launcher's *Address override* setting.
- **Your public IP changed**: everyone can keep their codes. Put your DDNS name or new IP in the launcher's *Address override* setting, or reinstall the server with `--advertise` and hand out the new server code.
- **"Bridge not running"** in REAPER: open the project from the launcher, which starts the bridge.
