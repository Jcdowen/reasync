-- ReaSync: Chat & progress window (opened by ReaSync; docked by default).
-- Left: sync progress, who's recording, people. Right: chat. When it's a hidden
-- dock tab and a message arrives, the tab's title flashes.
local dir = debug.getinfo(1, "S").source:match("^@?(.*[\\/])") or ""
local PN = dofile(dir .. "reasync_panel.lua")
local r = reaper
PN.open("chat", "ReaSync chat", 1, 900, 360)
local input, focus = "", false
local chat_scroll, left_scroll = 0, 0
local flash_until, seen_n, last_title, read_sent = 0, nil, nil, 0
REASYNC_PANEL = { }

local function send()
  local text = input:gsub("^%s+", ""):gsub("%s+$", "")
  if text == "" then return end
  PN.cmd({ cmd = "chat", text = text:sub(1, 500) })
  input = ""
  chat_scroll = 0
end

local function key(ch)
  if ch == 13 then send()
  elseif ch == 27 then focus = false
  elseif ch == 8 then
    local cut = #input
    while cut > 0 and (input:byte(cut) & 0xC0) == 0x80 do cut = cut - 1 end
    input = input:sub(1, math.max(cut - 1, 0))
  elseif ch == 22 and r.CF_GetClipboard then
    input = (input .. (r.CF_GetClipboard() or ""):gsub("[\r\n]+", " ")):sub(1, 500)
  elseif (ch >= 32 and ch < 127) or (ch >= 160 and ch < 256) then
    input = (input .. utf8.char(ch)):sub(1, 500)
  elseif ch >= 0x75000000 and ch < 0x76000000 then
    local cp = ch - 0x75000000
    if cp >= 32 and cp < 0x110000 then input = (input .. utf8.char(cp)):sub(1, 500) end
  end
end
REASYNC_PANEL.key = key
REASYNC_PANEL.focus = function(on) focus = on end
REASYNC_PANEL.input = function() return input end
REASYNC_PANEL.copy_mix = function(user) PN.cmd({ cmd = "copy_mix", user = user }) end

local function set_title(t)
  if t ~= last_title then last_title = t; gfx.init(t) end
end

