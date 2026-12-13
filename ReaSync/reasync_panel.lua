-- ReaSync panels: shared code for the "Chat & progress" and "Rehearsal" windows.
-- Each panel is its own small script (REAPER gives one window per script). The main
-- ReaSync script writes what to show into ui_state.json; panels send commands back as
-- files in ui_cmd/. Loaded with dofile() by the panel scripts.
local r = reaper
local PN = {}
local json = {}
local ARR = {}
function json.array(t) return setmetatable(t or {}, ARR) end

local escmap = { ['"'] = '\\"', ['\\'] = '\\\\', ['\b'] = '\\b', ['\f'] = '\\f',
                 ['\n'] = '\\n', ['\r'] = '\\r', ['\t'] = '\\t' }
local function esc_str(s)
  return '"' .. (s:gsub('[%c"\\]', function(c)
    return escmap[c] or string.format("\\u%04x", c:byte())
  end)) .. '"'
end

local function enc(v, out)
  local t = type(v)
  if t == "nil" then out[#out + 1] = "null"
  elseif t == "boolean" then out[#out + 1] = v and "true" or "false"
  elseif t == "number" then
    if v ~= v or v == math.huge or v == -math.huge then out[#out + 1] = "0"
    elseif math.type(v) == "integer" then out[#out + 1] = string.format("%d", v)
    elseif v == math.floor(v) and math.abs(v) < 1e15 then out[#out + 1] = string.format("%d", math.floor(v))
    else out[#out + 1] = string.format("%.17g", v) end
  elseif t == "string" then out[#out + 1] = esc_str(v)
  elseif t == "table" then
    if getmetatable(v) == ARR or v[1] ~= nil then
      out[#out + 1] = "["
      for i = 1, #v do
        if i > 1 then out[#out + 1] = "," end
        enc(v[i], out)
      end
      out[#out + 1] = "]"
    else
      local keys = {}
      for k in pairs(v) do keys[#keys + 1] = k end
      table.sort(keys)
      out[#out + 1] = "{"
      for i, k in ipairs(keys) do
        if i > 1 then out[#out + 1] = "," end
        out[#out + 1] = esc_str(tostring(k)); out[#out + 1] = ":"
        enc(v[k], out)
      end
      out[#out + 1] = "}"
    end
  end
end
function json.encode(v) local out = {}; enc(v, out); return table.concat(out) end

local unesc = { b = "\b", f = "\f", n = "\n", r = "\r", t = "\t", ['"'] = '"', ["\\"] = "\\", ["/"] = "/" }
function json.decode(s)
  local pos = 1
  local function ws() pos = s:find("[^ \t\r\n]", pos) or (#s + 1) end
  local function str()
    if s:sub(pos, pos) ~= '"' then error("expected string at " .. pos) end
    pos = pos + 1
    local buf = {}
    while true do
      local c = s:sub(pos, pos)
      if c == "" then error("unterminated string") end
      if c == '"' then pos = pos + 1; break end
      if c == "\\" then
        local e = s:sub(pos + 1, pos + 1)
        if e == "u" then
          local cp = tonumber(s:sub(pos + 2, pos + 5), 16) or 63
          pos = pos + 6
          if cp >= 0xD800 and cp <= 0xDBFF and s:sub(pos, pos + 1) == "\\u" then
            local lo = tonumber(s:sub(pos + 2, pos + 5), 16)
            if lo and lo >= 0xDC00 and lo <= 0xDFFF then
              cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00); pos = pos + 6
            end
          end
          buf[#buf + 1] = utf8.char(cp)
        else
          buf[#buf + 1] = unesc[e] or e; pos = pos + 2
        end
      else
        local nxt = s:find('["\\]', pos)
        if not nxt then error("unterminated string") end
        buf[#buf + 1] = s:sub(pos, nxt - 1); pos = nxt
      end
    end
    return table.concat(buf)
  end
  local val
  function val()
    ws()
    local c = s:sub(pos, pos)
    if c == "{" then
      pos = pos + 1; local t = {}; ws()
      if s:sub(pos, pos) == "}" then pos = pos + 1; return t end
      while true do
        ws(); local k = str(); ws()
        if s:sub(pos, pos) ~= ":" then error("expected : at " .. pos) end
        pos = pos + 1
        t[k] = val(); ws()
        local d = s:sub(pos, pos); pos = pos + 1
        if d == "}" then return t elseif d ~= "," then error("expected , or } at " .. pos) end
      end
    elseif c == "[" then
      pos = pos + 1; local t = json.array({}); ws()
      if s:sub(pos, pos) == "]" then pos = pos + 1; return t end
      while true do
        t[#t + 1] = val(); ws()
        local d = s:sub(pos, pos); pos = pos + 1
        if d == "]" then return t elseif d ~= "," then error("expected , or ] at " .. pos) end
      end
    elseif c == '"' then return str()
    elseif s:sub(pos, pos + 3) == "true" then pos = pos + 4; return true
    elseif s:sub(pos, pos + 4) == "false" then pos = pos + 5; return false
    elseif s:sub(pos, pos + 3) == "null" then pos = pos + 4; return nil
    else
      local num = s:match("^-?%d+%.?%d*[eE]?[-+]?%d*", pos)
      if not num or num == "" then error("bad json at " .. pos) end
      pos = pos + #num
      return tonumber(num)
    end
  end
  return val()
end
PN.json = json

PN.BASE = r.GetResourcePath():gsub("\\", "/") .. "/ReaSync"
local function read_file(p)
  local f = io.open(p, "rb"); if not f then return nil end
  local d = f:read("a"); f:close(); return d
end
local function write_atomic(path, data)
  local tmp = path .. ".tmp"
  local f = io.open(tmp, "wb"); if not f then return end
  f:write(data); f:close()
  if not os.rename(tmp, path) then os.remove(path); os.rename(tmp, path) end
end
PN.read_file = read_file

-- send a command to the main ReaSync script
local cmd_n = 0
function PN.cmd(t)
  cmd_n = cmd_n + 1
  r.RecursiveCreateDirectory(PN.BASE .. "/ui_cmd", 0)
  write_atomic(string.format("%s/ui_cmd/%s-%012d-%04d.json", PN.BASE, PN.key, math.floor(r.time_precise() * 1000), cmd_n),
               json.encode(t))
end

function PN.parse_hex(hex)
  local a, b, c = tostring(hex or ""):match("^#?(%x%x)(%x%x)(%x%x)$")
  if a then return tonumber(a, 16) / 255, tonumber(b, 16) / 255, tonumber(c, 16) / 255 end
end

-- window: docked by default, remembers where you put it
function PN.open(key, title, default_dock, w, h)
  PN.key, PN.title = key, title
  local saved = tonumber(r.GetExtState("ReaSync", "dock_" .. key))
  PN.dock = saved or default_dock
  gfx.ext_retina = 1
  gfx.init(title, w, h, PN.dock)
  PN.zoom, PN.S = 1, 1
  PN.last_cap, PN.state, PN.state_raw, PN.next_read, PN.next_alive = 0, nil, nil, 0, 0
  PN.started = os.time()
  PN.scale()
end
function PN.P(v) return math.floor(v * PN.S + 0.5) end
function PN.scale()
  local dpi = (gfx.ext_retina and gfx.ext_retina > 0) and gfx.ext_retina or 1
  PN.S = dpi * (PN.zoom or 1)
  gfx.setfont(1, "Arial", PN.P(15))
  gfx.setfont(2, "Arial", PN.P(11))
end

function PN.button(x, y, w, h, label, click, on)
  local mx, my = gfx.mouse_x, gfx.mouse_y
  local hover = mx >= x and mx < x + w and my >= y and my < y + h
  if on then gfx.set(0.22, 0.42, 0.32) else gfx.set(0.24, 0.24, 0.28) end
  if hover then gfx.set(gfx.r + 0.06, gfx.g + 0.06, gfx.b + 0.06) end
  gfx.rect(x, y, w, h, 1)
  gfx.set(0.92, 0.92, 0.92)
  local tw, th = gfx.measurestr(label)
  gfx.x, gfx.y = x + (w - tw) / 2, y + (h - th) / 2
  gfx.drawstr(label)
  return click and hover
end

-- a scrolling column: lines outside it aren't drawn
function PN.column(x, top, w, bottom, scroll)
  local c = { x = x, top = top, w = w, bottom = bottom, y = top - (scroll or 0) }
  function c.visible(hh) return c.y >= c.top - 1 and c.y + (hh or gfx.texth) <= c.bottom + 1 end
  function c.line(txt, rr, gg, bb, indent)
    if c.visible() then
      gfx.set(rr or 0.85, gg or 0.85, bb or 0.85); gfx.x, gfx.y = c.x + (indent or 0), c.y; gfx.drawstr(txt)
    end
    c.y = c.y + gfx.texth + PN.P(5)
  end
  function c.gap(n) c.y = c.y + PN.P(n or 6) end
  function c.height() return c.y - c.top + (scroll or 0) end
  return c
end

function PN.wrap(text, width)
  local out, cur = {}, ""
  for word in tostring(text):gmatch("%S+") do
    local try = cur == "" and word or (cur .. " " .. word)
    if gfx.measurestr(try) > width and cur ~= "" then out[#out + 1] = cur; cur = word else cur = try end
  end
  if cur ~= "" then out[#out + 1] = cur end
  return out
end

-- window flags: 2 = has keyboard focus, 4 = visible (not a hidden dock tab)
function PN.flags()
  local f = gfx.getchar(65536)
  if not f or f < 0 then return 7 end
  if (f & 1) == 0 then return 7 end   -- (older REAPER: unknown, assume visible)
  return f
end

-- one pass of the panel's loop; draw(state, click, ch) does the drawing. Returns false to stop.
function PN.step(draw)
  local ch = gfx.getchar()
  if ch < 0 then return false end
  local now = os.time()
  if r.time_precise() >= PN.next_read then
    PN.next_read = r.time_precise() + 0.25
    local d = read_file(PN.BASE .. "/ui_state.json")
    if d and d ~= PN.state_raw then
      local ok, s = pcall(json.decode, d)
      if ok and type(s) == "table" then PN.state, PN.state_raw = s, d end
    end
    -- the main script stopped: close with it
    local ok, a = pcall(json.decode, read_file(PN.BASE .. "/reasync_alive.json") or "")
    local t = ok and type(a) == "table" and tonumber(a.t) or nil
    if t == 0 or ((t or 0) < now - 8 and now - PN.started > 8) then return false end
  end
  if r.time_precise() >= PN.next_alive then
    PN.next_alive = r.time_precise() + 1
    write_atomic(PN.BASE .. "/panel_" .. PN.key .. ".json", json.encode({ t = now }))
    local d = gfx.dock(-1)
    if d ~= PN.dock then PN.dock = d; r.SetExtState("ReaSync", "dock_" .. PN.key, tostring(d), true) end
  end
  local z = PN.state and tonumber(PN.state.zoom) or 1
  local dpi = (gfx.ext_retina and gfx.ext_retina > 0) and gfx.ext_retina or 1
  if math.abs(z * dpi - PN.S) > 0.001 then PN.zoom = z; PN.scale() end
  local click = (gfx.mouse_cap & 1) == 1 and (PN.last_cap & 1) == 0
  PN.last_cap = gfx.mouse_cap
  gfx.set(0.12, 0.12, 0.14); gfx.rect(0, 0, gfx.w, gfx.h, 1)
  gfx.setfont(1)
  if not PN.state then
    gfx.set(0.7, 0.7, 0.75); gfx.x, gfx.y = PN.P(14), PN.P(12)
    gfx.drawstr("Waiting for ReaSync...")
  else
    draw(PN.state, click, ch)
  end
  gfx.update()
  return true
end

function PN.run(draw, on_exit)
  local function loop()
    local ok, more = xpcall(PN.step, debug.traceback, draw)
    if not ok then r.ShowConsoleMsg("ReaSync " .. PN.title .. ": " .. tostring(more) .. "\n"); more = true end
    if more then r.defer(loop) else
      os.remove(PN.BASE .. "/panel_" .. PN.key .. ".json")
      if on_exit then on_exit() end
      gfx.quit()
    end
  end
  r.atexit(function() os.remove(PN.BASE .. "/panel_" .. PN.key .. ".json") end)
  loop()
end

return PN
