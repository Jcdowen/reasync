-- ReaSync: Rehearsal window (opened by ReaSync; docked by default).
-- A switch per track: while rehearsal is ON, what you record or change on that track
-- stays on your computer. Record-armed tracks are listed first.
local dir = debug.getinfo(1, "S").source:match("^@?(.*[\\/])") or ""
local PN = dofile(dir .. "reasync_panel.lua")
local r = reaper
PN.open("rehearsal", "ReaSync rehearsal", 1, 700, 360)
local scroll = 0
local wish = {}   -- track guid -> what I clicked, until ReaSync confirms
REASYNC_PANEL = {}
local function toggle(g, on)
  wish[g] = { on = on, t = r.time_precise() }
  PN.cmd({ cmd = "rehearsal", g = g, on = on })
end
REASYNC_PANEL.toggle = toggle

local function draw(s, click, ch)
  local P = PN.P
  local tracks = s.tracks or {}
  local list = {}
  for _, t in ipairs(tracks) do if t.armed then list[#list + 1] = t end end
  for _, t in ipairs(tracks) do if not t.armed then list[#list + 1] = t end end
  gfx.set(0.6, 0.75, 0.95); gfx.x, gfx.y = P(12), P(8)
  gfx.drawstr("Rehearsal - your takes on a track stay with you until you switch it off")
  local top = P(8) + gfx.texth + P(8)
  if s.tcp_note then gfx.set(0.95, 0.75, 0.35); gfx.x, gfx.y = P(12), top; gfx.drawstr(s.tcp_note); top = top + gfx.texth + P(6) end
  local colw = P(400)
  local cols = math.max(1, math.floor((gfx.w - P(12)) / colw))
  colw = math.floor((gfx.w - P(12)) / cols)
  local rowh = P(30)
  local nrows = math.ceil(#list / cols)
  local maxs = math.max(0, nrows * rowh - (gfx.h - top - P(6)))
  if gfx.mouse_wheel ~= 0 then scroll = scroll - gfx.mouse_wheel / 120 * rowh; gfx.mouse_wheel = 0 end
  scroll = math.max(0, math.min(scroll, maxs))
  local now = r.time_precise()
  for i, t in ipairs(list) do
    local c, row = (i - 1) % cols, (i - 1) // cols
    local x, y = P(12) + c * colw, top + row * rowh - scroll
    if y >= top - 1 and y + rowh <= gfx.h + 1 then
      local w_ = wish[t.g]
      if w_ and (w_.on == t.on or now - w_.t > 3) then wish[t.g] = nil; w_ = nil end
      local on = w_ and w_.on or t.on
      if t.armed then gfx.set(1, 0.4, 0.4) else gfx.set(0.86, 0.86, 0.9) end
      local label = (t.armed and "\xE2\x97\x8F " or "") .. string.format("%d. %s", t.i, t.name)
      local bw = P(150)
      local held = (on and (t.held or 0) > 0) and string.format("  (%d held)", t.held) or ""
      while label ~= "" and gfx.measurestr(label .. held) > colw - bw - P(20) do label = label:sub(1, -2) end
      gfx.x, gfx.y = x, y + P(5); gfx.drawstr(label)
      if held ~= "" then gfx.set(0.5, 0.7, 1); gfx.drawstr(held) end
      if PN.button(x + colw - bw - P(14), y, bw, P(24), on and "Rehearsal: ON" or "Rehearsal: off", click, on) then
        toggle(t.g, not on)
      end
    end
  end
  if #list == 0 then gfx.set(0.55, 0.55, 0.6); gfx.x, gfx.y = P(12), top; gfx.drawstr("No tracks yet") end
end

PN.run(draw)
