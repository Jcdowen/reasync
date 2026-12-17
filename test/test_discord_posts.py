import os as _os
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""Discord: one post per project. Archived posts count, the oldest of several is kept, and two channel
updates never run at once (that made two posts for one project). Runs on any OS (no gateway, no IPC)."""
import asyncio, json, sys, tempfile, time, types
from pathlib import Path
sys.path.insert(0, APP)
import reasync_discord as rd
import reasync_bridge as rb

class FakeDiscord:
    def __init__(self):
        self.threads = {}   # id -> {name, archived, owner}
        self.n = 1000
        self.calls = []
        self.files = []
    async def rest(self, method, path, body=None, files=None):
        self.calls.append((method, path))
        if files:
            self.files.append((method, path, body, files))
        await asyncio.sleep(0.01)
        if method == "GET" and path == "/guilds/9/threads/active":
            return 200, {"threads": [dict(id=k, name=v["name"], parent_id="5", owner_id=v["owner"]) for k, v in self.threads.items() if not v["archived"]]}
        if method == "GET" and path.startswith("/channels/5/threads/archived/public"):
            return 200, {"threads": [dict(id=k, name=v["name"], parent_id="5", owner_id=v["owner"],
                                          thread_metadata={"archive_timestamp": "2026-12-16T10:00:00"})
                                     for k, v in self.threads.items() if v["archived"]], "has_more": False}
        if method == "POST" and path == "/channels/5/threads":
            await asyncio.sleep(0.1)   # (Discord takes a moment: plenty of time for a second update to start)
            self.n += 1; tid = str(self.n)
            btn = body["message"]["components"][0]["components"][0]
            pid = str(rb.parse_project_code(rb.parse_open_link(btn["url"])["project"])[0])
            self.threads[tid] = {"name": body["name"], "archived": False, "owner": "77", "pid": pid, "btn": btn}
            return 201, {"id": tid, "message": {"id": tid}}
        if method == "GET" and path.startswith("/channels/") and "/messages" in path:
            t = self.threads.get(path.split("/")[2])
            if not t: return 404, {}
            return 200, [{"id": path.split("/")[2], "author": {"id": t["owner"]}, "embeds": [{}],
                          "components": [{"components": [t.get("btn") or {"custom_id": f"join:{t.get('pid')}"}]}] if t.get("pid") else []}]
        if method == "DELETE" and path.startswith("/channels/"):
            self.threads.pop(path.split("/")[2], None); return 204, None
        if method == "PATCH":
            return 200, {}
        return 404, {}

def bot(fake, projects):
    tmp = Path(tempfile.mkdtemp())
    srv = types.SimpleNamespace(data=tmp, projects=projects, code_for=lambda p: rb.make_project_code(p.id, bytes(16)),
                                server_code=lambda: rb.make_server_code("1.2.3.4", 9340, bytes(16)))
    b = rd.DiscordBot(srv, lambda *a: None)
    b.cfg.update(channel="5", token="x"); b.state, b.guild_id, b.bot_user, b.forum = "online", "9", "77", True
    b.rest = fake.rest
    b.project_embed = lambda p: {"title": p.name}
    return b

def proj(i, name, state=None, folder=None):
    folder = Path(folder or tempfile.mkdtemp())
    return types.SimpleNamespace(id=i, name=name, meta={}, state=state or {"tracks": {}, "items": {}},
                                 last_change=None, folder=folder, media=folder / "media")
ok = []
async def main():
    # 1. two updates at once: still one post
    f = FakeDiscord(); b = bot(f, {1: proj(1, "Chiron Beta Prime")})
    await asyncio.gather(b.sync_channel(), b.sync_channel(), b.sync_channel())
    names = [t["name"] for t in f.threads.values()]
    ok.append((f"three updates at once make one post ({len(names)})", names == ["Chiron Beta Prime"]))
    # 2. three projects share a title (it happens): the bot forgot all three posts - each gets its own back
    C = "Chiron Beta Prime"
    f = FakeDiscord(); f.threads = {"500": {"name": C, "archived": True, "owner": "77", "pid": "12"},
                                    "501": {"name": C, "archived": False, "owner": "77", "pid": "13"},
                                    "502": {"name": C, "archived": False, "owner": "77", "pid": "14"}}
    b = bot(f, {12: proj(12, C), 13: proj(13, C), 14: proj(14, C)})
    await b.sync_channel()
    got = {k: v["thread"] for k, v in b.cfg["threads"].items()}
    ok.append((f"three projects with one title keep their own posts {got}", got == {"12": "500", "13": "501", "14": "502"} and len(f.threads) == 3))
    # 3. a second post for a project that has one goes; a person's post with the same title stays
    f = FakeDiscord(); f.threads = {"500": {"name": C, "archived": True, "owner": "77", "pid": "12"},
                                    "900": {"name": C, "archived": False, "owner": "77", "pid": "12"},
                                    "600": {"name": C, "archived": False, "owner": "someone"}}
    b = bot(f, {12: proj(12, C)})
    b.cfg["threads"] = {"12": {"thread": "500", "message": "500", "name": C}}
    await b.reconcile({"12": b.srv.projects[12]})
    ok.append(("a second post for the same project is deleted; a person's post is left alone",
               sorted(f.threads) == ["500", "600"] and b.cfg["threads"]["12"]["thread"] == "500"))
    # 4. a forgotten archived post isn't made again
    f = FakeDiscord(); f.threads = {"500": {"name": "Kokomo", "archived": True, "owner": "77", "pid": "2"}}
    b = bot(f, {2: proj(2, "Kokomo")})
    await b.sync_channel()
    ok.append(("an archived post the bot forgot is used, not made again", sorted(f.threads) == ["500"] and b.cfg["threads"]["2"]["thread"] == "500"))
    # 4b. a post made with the Open project button (1.4.6) is found again by the project code in its link
    f = FakeDiscord(); pr = {3: proj(3, "Linked")}; b = bot(f, pr)
    await b.sync_channel()
    first = dict(b.cfg["threads"]); b.cfg["threads"] = {}; b.posted.clear(); b.reconciled = 0
    await b.sync_channel()
    btn = f.threads[first["3"]["thread"]]["btn"]
    ok.append(("a post's Open project button links to the project (codes after the #), and the post is found again by it",
               btn["style"] == 5 and btn["url"].startswith(rb.OPEN_PAGE + "#")
               and rb.parse_open_link(btn["url"])["project"] == rb.make_project_code(3, bytes(16))
               and len(f.threads) == 1 and b.cfg["threads"]["3"]["thread"] == first["3"]["thread"]))
    # 5. the arrangement picture: attached to the post, drawn again only when the arrangement changes
    import wave
    d = Path(tempfile.mkdtemp()); (d / "media").mkdir()
    with wave.open(str(d / "media" / "vox.wav"), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
        w.writeframes(b"".join(int(20000 * ((i // 40) % 2 * 2 - 1)).to_bytes(2, "little", signed=True) for i in range(80000)))
    st = {"tracks": {"T1": {"guid": "T1", "idx": 0, "name": "Vox", "color": 0x1000000 | 0xC4C42E, "depth": 0}},
          "items": {"I1": {"track": "T1", "pos": 2, "len": 8, "kind": "audio", "path": "C:/x/vox.wav", "soffs": 0, "rate": 1}},
          "markers": {}}
    f = FakeDiscord(); pr = proj(7, "Pic Song", st, d); b = bot(f, {7: pr})
    pr.last_change = time.time() - 60
    await b.sync_channel()
    png = f.files[0][3][0][1] if f.files else b""
    ok.append(("a project's post gets a picture of its arrangement (a PNG, 1280 wide)",
               len(f.files) == 1 and png[:4] == b"\x89PNG" and int.from_bytes(png[16:20], "big") == 1280
               and f.files[0][2]["attachments"][0]["filename"] == "arrangement.png"))
    ok.append(("...with a waveform cache kept beside the project", (d / "peaks" / "vox.wav.peaks").exists()))
    b.posted.clear(); await b.sync_channel()
    ok.append(("nothing changed: it isn't sent again", len(f.files) == 1))
    st["items"]["I1"]["pos"] = 4; pr.last_change = time.time()
    b.preview_at["7"] = 0; b.posted.clear(); await b.sync_channel()     # (as if the last picture was long ago)
    b.preview_at["7"] = time.time()                                      # (...and now as if it was just sent)
    ok.append(("just changed: it waits for things to go quiet", len(f.files) == 1))
    pr.last_change = time.time() - 60; b.posted.clear(); await b.sync_channel()
    ok.append(("...and at most one picture every 2 minutes per project", len(f.files) == 1))
    b.preview_at.clear(); b.posted.clear(); await b.sync_channel()
    ok.append(("after that, the new arrangement is sent", len(f.files) == 2))
    f2 = FakeDiscord(); b2 = bot(f2, {8: proj(8, "Empty")}); await b2.sync_channel()
    ok.append(("a project with no tracks gets no picture", not f2.files))
    # the upload itself: multipart, the PNG as files[0], the attachment list as payload_json
    import email, http.server, threading
    got = {}
    class Catch(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_PATCH(self):
            got["ct"] = self.headers["Content-Type"]; got["raw"] = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")
    srv = http.server.HTTPServer(("127.0.0.1", 0), Catch); threading.Thread(target=srv.handle_request, daemon=True).start()
    old_api = rd.API; rd.API = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        code, _ = await asyncio.get_running_loop().run_in_executor(None, b._http, "PATCH", "/channels/1/messages/1",
                                                                   {"attachments": [{"id": 0, "filename": "arrangement.png"}]},
                                                                   [("arrangement.png", png)])
    finally:
        rd.API = old_api
    msg = email.message_from_bytes(b"Content-Type: " + got.get("ct", "").encode() + b"\r\n\r\n" + got.get("raw", b""))
    parts = {pt.get_param("name", header="content-disposition"): pt for pt in msg.get_payload()} if msg.is_multipart() else {}
    ok.append(("the upload is a proper multipart request (payload_json + files[0] = the PNG)",
               code == 200 and json.loads(parts["payload_json"].get_payload(decode=True))["attachments"][0]["id"] == 0
               and parts["files[0]"].get_payload(decode=True) == png and parts["files[0]"].get_filename() == "arrangement.png"))
asyncio.run(main())
for k, v in ok: print("PASS" if v else "FAIL", k)
print(f"{sum(v for _, v in ok)}/{len(ok)} passed")
sys.exit(0 if all(v for _, v in ok) else 1)