local function draw(s, click, ch)
  local P = PN.P
  if focus and ch > 0 then key(ch) end
  local flags = PN.flags()
  local visible, focused = (flags & 4) ~= 0, (flags & 2) ~= 0
  local unread = tonumber(s.unread) or 0
  local now = r.time_precise()
  if seen_n and #(s.chat or {}) > seen_n and unread > 0 then flash_until = now + 4 end
  seen_n = #(s.chat or {})
  -- the dock tab: flashes while there's something unread and you can't see it
  if unread > 0 and not visible then
    set_title((math.floor(now * 2) % 2 == 0) and string.format("\xE2\x97\x8F %d NEW - ReaSync chat", unread) or "ReaSync chat")
  else
    set_title(unread > 0 and string.format("ReaSync chat (%d new)", unread) or "ReaSync chat")
  end
  local split = gfx.w >= P(760)
  local lx, lw = P(12), split and math.floor(gfx.w * 0.42) - P(18) or gfx.w - P(24)
  local cx = split and math.floor(gfx.w * 0.42) + P(6) or P(12)
  local cw = split and gfx.w - cx - P(12) or gfx.w - P(24)
  local ctop = split and P(8) or math.floor(gfx.h * 0.45)
  local mx, my = gfx.mouse_x, gfx.mouse_y
  local over_chat = mx >= cx and mx < cx + cw and my >= ctop and my < gfx.h

  -- left: progress and people
  local L = PN.column(lx, P(8), lw, split and gfx.h - P(6) or ctop - P(8), left_scroll)
  if s.live then L.line("\xE2\x97\x8F LIVE - " .. tostring(s.project or "") .. "  (" .. tostring(s.others or 0) .. " others)", 1, 0.45, 0.45)
  else L.line("OFFLINE - not syncing", 0.7, 0.7, 0.75) end
  for _, t in ipairs(s.progress or {}) do
    local c = t.col or {}
    L.line(t.text, c[1], c[2], c[3])
    if t.frac and L.visible(P(5)) then
      gfx.set(0.22, 0.22, 0.26); gfx.rect(lx, L.y - P(4), lw, P(4), 1)
      gfx.set(0.35, 0.65, 1); gfx.rect(lx, L.y - P(4), math.floor(lw * t.frac), P(4), 1)
      L.gap(3)
    end
  end
  for _, rr in ipairs(s.recording or {}) do
    local blink = (math.floor(now * 2) % 2 == 0) and 1 or 0.55
    L.line(rr, blink, 0.25, 0.25)
  end
  L.gap(4)
  L.line(#(s.people or {}) > 0 and "People" or "People - nobody else here yet", 0.6, 0.75, 0.95)
  for _, p in ipairs(s.people or {}) do
    if L.visible() then
      local cr, cg, cb = PN.parse_hex(p.color)
      gfx.set(cr or 0.5, cg or 0.5, cb or 0.5); gfx.rect(lx, L.y + P(2), P(11), gfx.texth - P(3), 1)
    end
    if L.visible(P(22)) and PN.button(lx + lw - P(96), L.y - P(2), P(96), gfx.texth + P(4), "Copy mix", click) then
      PN.cmd({ cmd = "copy_mix", user = p.name })   -- their own faders/pans/mutes become yours
    end
    if p.rec then L.line(p.line, 1, 0.4, 0.4, P(18)) else L.line(p.line, 0.88, 0.88, 0.9, P(18)) end
    if p.reh then L.line(p.reh, 0.5, 0.7, 1, P(30)) end
    if p.sync then local c = p.sync_col or {}; L.line(p.sync, c[1], c[2], c[3], P(30)) end
    if p.last then L.line(p.last, 0.6, 0.6, 0.65, P(30)) end
  end
  if #(s.feed or {}) > 0 then
    L.gap(4); L.line("Recent", 0.6, 0.75, 0.95)
    for _, f in ipairs(s.feed) do L.line(f, 0.6, 0.6, 0.65, P(8)) end
  end
  local lh = L.height()
  if split then gfx.set(0.3, 0.3, 0.34); gfx.line(cx - P(8), P(8), cx - P(8), gfx.h - P(8)) end

  -- right: chat
  local head_flash = now < flash_until and (math.floor(now * 4) % 2 == 0)
  if head_flash then gfx.set(0.75, 0.45, 0.1); gfx.rect(cx - P(4), ctop - P(2), cw + P(8), gfx.texth + P(6), 1) end
  gfx.set(0.6, 0.75, 0.95); gfx.x, gfx.y = cx, ctop
  gfx.drawstr(unread > 0 and string.format("Chat  (%d new)", unread) or "Chat")
  local bh = gfx.texth + P(10)
  local box_y = gfx.h - bh - P(8)
  local area_top, area_bot = ctop + gfx.texth + P(8), box_y - P(6)
  -- messages, newest at the bottom; the wheel scrolls back
  local rows = {}
  for _, m in ipairs(s.chat or {}) do
    local head = os.date("%H:%M", math.floor(m.t or 0)) .. "  " .. tostring(m.who) .. ":"
    local hw = gfx.measurestr(head) + P(8)
    local lines = PN.wrap(m.text or "", cw - hw)
    if #lines == 0 then lines = { "" } end
    for k, ln in ipairs(lines) do rows[#rows + 1] = { head = k == 1 and head or nil, hw = hw, text = ln, color = m.color } end
  end
  local lh_ = gfx.texth + P(3)
  local fit = math.max(1, math.floor((area_bot - area_top) / lh_))
  chat_scroll = math.max(0, math.min(chat_scroll, math.max(0, #rows - fit)))
  local last = #rows - chat_scroll
  local first = math.max(1, last - fit + 1)
  local yy = area_bot - (last - first + 1) * lh_
  if #rows == 0 then gfx.set(0.55, 0.55, 0.6); gfx.x, gfx.y = cx, area_top; gfx.drawstr("No messages yet - say hi below") end
  for i = first, last do
    local row = rows[i]
    if row.head then
      local cr, cg, cb = PN.parse_hex(row.color)
      gfx.set(cr or 0.8, cg or 0.8, cb or 0.8); gfx.x, gfx.y = cx, yy; gfx.drawstr(row.head)
    end
    gfx.set(0.92, 0.92, 0.94); gfx.x, gfx.y = cx + row.hw, yy; gfx.drawstr(row.text)
    yy = yy + lh_
  end
  if chat_scroll > 0 then gfx.set(0.5, 0.6, 0.8); gfx.x, gfx.y = cx + cw - gfx.measurestr("v newer v"), area_bot - lh_; gfx.drawstr("v newer v") end
  -- input box
  local bxw = cw - P(86)
  gfx.set(focus and 0.2 or 0.16, focus and 0.22 or 0.16, focus and 0.28 or 0.19); gfx.rect(cx, box_y, bxw, bh, 1)
  gfx.set(focus and 0.5 or 0.3, focus and 0.6 or 0.3, focus and 0.9 or 0.35); gfx.rect(cx, box_y, bxw, bh, 0)
  local shown = input
  while shown ~= "" and gfx.measurestr(shown) > bxw - P(16) do shown = shown:sub(2) end
  gfx.x, gfx.y = cx + P(6), box_y + P(5)
  if input == "" and not focus then gfx.set(0.5, 0.5, 0.55); gfx.drawstr("Type a message... (Enter sends)")
  else
    gfx.set(0.95, 0.95, 0.95); gfx.drawstr(shown)
    if focus and (now * 2) % 2 < 1.2 then gfx.drawstr("|") end
  end
  if PN.button(cx + bxw + P(6), box_y, P(80), bh, "Send", click, input ~= "") then send() end
  if click then focus = mx >= cx and mx < cx + bxw and my >= box_y and my < box_y + bh end
  -- mouse wheel: chat or the left column, whichever it's over
  if gfx.mouse_wheel ~= 0 then
    if over_chat then chat_scroll = chat_scroll + gfx.mouse_wheel // 40
    else left_scroll = left_scroll - gfx.mouse_wheel / 120 * P(40) end
    gfx.mouse_wheel = 0
  end
  local lmax = math.max(0, lh - ((split and gfx.h or ctop) - P(14)))
  left_scroll = math.max(0, math.min(left_scroll, lmax))
  -- seen: you're looking at it
  if unread > 0 and visible and (focused or over_chat or focus) and now - read_sent > 1 then
    read_sent = now
    PN.cmd({ cmd = "chat_read" })
  end
end

PN.run(draw)
