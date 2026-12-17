import os as _os
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""Discord: one post per project. Archived posts count, the oldest of several is kept, and two channel
updates never run at once (that made two posts for one project). Runs on any OS (no gateway, no IPC)."""
import asyncio, json, sys, tempfile, types
from pathlib import Path
sys.path.insert(0, APP)
import reasync_discord as rd

class FakeDiscord:
    def __init__(self):
        self.threads = {}   # id -> {name, archived, owner}
        self.n = 1000
        self.calls = []
    async def rest(self, method, path, body=None):
        self.calls.append((method, path))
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
            pid = body["message"]["components"][0]["components"][0]["custom_id"][5:]
            self.threads[tid] = {"name": body["name"], "archived": False, "owner": "77", "pid": pid}
            return 201, {"id": tid, "message": {"id": tid}}
        if method == "GET" and path.startswith("/channels/") and "/messages" in path:
            t = self.threads.get(path.split("/")[2])
            if not t: return 404, {}
            return 200, [{"id": path.split("/")[2], "author": {"id": t["owner"]}, "embeds": [{}],
                          "components": [{"components": [{"custom_id": f"join:{t.get('pid')}"}]}] if t.get("pid") else []}]
        if method == "DELETE" and path.startswith("/channels/"):
            self.threads.pop(path.split("/")[2], None); return 204, None
        if method == "PATCH":
            return 200, {}
        return 404, {}

def bot(fake, projects):
    tmp = Path(tempfile.mkdtemp())
    srv = types.SimpleNamespace(data=tmp, projects=projects)
    b = rd.DiscordBot(srv, lambda *a: None)
    b.cfg.update(channel="5", token="x"); b.state, b.guild_id, b.bot_user, b.forum = "online", "9", "77", True
    b.rest = fake.rest
    b.project_embed = lambda p: {"title": p.name}
    return b

def proj(i, name): return types.SimpleNamespace(id=i, name=name, meta={})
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
asyncio.run(main())
for k, v in ok: print("PASS" if v else "FAIL", k)
print(f"{sum(v for _, v in ok)}/{len(ok)} passed")
sys.exit(0 if all(v for _, v in ok) else 1)
