-- ReaSync.lua  v1.0
-- Live-syncs the current REAPER project with a peer over the internet.
-- Works together with reasync_bridge.py (which does the networking).
--
-- Synced: tracks (name, order, folder depth, colour; volume/pan/mute/solo only
--         in Mixing mode, which anyone can switch on for everyone),
--         items (position, length, mute, volume, take name, MIDI notes/CC,
--         audio source file + offset + playrate), markers & regions,
--         project tempo/time signature, time selection, loop points and the
--         repeat button, play/stop and edit cursor. Any number of people can
--         join one host; the host relays everything.
-- Synced plugins: REAPER's own ones and TONE3000 (see FXS).
-- Not synced: other plugins, envelopes/automation, routing/sends, take FX,
--             multiple takes (only the active take), selection.
--
-- Shared audio lives in Documents/REAPER Media/ReaSync Shared/<session>/.
-- Run it from Actions > Show action list > New action > Load ReaScript.
-- Close the ReaSync window to stop syncing.

local r = reaper
local K = {}   -- constants
local open_panel
local VERSION = "1.4.11"   -- must match reasync_bridge.py

---------------------------------------------------------------------------
-- Paths (must match the bridge's --dir; default is <REAPER resource>/ReaSync)
---------------------------------------------------------------------------
local BASE = r.GetResourcePath():gsub("\\", "/") .. "/ReaSync"
local INBOX = BASE .. "/inbox"
local OUTBOX = BASE .. "/outbox"
local MEDIA = BASE .. "/media"
local STATUS_FILE = BASE .. "/status.json"
for _, d in ipairs({ BASE, INBOX, OUTBOX, MEDIA }) do r.RecursiveCreateDirectory(d, 0) end

local SCRIPT_DIR = (debug.getinfo(1, "S").source:match("^@?(.*[/\\])") or "")

---------------------------------------------------------------------------
-- Shared media folder: <Documents>/REAPER Media/ReaSync Shared/<session>/
-- Received audio lands here and (optionally) this project records here too.
---------------------------------------------------------------------------
function K.dir_exists(p) return p and os.rename(p, p) and true or false end
function K.default_media_root()
  for _, base in ipairs({ os.getenv("OneDrive"), os.getenv("USERPROFILE"), os.getenv("HOME") }) do
    if base and K.dir_exists(base .. "/Documents") then
      return (base .. "/Documents/REAPER Media/ReaSync Shared"):gsub("\\", "/")
    end
  end
  return BASE .. "/Shared Media"
end
-- Folder picker: js_ReaScriptAPI if installed, else the OS's own dialog, else nil.
-- Returns path, or nil + true when no picker is available on this system.
local function pick_folder(title, start)
  start = (start or ""):gsub("/+$", "")
  if r.JS_Dialog_BrowseForFolder then
    local rv, p = r.JS_Dialog_BrowseForFolder(title, start)
    if rv == 1 and p and p ~= "" then return (p:gsub("\\", "/")) end
    return nil
  end
  local os_name, cmd = r.GetOS(), nil
  if os_name:find("Win") then
    local s = start:gsub("/", "\\"):gsub("'", "''")
    cmd = 'powershell -NoProfile -STA -Command "Add-Type -AssemblyName System.Windows.Forms; ' ..
          '$o = New-Object System.Windows.Forms.Form -Property @{TopMost=$true}; ' ..
          '$d = New-Object System.Windows.Forms.FolderBrowserDialog; $d.Description = \'' .. title .. '\'; ' ..
          '$d.SelectedPath = \'' .. s .. '\'; if ($d.ShowDialog($o) -eq \'OK\') { $d.SelectedPath }"'
  elseif os_name:find("OSX") or os_name:find("mac") then
    cmd = "osascript -e 'POSIX path of (choose folder with prompt \"" .. title .. "\")'"
  else
    cmd = 'zenity --file-selection --directory --title="' .. title .. '"'
  end
  local out = r.ExecProcess(cmd, 600000)
  if not out then return nil, true end
  local code, rest = out:match("^(%-?%d+)\n?(.*)$")
  rest = (rest or ""):gsub("[\r\n]+$", "")
  if code == "0" and rest ~= "" then return (rest:gsub("\\", "/"):gsub("/+$", "")) end
  return nil, code ~= "0" and code ~= "1"  -- 1/0-with-nothing = cancelled
end

-- Ask once, ever: where ReaSync keeps sessions. Stored globally, so every project uses it.
local MEDIA_ROOT = r.GetExtState("ReaSync", "media_root")
if MEDIA_ROOT == "" then
  local def = K.default_media_root()
  MEDIA_ROOT = def
  local ok = r.ShowMessageBox(
    "Choose the folder where ReaSync keeps your shared sessions\n(audio from others, your recordings and saved projects).\n\n" ..
    "You're only asked once - it's used for every project.\nChange it any time with 'Change folder...'.\n\n" ..
    "Cancel = use the default:\n" .. def, "ReaSync - first run", 1)
  if ok == 1 then
    local p, unavailable = pick_folder("Folder for ReaSync sessions", def)
    if not p and unavailable then
      local got, v = r.GetUserInputs("ReaSync sessions folder", 1, "Folder for ReaSync sessions:,extrawidth=320", def)
      if got and v ~= "" then p = v:gsub("\\", "/"):gsub("/+$", "") end
    end
    if p then MEDIA_ROOT = p end
  end
  r.SetExtState("ReaSync", "media_root", MEDIA_ROOT, true)
end
local ui = { sync_transport = false, paused = false, msg = "", sent = 0, recv = 0, missing = {},
             rec_shared = r.GetExtState("ReaSync", "rec_shared") ~= "0" }
local session_name = nil   -- shared by the host, used as the subfolder name
local media_dir = nil
local orig_record_path = nil

K.TICK = 0.1          -- seconds between sync passes
K.ITEM_RESCAN = 1.0   -- fallback full item rescan interval

---------------------------------------------------------------------------
-- Minimal JSON (sorted keys so encodings are comparable)
---------------------------------------------------------------------------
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

---------------------------------------------------------------------------
-- Base64 (for raw MIDI event buffers)
---------------------------------------------------------------------------
K.B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
local B64E, B64D = {}, {}
for i = 1, 64 do local ch = K.B64:sub(i, i); B64E[i - 1] = ch; B64D[ch:byte()] = i - 1 end

local function b64enc(data)
  local out = {}
  for i = 1, #data, 3 do
    local a, b, c = data:byte(i, i + 2)
    local v = (a << 16) | ((b or 0) << 8) | (c or 0)
    out[#out + 1] = B64E[(v >> 18) & 63] .. B64E[(v >> 12) & 63] ..
      (b and B64E[(v >> 6) & 63] or "=") .. (c and B64E[v & 63] or "=")
  end
  return table.concat(out)
end

local function b64dec(s)
  s = s:gsub("[^%w%+/]", "")
  local out = {}
  for i = 1, #s, 4 do
    local c1, c2, c3, c4 = s:byte(i, i + 3)
    local v = (B64D[c1] << 18) | ((c2 and B64D[c2] or 0) << 12) |
              ((c3 and B64D[c3] or 0) << 6) | (c4 and B64D[c4] or 0)
    local bytes = string.char((v >> 16) & 255)
    if c3 then bytes = bytes .. string.char((v >> 8) & 255) end
    if c4 then bytes = bytes .. string.char(v & 255) end
    out[#out + 1] = bytes
  end
  return table.concat(out)
end

---------------------------------------------------------------------------
-- File helpers
---------------------------------------------------------------------------
local function read_file(p)
  local f = io.open(p, "rb"); if not f then return nil end
  local d = f:read("a"); f:close(); return d
end

local function write_atomic(path, data)
  local tmp = path .. ".tmp"
  local f = io.open(tmp, "wb"); if not f then return false end
  f:write(data); f:close()
  if os.rename(tmp, path) then return true end
  -- Windows can't rename onto an existing file: remove it first
  os.remove(path)
  if os.rename(tmp, path) then return true end
  -- last resort: write in place
  f = io.open(path, "wb"); if not f then return false end
  f:write(data); f:close()
  os.remove(tmp)
  return true
end

local function list_files(dir, suffix)
  local files, i = {}, 0
  r.EnumerateFiles(dir, -1) -- invalidate REAPER's directory cache
  while true do
    local fn = r.EnumerateFiles(dir, i)
    if not fn then break end
    if not suffix or fn:sub(-#suffix) == suffix then files[#files + 1] = fn end
    i = i + 1
  end
  table.sort(files)
  return files
end

local function clear_dir(dir)
  for _, fn in ipairs(list_files(dir)) do os.remove(dir .. "/" .. fn) end
end

local function basename(p) return ((p or ""):match("([^/\\]+)$")) or "" end

-- The launcher writes launch.json: which project to open (name, number, code, .rpp)
K.LAUNCH_FILE = BASE .. "/launch.json"
local function read_launch()
  local d = read_file(K.LAUNCH_FILE)
  if not d then return nil end
  local ok, v = pcall(json.decode, d)
  return (ok and type(v) == "table") and v or nil
end
local launch = read_launch()

-- Per-track versions from the server, remembered in a file that survives a crash:
-- localmeta[track guid] = { rev, mtime, by, dirty }  (dirty = changed here, not yet confirmed)
local localmeta = {}
local META_FILE = nil
local meta_dirty, meta_saved_at = false, 0
-- one file per server project (named after the server's address and the project number)
function K.meta_open(server_addr, pid)
  local fn = BASE .. "/projects/" .. tostring(server_addr):gsub("[^%w%.%-]", "_") .. "_" .. tostring(pid) .. ".json"
  if fn == META_FILE then return end
  if META_FILE and meta_dirty then write_atomic(META_FILE, json.encode(localmeta)) end
  r.RecursiveCreateDirectory(BASE .. "/projects", 0)
  META_FILE, localmeta, meta_dirty = fn, {}, false
  local d = read_file(fn)
  if d then
    local ok, v = pcall(json.decode, d)
    if ok and type(v) == "table" then localmeta = v end
  end
end

---------------------------------------------------------------------------
-- Log files: <REAPER resource>/ReaSync/logs/reasync-YYYY-MM-DD.log (kept 14 days)
---------------------------------------------------------------------------
local LOG_DIR = BASE .. "/logs"
local log_fh, log_day = nil, nil
local function meta_save(now, force)
  if META_FILE and meta_dirty and (force or now - meta_saved_at > 2) then
    write_atomic(META_FILE, json.encode(localmeta))
    meta_dirty, meta_saved_at = false, now
  end
end

local function rlog(fmt, ...)
  local ok, msg = pcall(string.format, fmt, ...)
  if not ok then msg = tostring(fmt) end
  local day = os.date("%Y-%m-%d")
  if day ~= log_day then
    if log_fh then log_fh:close() end
    r.RecursiveCreateDirectory(LOG_DIR, 0)
    log_fh, log_day = io.open(LOG_DIR .. "/reasync-" .. day .. ".log", "ab"), day
    local cutoff = os.date("%Y-%m-%d", os.time() - 14 * 86400)
    for _, fn in ipairs(list_files(LOG_DIR, ".log")) do
      local d = fn:match("(%d%d%d%d%-%d%d%-%d%d)%.log$")
      if d and d < cutoff then os.remove(LOG_DIR .. "/" .. fn) end
    end
  end
  if log_fh then
    log_fh:write(os.date("%H:%M:%S"), "  ", msg, "\n")
    log_fh:flush()
  end
end
local function rnd(x) return math.floor((x or 0) * 1e6 + 0.5) / 1e6 end

local function safe_name(s)
  s = (s or ""):gsub('[<>:"/\\|%?%*%c]', "_"):gsub("^%s+", ""):gsub("[%s%.]+$", "")
  return s ~= "" and s or "Session"
end

local function apply_record_path(on)
  if on and media_dir then
    if orig_record_path == nil then
      local _, p = r.GetSetProjectInfo_String(0, "RECORD_PATH", "", false)
      orig_record_path = p or ""
    end
    r.GetSetProjectInfo_String(0, "RECORD_PATH", media_dir, true)
  elseif orig_record_path ~= nil then
    r.GetSetProjectInfo_String(0, "RECORD_PATH", orig_record_path, true)
    orig_record_path = nil
  end
end

-- Choose the session subfolder; tell the bridge where received files go.
local function set_session(name)
  session_name = safe_name(name)
  rlog("session folder: %s/%s", MEDIA_ROOT, session_name)
  media_dir = MEDIA_ROOT .. "/" .. session_name
  r.RecursiveCreateDirectory(media_dir, 0)
  write_atomic(BASE .. "/config.json", json.encode({ media_dir = media_dir, media_root = MEDIA_ROOT, session = session_name,
                                                     script_dir = (SCRIPT_DIR:gsub("[/\\]$", "")) }))
  if ui.rec_shared then apply_record_path(true) end
end

local function norm_path(p)
  p = (p or ""):gsub("\\", "/"):gsub("/+", "/")
  if r.GetOS():find("Win") then p = p:lower() end
  return p
end

-- Is this file inside the shared media folder (or the legacy received-files folder)?

function K.copy_file(src, dst)
  local fi = io.open(src, "rb"); if not fi then return false end
  local fo = io.open(dst, "wb"); if not fo then fi:close() return false end
  while true do
    local chunk = fi:read(1048576)
    if not chunk then break end
    fo:write(chunk)
  end
  fi:close(); fo:close()
  return true
end

-- True once we know the real session (a joiner is in "Unsorted" until the host tells it)
local function session_known() return media_dir ~= nil and session_name ~= nil and session_name ~= "Unsorted" end

local function in_session(p)
  if not media_dir or not p or p == "" then return false end
  local rt = norm_path(media_dir):gsub("/$", "") .. "/"
  return norm_path(p):sub(1, #rt) == rt
end

local function file_size(p)
  local f = io.open(p, "rb"); if not f then return nil end
  local s = f:seek("end"); f:close(); return s
end

-- The same audio? Compared byte by byte: takes exported at the same length have the same size.
function K.same_file(a, b)
  if file_size(a) ~= file_size(b) then return false end
  local fa, fb = io.open(a, "rb"), io.open(b, "rb")
  local same = fa and fb and true or false
  while same do
    local x, y = fa:read(1048576), fb:read(1048576)
    if x ~= y then same = false elseif not x then break end
  end
  if fa then fa:close() end
  if fb then fb:close() end
  return same
end

-- Put a file into this session's folder and return its path there (nil if that failed).
-- Files that merely arrived in Unsorted / the old received folder are moved; anything else is copied.
local function into_session(p)
  if not session_known() or not p or p == "" then return nil end
  if in_session(p) then return p end
  r.RecursiveCreateDirectory(media_dir, 0)
  local bn = basename(p)
  local stem, ext = bn:match("^(.-)(%.[^.]*)$")
  stem, ext = stem or bn, ext or ""
  local np = norm_path(p)
  local uns, leg = norm_path(MEDIA_ROOT .. "/Unsorted/"), norm_path(MEDIA .. "/")
  local received = np:sub(1, #uns) == uns or np:sub(1, #leg) == leg
  local dst, n = media_dir .. "/" .. bn, 2
  -- (a name is also taken when someone else's file of that name is here as a proxy)
  while r.file_exists(dst) or (not received and K.proxy_file(dst)) do
    if K.same_file(p, dst) then return dst end -- already in the session folder
    dst = string.format("%s/%s_%d%s", media_dir, stem, n, ext); n = n + 1
  end
  if received and os.rename(p, dst) then return dst end
  if K.copy_file(p, dst) then return dst end
  return nil
end

function K.host_session_name()
  local pn = r.GetProjectName(0, "") or ""
  pn = pn:gsub("%.[Rr][Pp][Pp]$", "")
  if pn == "" then pn = "Session " .. os.date("%Y-%m-%d %H%M") end
  return pn
end

-- Save the .rpp into this session's folder (next to its audio)
local function save_project_here()
  if not media_dir or not session_name then ui.msg = "Not in a session yet"; return end
  if not r.Main_SaveProjectEx then
    ui.msg = "This REAPER version can't save from scripts - use File > Save project as"
    return
  end
  local fn = media_dir .. "/" .. session_name .. ".rpp"
  if r.file_exists(fn) and r.ShowMessageBox(fn .. "\n\nalready exists. Replace it?", "ReaSync", 4) ~= 6 then return end
  r.RecursiveCreateDirectory(media_dir, 0)
  r.Main_SaveProjectEx(0, fn, 8)   -- &8: this becomes the project's file
  ui.bound_fn = select(2, r.EnumProjects(-1)) or fn
  rlog("saved project as %s", fn)
  local _, cur = r.EnumProjects(-1)
  local function n(p) p = (p or ""):gsub("\\", "/"); return r.GetOS():find("Win") and p:lower() or p end
  if n(cur) == n(fn) then ui.msg = "Project saved as " .. fn
  elseif r.file_exists(fn) then ui.msg = "Saved a copy of the project to " .. fn
  else ui.msg = "Couldn't save to " .. fn end
end

function K.open_folder(p)
  r.RecursiveCreateDirectory(p, 0)
  if r.CF_ShellExecute then r.CF_ShellExecute(p)
  elseif r.GetOS():find("Win") then os.execute('start "" "' .. p:gsub("/", "\\") .. '"')
  elseif r.GetOS():find("OSX") or r.GetOS():find("mac") then os.execute('open "' .. p .. '"')
  else os.execute('xdg-open "' .. p .. '" &') end
end

---------------------------------------------------------------------------
-- State
---------------------------------------------------------------------------
local st = nil              -- bridge status
local seen_session = nil
local last = nil            -- last snapshot (baseline)
local last_cc = -1
local timers = { next_item_scan = 0, next_status = 0, next_tcp_check = 0, next_media_check = 0, next_need = 0,
                 next_backup = nil, backup_cc = -1, next_tick = 0, pend_since = nil }  -- timers
local cur_proj = nil
local full_confirmed = false
local full_requests = {}    -- peer id (or "*") -> true: send them our project
local startup_checked = false
local out_seq = 0
K.RUN = string.format("%.0f-%d", r.time_precise() * 1000, math.random(1, 1000000000))   -- this run of ReaSync
local last_playing, last_cursor = false, 0
local local_rec, rec_sent_at = false, 0
local deferred = {}         -- remote messages held back while we record
local applied_seq, max_seq = 0, 0  -- bridge inbox numbers we've fully applied / seen
local pending = {}          -- joiner: object -> our edits the host hasn't echoed back yet
local remote_rec = {}       -- user -> { tracks, names, start, seen }
local flash_saved = {}      -- track guid -> real colour, while that track flashes (waiting for files)
local flash_last = {}       -- track guid -> the colour we last painted (to spot the user recolouring)
local waiting_tracks = {}   -- track guid -> true: has items waiting for a file
local rehearsal_set = {}    -- track guid -> name: my tracks in rehearsal mode (their items stay local)
local held_counts = {}      -- track guid -> number of items held back on it
local mixmode = false       -- shared: sync track volume/pan/mute/solo?
local people = {}           -- user -> latest presence
local feed = {}             -- recent actions by others, newest first
-- Me: my name (given by the server) and my colour (picked in the launcher or here).
-- New tracks and items I make take my colour; profile.json is shared with the launcher.
-- chat with everyone in the project (kept by the server)
local chat = { msgs = {}, input = "", focus = false, unread = 0, area = nil, box = nil }
function chat.add(m)
  chat.msgs[#chat.msgs + 1] = m
  while #chat.msgs > 200 do table.remove(chat.msgs, 1) end
end
local me = { name = nil, rgb = nil, auto = true, file = BASE .. "/profile.json", read_at = 0, raw = nil,
             palette = { { 230, 80, 70 }, { 70, 150, 230 }, { 90, 190, 90 }, { 240, 170, 50 }, { 170, 100, 220 },
                         { 50, 190, 190 }, { 235, 110, 170 }, { 160, 200, 60 }, { 230, 130, 60 }, { 110, 120, 230 },
                         { 200, 160, 110 }, { 150, 150, 160 } } }
function me.parse(hex)
  local a, b, c = tostring(hex or ""):match("^#?(%x%x)(%x%x)(%x%x)$")
  if a then return { tonumber(a, 16), tonumber(b, 16), tonumber(c, 16) } end
end
function me.hex(rgb) rgb = rgb or me.color(); return string.format("#%02x%02x%02x", rgb[1], rgb[2], rgb[3]) end
function me.default_for(name)
  local h = 0
  for i = 1, #(name or "") do h = (h * 31 + name:byte(i)) % 1000003 end
  return me.palette[h % #me.palette + 1]
end
function me.color() return me.rgb or me.default_for(me.name or "") end
function me.native(rgb) rgb = rgb or me.color(); return r.ColorToNative(rgb[1], rgb[2], rgb[3]) | 0x1000000 end
function me.load()
  local d = read_file(me.file)
  if d == me.raw then return false end
  me.raw = d
  local ok, v = pcall(json.decode, d or "")
  if ok and type(v) == "table" then
    local rgb = me.parse(v.color)
    -- (1.2.5: colouring only ever touches brand new, uncoloured things now, so it's back ON for
    --  everyone once - earlier versions made it easy to switch off by accident)
    me.auto = v.auto_color ~= false or not v.auto_color_v2
    if not v.auto_color_v2 then me.fix_auto = true end
    local changed = rgb and (not me.rgb or me.hex(rgb) ~= me.hex(me.rgb))
    return changed and rgb or false
  end
  return false
end
function me.save()
  local v = {}
  local ok, old = pcall(json.decode, read_file(me.file) or "")
  if ok and type(old) == "table" then v = old end
  if me.rgb then v.color = me.hex(me.rgb) end
  v.auto_color = me.auto
  v.auto_color_v2 = true
  me.raw = json.encode(v)
  write_atomic(me.file, me.raw)
end
do local rgb = me.load(); if rgb then me.rgb = rgb end end
if me.fix_auto then me.fix_auto = nil; me.save() end
local pres_sent_at, last_pres_key = 0, ""
local my_action, my_action_n = nil, 0
local suppress_until = 0

---------------------------------------------------------------------------
-- Snapshot
---------------------------------------------------------------------------
local function item_guid(it)
  local _, g = r.GetSetMediaItemInfo_String(it, "GUID", "", false); return g
end

local function source_path(take)
  local src = r.GetMediaItemTake_Source(take)
  if not src then return "" end
  local parent = r.GetMediaSourceParent(src)
  while parent do src = parent; parent = r.GetMediaSourceParent(src) end
  return r.GetMediaSourceFileName(src, "") or ""   -- (older REAPERs need the "")
end

-- Plugin sync: REAPER's own plugins (the Cockos VSTs and the JS effects that come with REAPER).
-- Each track's chain of those (order, on/off, every knob) is part of the track and synced.
-- TONE3000 is synced too, with its chain and models (FXS.T3K).
-- Any other plugin stays on your computer only, and ReaSync's own switch is never synced.
local FXS = { every = 0.3, next_at = 0, missing = {}, phantom = {} }
do
-- TONE3000 (NAM amp models). Most of what it does isn't knobs: the chain of blocks, their settings and the
-- models live in its saved state (a JUCE ValueTree, up to several MB with the models inside). So:
--  * knobs go live, by name (pm);
--  * the rest of the state goes along (s) once it has been still for a moment, without its big parts
--    (the models): each of those is a file in "ReaSync Plugins", named after what's in it,
--    sent once like audio is, and put back in place on the other side (f = where each one goes).
-- KEY is a name no REAPER can find, on purpose: a ReaSync without this code then treats it as a plugin that
-- isn't installed, and keeps it for everyone. Never change it.
FXS.T3K = { KEY = "TONE3000 (needs ReaSync 1.4.9 or newer)", ADD = "VST3: TONE3000 (TONE3000)", DIR = "ReaSync Plugins",
            BIG = 32768, STILL = 0.8, SETTLE = 3, fx = {}, names = {}, enc = {}, enc_n = 0,
            MINE = { editorScale = true, editorStretch = true, editorExtraHeight = true } }   -- my window size stays mine
local E2 = {}   -- 12 bits -> two base64 characters
for i = 0, 63 do for j = 0, 63 do E2[i << 6 | j] = B64E[i] .. B64E[j] end end
function FXS.T3K.b64(d)   -- several times quicker than b64enc (these are megabytes); #d must be a multiple of 3
  local out, n, fast, unpack = {}, 0, #d - #d % 12, string.unpack
  for i = 1, fast, 12 do
    local a, b, c, e = unpack(">I3I3I3I3", d, i)
    n = n + 1
    out[n] = E2[a >> 12] .. E2[a & 4095] .. E2[b >> 12] .. E2[b & 4095] .. E2[c >> 12] .. E2[c & 4095] .. E2[e >> 12] .. E2[e & 4095]
  end
  out[n + 1] = b64enc(d:sub(fast + 1))
  return table.concat(out)
end
function FXS.T3K.dec(s)   -- and quicker than b64dec, for clean base64 whose length is a multiple of 4
  local out, n, fast = {}, 0, math.max(0, #s - 4 - (#s - 4) % 16)
  local D, byte, pack = B64D, string.byte, string.pack
  for i = 1, fast, 16 do
    local a, b, c, d, e, f, g, h, k, l, m, o, p, q, t, u = byte(s, i, i + 15)
    n = n + 1
    out[n] = pack(">I3I3I3I3", D[a] << 18 | D[b] << 12 | D[c] << 6 | D[d], D[e] << 18 | D[f] << 12 | D[g] << 6 | D[h],
                  D[k] << 18 | D[l] << 12 | D[m] << 6 | D[o], D[p] << 18 | D[q] << 12 | D[t] << 6 | D[u])
  end
  out[n + 1] = b64dec(s:sub(fast + 1))
  return table.concat(out)
end
function FXS.T3K.bytes(b, from, len)   -- bytes [from, from+len) of what base64 string b holds, decoding only those
  if len <= 0 then return "" end
  local g = from // 3
  local d = FXS.T3K.dec(b:sub(g * 4 + 1, ((from + len - 1) // 3 + 1) * 4))
  return d:sub(from - g * 3 + 1, from - g * 3 + len)
end
function FXS.T3K.hash(d)   -- 128 bits, to name files after their contents
  local h1, h2, n = 0x243F6A8885A308D3 ~ #d, 0x13198A2E03707344, #d
  local p = d .. string.rep("\0", -n % 16)
  for i = 1, #p, 16 do
    local a, b = string.unpack("<i8i8", p, i)
    h1 = (h1 ~ a) * 0x100000001B3; h1 = h1 ~ (h1 >> 29)
    h2 = (h2 ~ b ~ h1) * 0x5851F42D4C957F2D; h2 = h2 ~ (h2 >> 32)
  end
  h1 = (h1 ~ h2) * 0x100000001B3; h1 = h1 ~ (h1 >> 31)
  return string.format("%016x%016x", h1, h2)
end
-- Split a state: lit = the small parts in order, big = the large ones, mine = my window size,
-- c = what identifies this setup (leaving out the knobs and the window size).
function FXS.T3K.split(b)
  local T = FXS.T3K
  local n = #b // 4 * 3 - #b:match("=*$")
  local wat, win = 0, ""
  local function get(at, len)
    if at < 0 or len < 0 or at + len > n then error("cut short") end
    if at < wat or at + len > wat + #win then wat = at; win = T.bytes(b, at, math.min(math.max(len, 3072), n - at)) end
    return win:sub(at - wat + 1, at - wat + len)
  end
  local pos = (get(0, math.min(n, 64)):find("T3KB", 1, true) or error("not a TONE3000 state")) + 3
  local cuts, skips, mine, big = {}, {}, {}, {}
  local function cstr()
    local e = get(pos, math.min(256, n - pos)):find("\0", 1, true) or error("odd name")
    local s = get(pos, e - 1); pos = pos + e
    return s
  end
  local function int()   -- (JUCE's compressed int: how many bytes, then those)
    local k = get(pos, 1):byte()
    if k == 0 then pos = pos + 1; return 0 end
    if k > 4 then error("odd number") end
    local v = string.unpack("<I" .. k, get(pos + 1, k)); pos = pos + 1 + k
    return v
  end
  local function tree(depth)
    if depth > 40 then error("too deep") end
    local start = pos
    local kind = cstr()
    for _ = 1, int() do
      local name = cstr()
      local len = int()
      get(pos + len, 0)
      if len >= T.BIG then cuts[#cuts + 1] = { pos, len }
      elseif depth == 1 and T.MINE[name] then
        mine[name] = { pos, len }; skips[#skips + 1] = { pos, len }
      end
      pos = pos + len
    end
    for _ = 1, int() do tree(depth + 1) end
    if kind == "PARAMETERS" then skips[#skips + 1] = { start, pos - start } end
  end
  tree(1)
  local lit, id, at, lat, moved = {}, {}, 0, 0, {}
  cuts[#cuts + 1] = { n, 0 }
  table.sort(skips, function(x, y) return x[1] < y[1] end)
  for _, c in ipairs(cuts) do
    local piece = T.bytes(b, at, c[1] - at)
    lit[#lit + 1] = piece
    local p = at
    for _, s in ipairs(skips) do
      if s[1] >= at and s[1] + s[2] <= c[1] then
        id[#id + 1] = piece:sub(p - at + 1, s[1] - at); p = s[1] + s[2]
      end
    end
    id[#id + 1] = piece:sub(p - at + 1)
    for name, m in pairs(mine) do if m[1] >= at and m[1] < c[1] then moved[name] = { lat + m[1] - at, m[2] } end end
    lat = lat + #piece
    if c[2] > 0 then
      -- (the same model comes by on every change: remember it by its base64, so it's decoded once)
      local g1, g2 = c[1] // 3 * 4, ((c[1] + c[2] - 1) // 3 + 1) * 4
      local key = c[1] % 3 .. ":" .. c[2] .. ":" .. b:sub(g1 + 1, g2)
      local nm = T.names[key]
      if not nm then
        local d = T.bytes(b, c[1], c[2])
        nm = "t3k-" .. T.hash(d) .. ".bin"
        T.names_n = (T.names_n or 0) + 1
        if T.names_n > 60 then T.names, T.names_n = {}, 1 end
        T.names[key] = nm
        big[#big + 1] = { n = nm, at = lat, z = c[2], data = d }
      else big[#big + 1] = { n = nm, at = lat, z = c[2], from = c[1] } end
      id[#id + 1] = nm
    end
    at = c[1] + c[2]
  end
  return { lit = table.concat(lit), big = big, mine = moved, c = T.hash(table.concat(id, "\1")) }
end
function FXS.T3K.file(name)   -- where a model file is on this computer (nil: not here)
  if type(name) ~= "string" or not name:match("^t3k%-%x+%.bin$") or not media_dir then return nil end
  for _, p in ipairs({ media_dir .. "/" .. FXS.T3K.DIR .. "/" .. name, media_dir .. "/" .. name }) do
    if r.file_exists(p) then return p end
  end
end
function FXS.T3K.keep_files(b, sp)   -- write the models of a state of mine where the bridge can send them
  if not session_known() or not media_dir then return false end
  local dir = media_dir .. "/" .. FXS.T3K.DIR
  for _, f in ipairs(sp.big) do
    local p = FXS.T3K.file(f.n)
    if not p or file_size(p) ~= f.z then
      r.RecursiveCreateDirectory(dir, 0)
      if not write_atomic(dir .. "/" .. f.n, f.data or FXS.T3K.bytes(b, f.from, f.z)) then return false end
    end
  end
  return true
end
-- Put a state back together as base64. Returns nil and the missing files' names if some aren't here yet.
function FXS.T3K.join(e, own)
  local T = FXS.T3K
  local missing, files = {}, {}
  for i, f in ipairs(e.f or {}) do
    local p = T.file(f.n)
    if not p or file_size(p) ~= f.z then missing[#missing + 1] = f.n else files[i] = p end
  end
  if #missing > 0 then return nil, missing end
  local lit = b64dec(e.s)
  for name, m in pairs(e.w or {}) do   -- my own window size
    local o = own and own.mine[name]
    if o and T.MINE[name] and o[2] == m[2] and m[1] >= 0 and m[1] + m[2] <= #lit then
      lit = lit:sub(1, m[1]) .. own.lit:sub(o[1] + 1, o[1] + o[2]) .. lit:sub(m[1] + m[2] + 1)
    end
  end
  local out, carry, at, total = {}, "", 0, 0
  local function add(d, key)   -- base64 goes by 3 bytes, so what's left over waits for the next part
    local lead = -#carry % 3
    if #d < lead then carry = carry .. d; return end
    local head = carry .. d:sub(1, lead)
    if head ~= "" then out[#out + 1] = b64enc(head) end
    local whole = (#d - lead) // 3 * 3
    local k = key and key .. ":" .. lead
    local x = k and T.enc[k]
    if not x then
      x = T.b64(d:sub(lead + 1, lead + whole))
      if k then
        T.enc_n = T.enc_n + 1
        if T.enc_n > 40 then T.enc, T.enc_n = {}, 1 end
        T.enc[k] = x
      end
    end
    out[#out + 1] = x
    carry = d:sub(lead + whole + 1)
  end
  for i, f in ipairs(e.f or {}) do
    if type(f.at) ~= "number" or f.at < at or f.at > #lit then error("odd state") end
    add(lit:sub(at + 1, f.at)); at = f.at
    add(read_file(files[i]) or "", f.n)
  end
  add(lit:sub(at + 1))
  if carry ~= "" then out[#out + 1] = b64enc(carry) end
  return table.concat(out)
end
function FXS.T3K.knobs(tr, i)   -- its own knobs by name (not the hundreds of MIDI ones, nor the preset switch)
  local T = FXS.T3K
  local n = r.TrackFX_GetNumParams(tr, i)
  if not T.list or T.list_n ~= n then
    T.list, T.list_n = {}, n
    for k = 0, n - 1 do
      local _, nm = r.TrackFX_GetParamName(tr, i, k, "")
      if (nm or ""):find("^MIDI CC") then break end
      if (nm or "") ~= "" and nm ~= "Program" and nm ~= "Bypass" then T.list[#T.list + 1] = { k, nm } end
    end
  end
  return T.list
end
function FXS.T3K.levels(tr, i)
  local pm = {}
  for _, k in ipairs(FXS.T3K.knobs(tr, i)) do
    pm[k[2]] = math.floor(r.TrackFX_GetParamNormalized(tr, i, k[1]) * 1e6 + 0.5) / 1e6
  end
  return pm
end
function FXS.T3K.set_levels(tr, i, pm)
  for _, k in ipairs(FXS.T3K.knobs(tr, i)) do
    local v = pm[k[2]]
    if type(v) == "number" and math.abs(r.TrackFX_GetParamNormalized(tr, i, k[1]) - v) > 2e-6 then
      r.TrackFX_SetParamNormalized(tr, i, k[1], v)
    end
  end
end
function FXS.T3K.read(tr, i, x)   -- the state now (x.b), split (x.sp); false if it can't be had
  local ok, b = r.TrackFX_GetNamedConfigParm(tr, i, "vst_chunk")
  if not ok or (b or "") == "" then return false end
  if b ~= x.b then
    local good, sp = pcall(FXS.T3K.split, b)
    if not good then
      if not FXS.T3K.odd then rlog("ERROR TONE3000's settings can't be read (%s) - only its knobs sync", tostring(sp)) end
      FXS.T3K.odd = true
      return false
    end
    x.b, x.sp = b, sp
  end
  return true
end
function FXS.T3K.snap(tr, i)
  local T, now = FXS.T3K, r.time_precise()
  local g = r.TrackFX_GetFXGUID(tr, i) or ""
  local x = T.fx[g] or {}
  T.fx[g] = x
  local pm = T.levels(tr, i)
  local pk = json.encode(pm)
  -- reading the state takes a few ms, so only look when it may have changed
  if not x.want and (not x.st or x.cand or pk ~= x.pk or now >= (x.next_at or 0) or r.TrackFX_GetOpen(tr, i)) then
    x.next_at = now + 2
    if T.read(tr, i, x) then
      local c = x.sp.c
      if x.got and (c == x.got or (now < (x.settle or 0) and not r.TrackFX_GetOpen(tr, i))) then
        x.got, x.cand = c, nil      -- what the plugin made of someone else's state: not an edit of mine
      elseif x.st and c == x.st.c then x.cand, x.got = nil, nil
      elseif x.st and x.cand ~= c then x.cand, x.cand_at = c, now
      elseif not x.st or now - x.cand_at >= T.STILL then
        if T.keep_files(x.b, x.sp) then
          local f = json.array({})
          for k, y in ipairs(x.sp.big) do f[k] = { n = y.n, at = y.at, z = y.z } end
          x.st = { c = c, s = b64enc(x.sp.lit), f = f, w = x.sp.mine }
          x.cand, x.got = nil, nil
        end
      end
    end
  end
  x.pk = pk
  local st_ = x.want or x.st or {}
  return { k = T.KEY, on = r.TrackFX_GetEnabled(tr, i) and true or false, pm = pm, c = st_.c, s = st_.s, f = st_.f, w = st_.w }
end
function FXS.T3K.apply(tr, i, e)
  local T, now = FXS.T3K, r.time_precise()
  local g = r.TrackFX_GetFXGUID(tr, i) or ""
  local x = T.fx[g] or {}
  T.fx[g] = x
  local pm = type(e.pm) == "table" and e.pm or {}
  if type(e.c) == "string" and type(e.s) == "string" then
    local st_ = { c = e.c, s = e.s, f = e.f, w = e.w }
    x.want = nil
    local readable = T.read(tr, i, x)
    if readable and (x.sp.c == e.c or (x.got == x.sp.c and x.st and x.st.c == e.c)) then x.st, x.cand = st_, nil
    else
      local ok, b, missing = pcall(T.join, e, readable and x.sp or nil)
      if not ok then rlog("ERROR TONE3000 settings from someone else can't be used: %s", tostring(b)); x.st = st_
      elseif not b then x.want, x.missing = st_, missing     -- its models are on their way (T3K.retry)
      else
        r.TrackFX_SetNamedConfigParm(tr, i, "vst_chunk", b)
        x.st, x.cand, x.b, x.settle, x.got = st_, nil, nil, now + T.SETTLE, nil
        if T.read(tr, i, x) then
          x.got = x.sp.c
          if x.got ~= e.c then rlog("TONE3000 didn't take those settings as they are (is it up to date here?)") end
        end
      end
      if ok and not b then rlog("TONE3000: waiting for %d model file(s)", #missing) end
    end
  end
  T.set_levels(tr, i, pm)
end
function FXS.T3K.retry(missing, waiting)   -- (with the audio files) load settings whose models have arrived
  local T, any = FXS.T3K, false
  for _, x in pairs(T.fx) do any = any or x.want ~= nil end
  if not any then return 0 end
  local done, here = 0, {}
  for t = 0, r.CountTracks(0) - 1 do
    local tr = r.GetTrack(0, t)
    for _, c in ipairs(FXS.chain(tr)) do
      local g = c.key == T.KEY and r.TrackFX_GetFXGUID(tr, c.idx) or nil
      local x = g and T.fx[g]
      if x and x.want then
        here[g] = true
        local miss = {}
        for _, f in ipairs(x.want.f or {}) do
          local p = T.file(f.n)
          if not p or file_size(p) ~= f.z then miss[#miss + 1] = f.n end
        end
        if #miss == 0 then
          local e = x.want
          T.apply(tr, c.idx, { c = e.c, s = e.s, f = e.f, w = e.w, pm = T.levels(tr, c.idx) })
          done = done + 1
        else
          for _, n in ipairs(miss) do missing[n] = true end
          waiting[r.GetTrackGUID(tr)] = true
        end
      end
    end
  end
  for g, x in pairs(T.fx) do if x.want and not here[g] then T.fx[g] = nil end end   -- (deleted meanwhile)
  return done
end
end
function FXS.info(tr, i)
  local _, ident = r.TrackFX_GetNamedConfigParm(tr, i, "fx_ident")
  local okn, name = r.TrackFX_GetNamedConfigParm(tr, i, "fx_name")
  if not okn or (name or "") == "" then _, name = r.TrackFX_GetFXName(tr, i, "") end
  ident, name = ident or "", name or ""
  if ident:lower():find("reasync_rehearsal", 1, true) or name:find("ReaSync", 1, true) then return nil end
  if name:match("^VST3?i?: .*%(Cockos%)$") then return name end                       -- ReaEQ, ReaComp, ...
  if name:sub(1, #FXS.T3K.ADD) == FXS.T3K.ADD then return FXS.T3K.KEY end
  if name:match("^JS: ") and ident ~= "" and not ident:find("^ReaSync") then         -- JS effects
    return "JS:" .. ident:gsub("\\", "/")
  end
  return nil
end
function FXS.chain(tr)   -- the synced plugins on a track: { {idx, key}, ... }
  local l = {}
  for i = 0, r.TrackFX_GetCount(tr) - 1 do
    local k = FXS.info(tr, i)
    if k then l[#l + 1] = { idx = i, key = k } end
  end
  return l
end
function FXS.snap(tr, g)
  local out = json.array({})
  for _, c in ipairs(FXS.chain(tr)) do
    if c.key == FXS.T3K.KEY then out[#out + 1] = FXS.T3K.snap(tr, c.idx)
    else
      local p = json.array({})
      for k = 0, r.TrackFX_GetNumParams(tr, c.idx) - 1 do
        p[#p + 1] = math.floor(r.TrackFX_GetParamNormalized(tr, c.idx, k) * 1e6 + 0.5) / 1e6
      end
      out[#out + 1] = { k = c.key, on = r.TrackFX_GetEnabled(tr, c.idx) and true or false, p = p }
    end
  end
  -- plugins someone else has that aren't installed here: keep reporting them, so we never remove them
  for _, ph in ipairs(FXS.phantom[g] or {}) do table.insert(out, math.min(ph.pos, #out + 1), ph.entry) end
  return out
end
function FXS.apply(tr, g, want)
  local ci, phantom = 1, {}
  for w, entry in ipairs(want) do
    local cur = FXS.chain(tr)
    local slot, placed = cur[ci], nil
    if slot and slot.key == entry.k then placed = slot.idx
    else
      local found
      for j = ci + 1, #cur do if cur[j].key == entry.k then found = j; break end end
      local dest = slot and slot.idx or ((cur[ci - 1] and cur[ci - 1].idx + 1) or 0)
      if found then
        r.TrackFX_CopyToTrack(tr, cur[found].idx, tr, dest, true)
        placed = dest
      else
        local add = entry.k == FXS.T3K.KEY and FXS.T3K.ADD or entry.k
        local n = r.TrackFX_AddByName(tr, add, false, -1000 - dest)
        if n >= 0 then
          placed = n
          r.TrackFX_Show(tr, n, 2); r.TrackFX_SetOpen(tr, n, false)   -- no pop-up window
        else
          phantom[#phantom + 1] = { pos = w, entry = entry }
          if not FXS.missing[entry.k] then rlog("plugin not installed here: %s", add) end
          FXS.missing[entry.k] = true
        end
      end
    end
    if placed then
      ci = ci + 1
      if r.TrackFX_GetEnabled(tr, placed) ~= (entry.on ~= false) then r.TrackFX_SetEnabled(tr, placed, entry.on ~= false) end
      if entry.k == FXS.T3K.KEY then FXS.T3K.apply(tr, placed, entry) end
      local n = math.min(#(entry.p or {}), r.TrackFX_GetNumParams(tr, placed))
      for k = 1, n do
        local v = entry.p[k]
        if math.abs(r.TrackFX_GetParamNormalized(tr, placed, k - 1) - v) > 2e-6 then
          r.TrackFX_SetParamNormalized(tr, placed, k - 1, v)
        end
      end
    end
  end
  local cur = FXS.chain(tr)
  for j = #cur, ci, -1 do r.TrackFX_Delete(tr, cur[j].idx) end   -- removed by someone else
  FXS.phantom[g] = #phantom > 0 and phantom or nil
end

local function snap_tracks(fresh_fx)
  local t = {}
  for i = 0, r.CountTracks(0) - 1 do
    local tr = r.GetTrack(0, i)
    local _, name = r.GetSetMediaTrackInfo_String(tr, "P_NAME", "", false)
    local g = r.GetTrackGUID(tr)
    local rec = {
      guid = g, idx = i, name = name,
      color = flash_saved[g] or r.GetMediaTrackInfo_Value(tr, "I_CUSTOMCOLOR"),
      depth = r.GetMediaTrackInfo_Value(tr, "I_FOLDERDEPTH"),
    }
    local _, own = r.GetSetMediaTrackInfo_String(tr, "P_EXT:reasync_owner", "", false)
    if own and own ~= "" then rec.owner = own end
    if fresh_fx or not (last and last.tracks and last.tracks[g]) then rec.fx = FXS.snap(tr, g)
    else rec.fx = last.tracks[g].fx end
    if mixmode then
      rec.vol = rnd(r.GetMediaTrackInfo_Value(tr, "D_VOL"))
      rec.pan = rnd(r.GetMediaTrackInfo_Value(tr, "D_PAN"))
      rec.mute = r.GetMediaTrackInfo_Value(tr, "B_MUTE")
      rec.solo = r.GetMediaTrackInfo_Value(tr, "I_SOLO")
    end
    t[g] = rec
  end
  return t
end

local outside_files = {}   -- audio files used here that live outside the shared folder

local function snap_items()
  local t = {}
  outside_files = {}
  for i = 0, r.CountMediaItems(0) - 1 do
    local it = r.GetMediaItem(0, i)
    local g = item_guid(it)
    local rec = {
      guid = g, track = r.GetTrackGUID(r.GetMediaItem_Track(it)),
      pos = rnd(r.GetMediaItemInfo_Value(it, "D_POSITION")),
      len = rnd(r.GetMediaItemInfo_Value(it, "D_LENGTH")),
      mute = r.GetMediaItemInfo_Value(it, "B_MUTE"),
      vol = rnd(r.GetMediaItemInfo_Value(it, "D_VOL")),
      color = r.GetMediaItemInfo_Value(it, "I_CUSTOMCOLOR"),
      kind = "empty",
    }
    local _, own = r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_owner", "", false)
    if own and own ~= "" then rec.owner = own end
    local take = r.GetActiveTake(it)
    if take then
      local _, tn = r.GetSetMediaItemTakeInfo_String(take, "P_NAME", "", false)
      rec.name = tn
      if r.TakeIsMIDI(take) then
        rec.kind = "midi"
        local ok, buf = r.MIDI_GetAllEvts(take, "")
        rec.midi = ok and b64enc(buf) or ""
      else
        rec.kind = "audio"
        rec.soffs = rnd(r.GetMediaItemTakeInfo_Value(take, "D_STARTOFFS"))
        rec.rate = rnd(r.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE"))
        local p = K.proxy_of(it)
        if p == "" then p = source_path(take) end
        if p == "" then
          local _, pend = r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_path", "", false)
          p = pend
        end
        rec.path = p
        if p ~= "" and session_known() and not in_session(p) and r.file_exists(p) then outside_files[p] = true end
      end
    else
      local _, notes = r.GetSetMediaItemInfo_String(it, "P_NOTES", "", false)
      rec.notes = notes
    end
    t[g] = rec
  end
  return t
end

local function snap_markers()
  local t, i = {}, 0
  while true do
    local ret, isrgn, pos, rend, name, idx, color = r.EnumProjectMarkers3(0, i)
    if ret == 0 then break end
    local key = (isrgn and "R" or "M") .. idx
    t[key] = { key = key, rgn = isrgn, idx = idx, pos = rnd(pos),
               rend = isrgn and rnd(rend) or 0, name = name, color = color }
    i = i + 1
  end
  return t
end

local function snap_loop()
  local ts_s, ts_e = r.GetSet_LoopTimeRange2(0, false, false, 0, 0, false)
  local lp_s, lp_e = r.GetSet_LoopTimeRange2(0, false, true, 0, 0, false)
  return { ts_s = rnd(ts_s), ts_e = rnd(ts_e), lp_s = rnd(lp_s), lp_e = rnd(lp_e), rep = r.GetSetRepeat(-1) }
end

function K.snap_tempo()
  local num, den, bpm = r.TimeMap_GetTimeSigAtTime(0, 0)
  return { bpm = rnd(bpm), num = num, den = den }
end

local function encmap(t)
  local m = {}
  for k, v in pairs(t) do m[k] = json.encode(v) end
  return m
end

local function snapshot(force)
  local s = {}
  local now = r.time_precise()
  local fresh_fx = force or now >= FXS.next_at
  if fresh_fx then FXS.next_at = now + FXS.every end
  s.tracks = snap_tracks(fresh_fx); s.tracks_s = encmap(s.tracks)
  s.loop = snap_loop(); s.loop_s = json.encode(s.loop)
  if force or not last then
    s.items = snap_items(); s.items_s = encmap(s.items)
    s.markers = snap_markers(); s.markers_s = encmap(s.markers)
    s.tempo = K.snap_tempo(); s.tempo_s = json.encode(s.tempo)
  else
    s.items, s.items_s = last.items, last.items_s
    s.markers, s.markers_s = last.markers, last.markers_s
    s.tempo, s.tempo_s = last.tempo, last.tempo_s
  end
  return s
end

-- Switch Mixing mode. The track baseline is re-taken so the switch itself
-- sends nothing; whoever switches it ON then shares their mix (see toggle_mixmode).
-- Mixing mode is a mix of its own: switching it on keeps everyone's personal faders/pans/
-- mutes/solos in the project (P_EXT), switching it off puts them back.
local MIXKEY = "P_EXT:reasync_mymix"
local function personal_mix(save)
  for i = 0, r.CountTracks(0) - 1 do
    local tr = r.GetTrack(0, i)
    local _, saved = r.GetSetMediaTrackInfo_String(tr, MIXKEY, "", false)
    if save then
      if (saved or "") == "" then   -- (after a crash mid-mix the saved one is still the right one)
        r.GetSetMediaTrackInfo_String(tr, MIXKEY, json.encode({
          vol = r.GetMediaTrackInfo_Value(tr, "D_VOL"), pan = r.GetMediaTrackInfo_Value(tr, "D_PAN"),
          mute = r.GetMediaTrackInfo_Value(tr, "B_MUTE"), solo = r.GetMediaTrackInfo_Value(tr, "I_SOLO") }), true)
      end
    elseif (saved or "") ~= "" then
      local ok, m = pcall(json.decode, saved)
      if ok and type(m) == "table" then
        if m.vol then r.SetMediaTrackInfo_Value(tr, "D_VOL", m.vol) end
        if m.pan then r.SetMediaTrackInfo_Value(tr, "D_PAN", m.pan) end
        if m.mute then r.SetMediaTrackInfo_Value(tr, "B_MUTE", m.mute) end
        if m.solo then r.SetMediaTrackInfo_Value(tr, "I_SOLO", m.solo) end
      end
      r.GetSetMediaTrackInfo_String(tr, MIXKEY, "", true)
    end
  end
end

function K.my_levels()
  local lv = {}
  for i = 0, r.CountTracks(0) - 1 do
    local tr = r.GetTrack(0, i)
    lv[r.GetTrackGUID(tr)] = { vol = rnd(r.GetMediaTrackInfo_Value(tr, "D_VOL")), pan = rnd(r.GetMediaTrackInfo_Value(tr, "D_PAN")),
                               mute = r.GetMediaTrackInfo_Value(tr, "B_MUTE"), solo = r.GetMediaTrackInfo_Value(tr, "I_SOLO") }
  end
  return lv
end

local function set_mixmode(on)
  local was = mixmode
  mixmode = on and true or false
  if mixmode and not was then personal_mix(true)
  elseif was and not mixmode then personal_mix(false); rlog("mixing mode off: my own mix is back") end
  if last and last.loop then last.loop = snap_loop(); last.loop_s = json.encode(last.loop) end
  ui.sync_transport = mixmode   -- group listen mode (shared play/stop) follows mixing mode (can still be flipped by hand)
  rlog("mixing mode %s (group listen mode %s)", mixmode and "ON" or "OFF", mixmode and "ON" or "OFF")
  if last then
    last.tracks = snap_tracks(); last.tracks_s = encmap(last.tracks)
  end
end

-- Rehearsal mode. Each track carries a tiny pass-through effect, "ReaSync Rehearsal",
-- whose one switch is shown in the track panel; that switch is the setting. (A track
-- without the effect falls back to a flag stored in the project.) Never synced.
K.JS_REL = "ReaSync/reasync_rehearsal.jsfx"
K.JS_SRC = [[
desc:ReaSync Rehearsal
//tags: utility ReaSync
//author: ReaSync
// Rehearsal ON: your recordings/edits on this track stay on your computer until
// you switch it off. Drag right or scroll up = ON, drag left or scroll down = off.
// This effect does nothing to the audio.
slider1:0<0,1,1{off,ON (private)}>Rehearsal
in_pin:none
out_pin:none
options:no_meter
]]
local tcp_note = nil  -- shown in the window when the track-panel switch can't be added right now

function K.ensure_jsfx_file()
  local dir = r.GetResourcePath():gsub("\\", "/") .. "/Effects/ReaSync"
  local path = dir .. "/reasync_rehearsal.jsfx"
  if read_file(path) ~= K.JS_SRC then
    r.RecursiveCreateDirectory(dir, 0)
    local f = io.open(path, "wb")
    if f then f:write(K.JS_SRC); f:close() end
  end
end

local function reh_fx_index(tr)
  for i = 0, r.TrackFX_GetCount(tr) - 1 do
    local ok, ident = r.TrackFX_GetNamedConfigParm(tr, i, "fx_ident")
    if ok and ident:lower():find("reasync_rehearsal", 1, true) then return i end
  end
  return -1
end

local function tcp_has(tr, fx)
  for k = 0, r.CountTCPFXParms(0, tr) - 1 do
    local ok, f, p = r.GetTCPFXParm(0, tr, k)
    if ok and f == fx and p == 0 then return true end
  end
  return false
end

-- Show the effect's switch in the track panel. With SWS: one call. Without: add a
-- "PARM_TCP 0" line to the effect in the track's saved state - REAPER reloads that
-- track's plug-ins when we do, so only while stopped, and only once per track.
local tcp_attempts = {}   -- track guid -> chunk edits tried (never loop reloading a track)
function K.show_in_tcp(tr, fx)
  if tcp_has(tr, fx) then return true end
  if r.SNM_AddTCPFXParm then
    r.SNM_AddTCPFXParm(tr, fx, 0)
    return tcp_has(tr, fx)
  end
  local g = r.GetTrackGUID(tr)
  local tries = tcp_attempts[g] or 0
  if tries >= 2 then return false end
  if r.GetPlayState() ~= 0 then tcp_note = "Track-panel Rehearsal switches will appear when playback stops"; return false end
  r.TrackFX_Show(tr, fx, 2)  -- a floating window changes the saved state; close it first
  local ok, chunk = r.GetTrackStateChunk(tr, "", false)
  if not ok then return false end
  local lines = {}
  for line in (chunk .. "\n"):gmatch("([^\n]*)\n") do lines[#lines + 1] = line end
  local js = nil
  for i, line in ipairs(lines) do
    if line:match("^%s*<JS") and line:lower():find("reasync_rehearsal", 1, true) then js = i; break end
  end
  if not js then return false end
  local close = nil
  for i = js + 1, #lines do if lines[i]:match("^%s*>%s*$") then close = i; break end end
  if not close then return false end
  local insert_at, has = close + 1, false
  for i = close + 1, #lines do
    local s = lines[i]:match("^%s*(%S+)") or ""
    if s == "BYPASS" or s:sub(1, 1) == "<" or s == ">" then insert_at = i; break end
    if s == "PARM_TCP" then has = i end
    if s == "WAK" then insert_at = i; break end
    insert_at = i + 1
  end
  if has then
    -- a PARM_TCP line for this effect exists but REAPER doesn't show it: replace it
    table.remove(lines, has)
    if insert_at > has then insert_at = insert_at - 1 end
  end
  -- 1st try: where REAPER writes it (before WAK); 2nd try: right after the effect's block
  table.insert(lines, tries == 0 and insert_at or close + 1, "PARM_TCP 0")
  tcp_attempts[g] = tries + 1
  r.SetTrackStateChunk(tr, table.concat(lines, "\n"), false)
  local fx2 = reh_fx_index(tr)
  if fx2 >= 0 then r.TrackFX_Show(tr, fx2, 2) end
  if tcp_has(tr, fx2) then return true end
  if tcp_attempts[g] >= 2 then
    -- leave a note for troubleshooting (no console pop-up)
    local f = io.open(BASE .. "/track_panel_debug.txt", "ab")
    if f then
      f:write(os.date() .. "  couldn't show the switch on a track; its effect section:\n")
      for i = math.max(1, js - 2), math.min(#lines, close + 6) do f:write("  " .. lines[i] .. "\n") end
      f:close()
    end
    tcp_note = "Some tracks couldn't show the Rehearsal switch - use the buttons below (details in track_panel_debug.txt)"
  end
  return false
end

-- In a group session every track gets the effect and its track-panel switch.
function K.ensure_rehearsal_controls(now)
  if now < timers.next_tcp_check then return end
  timers.next_tcp_check = now + 2
  tcp_note = nil
  K.ensure_jsfx_file()
  for i = 0, r.CountTracks(0) - 1 do
    local tr = r.GetTrack(0, i)
    local fx = reh_fx_index(tr)
    if fx < 0 then
      for _, name in ipairs({ "JS:" .. K.JS_REL, "JS:ReaSync/reasync_rehearsal", "JS:ReaSync Rehearsal" }) do
        fx = r.TrackFX_AddByName(tr, name, false, -1)
        if fx >= 0 then break end
      end
      if fx >= 0 then
        -- REAPER may auto-open a window for newly added effects: close it
        r.TrackFX_Show(tr, fx, 2)
        r.TrackFX_SetOpen(tr, fx, false)
      end
      if fx >= 0 then
        -- carry over a rehearsal flag set before the effect existed
        local _, v = r.GetSetMediaTrackInfo_String(tr, "P_EXT:reasync_rehearsal", "", false)
        r.TrackFX_SetParam(tr, fx, 0, v == "1" and 1 or 0)
      else
        tcp_note = "Couldn't add the ReaSync Rehearsal effect - use the Rehearsal buttons below"
      end
    end
    if fx >= 0 then K.show_in_tcp(tr, fx) end
  end
end

function K.read_rehearsal()
  local s = {}
  for i = 0, r.CountTracks(0) - 1 do
    local tr = r.GetTrack(0, i)
    local fx, on = reh_fx_index(tr), false
    if fx >= 0 then
      on = r.TrackFX_GetParam(tr, fx, 0) >= 0.5
    else
      local _, v = r.GetSetMediaTrackInfo_String(tr, "P_EXT:reasync_rehearsal", "", false)
      on = v == "1"
    end
    if on then
      local _, n = r.GetSetMediaTrackInfo_String(tr, "P_NAME", "", false)
      s[r.GetTrackGUID(tr)] = (n ~= "" and n) or ("Track " .. (i + 1))
    end
  end
  return s
end

local function set_rehearsal(tr, on)
  local fx = reh_fx_index(tr)
  if fx >= 0 then r.TrackFX_SetParam(tr, fx, 0, on and 1 or 0) end
  r.GetSetMediaTrackInfo_String(tr, "P_EXT:reasync_rehearsal", on and "1" or "", true)
end

-- Items on rehearsal tracks stay local: the snapshot keeps the version everyone
-- else already has, so nothing about them is sent until rehearsal is switched off.
local function apply_hold(s)
  if not next(rehearsal_set) then held_counts = {}; return end
  if not last or s.items == last.items then return end  -- not rescanned: counts unchanged
  held_counts = {}
  local keys = {}
  for k, rec in pairs(s.items) do if rehearsal_set[rec.track] then keys[k] = rec.track end end
  for k, rec in pairs(last.items) do if rehearsal_set[rec.track] then keys[k] = keys[k] or rec.track end end
  for k, g in pairs(keys) do
    if s.items_s[k] ~= last.items_s[k] then held_counts[g] = (held_counts[g] or 0) + 1 end
    s.items[k], s.items_s[k] = last.items[k], last.items_s[k]
  end
end

---------------------------------------------------------------------------
-- Diff
---------------------------------------------------------------------------
local function diff(a, b)
  local ops, dels = {}, {}
  if a.tempo_s ~= b.tempo_s then ops[#ops + 1] = { op = "tempo", rec = b.tempo } end
  -- time selection / loop points (the highlighting) are shared only in Mixing mode
  if mixmode and a.loop_s ~= b.loop_s then ops[#ops + 1] = { op = "loop", rec = b.loop } end
  local function cat(name, cur, cur_s, last_s, sortkey)
    local ups = {}
    for k, s in pairs(cur_s) do if last_s[k] ~= s then ups[#ups + 1] = cur[k] end end
    if sortkey then table.sort(ups, function(x, y) return x[sortkey] < y[sortkey] end) end
    for _, rec in ipairs(ups) do ops[#ops + 1] = { op = name, rec = rec } end
    for k in pairs(last_s) do if not cur_s[k] then dels[#dels + 1] = { op = name .. "_del", key = k } end end
  end
  cat("track", b.tracks, b.tracks_s, a.tracks_s, "idx")
  cat("item", b.items, b.items_s, a.items_s)
  cat("marker", b.markers, b.markers_s, a.markers_s)
  -- items before tracks so deletes are tidy on the other side
  table.sort(dels, function(x, y) return x.op < y.op end) -- item_del < marker_del < track_del
  for _, d in ipairs(dels) do ops[#ops + 1] = d end
  return ops
end

---------------------------------------------------------------------------
-- Messaging
---------------------------------------------------------------------------
local function online()
  return st and st.connected and (os.time() - (st.t or 0)) < 5
end

-- Which object an edit touches (same rule as op_key in the bridge)
local EDIT_OPS = { track = 1, item = 1, marker = 1, tempo = 1, loop = 1, track_del = 1, item_del = 1, marker_del = 1 }
local function op_key(op)
  local k = op.op
  if not EDIT_OPS[k] then return nil end
  if k == "tempo" or k == "loop" then return k end
  local base = k:gsub("_del$", "")
  local id = op.key or (op.rec and (op.rec.guid or op.rec.key))
  return id and (base .. ":" .. id) or nil
end

local function send_ops(ops, to)
  if #ops == 0 or not online() then return end
  if st.role == "join" then
    for _, op in ipairs(ops) do
      local k = op_key(op)
      if k then pending[k] = (pending[k] or 0) + 1 end
    end
  end
  out_seq = out_seq + 1
  local msg = { ops = json.array(ops), seen = applied_seq }
  if to and to ~= "*" then msg.to = to end
  write_atomic(string.format("%s/%012d.json", OUTBOX, out_seq), json.encode(msg))
  ui.sent = ui.sent + #ops
end

-- ReaSync stopped (project closed, script ended, REAPER closing): the bridge leaves the session at once.
-- If ReaSync starts again (a new K.RUN in reasync_alive.json), the bridge rejoins by itself.
function K.leave(why)
  out_seq = out_seq + 1
  write_atomic(string.format("%s/%012d.json", OUTBOX, out_seq),
               json.encode({ ops = json.array({ { op = "_leave", run = K.RUN, why = tostring(why or "") } }) }))
end

-- Full-res on/off for this project: the bridge keeps it (and tells the server what to send)
function K.set_full_res(on)
  out_seq = out_seq + 1
  write_atomic(string.format("%s/%012d.json", OUTBOX, out_seq),
               json.encode({ ops = json.array({ { op = "_full_res", on = on and true or false } }) }))
  if st then st.full_res = on and true or false end
  ui.msg = on and "Full-res: downloading the original audio..." or "Back to proxies for big files"
  rlog("full-res %s", on and "on" or "off")
end

local function list_sorted(map, key)
  local l = json.array({})
  for _, v in pairs(map) do l[#l + 1] = v end
  if key then table.sort(l, function(a, b) return a[key] < b[key] end) end
  return l
end

local function send_full(to)
  local s = snapshot(true)
  apply_hold(s)
  rlog("sending the full project to %s", (to and to ~= "*") and to or "everyone")
  -- a full push to everyone makes this our new baseline; a snapshot for one
  -- newcomer must not, or our unsent edits would never reach the others
  if not to or to == "*" then last = s end
  send_ops({ { op = "full", tracks = list_sorted(s.tracks, "idx"), items = list_sorted(s.items),
               markers = list_sorted(s.markers), tempo = s.tempo, loop = s.loop, mix = mixmode, session = session_name } }, to)
  ui.msg = (to and to ~= "*") and "Sent project to a new arrival" or "Sent full project to everyone"
end

---------------------------------------------------------------------------
-- Apply remote changes
---------------------------------------------------------------------------
local function track_map()
  local m = {}
  for i = 0, r.CountTracks(0) - 1 do local tr = r.GetTrack(0, i); m[r.GetTrackGUID(tr)] = tr end
  return m
end

local function item_map()
  local m = {}
  for i = 0, r.CountMediaItems(0) - 1 do local it = r.GetMediaItem(0, i); m[item_guid(it)] = it end
  return m
end

local function valid_track(tr) return tr and r.ValidatePtr2(0, tr, "MediaTrack*") end
local function valid_item(it) return it and r.ValidatePtr2(0, it, "MediaItem*") end

function K.move_track(tr, cur, want)
  local sel = {}
  for i = 0, r.CountSelectedTracks(0) - 1 do sel[#sel + 1] = r.GetSelectedTrack(0, i) end
  r.SetOnlyTrackSelected(tr)
  r.ReorderSelectedTracks(cur < want and want + 1 or want, 0)
  r.SetTrackSelected(tr, false)
  for _, t in ipairs(sel) do if valid_track(t) then r.SetTrackSelected(t, true) end end
end

local function apply_tracks(list, ctx)
  table.sort(list, function(a, b) return (a.idx or 0) < (b.idx or 0) end)
  for _, rec in ipairs(list) do
    ctx.touched.tracks[rec.guid] = true
    local tr = ctx.tm[rec.guid]
    if not valid_track(tr) then
      local n = r.CountTracks(0)
      local idx = math.min(rec.idx or n, n)
      r.InsertTrackAtIndex(idx, true)
      tr = r.GetTrack(0, idx)
      r.GetSetMediaTrackInfo_String(tr, "GUID", rec.guid, true)
      ctx.tm[rec.guid] = tr
    end
    r.GetSetMediaTrackInfo_String(tr, "P_NAME", rec.name or "", true)
    if mixmode and rec.vol ~= nil then -- levels/mutes only travel in Mixing mode
      r.SetMediaTrackInfo_Value(tr, "D_VOL", rec.vol)
      r.SetMediaTrackInfo_Value(tr, "D_PAN", rec.pan or 0)
      r.SetMediaTrackInfo_Value(tr, "B_MUTE", rec.mute or 0)
      r.SetMediaTrackInfo_Value(tr, "I_SOLO", rec.solo or 0)
    end
    if flash_saved[rec.guid] ~= nil then flash_saved[rec.guid] = rec.color or 0  -- painted once the flash ends
    else r.SetMediaTrackInfo_Value(tr, "I_CUSTOMCOLOR", rec.color or 0) end
    if rec.owner then r.GetSetMediaTrackInfo_String(tr, "P_EXT:reasync_owner", rec.owner, true) end
    if type(rec.fx) == "table" then FXS.apply(tr, rec.guid, rec.fx) end
    local cur = math.floor(r.GetMediaTrackInfo_Value(tr, "IP_TRACKNUMBER")) - 1
    local want = math.min(rec.idx or cur, r.CountTracks(0) - 1)
    if cur ~= want then K.move_track(tr, cur, want) end
  end
  -- folder structure last, once order is settled
  for _, rec in ipairs(list) do
    local tr = ctx.tm[rec.guid]
    if valid_track(tr) then r.SetMediaTrackInfo_Value(tr, "I_FOLDERDEPTH", rec.depth or 0) end
  end
end

-- Find a file someone else's item refers to. For safety this ONLY looks in the
-- shared folder, by bare file name; a path sent by someone else is never opened.
-- And only in THIS session's folder (or where files land before the session is known): another
-- song's Kick.wav is a different Kick.wav. When another song has the very same file, the bridge
-- checks its contents and copies it over (pick_local_name).
local function find_media(path)
  local bn = basename(path)
  if bn == "" or bn:sub(1, 1) == "." then return nil end
  if media_dir and r.file_exists(media_dir .. "/" .. bn) then return media_dir .. "/" .. bn end
  local function search(dir, depth)
    if r.file_exists(dir .. "/" .. bn) then return dir .. "/" .. bn end
    if depth >= 2 then return nil end
    r.EnumerateSubdirectories(dir, -1)
    local i = 0
    while true do
      local sub = r.EnumerateSubdirectories(dir, i)
      if not sub then break end
      local hit = search(dir .. "/" .. sub, depth + 1)
      if hit then return hit end
      i = i + 1
    end
    return nil
  end
  return (media_dir and search(media_dir, 1)) or search(MEDIA_ROOT .. "/Unsorted", 1) or search(MEDIA, 0)
end

-- Proxies (1.4.0+): the server makes a small Opus copy of every big audio file. Unless Full-res is on,
-- that's what arrives (into "ReaSync Proxies/<file>.proxy.opus"), and the item plays it while it keeps
-- saying the original's path (P_EXT:reasync_proxy), so nobody else ever sees a proxy.
K.PROXY_DIR = "ReaSync Proxies"
function K.proxy_file(path)
  local bn = basename(path)
  if not media_dir or bn == "" then return nil end
  local f = media_dir .. "/" .. K.PROXY_DIR .. "/" .. bn .. ".proxy.opus"
  if r.file_exists(f) then return f end
  return nil
end
function K.full_res() return (st and st.full_res) and true or false end
function K.proxy_of(it)   -- the original this item stands in for ("" when it plays its own file)
  local _, o = r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_proxy", "", false)
  return o or ""
end
function K.set_source(take, path)
  local src = r.PCM_Source_CreateFromFile(path)
  if not src then return false end
  local old = r.GetMediaItemTake_Source(take)
  r.SetMediaItemTake_Source(take, src)
  if old then r.PCM_Source_Destroy(old) end
  return true
end

local function apply_item(rec, ctx)
  ctx.touched.items[rec.guid] = true
  local tr = ctx.tm[rec.track]
  if not valid_track(tr) then return end
  local it = ctx.im[rec.guid]
  if not valid_item(it) then it = nil end
  if it then -- item changed type (e.g. glued) -> recreate
    local take = r.GetActiveTake(it)
    local kind = take and (r.TakeIsMIDI(take) and "midi" or "audio") or "empty"
    if kind ~= rec.kind then r.DeleteTrackMediaItem(r.GetMediaItem_Track(it), it); it = nil end
  end
  if not it then
    if rec.kind == "midi" then
      it = r.CreateNewMIDIItemInProj(tr, rec.pos, rec.pos + rec.len, false)
    else
      it = r.AddMediaItemToTrack(tr)
      if rec.kind == "audio" then r.AddTakeToMediaItem(it) end
    end
    r.GetSetMediaItemInfo_String(it, "GUID", rec.guid, true)
    ctx.im[rec.guid] = it
  end
  if r.GetMediaItem_Track(it) ~= tr then r.MoveMediaItemToTrack(it, tr) end
  local take = r.GetActiveTake(it)
  if rec.kind == "midi" and take then
    r.MIDI_SetItemExtents(it, r.TimeMap2_timeToQN(0, rec.pos), r.TimeMap2_timeToQN(0, rec.pos + rec.len))
    if rec.midi and rec.midi ~= "" then r.MIDI_SetAllEvts(take, b64dec(rec.midi)); r.MIDI_Sort(take) end
  else
    r.SetMediaItemInfo_Value(it, "D_POSITION", rec.pos)
    r.SetMediaItemInfo_Value(it, "D_LENGTH", rec.len)
  end
  r.SetMediaItemInfo_Value(it, "B_MUTE", rec.mute or 0)
  r.SetMediaItemInfo_Value(it, "D_VOL", rec.vol or 1)
  if rec.color then r.SetMediaItemInfo_Value(it, "I_CUSTOMCOLOR", rec.color) end
  if rec.owner then r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_owner", rec.owner, true) end
  if take then
    r.GetSetMediaItemTakeInfo_String(take, "P_NAME", rec.name or "", true)
    if rec.kind == "audio" then
      local curp = K.proxy_of(it)
      if curp == "" then curp = source_path(take) end
      if rec.path and rec.path ~= "" and basename(curp) ~= basename(rec.path) then
        local lp = find_media(rec.path)
        if lp then lp = into_session(lp) or lp end
        if lp then
          local src = r.PCM_Source_CreateFromFile(lp)
          if src then
            local old = r.GetMediaItemTake_Source(take)
            r.SetMediaItemTake_Source(take, src)
            if old then r.PCM_Source_Destroy(old) end
            ctx.peaks = true
          end
          r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_path", "", true)
          r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_proxy", "", true)
          ui.missing[basename(rec.path)] = nil
        else
          local px = not K.full_res() and K.proxy_file(rec.path)
          if px and K.set_source(take, px) then
            ctx.peaks = true
            r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_proxy", rec.path, true)
            r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_path", "", true)
            ui.missing[basename(rec.path)] = nil
          else
            -- it played another file until now: silent until the new one is here (retry_missing_media
            -- fills in items that have no file), instead of playing the old one for good
            if source_path(take) ~= "" and r.PCM_Source_CreateFromType then
              local none, old = r.PCM_Source_CreateFromType("WAVE"), r.GetMediaItemTake_Source(take)
              if none and r.SetMediaItemTake_Source(take, none) and old then r.PCM_Source_Destroy(old) end
            end
            r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_proxy", "", true)
            r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_path", rec.path, true)
            ui.missing[basename(rec.path)] = true
          end
        end
      end
      r.SetMediaItemTakeInfo_Value(take, "D_STARTOFFS", rec.soffs or 0)
      r.SetMediaItemTakeInfo_Value(take, "D_PLAYRATE", rec.rate or 1)
    end
  elseif rec.notes then
    r.GetSetMediaItemInfo_String(it, "P_NOTES", rec.notes, true)
  end
end

local function apply_marker(rec)
  local ok = r.SetProjectMarker3(0, rec.idx, rec.rgn, rec.pos, rec.rend or 0, rec.name or "", rec.color or 0)
  if not ok then r.AddProjectMarker2(0, rec.rgn, rec.pos, rec.rend or 0, rec.name or "", rec.idx, rec.color or 0) end
end

local function apply_tempo(rec)
  if r.CountTempoTimeSigMarkers(0) > 0 then
    local _, tpos, _, _, _, _, _, lin = r.GetTempoTimeSigMarker(0, 0)
    r.SetTempoTimeSigMarker(0, 0, tpos, -1, -1, rec.bpm, rec.num, rec.den, lin)
  else
    local num, den = r.TimeMap_GetTimeSigAtTime(0, 0)
    if num ~= rec.num or den ~= rec.den then
      r.SetTempoTimeSigMarker(0, -1, 0, -1, -1, rec.bpm, rec.num, rec.den, false)
    else
      r.SetCurrentBPM(0, rec.bpm, false)
    end
  end
  r.UpdateTimeline()
end

local function apply_loop(rec)
  if not rec then return end
  r.GetSet_LoopTimeRange2(0, true, false, rec.ts_s or 0, rec.ts_e or 0, false)
  r.GetSet_LoopTimeRange2(0, true, true, rec.lp_s or 0, rec.lp_e or 0, false)
  if rec.rep ~= nil and r.GetSetRepeat(-1) ~= rec.rep then r.GetSetRepeat(rec.rep) end
end

local function apply_edits(ops, ctx)
  local tracks = {}
  for _, op in ipairs(ops) do if op.op == "track" then tracks[#tracks + 1] = op.rec end end
  -- tempo first (MIDI positions depend on it), then tracks, then everything else in order
  for _, op in ipairs(ops) do if op.op == "tempo" then apply_tempo(op.rec); ctx.touched.tempo = true end end
  if #tracks > 0 then apply_tracks(tracks, ctx) end
  for _, op in ipairs(ops) do
    local k = op.op
    if k == "item" then apply_item(op.rec, ctx)
    elseif k == "marker" then apply_marker(op.rec); ctx.touched.markers[op.rec.key] = true
    elseif k == "item_del" then
      ctx.touched.items[op.key] = true
      local it = ctx.im[op.key]
      if valid_item(it) then r.DeleteTrackMediaItem(r.GetMediaItem_Track(it), it) end
      ctx.im[op.key] = nil
    elseif k == "track_del" then
      ctx.touched.tracks[op.key] = true
      local tr = ctx.tm[op.key]
      if valid_track(tr) then r.DeleteTrack(tr) end
      ctx.tm[op.key] = nil
    elseif k == "marker_del" then
      ctx.touched.markers[op.key] = true
      r.DeleteProjectMarker(0, tonumber(op.key:sub(2)), op.key:sub(1, 1) == "R")
    end
  end
end

local function apply_full(f, ctx)
  local want_t, want_i, want_m = {}, {}, {}
  for _, t in ipairs(f.tracks or {}) do want_t[t.guid] = true end
  for _, it in ipairs(f.items or {}) do want_i[it.guid] = true end
  for _, m in ipairs(f.markers or {}) do want_m[m.key] = true end
  ctx.touched.full_items = want_i
  for g, it in pairs(ctx.im) do
    local keep = valid_item(it) and rehearsal_set[r.GetTrackGUID(r.GetMediaItem_Track(it))]
    if not want_i[g] and valid_item(it) and not keep then r.DeleteTrackMediaItem(r.GetMediaItem_Track(it), it) end
    if not want_i[g] then ctx.im[g] = nil end
  end
  for i = r.CountTracks(0) - 1, 0, -1 do
    local tr = r.GetTrack(0, i)
    local g = r.GetTrackGUID(tr)
    if not want_t[g] then r.DeleteTrack(tr); ctx.tm[g] = nil end
  end
  for k, m in pairs(snap_markers()) do
    if not want_m[k] then r.DeleteProjectMarker(0, m.idx, m.rgn) end
  end
  if f.mix ~= nil and f.mix ~= mixmode then set_mixmode(f.mix) end
  if f.session and st and st.role == "join" and f.session ~= session_name then set_session(f.session) end
  if f.tempo then apply_tempo(f.tempo) end
  local tl = {}
  for _, t in ipairs(f.tracks or {}) do tl[#tl + 1] = t end
  apply_tracks(tl, ctx)
  for _, it in ipairs(f.items or {}) do apply_item(it, ctx) end
  for _, m in ipairs(f.markers or {}) do apply_marker(m) end
  if mixmode then apply_loop(f.loop) end
  ctx.touched.all = true
end

local function new_touched()
  return { tracks = {}, items = {}, markers = {} }
end

local function run_edit_block(fn, label, touched)
  r.Undo_BeginBlock2(0)
  r.PreventUIRefresh(1)
  local ctx = { tm = track_map(), im = item_map(), peaks = false, touched = touched }
  local ok, err = pcall(fn, ctx)
  r.PreventUIRefresh(-1)
  r.Undo_EndBlock2(0, label, -1)
  r.TrackList_AdjustWindows(false)
  r.UpdateArrange()
  if ctx.peaks then r.Main_OnCommand(40047, 0) end -- Peaks: Build any missing peaks
  if not ok then ui.msg = "Apply error: " .. tostring(err); rlog("ERROR applying remote changes: %s", tostring(err)) end
end

local function is_playing()
  local ps = r.GetPlayState()
  return (ps & 1) == 1 or (ps & 4) == 4, (ps & 4) == 4
end

local function apply_transport(op)
  if not ui.sync_transport then return end
  suppress_until = r.time_precise() + 0.5
  local playing, recording = is_playing()
  if recording then return end -- never let the peer interrupt a local recording
  if op.op == "transport" then
    if op.play then
      if not playing then
        r.SetEditCurPos(op.pos or r.GetCursorPosition(), false, false)
        r.OnPlayButton()
      end
    elseif playing then
      r.OnStopButton()
    end
  elseif op.op == "cursor" and not playing and op.pos then
    r.SetEditCurPos(op.pos, true, false)
  end
end

local function confirm_full()
  if full_confirmed then return true end
  if r.CountTracks(0) == 0 and r.CountMediaItems(0) == 0 then full_confirmed = true; return true end
  local res = r.ShowMessageBox(
    "Your peer is sending their project.\n\nReplace everything in this project tab with theirs?\n" ..
    "(One Ctrl+Z undoes it, but that undo will then sync back to them.)\n\n" ..
    "Tip: open a new empty project tab before joining.", "ReaSync", 4)
  if res == 6 then full_confirmed = true; return true end
  ui.paused = true
  ui.msg = "Paused - you declined the peer's project"
  return false
end

function K.armed_tracks()
  local g = json.array({})
  for i = 0, r.CountTracks(0) - 1 do
    local tr = r.GetTrack(0, i)
    if r.GetMediaTrackInfo_Value(tr, "I_RECARM") == 1 then g[#g + 1] = r.GetTrackGUID(tr) end
  end
  return g
end

-- Show a red record icon on tracks others are recording on (local only, never synced)
-- Tracks someone else is recording on (they pulse red locally - see update_flash).
-- No track icons: Default 6.0 draws those huge over the track's buttons.
local remote_rec_tracks = {}
local function update_rec_icons()
  remote_rec_tracks = {}
  for _, rr in pairs(remote_rec) do for _, g in ipairs(rr.tracks or {}) do remote_rec_tracks[g] = true end end
end

local function restore_rec_icons()
  remote_rec, remote_rec_tracks = {}, {}
end

-- ReaSync 0.2 used track icons; take any it left behind out of the project
function K.clear_old_icons()
  for i = 0, r.CountTracks(0) - 1 do
    local tr = r.GetTrack(0, i)
    local _, ic = r.GetSetMediaTrackInfo_String(tr, "P_ICON", "", false)
    if ic and ic:lower():find("reasync_r", 1, true) then r.GetSetMediaTrackInfo_String(tr, "P_ICON", "", true) end
  end
end

local function handle_rec(op)
  local who = op.user or "Someone"
  if (op.on and not remote_rec[who]) or (not op.on and remote_rec[who]) then
    rlog("%s %s recording", who, op.on and "started" or "stopped")
  end
  if op.on then
    local tm, names = track_map(), {}
    for _, g in ipairs(op.tracks or {}) do
      local tr = tm[g]
      if tr then
        local _, n = r.GetSetMediaTrackInfo_String(tr, "P_NAME", "", false)
        names[#names + 1] = (n ~= "" and n) or ("Track " .. math.floor(r.GetMediaTrackInfo_Value(tr, "IP_TRACKNUMBER")))
      end
    end
    local prev = remote_rec[who]
    remote_rec[who] = { tracks = op.tracks or {}, names = names,
                        start = prev and prev.start or r.time_precise(), seen = r.time_precise() }
  else
    remote_rec[who] = nil
  end
  update_rec_icons()
end

-- Compare my tracks with the server's copy: anything different is shown side by side.
local compare_done = false
local function track_sig(trk, items)
  local t = trk and json.encode({ name = trk.name, color = trk.color, depth = trk.depth }) or "-"
  local its = {}
  for _, it in ipairs(items) do
    local c = {}
    for k2, v in pairs(it) do c[k2] = v end
    if c.path then c.path = basename(c.path) end
    if c.color == 0 then c.color = nil end
    its[#its + 1] = json.encode(c)
  end
  table.sort(its)
  return t .. "|" .. table.concat(its, "|")
end

function K.nothing_to_keep(rows)
  for _, row in ipairs(rows) do
    if row.choice ~= "server" or row.mine_dirty or row.mine_only or row.mine_deleted then return false end
  end
  return true
end
-- which item fields differ (for the log: a difference that keeps coming back needs to be seen)
function K.sig_diff(a, b)
  local out = {}
  for _, k in ipairs({ "pos", "len", "mute", "vol", "color", "kind", "name", "soffs", "rate", "path", "owner", "notes", "midi" }) do
    local x, y = a[k], b[k]
    if k == "path" then x, y = x and basename(x), y and basename(y) end
    if k == "color" then x, y = (x ~= 0) and x or nil, (y ~= 0) and y or nil end
    if x ~= y then out[#out + 1] = k end
  end
  return table.concat(out, ",")
end

local function build_compare(full)
  local s = snapshot(true)
  local srv_t, srv_i = {}, {}
  for _, t in ipairs(full.tracks or {}) do srv_t[t.guid] = t end
  for _, it in ipairs(full.items or {}) do
    srv_i[it.track] = srv_i[it.track] or {}
    table.insert(srv_i[it.track], it)
  end
  local loc_i = {}
  for _, it in pairs(s.items) do
    loc_i[it.track] = loc_i[it.track] or {}
    table.insert(loc_i[it.track], it)
  end
  local rows = {}
  for g, lt in pairs(s.tracks) do
    local st_ = srv_t[g]
    local lsig = track_sig(lt, loc_i[g] or {})
    local ssig = st_ and track_sig(st_, srv_i[g] or {}) or nil
    if lsig ~= ssig then
      local why = {}
      if not st_ then why[1] = "not on the server"
      else
        if lt.name ~= st_.name or lt.color ~= st_.color or lt.depth ~= st_.depth then why[1] = "track" end
        local by = {}
        for _, it in ipairs(srv_i[g] or {}) do by[it.guid] = it end
        for _, it in ipairs(loc_i[g] or {}) do
          local o = by[it.guid]
          if not o then why[#why + 1] = "item only here"
          else local d = K.sig_diff(it, o); if d ~= "" then why[#why + 1] = "item " .. d end; by[it.guid] = nil end
        end
        if next(by) then why[#why + 1] = "item only on the server" end
      end
      rlog("  differs: %s (%s)", lt.name ~= "" and lt.name or g, table.concat(why, "; "))
      local m = localmeta[g] or {}
      local sv = (full.trev or {})[g] or {}
      local choice = "server"
      if not st_ then choice = "mine"
      elseif m.dirty and (m.mtime or 0) >= (sv.mtime or 0) then choice = "mine" end
      rows[#rows + 1] = { guid = g, name = (lt.name ~= "" and lt.name) or ("Track " .. (lt.idx + 1)), idx = lt.idx,
                          mine_n = #(loc_i[g] or {}), server_n = #(srv_i[g] or {}), mine_only = not st_,
                          mine_time = m.mtime, mine_dirty = m.dirty, server_time = sv.mtime, server_by = sv.by,
                          choice = choice }
    end
  end
  -- tracks I deleted while offline (the server still has them)
  for g, st_ in pairs(srv_t) do
    local m = localmeta[g]
    if not s.tracks[g] and m and m.dirty then
      local sv = (full.trev or {})[g] or {}
      rows[#rows + 1] = { guid = g, name = (st_.name ~= "" and st_.name) or ("Track " .. ((st_.idx or 0) + 1)),
                          idx = st_.idx or 0, mine_n = 0, server_n = #(srv_i[g] or {}), mine_deleted = true,
                          mine_time = m.mtime, mine_dirty = true, server_time = sv.mtime, server_by = sv.by,
                          choice = ((m.mtime or 0) >= (sv.mtime or 0)) and "mine" or "server" }
    end
  end
  table.sort(rows, function(a, b) return a.idx < b.idx end)
  return rows
end

-- forward declaration: defined after the edit machinery
local apply_compare

local function handle_ops(ops, from, touched)
  local edits, full = {}, nil
  local function flush()
    if #edits > 0 and not ui.paused then
      local kinds = {}
      for _, e in ipairs(edits) do kinds[e.op] = (kinds[e.op] or 0) + 1 end
      local parts = {}
      for k, n in pairs(kinds) do parts[#parts + 1] = n .. " " .. k end
      table.sort(parts)
      rlog("applying from %s: %s", tostring(from or "?"), table.concat(parts, ", "))
      run_edit_block(function(ctx) apply_edits(edits, ctx) end, "ReaSync: remote edit", touched)
    end
    edits = {}
  end
  for _, op in ipairs(ops) do
    local k = op.op
    if k == "request_full" then full_requests[from or "*"] = true
    elseif k == "transport" or k == "cursor" then apply_transport(op); touched.transport = true
    elseif k == "loop" then  -- no undo point for selections; only shared in Mixing mode
      if mixmode then apply_loop(op.rec); touched.loop = true end
    elseif k == "mixmode" then
      flush()
      set_mixmode(op.on)
      ui.msg = (op.user or "Someone") .. (op.on and " turned Mixing mode ON - levels & mutes are shared"
                                                 or " turned Mixing mode OFF - levels & mutes are yours again")
    elseif k == "shared_mix" then
      flush()
      if mixmode and type(op.levels) == "table" then
        run_edit_block(function(ctx)
          for g, lv in pairs(op.levels) do
            local tr = ctx.tm[g]
            if tr and r.ValidatePtr2(0, tr, "MediaTrack*") then
              if lv.vol then r.SetMediaTrackInfo_Value(tr, "D_VOL", lv.vol) end
              if lv.pan then r.SetMediaTrackInfo_Value(tr, "D_PAN", lv.pan) end
              if lv.mute then r.SetMediaTrackInfo_Value(tr, "B_MUTE", lv.mute) end
              if lv.solo then r.SetMediaTrackInfo_Value(tr, "I_SOLO", lv.solo) end
              touched.tracks[g] = true
            end
          end
        end, "ReaSync: shared mix", touched)
      end
    elseif k == "full" then flush(); full = op
    else edits[#edits + 1] = op end
    ui.recv = ui.recv + 1
  end
  if full and st and st.server and not compare_done then
    compare_done = true
    full_confirmed = true            -- the comparison replaces the "replace everything?" question
    local empty = #(full.tracks or {}) == 0 and #(full.items or {}) == 0 and #(full.markers or {}) == 0
    if empty and (r.CountTracks(0) > 0 or r.CountMediaItems(0) > 0) then
      rlog("the server's copy of this project is empty - uploading mine")
      flush()
      send_full("*")
      ui.msg = "Uploaded your project to the server - it's the shared version now"
      return
    end
    local rows = build_compare(full)
    if #rows > 0 and K.nothing_to_keep(rows) then
      -- none of the differing tracks has an edit of mine the server doesn't (nothing changed here offline):
      -- the server's version is the right one, so take it without asking (the question used to block sync)
      rlog("my copy differs from the server on %d track(s), none edited here since - taking the server's", #rows)
      rows = {}
    end
    if #rows > 0 then
      ui.compare = { full = full, rows = rows, from = from }
      rlog("my copy differs from the server on %d track(s) - waiting for the user to choose", #rows)
      flush()
      return
    end
  end
  if full and confirm_full() then
    rlog("loading the shared project from %s: %d tracks, %d items, %d markers", tostring(from or "?"),
         #(full.tracks or {}), #(full.items or {}), #(full.markers or {}))
    run_edit_block(function(ctx) apply_full(full, ctx) end, "ReaSync: load project", touched)
    ui.msg = "Loaded the shared project"
    for g, rv in pairs(full.trev or {}) do
      localmeta[g] = { rev = rv.rev, mtime = rv.mtime, by = rv.by }
    end
    meta_dirty = true
    -- a brand-new project tab gets saved into its session folder, so it opens next time
    local _, cur_fn = r.EnumProjects(-1)
    if (cur_fn or "") == "" and session_known() then
      local fn = media_dir .. "/" .. session_name .. ".rpp"
      if not r.file_exists(fn) then
        r.Main_SaveProjectEx(0, fn, 8)
        ui.bound_fn = select(2, r.EnumProjects(-1)) or fn
        rlog("saved the new project as %s", fn)
      end
    end
  end
  flush()
end

local function process_inbox(recording)
  local touched = nil
  local function run(ops, from)
    touched = touched or new_touched()
    handle_ops(ops, from, touched)
  end
  -- edits that arrived while we were recording go first, in order
  if not recording and not ui.compare and #deferred > 0 and not ui.paused then
    local q = deferred; deferred = {}
    for _, m in ipairs(q) do run(m.ops, m.from) end
    applied_seq = max_seq
    ui.msg = string.format("Applied %d held-back change(s) from while you recorded", #q)
  end
  for _, fn in ipairs(list_files(INBOX, ".json")) do
    local p = INBOX .. "/" .. fn
    local data = read_file(p)
    os.remove(p)
    if data and not ui.paused then
      local ok, msg = pcall(json.decode, data)
      if ok and type(msg) == "table" and msg.ops then
        local rest = json.array({})
        -- The host's order is final. Echoes of our own edits are already applied here;
        -- while one of ours is still on its way, others' edits to that object were
        -- ordered before it and lose.
        local mine = msg.origin ~= nil and st and msg.origin == st.you
        if type(msg.trev) == "table" then
          for g, rv in pairs(msg.trev) do
            local m = localmeta[g] or {}
            m.rev, m.mtime, m.by = rv.rev, rv.mtime, rv.by
            if mine then m.dirty = nil end   -- the server confirmed our change
            localmeta[g] = m
          end
          meta_dirty = true
        end
        for _, op in ipairs(msg.ops) do
          local k = (st and st.role == "join") and op_key(op) or nil
          if mine then
            if k and (pending[k] or 0) > 0 then pending[k] = pending[k] - 1 end
          elseif k and (pending[k] or 0) > 0 then
            -- dropped: superseded by our own edit
          elseif op.op == "rec" then handle_rec(op)
          elseif op.op == "error_report" then
            local who = op.user or "Someone"
            ui.last_report = { who = who, text = tostring(op.text or "?"), t = r.time_precise() }
            table.insert(feed, 1, { who = who, text = "hit an error (" .. (op.source or "ReaSync") .. "): " ..
                                    tostring(op.text or "?"):sub(1, 80), t = r.time_precise() })
            while #feed > 6 do table.remove(feed) end
            rlog("ERROR REPORT from %s (%s): %s\n%s", who, op.source or "ReaSync", tostring(op.text), tostring(op.trace or ""))
          elseif op.op == "mix_request" then   -- someone wants to copy my mix
            K.send_my_mix(op.user)
          elseif op.op == "mix_reply" then
            K.take_mix(op.user or "someone", op.levels)
          elseif op.op == "chat" then
            chat.add({ who = op.user or "Someone", text = tostring(op.text or ""), t = op.t or os.time(), color = op.color })
            chat.unread = chat.unread + 1
            rlog("chat from %s: %s", tostring(op.user), tostring(op.text))
          elseif op.op == "chat_history" then
            if #chat.msgs == 0 and type(op.msgs) == "table" then
              for _, m in ipairs(op.msgs) do
                chat.add({ who = m.user or "?", text = tostring(m.text or ""), t = m.t or 0, color = m.color })
              end
            end
          elseif op.op == "presence" then
            local who = op.user or "Someone"
            local prev = people[who]
            if op.act and op.act ~= "" and prev and prev.actn ~= op.actn then
              table.insert(feed, 1, { who = who, text = op.act, t = r.time_precise() })
              while #feed > 6 do table.remove(feed) end
            end
            op.seen = r.time_precise()
            op.act_t = (prev and prev.actn == op.actn) and prev.act_t or r.time_precise()
            people[who] = op
          elseif op.op == "mixmode" and recording then
            set_mixmode(op.on) -- a settings switch applies even mid-take
          else rest[#rest + 1] = op end
        end
        if #rest > 0 then
          if recording or ui.compare then deferred[#deferred + 1] = { ops = rest, from = msg.from }
          else run(rest, msg.from) end
        end
        local q = tonumber(msg.seq) or 0
        if q > max_seq then max_seq = q end
        if #deferred == 0 then applied_seq = max_seq end
      elseif not ok then
        rlog("ERROR bad message from the bridge: %s", tostring(msg))
      end
    end
  end
  return touched
end

---------------------------------------------------------------------------
-- Sync loop
---------------------------------------------------------------------------

-- Undo / redo of MY changes only (bound to Ctrl+Z / Ctrl+Shift+Z by the installer).
-- If my action is still REAPER's newest undo point, REAPER's own undo is used. If someone
-- else's edit landed after it, only the tracks/items/markers I changed are put back - and
-- only those nobody has changed since.
local U = { stack = {}, redo = {}, skip_until = 0, seen_cmd = r.GetExtState("ReaSync", "undo_cmd") }
local CAT = { track = "tracks", track_del = "tracks", item = "items", item_del = "items",
              marker = "markers", marker_del = "markers" }
function U.record(ops, a, b, now)
  if now < U.skip_until or ui.paused then return end
  local desc = r.Undo_CanUndo2(0) or ""
  -- a remote edit may have landed on top of my action in this same pass: use what was on top before it
  if desc:find("^ReaSync") then desc = (U.top_before or ""):find("^ReaSync") and "" or (U.top_before or "") end
  local e = U.stack[#U.stack]
  local fresh = not e or e.desc ~= desc or now - e.t > 3   -- one entry per action (a drag stays one)
  for _, op in ipairs(ops) do
    local cat = CAT[op.op]
    if cat then
      local key = (op.rec and (op.rec.guid or op.rec.key)) or op.key
      if fresh then
        e = { desc = desc, t = now, objs = {}, n = 0 }
        U.stack[#U.stack + 1] = e
        while #U.stack > 100 do table.remove(U.stack, 1) end
        U.redo = {}
        fresh = false
      end
      local id = cat .. "|" .. key
      local o = e.objs[id]
      if not o then
        o = { cat = cat, key = key, before = a[cat][key] or false }
        e.objs[id] = o
        e.n = e.n + 1
      end
      o.after = b[cat][key] or false
      o.after_s = b[cat .. "_s"][key] or ""
      e.t = now
    end
  end
end

function K.undo_ops(objs, to_before)
  local cur = snapshot(true)
  local ops, kept = {}, 0
  for _, o in pairs(objs) do
    local want, expect = o.before, o.after_s
    if not to_before then want, expect = o.after, o.before_s or "" end
    if (cur[o.cat .. "_s"][o.key] or "") == expect then
      local kind = o.cat:sub(1, -2)   -- tracks -> track
      if want then ops[#ops + 1] = { op = kind, rec = want }
      else ops[#ops + 1] = { op = kind .. "_del", key = o.key } end
    else
      kept = kept + 1   -- someone changed it after me: theirs stays
    end
  end
  return ops, kept
end

function U.run(which, now)
  local stack = which == "undo" and U.stack or U.redo
  local e = stack[#stack]
  if not e then ui.msg = which == "undo" and "Nothing of yours to undo" or "Nothing to redo"; return end
  -- my action is REAPER's newest undo point: REAPER's own undo/redo does it exactly
  local top
  if which == "undo" then top = r.Undo_CanUndo2(0) else top = r.Undo_CanRedo2(0) end
  local what = e.desc ~= "" and e.desc or "change"
  local msg = string.format("%s your '%s'", which == "undo" and "Undid" or "Redid", what)
  if top and top ~= "" and not top:find("^ReaSync") and top == e.desc then
    r.Main_OnCommand(which == "undo" and 40029 or 40030, 0)
    rlog("%s (REAPER's own): %s", which, top)
  else
    local ops, kept = K.undo_ops(e.objs, which == "undo")
    if #ops > 0 then
      local touched = new_touched()
      run_edit_block(function(ctx) apply_edits(ops, ctx) end, "ReaSync: " .. which .. " my " .. (e.desc ~= "" and e.desc or "change"), touched)
    end
    rlog("%s my '%s': %d thing(s) put back, %d left alone (changed by someone since)", which, e.desc, #ops, kept)
    if kept > 0 then msg = msg .. string.format(" - %d thing(s) someone else changed since were left alone", kept) end
  end
  ui.msg = msg
  table.remove(stack)
  -- what we just did goes out as my edit, but isn't a new undo step
  for _, o in pairs(e.objs) do o.before_s = (o.before and json.encode(o.before)) or "" end
  local other = which == "undo" and U.redo or U.stack
  other[#other + 1] = e
  U.skip_until = now + 0.45
  timers.next_item_scan = 0
end

-- Ctrl+Z stays REAPER's own. But if it just took back someone ELSE's edit (an edit that arrived
-- from the session), put that straight back and undo MY last change instead - before anything is sent.
function U.is_remote(label)
  return label:find("^ReaSync: remote") or label:find("^ReaSync: shared mix") or label:find("^ReaSync: load project")
end
function U.guard(now)
  local redo = r.Undo_CanRedo2(0) or ""
  if redo == U.last_redo then return end
  U.last_redo = redo
  if redo ~= "" and U.is_remote(redo) and U.seen_redo_ok then
    r.Main_OnCommand(40030, 0)   -- Redo: someone else's edit goes back in
    rlog("Ctrl+Z took back someone else's edit (%s) - put it back, undoing my own last change instead", redo)
    U.last_redo = r.Undo_CanRedo2(0) or ""
    U.run("undo", now)
    U.last_redo = r.Undo_CanRedo2(0) or ""
  end
  U.seen_redo_ok = true
end

function U.poll(now)
  local c = r.GetExtState("ReaSync", "undo_cmd")
  if c ~= "" and c ~= U.seen_cmd then
    U.seen_cmd = c
    U.run(c:match("^redo") and "redo" or "undo", now)
  end
end

-- My own mix: in Mixing mode, the one I had before switching it on (kept in the project)
function K.own_levels()
  local lv = K.my_levels()
  if mixmode then
    for i = 0, r.CountTracks(0) - 1 do
      local tr = r.GetTrack(0, i)
      local _, saved = r.GetSetMediaTrackInfo_String(tr, MIXKEY, "", false)
      local ok, m = pcall(json.decode, saved or "")
      if ok and type(m) == "table" and m.vol then
        lv[r.GetTrackGUID(tr)] = { vol = rnd(m.vol), pan = rnd(m.pan or 0), mute = m.mute or 0, solo = m.solo or 0 }
      end
    end
  end
  return lv
end

function K.send_my_mix(to)
  if not to then return end
  send_ops({ { op = "mix_reply", to = to, levels = K.own_levels() } })
  rlog("%s copied my mix", tostring(to))
end

-- someone else's mix becomes MY own mix (in Mixing mode it's what I get back when it's switched off)
function K.take_mix(who, levels)
  if type(levels) ~= "table" then return end
  local n = 0
  r.Undo_BeginBlock2(0)
  for i = 0, r.CountTracks(0) - 1 do
    local tr = r.GetTrack(0, i)
    local lv = levels[r.GetTrackGUID(tr)]
    if type(lv) == "table" then
      n = n + 1
      if mixmode then
        r.GetSetMediaTrackInfo_String(tr, MIXKEY, json.encode({ vol = lv.vol, pan = lv.pan, mute = lv.mute, solo = lv.solo }), true)
      else
        if lv.vol then r.SetMediaTrackInfo_Value(tr, "D_VOL", lv.vol) end
        if lv.pan then r.SetMediaTrackInfo_Value(tr, "D_PAN", lv.pan) end
        if lv.mute then r.SetMediaTrackInfo_Value(tr, "B_MUTE", lv.mute) end
        if lv.solo then r.SetMediaTrackInfo_Value(tr, "I_SOLO", lv.solo) end
      end
    end
  end
  r.Undo_EndBlock2(0, "ReaSync: copy " .. who .. "'s mix", -1)
  if last then last.tracks = snap_tracks(); last.tracks_s = encmap(last.tracks) end
  rlog("copied %s's mix (%d tracks)%s", who, n, mixmode and " - mine for when Mixing mode is off" or "")
  ui.msg = string.format("You now have %s's mix (%d tracks)%s", who, n, mixmode and " - you'll hear it when Mixing mode is off" or "")
end

-- My own mix (in Mixing mode: the one I had before switching it on) becomes the group mix.
function K.push_my_mix()
  local lv = K.own_levels()
  send_ops({ { op = "mix_push", levels = lv } })
  rlog("pushed my mix to the group mix (%s)", mixmode and "my own levels from before Mixing mode" or "my current levels")
  ui.msg = "Your mix is now the group mix" .. (mixmode and " - everyone hears it now" or " - everyone hears it in Mixing mode")
end

local function toggle_mixmode()
  local on = not mixmode
  -- my levels only seed the shared mix for tracks it doesn't have yet (the server keeps it)
  send_ops({ { op = "mixmode", on = on, levels = on and K.my_levels() or nil } })
  set_mixmode(on)
  if on then
    last.loop_s = ""   -- and our current time selection / loop goes out too
    ui.msg = "Mixing mode ON - everyone is hearing the shared mix"
  else
    ui.msg = "Mixing mode OFF - everyone has their own mix back"
  end
end

local function reset_baseline()
  last = snapshot(true)
  last_cc = r.GetProjectStateChangeCount(0)
  last_playing = is_playing()
  last_cursor = r.GetCursorPosition()
end

-- After applying remote edits, accept the new state only for the objects
-- they touched, so local edits made in the meantime still get sent.
local function merge_baseline(t)
  local fresh = snapshot(true)
  if t.all then
    last = fresh
    for k, rec in pairs(fresh.items) do
      if rehearsal_set[rec.track] and not (t.full_items or {})[k] then
        last.items[k], last.items_s[k] = nil, nil  -- still ours alone
      end
    end
  else
    for _, cat in ipairs({ "tracks", "items", "markers" }) do
      for key in pairs(t[cat]) do
        last[cat][key] = fresh[cat][key]
        last[cat .. "_s"][key] = fresh[cat .. "_s"][key]
      end
    end
    if t.tempo then last.tempo, last.tempo_s = fresh.tempo, fresh.tempo_s end
    if t.loop then last.loop, last.loop_s = fresh.loop, fresh.loop_s end
  end
  if t.transport or t.all then
    last_playing = is_playing()
    last_cursor = r.GetCursorPosition()
  end
end

apply_compare = function()
  local c = ui.compare
  if not c then return end
  local f, keep = c.full, {}
  for _, row in ipairs(c.rows) do if row.choice == "mine" then keep[row.guid] = true end end
  local s = snapshot(true)
  local tracks, items, push = json.array({}), json.array({}), {}
  for _, t in ipairs(f.tracks or {}) do if not keep[t.guid] then tracks[#tracks + 1] = t end end
  for _, it in ipairs(f.items or {}) do if not keep[it.track] then items[#items + 1] = it end end
  -- kept tracks the server has stay where the server has them; tracks only I have go after the rest
  local srv_idx, top = {}, -1
  for _, t in ipairs(f.tracks or {}) do srv_idx[t.guid] = t.idx; top = math.max(top, t.idx or 0) end
  local mine_new = {}
  for g in pairs(keep) do if s.tracks[g] and srv_idx[g] == nil then mine_new[#mine_new + 1] = g end end
  table.sort(mine_new, function(a, b) return (s.tracks[a].idx or 0) < (s.tracks[b].idx or 0) end)
  for i, g in ipairs(mine_new) do srv_idx[g] = top + i end
  for g in pairs(keep) do
    if s.tracks[g] then
      local c = {}
      for k2, v in pairs(s.tracks[g]) do c[k2] = v end
      c.idx = srv_idx[g]
      s.tracks[g] = c
    end
  end
  for g in pairs(keep) do
    if s.tracks[g] then tracks[#tracks + 1] = s.tracks[g]; push[#push + 1] = { op = "track", rec = s.tracks[g] }
    else push[#push + 1] = { op = "track_del", key = g } end   -- I deleted it
    for _, it in pairs(s.items) do
      if it.track == g then items[#items + 1] = it; push[#push + 1] = { op = "item", rec = it } end
    end
    for _, it in ipairs(f.items or {}) do
      if it.track == g and not s.items[it.guid] then push[#push + 1] = { op = "item_del", key = it.guid } end
    end
  end
  local merged = {}
  for k2, v in pairs(f) do merged[k2] = v end
  merged.tracks, merged.items = tracks, items
  ui.compare = nil
  local touched = new_touched()
  run_edit_block(function(ctx) apply_full(merged, ctx) end, "ReaSync: load project (with my versions kept)", touched)
  merge_baseline(touched)
  for g, rv in pairs(f.trev or {}) do if not keep[g] then localmeta[g] = { rev = rv.rev, mtime = rv.mtime, by = rv.by } end end
  local t_now = os.time()
  for g in pairs(keep) do
    local m = localmeta[g] or {}
    m.mtime, m.dirty = t_now, true
    localmeta[g] = m
  end
  meta_dirty = true
  if #push > 0 then send_ops(push) end
  local n = 0
  for _ in pairs(keep) do n = n + 1 end
  rlog("comparison settled: kept my version of %d track(s), the server's for the rest", n)
  ui.msg = string.format("Kept your version of %d track(s); the rest came from the server", n)
end

local last_online, last_peers = nil, nil
function K.log_status_change()
  local on = online() and true or false
  local peers = st and st.peer or ""
  if on ~= last_online or peers ~= last_peers then
    if on then rlog("connected (%s) - %s - bridge %s, build %s", st.role or "?", tostring(peers), tostring(st.version), tostring(st.build))
    else rlog("not connected (%s)", st and ((os.time() - (st.t or 0)) > 5 and "bridge not running" or "waiting for peer") or "no bridge status") end
    last_online, last_peers = on, peers
  end
  if st and st.update and st.update.state ~= ui.logged_update then
    ui.logged_update = st.update.state
    rlog("update %s: version %s from %s %s", st.update.state, tostring(st.update.version), tostring(st.update.from),
         st.update.error and ("- " .. st.update.error) or "")
  end
end

-- New tracks and items made here are mine: they get my name, and my colour. Only things that are
-- really new (never seen before in this session) and belong to nobody yet: a split, cut/paste or copy
-- of someone's item keeps their name and colour, and anything that already has a colour keeps it.
local function claim_new(cur)
  if not me.name or not last or ui.paused then return end
  local known = ui.known or {}
  ui.known = known
  for g in pairs(last.tracks) do known[g] = true end
  if cur.items ~= last.items or not ui.known_items then
    for g in pairs(last.items) do known[g] = true end
    ui.known_items = true
  end
  local col = me.auto and me.native() or nil
  local tmap, imap
  for g, rec in pairs(cur.tracks) do
    if not known[g] and not last.tracks[g] and (rec.owner or "") == "" then
      tmap = tmap or track_map()
      local tr = tmap[g]
      if tr then
        r.GetSetMediaTrackInfo_String(tr, "P_EXT:reasync_owner", me.name, true)
        rec.owner = me.name
        if col and (rec.color or 0) == 0 then r.SetMediaTrackInfo_Value(tr, "I_CUSTOMCOLOR", col); rec.color = col end
        cur.tracks_s[g] = json.encode(rec)
      end
    end
    known[g] = true
  end
  if cur.items == last.items then return end
  for g, rec in pairs(cur.items) do
    if not known[g] and not last.items[g] and (rec.owner or "") == "" then
      imap = imap or item_map()
      local it = imap[g]
      if it then
        r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_owner", me.name, true)
        rec.owner = me.name
        if col and (rec.color or 0) == 0 then r.SetMediaItemInfo_Value(it, "I_CUSTOMCOLOR", col); rec.color = col end
        cur.items_s[g] = json.encode(rec)
      end
    end
    known[g] = true
  end
  if tmap or imap then r.UpdateArrange() end
end

-- ReaSync works with ONE project: its tab. Any other tab is closed (REAPER asks to save it if
-- needed); if it stays open, ReaSync keeps its own tab in front and never syncs the other one.
-- A different project opened INTO ReaSync's tab stops ReaSync, so it can't overwrite the session.
function K.stop(reason)
  rlog("STOPPED: %s", reason)
  ui.stopped = reason
  K.leave(reason)   -- before the message box, which waits for a click
  r.ShowMessageBox(reason, "ReaSync", 0)
end

function K.same_content()
  local had, common = 0, 0
  for _ in pairs(last and last.tracks or {}) do had = had + 1 end
  local n = r.CountTracks(0)
  if had == 0 then return n == 0 and r.CountMediaItems(0) == 0 end
  for i = 0, n - 1 do if last.tracks[r.GetTrackGUID(r.GetTrack(0, i))] then common = common + 1 end end
  return common > 0
end

function K.one_project()
  local mine = cur_proj
  if not mine then return true end
  if r.ValidatePtr and not r.ValidatePtr(mine, "ReaProject*") then
    K.stop("ReaSync's project was closed, so ReaSync has stopped.\n\nOpen the project again from the ReaSync launcher.")
    return false
  end
  local tabs, i = {}, 0
  while true do
    local p = r.EnumProjects(i)
    if not p then break end
    tabs[#tabs + 1] = p
    i = i + 1
  end
  ui.close_tried = ui.close_tried or {}
  if #tabs > 1 then
    for _, p in ipairs(tabs) do
      if p ~= mine and not ui.close_tried[tostring(p)] then
        ui.close_tried[tostring(p)] = true
        if not ui.one_warned then
          ui.one_warned = true
          r.ShowMessageBox("ReaSync works with one project at a time, so the other project tab is being closed" ..
                           " (REAPER asks first if it has unsaved changes).\n\nTo work on another project, open it" ..
                           " from the ReaSync launcher.", "ReaSync", 0)
        end
        r.SelectProjectInstance(p)
        r.Main_OnCommand(40860, 0)   -- Close current project tab (REAPER asks to save it if needed)
        rlog("closed another project tab (ReaSync works with one project at a time)")
      end
    end
  end
  if r.EnumProjects(-1) ~= mine then
    r.SelectProjectInstance(mine)
    ui.msg = "ReaSync works with one project at a time - close your other project tab"
    return false
  end
  local _, fn = r.EnumProjects(-1)
  fn = fn or ""
  if fn ~= ui.bound_fn then
    if K.same_content() then ui.bound_fn = fn   -- saved under another name: same project
    else
      K.stop("A different project was opened in ReaSync's tab, so ReaSync has stopped (it won't send that" ..
             " project to the session).\n\nOpen the session again from the ReaSync launcher.")
      return false
    end
  end
  return true
end

-- Pick a new colour: my tracks/items that still have my old colour change with it.
local function set_my_color(rgb)
  local old = math.floor(me.native())
  me.rgb = rgb
  me.save()
  local new = me.native()
  rlog("my colour is now %s", me.hex())
  if not me.name or old == new then return end
  local n = 0
  r.Undo_BeginBlock2(0)
  for i = 0, r.CountTracks(0) - 1 do
    local tr = r.GetTrack(0, i)
    local _, own = r.GetSetMediaTrackInfo_String(tr, "P_EXT:reasync_owner", "", false)
    local g = r.GetTrackGUID(tr)
    local cur = flash_saved[g] or r.GetMediaTrackInfo_Value(tr, "I_CUSTOMCOLOR")
    if own == me.name and math.floor(cur) == old then
      if flash_saved[g] ~= nil then flash_saved[g] = new else r.SetMediaTrackInfo_Value(tr, "I_CUSTOMCOLOR", new) end
      n = n + 1
    end
  end
  for i = 0, r.CountMediaItems(0) - 1 do
    local it = r.GetMediaItem(0, i)
    local _, own = r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_owner", "", false)
    if own == me.name and math.floor(r.GetMediaItemInfo_Value(it, "I_CUSTOMCOLOR")) == old then
      r.SetMediaItemInfo_Value(it, "I_CUSTOMCOLOR", new)
      n = n + 1
    end
  end
  r.Undo_EndBlock2(0, "ReaSync: my colour", -1)
  r.UpdateArrange()
  timers.next_item_scan = 0   -- send the recoloured items right away
  ui.msg = string.format("Your colour changed - %d of your tracks/items recoloured", n)
end

-- my tracks and items that have no colour yet (made with colouring off, or before ReaSync) get mine
function K.colour_uncoloured()
  if not me.name then ui.msg = "Not connected yet"; return end
  local col, n = me.native(), 0
  r.Undo_BeginBlock2(0)
  for i = 0, r.CountTracks(0) - 1 do
    local tr = r.GetTrack(0, i)
    local _, own = r.GetSetMediaTrackInfo_String(tr, "P_EXT:reasync_owner", "", false)
    if own == me.name and flash_saved[r.GetTrackGUID(tr)] == nil and math.floor(r.GetMediaTrackInfo_Value(tr, "I_CUSTOMCOLOR")) == 0 then
      r.SetMediaTrackInfo_Value(tr, "I_CUSTOMCOLOR", col); n = n + 1
    end
  end
  for i = 0, r.CountMediaItems(0) - 1 do
    local it = r.GetMediaItem(0, i)
    local _, own = r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_owner", "", false)
    if own == me.name and math.floor(r.GetMediaItemInfo_Value(it, "I_CUSTOMCOLOR")) == 0 then
      r.SetMediaItemInfo_Value(it, "I_CUSTOMCOLOR", col); n = n + 1
    end
  end
  r.Undo_EndBlock2(0, "ReaSync: colour my uncoloured tracks/items", -1)
  r.UpdateArrange()
  timers.next_item_scan = 0
  ui.msg = n > 0 and string.format("Coloured %d of your track(s)/item(s) that had no colour", n)
                  or "All your tracks and items already have a colour"
end

local function read_status()
  local lv = read_launch()
  if lv and launch and lv.seq ~= launch.seq and not ui.restart_pending then
    rlog("the launcher opened another project (%s) - switching", tostring(lv.project_name))
    ui.restart_pending = r.time_precise()
  end
  local d = read_file(STATUS_FILE)
  if d then
    local ok, s = pcall(json.decode, d)
    if ok and type(s) == "table" then st = s end
  end
  if st and st.server and st.project_id and st.target then K.meta_open(st.target, st.project_id) end
  if st and st.name and st.name ~= me.name then me.name = st.name; rlog("my name in this project: %s", me.name) end
  local rgb = me.load()
  if rgb then set_my_color(rgb) end
  -- When ReaSync starts while already connected, catch up. (New arrivals after
  -- that are handled by the host's bridge, which asks us for a snapshot for them.)
  if st and st.session ~= seen_session then
    seen_session = st.session; pending = {}
    if st.server and seen_session then compare_done = false; startup_checked = false end
  end
  if st and st.server and st.project_name and st.project_name ~= "" and st.project_name ~= session_name then
    set_session(st.project_name)   -- a server project: its folder is named after the project
  elseif st and not session_name then
    set_session(st.role == "host" and K.host_session_name() or "Unsorted")
  end
  -- a project someone uploaded (a consolidated .zip): the bridge has unpacked it; open it and upload it
  local imp_raw = read_file(BASE .. "/import.json")
  if imp_raw and st and st.server and not is_playing() then
    local ok, imp = pcall(json.decode, imp_raw)
    os.remove(BASE .. "/import.json")
    if ok and type(imp) == "table" and imp.project_id == st.project_id and imp.rpp and r.file_exists(imp.rpp) then
      r.Main_openProject(imp.rpp)   -- in ReaSync's tab (REAPER asks to save what was there, if needed)
      local _, nfn = r.EnumProjects(-1)
      if norm_path(nfn or "") ~= norm_path(imp.rpp) then
        ui.msg = "The uploaded project wasn't opened - open the project again from the launcher to get it"
      else
        cur_proj = r.EnumProjects(-1)
        ui.bound_fn = nfn
        reset_baseline()
        compare_done, startup_checked, full_confirmed = false, false, false   -- -> uploads it (the project is empty)
        rlog("opened the uploaded project %s - uploading it to the server", imp.rpp)
        ui.msg = "Opened the uploaded project - sending it to the server"
      end
    end
  end
  -- back online after a drop-out (or a crash): compare my tracks with the server's again
  local on = online() and true or false
  if on and not ui.was_online and st.server then compare_done = false; startup_checked = false end
  ui.was_online = on
  if online() and not startup_checked then
    startup_checked = true
    if ui.paused then return end
    if st.role == "host" then send_full()
    else send_ops({ { op = "request_full" } }) end
  end
end

function K.transport_detect(now, ops)
  local playing = is_playing()
  local cur = r.GetCursorPosition()
  if ui.sync_transport and now >= suppress_until then
    if playing ~= last_playing then
      ops[#ops + 1] = { op = "transport", play = playing, pos = rnd(cur) }
    elseif not playing and math.abs(cur - last_cursor) > 1e-6 then
      ops[#ops + 1] = { op = "cursor", pos = rnd(cur) }
    end
  end
  last_playing, last_cursor = playing, cur
end

-- While connected, tint REAPER's timeline + transport red so a shared session
-- never looks like a solo one. Temporary: never saved into the theme.
K.TINT = { col_tl_bg = { 120, 22, 22 }, col_trans_bg = { 95, 18, 18 } }
local tint_saved = nil
local function set_live_tint(on)
  if not r.SetThemeColor then return end
  if on and not tint_saved then
    tint_saved = {}
    for key, c in pairs(K.TINT) do
      tint_saved[key] = r.GetThemeColor(key, 0)
      r.SetThemeColor(key, r.ColorToNative(c[1], c[2], c[3]), 0)
    end
    r.ThemeLayout_RefreshAll()
  elseif not on and tint_saved then
    for key, c in pairs(tint_saved) do r.SetThemeColor(key, c, 0) end
    tint_saved = nil
    r.ThemeLayout_RefreshAll()
  end
end

-- Blink tracks orange while they wait for files. Local only: snapshots report the real colour.
K.FLASH = r.ColorToNative(255, 150, 0) | 0x1000000
K.REC_FLASH = r.ColorToNative(225, 40, 40) | 0x1000000
local function update_flash(now)
  local on = math.floor(now * 2.5) % 2 == 0
  local rec_on = math.floor(now * 1.5) % 2 == 0
  local tm = track_map()
  local signal = {}
  for g in pairs(waiting_tracks) do signal[g] = "wait" end
  for g in pairs(remote_rec_tracks) do signal[g] = "rec" end
  for g, kind in pairs(signal) do
    local tr = tm[g]
    if tr then
      local cur = r.GetMediaTrackInfo_Value(tr, "I_CUSTOMCOLOR")
      if flash_saved[g] == nil then
        flash_saved[g] = cur
      elseif cur ~= flash_last[g] then
        flash_saved[g] = cur  -- the user recoloured it mid-flash: that's the real colour now
      end
      local paint
      if kind == "rec" then paint = rec_on and K.REC_FLASH or flash_saved[g]
      else paint = on and K.FLASH or flash_saved[g] end
      r.SetMediaTrackInfo_Value(tr, "I_CUSTOMCOLOR", paint)
      flash_last[g] = paint
    end
  end
  for g, orig in pairs(flash_saved) do
    if not signal[g] then
      local tr = tm[g]
      if tr then
        local cur = r.GetMediaTrackInfo_Value(tr, "I_CUSTOMCOLOR")
        r.SetMediaTrackInfo_Value(tr, "I_CUSTOMCOLOR", cur ~= flash_last[g] and cur or orig)
      end
      flash_saved[g], flash_last[g] = nil, nil
    end
  end
end

local function stop_flash()
  waiting_tracks, remote_rec_tracks = {}, {}
  update_flash(0)
end

-- What's still on its way, for my window and for everyone else's People panel
local function sync_summary(now)
  local miss = {}
  for n in pairs(ui.missing) do miss[#miss + 1] = n end
  table.sort(miss)
  local shown = json.array({})
  for i = 1, math.min(#miss, 3) do shown[i] = miss[i] end
  local x = nil
  for _, t in ipairs((st and st.transfers) or {}) do
    if t.dir == "in" and t.size and t.size > 0 then
      local left = t.size - (t.done or 0)
      if not x or left > x.left then
        x = { name = t.name, pct = math.floor(100 * (t.done or 0) / t.size), rate = t.rate or 0, left = left }
      end
    end
  end
  local pend = 0
  for _, v in pairs(pending) do pend = pend + v end
  -- edits normally come back from the host within a moment; only report a real backlog
  if pend > 0 then timers.pend_since = timers.pend_since or now else timers.pend_since = nil end
  if timers.pend_since and now - timers.pend_since < 1.5 then pend = 0 end
  return { nmiss = #miss, miss = shown, pend = pend, held = #deferred,
           xfer = x and { name = x.name, pct = x.pct, rate = math.floor(x.rate) } or nil }
end

-- Every audio file used in the session must live in the session folder and be
-- linked from there: copy/move anything else in and relink it. Only ever touches
-- files this person put into their own project.
function K.auto_collect()
  if not session_known() or not next(outside_files) then return end
  local moved, failed, done = 0, 0, {}
  r.Undo_BeginBlock2(0)
  r.PreventUIRefresh(1)
  for i = 0, r.CountMediaItems(0) - 1 do
    local it = r.GetMediaItem(0, i)
    for t = 0, r.CountTakes(it) - 1 do
      local take = r.GetTake(it, t)
      if take and not r.TakeIsMIDI(take) then
        local p = source_path(take)
        if p ~= "" and not in_session(p) and r.file_exists(p) then
          if done[p] == nil then
            done[p] = into_session(p) or false
            if done[p] then moved = moved + 1 else failed = failed + 1 end
          end
          if done[p] then
            local src = r.PCM_Source_CreateFromFile(done[p])
            local old = r.GetMediaItemTake_Source(take)
            r.SetMediaItemTake_Source(take, src)
            if old then r.PCM_Source_Destroy(old) end
          end
        end
      end
    end
  end
  r.PreventUIRefresh(-1)
  r.Undo_EndBlock2(0, "ReaSync: put media into the session folder", -1)
  outside_files = {}
  ui.copy_failed = failed
  if moved > 0 then
    r.Main_OnCommand(40047, 0)
    r.UpdateArrange()
    ui.msg = string.format("Put %d file(s) into the session folder and linked them from there", moved)
    rlog("put %d file(s) into the session folder (%d failed)", moved, failed)
  end
end

-- Every 10 minutes (if anything changed): a copy of the project in <session>/Backups,
-- keeping the newest 48 (8 hours). Saved as a copy - the project keeps its own file.
K.BACKUP_EVERY, K.BACKUP_KEEP = 600, 48
function K.timed_backup(now)
  if not session_known() then return end
  timers.next_backup = timers.next_backup or (now + K.BACKUP_EVERY)
  if now < timers.next_backup then return end
  timers.next_backup = now + K.BACKUP_EVERY
  local cc = r.GetProjectStateChangeCount(0)
  if cc == timers.backup_cc then return end   -- nothing changed since the last backup
  local dir = media_dir .. "/Backups"
  r.RecursiveCreateDirectory(dir, 0)
  local fn = string.format("%s/%s %s.rpp", dir, session_name, os.date("%Y-%m-%d %H%M%S"))
  r.Main_SaveProjectEx(0, fn, 0)   -- no &8: a copy; the project's own file is unchanged
  if r.file_exists(fn) then
    timers.backup_cc = cc
    rlog("backup saved: %s", fn)
    local all = list_files(dir, ".rpp")
    for i = 1, #all - K.BACKUP_KEEP do os.remove(dir .. "/" .. all[i]) end
  else
    rlog("ERROR backup failed: %s", fn)
  end
end

-- Every few seconds: attach received files to items that were waiting for them,
-- and ask for anything still missing (only by name; only the shared folder answers).
function K.retry_missing_media(now)
  if now < timers.next_media_check then return end
  timers.next_media_check = now + 1.5
  local missing, attached, proxies = {}, 0, 0
  waiting_tracks = {}
  for i = 0, r.CountMediaItems(0) - 1 do
    local it = r.GetMediaItem(0, i)
    local take = r.GetActiveTake(it)
    if take and not r.TakeIsMIDI(take) and source_path(take) == "" then
      local _, want = r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_path", "", false)
      if want ~= "" then
        local lp = find_media(want)
        if lp then lp = into_session(lp) or lp end
        local px = not lp and not K.full_res() and K.proxy_file(want)
        if lp or px then
          if attached == 0 then r.PreventUIRefresh(1) end
          local src = r.PCM_Source_CreateFromFile(lp or px)
          if src then r.SetMediaItemTake_Source(take, src) end
          r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_path", "", true)
          r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_proxy", px and want or "", true)
          attached = attached + 1
        else
          missing[basename(want)] = true
          waiting_tracks[r.GetTrackGUID(r.GetMediaItem_Track(it))] = true
        end
      end
    elseif take and not r.TakeIsMIDI(take) then
      -- playing a proxy: swap in the original once it's here; with Full-res on, ask for it
      local orig = K.proxy_of(it)
      if orig ~= "" then
        local lp = find_media(orig)
        if lp then lp = into_session(lp) or lp end
        if lp then
          if attached == 0 then r.PreventUIRefresh(1) end
          if K.set_source(take, lp) then
            r.GetSetMediaItemInfo_String(it, "P_EXT:reasync_proxy", "", true)
            attached = attached + 1
          end
        else
          proxies = proxies + 1
          if K.full_res() then missing[basename(orig)] = true end
        end
      end
    end
  end
  ui.proxies = proxies
  if not ui.paused then
    local done = FXS.T3K.retry(missing, waiting_tracks)
    if done > 0 then
      ui.msg = "TONE3000's models arrived"
      rlog("loaded %d TONE3000 setup(s): the models arrived", done)
    end
  end
  if attached > 0 then
    r.PreventUIRefresh(-1)
    r.Main_OnCommand(40047, 0)
    r.UpdateArrange()
    ui.msg = string.format("Attached %d received file(s)", attached)
    rlog("attached %d received file(s)", attached)
  end
  ui.missing = missing
  local names = json.array({})
  for n in pairs(missing) do names[#names + 1] = n end
  if #names == 0 then ui.need_logged = nil end
  if #names > 0 and now >= timers.next_need and not ui.paused then
    timers.next_need = now + 6
    table.sort(names)
    local all = table.concat(names, ", ")
    if all ~= ui.need_logged or now >= (timers.need_log or 0) then   -- (not the same line every 6 s)
      ui.need_logged, timers.need_log = all, now + 600
      rlog("missing %d file(s), asking for them: %s", #names, all)
    end
    -- at most 50 are looked at per request: take turns, so files nobody has don't block the rest
    if #names > 50 then
      local from = (ui.need_from or 0) % #names
      local some = json.array({})
      for i = 1, 50 do some[i] = names[(from + i - 1) % #names + 1] end
      ui.need_from, names = from + 50, some
    end
    send_ops({ { op = "need_media", names = names } })
  end
end

local function sync_step(now)
  U.top_before = r.Undo_CanUndo2(0)
  if now >= timers.next_status then timers.next_status = now + 0.5; read_status(); K.log_status_change(); set_live_tint(online() and true or false) end
  if now >= (ui.next_alive or 0) then  -- lets the launcher see that ReaSync is running
    ui.next_alive = now + 2
    write_atomic(BASE .. "/reasync_alive.json", json.encode({ t = os.time(), seq = launch and launch.seq or 0, run = K.RUN }))
  end

  if not K.one_project() then return end   -- only ReaSync's project, nothing else, is ever synced
  U.guard(now)   -- (first: before any incoming edit or anything going out)

  local _, recording = is_playing()

  -- tell the others we're recording (repeated every 2 s so it clears if we drop out)
  if recording ~= local_rec then rlog("I %s recording", recording and "started" or "stopped") end
  if recording ~= local_rec or (recording and now - rec_sent_at > 2) then
    local_rec, rec_sent_at = recording, now
    if not ui.paused then
      send_ops({ { op = "rec", on = recording, tracks = recording and K.armed_tracks() or json.array({}) } })
    end
  end
  -- forget others' recording indicators that stopped refreshing
  local expired = false
  for who, rr in pairs(remote_rec) do
    if now - rr.seen > 6 then remote_rec[who] = nil; expired = true end
  end
  if expired then update_rec_icons() end
  if recording then update_flash(now) end
  for who, p in pairs(people) do
    if now - p.seen > 8 then people[who] = nil end
  end

  -- 1. apply everyone else's edits first (the host's order wins).
  --    While we record, they wait, so recording works exactly as it would alone.
  local touched = process_inbox(recording)
  if touched then merge_baseline(touched) end
  if not recording then
    for to in pairs(full_requests) do send_full(to) end
    full_requests = {}
    K.retry_missing_media(now)
    if not ui.paused then K.auto_collect() end
    update_flash(now)
    if online() then K.ensure_rehearsal_controls(now) end
    K.timed_backup(now)
  end

  -- 2. then send our own changes. While recording, items/markers/tempo are frozen
  --    and the new takes go out (with their audio) as soon as we stop.
  local cc = r.GetProjectStateChangeCount(0)
  local force = false
  if not recording and (cc ~= last_cc or now >= timers.next_item_scan) then
    force = true; last_cc = cc; timers.next_item_scan = now + K.ITEM_RESCAN
  end
  local reh = K.read_rehearsal()
  local changed = false
  for g in pairs(reh) do if not rehearsal_set[g] then changed = true end end
  for g in pairs(rehearsal_set) do if not reh[g] then changed = true; force = true end end
  for g, n in pairs(reh) do if not rehearsal_set[g] then rlog("rehearsal ON: %s", n) end end
  for g, n in pairs(rehearsal_set) do if not reh[g] then rlog("rehearsal off: %s (sharing held takes)", n) end end
  rehearsal_set = reh
  if ui.compare then meta_save(now); return end   -- nothing goes out until the comparison is settled
  r.SetExtState("ReaSync", "alive", tostring(r.time_precise()), false)   -- the undo/redo actions check this
  if not recording then U.poll(now) end
  local cur = snapshot(force)
  -- a file from elsewhere goes into the session folder first, so the item goes out once, with its final
  -- file name (that name may differ: Kick_2.wav when there's a Kick.wav already)
  if force and not ui.paused and next(outside_files) and session_known() then
    K.auto_collect()
    cur = snapshot(true)
  end
  claim_new(cur)
  apply_hold(cur)
  local ops = diff(last, cur)
  U.record(ops, last, cur, now)
  K.transport_detect(now, ops)
  if not ui.paused then   -- online or not: an edit not yet confirmed by the server is "mine"
    local t_now = os.time()
    for _, op in ipairs(ops) do
      local g = (op.op == "track" and op.rec.guid) or (op.op == "track_del" and op.key) or
                (op.op == "item" and op.rec.track) or (op.op == "item_del" and last.items[op.key] and last.items[op.key].track)
      if g then
        local m = localmeta[g] or {}
        m.mtime, m.dirty = t_now, true
        localmeta[g] = m
        meta_dirty = true
      end
    end
  end
  last = cur
  meta_save(now)

  -- presence: what I'm doing, for everyone else's People panel
  local desc = r.Undo_CanUndo2(0)
  if desc and desc ~= "" and not desc:find("^ReaSync") and desc ~= my_action then
    my_action, my_action_n = desc, my_action_n + 1
  end
  local playing = is_playing()
  local sel = json.array({})
  for i = 0, math.min(r.CountSelectedTracks(0), 3) - 1 do
    local tr = r.GetSelectedTrack(0, i)
    local _, n = r.GetSetMediaTrackInfo_String(tr, "P_NAME", "", false)
    sel[#sel + 1] = (n ~= "" and n) or ("Track " .. math.floor(r.GetMediaTrackInfo_Value(tr, "IP_TRACKNUMBER")))
  end
  if r.CountSelectedTracks(0) > 3 then sel[#sel + 1] = "..." end
  local sync = sync_summary(now)
  ui.sync = sync
  local pres = { op = "presence", play = playing, rec = recording,
                 pos = rnd(playing and r.GetPlayPosition() or r.GetCursorPosition()),
                 sel = sel, act = my_action or "", actn = my_action_n, sync = sync, reh = json.array({}),
                 color = me.hex() }
  for g, name in pairs(rehearsal_set) do pres.reh[#pres.reh + 1] = { name = name, held = held_counts[g] or 0 } end
  local key = json.encode({ pres.play, pres.rec, sel, pres.actn, playing and 0 or pres.pos, pres.color,
                            sync.nmiss, sync.pend > 0, sync.held, sync.xfer and sync.xfer.name or "",
                            sync.xfer and (sync.xfer.pct // 10) or 0, pres.reh })
  if key ~= last_pres_key or now - pres_sent_at > 1 then
    last_pres_key, pres_sent_at = key, now
    pres.plug = K.plugins_used(now)
    ops[#ops + 1] = pres
  end

  if not ui.paused then send_ops(ops) end
end

---------------------------------------------------------------------------
-- UI
---------------------------------------------------------------------------
local last_cap = 0

-- The names of the plugins this copy uses, for "Plugins used in song" in the launcher (only the names).
-- Sent when they change, and now and then (the server may have been updated or restarted meanwhile).
function K.plugins_used(now)
  if now < (timers.next_plug or 0) then return nil end
  timers.next_plug = now + 5
  local seen, l = {}, json.array({})
  for t = -1, r.CountTracks(0) - 1 do
    local tr = t < 0 and r.GetMasterTrack(0) or r.GetTrack(0, t)
    for i = 0, tr and r.TrackFX_GetCount(tr) - 1 or -1 do
      local _, ident = r.TrackFX_GetNamedConfigParm(tr, i, "fx_ident")
      local ok, n = r.TrackFX_GetNamedConfigParm(tr, i, "fx_name")
      if not ok or (n or "") == "" then _, n = r.TrackFX_GetFXName(tr, i, "") end
      n = n or ""
      if n:match("^JS: ") and (ident or "") ~= "" then n = "JS:" .. ident:gsub("\\", "/") end
      if n ~= "" and not seen[n] and not n:lower():find("reasync", 1, true) then seen[n] = true; l[#l + 1] = n end
    end
  end
  table.sort(l)
  local key = json.encode(l)
  if key == timers.plug_key and now < (timers.plug_again or 0) then return nil end
  timers.plug_key, timers.plug_again = key, now + 60
  return l
end

function K.status_text()
  if not st or (os.time() - (st.t or 0)) > 5 then
    return "Bridge not running - open the project from the ReaSync launcher", 0.95, 0.55, 0.35
  elseif st.connected then
    local lat = st.latency_ms and string.format("  (%d ms)", math.floor(st.latency_ms + 0.5)) or ""
    if st.role == "host" then
      return string.format("Hosting %d: %s%s", st.peers or 1, st.peer or "?", lat), 0.45, 0.9, 0.55
    end
    if st.server then
      return string.format("Connected to %s - project \"%s\"%s", st.peer or "the server", st.project_name or "?", lat), 0.45, 0.9, 0.55
    end
    return string.format("Connected to host %s%s", st.peer or "?", lat), 0.45, 0.9, 0.55
  elseif st.role == "host" then
    if st.code then
      return "Waiting for peer - pairing code:  " .. st.code, 0.95, 0.8, 0.35
    elseif st.public then
      return "Waiting for peer - give them:  " .. st.public, 0.95, 0.8, 0.35
    elseif st.upnp == "working" then
      return "Opening port on router (UPnP)...", 0.95, 0.8, 0.35
    elseif st.upnp == "failed" or st.upnp == "blocked" then
      return string.format("Hosting on port %s - UPnP %s, see bridge window", tostring(st.port or "?"), st.upnp), 0.95, 0.55, 0.35
    end
    return string.format("Hosting on port %s - waiting for peer", tostring(st.port or "?")), 0.95, 0.8, 0.35
  elseif st.error then
    return tostring(st.error), 0.95, 0.45, 0.35
  else
    return "Connecting to " .. tostring(st.target or "?") .. " ...", 0.95, 0.8, 0.35
  end
end

local function button(x, y, w, h, label, click, on)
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

-- UI scale: Windows/macOS display scaling (gfx.ext_retina) x the user's A-/A+ choice
local ui_zoom = tonumber(r.GetExtState("ReaSync", "ui_zoom")) or 1.0
local S = 1.0
local max_h = 1400
local function P(v) return math.floor(v * S + 0.5) end
local function apply_scale()
  local dpi = (gfx.ext_retina and gfx.ext_retina > 0) and gfx.ext_retina or 1
  S = dpi * ui_zoom * (ui.fit or 1)   -- (fit: shrinks to fit the window - no scrolling)
  gfx.setfont(1, "Arial", P(15))
  gfx.setfont(2, "Arial", P(11))
end
local function set_zoom(z)
  ui_zoom = math.max(0.7, math.min(3.0, math.floor(z * 10 + 0.5) / 10))
  r.SetExtState("ReaSync", "ui_zoom", string.format("%.1f", ui_zoom), true)
  apply_scale()
  ui.msg = string.format("Text size %d%%", math.floor(ui_zoom * 100 + 0.5))
end

function K.fmt_mb(b) return string.format("%.1f MB", (b or 0) / 1048576) end
function K.fmt_rate(bps)
  if not bps or bps <= 0 then return "starting..." end
  if bps >= 1048576 then return string.format("%.1f MB/s", bps / 1048576) end
  return string.format("%d KB/s", math.floor(bps / 1024))
end
function K.fmt_eta(secs)
  if not secs or secs ~= secs or secs == math.huge then return "" end
  secs = math.floor(secs + 0.5)
  if secs < 60 then return string.format("~%ds left", secs) end
  return string.format("~%dm%02ds left", secs // 60, secs % 60)
end

-- What the Chat & progress and Rehearsal windows show (they're separate scripts).
function K.publish_ui()
  local now = r.time_precise()
  local s = { live = online() and true or false, project = st and st.project_name or session_name, zoom = ui_zoom,
              others = 0, unread = chat.unread, paused = ui.paused and true or false, msg = ui.msg,
              full_res = K.full_res(), proxies = ui.proxies or 0, progress = json.array({}), recording = json.array({}),
              people = json.array({}), feed = json.array({}), chat = json.array({}), tracks = json.array({}),
              tcp_note = tcp_note, compare = ui.compare and #ui.compare.rows or 0 }
  local names = {}
  for who in pairs(people) do names[#names + 1] = who end
  table.sort(names)
  s.others = #names
  local function add(text, rr, gg, bb, frac) s.progress[#s.progress + 1] = { text = text, col = { rr, gg, bb }, frac = frac } end
  local busy = false
  if online() then
    for _, t in ipairs(st.transfers or {}) do
      busy = true
      local arrow = t.dir == "in" and ("\xE2\x86\x93 from " .. t.peer) or ("\xE2\x86\x91 to " .. t.peer)
      if (t.size or 0) > 0 then
        local frac = math.min(1, (t.done or 0) / t.size)
        local eta = (t.rate or 0) > 0 and (t.size - t.done) / t.rate or nil
        local extra = (t.queued or 0) > 0 and string.format("  (+%d queued)", t.queued) or ""
        if t.waiting then
          add(string.format("%s:  %s   %s   waiting...%s", arrow, t.name, K.fmt_mb(t.size), extra), 0.95, 0.8, 0.4)
        else
          add(string.format("%s:  %s   %d%%  %s / %s   %s  %s%s", arrow, t.name, math.floor(frac * 100),
              K.fmt_mb(t.done), K.fmt_mb(t.size), K.fmt_rate(t.rate), K.fmt_eta(eta), extra), 0.75, 0.85, 1, frac)
        end
      else
        add(string.format("%s:  %d file(s) queued", arrow, t.queued or 0), 0.75, 0.85, 1)
      end
    end
  end
  local nmiss = 0
  for _ in pairs(ui.missing) do nmiss = nmiss + 1 end
  if nmiss > 0 then add(string.format("Missing media: %d file(s) - requesting them automatically...", nmiss), 0.95, 0.6, 0.4) end
  local sm = ""
  local sy = ui.sync
  if online() and sy then
    local parts = {}
    if sy.nmiss > 0 then parts[#parts + 1] = string.format("%d file(s) missing", sy.nmiss) end
    if sy.pend > 0 then parts[#parts + 1] = string.format("%d edit(s) waiting for the server", sy.pend) end
    if sy.held > 0 then parts[#parts + 1] = string.format("%d change(s) held while you record", sy.held) end
    if #parts > 0 then sm = "Syncing: " .. table.concat(parts, ", ")
    elseif not busy then sm = "\xE2\x9C\x93 Everything in sync" end
  end
  ui.sync_summary = sm
  if sm ~= "" then add(sm, sm:find("^Syncing") and 0.95 or 0.45, sm:find("^Syncing") and 0.75 or 0.9, sm:find("^Syncing") and 0.35 or 0.55) end
  if local_rec then add("\xE2\x97\x8F You're recording - syncing resumes when you stop", 1, 0.3, 0.3) end
  for who, rr in pairs(remote_rec) do
    local secs = math.floor(now - rr.start)
    local on = #rr.names > 0 and (" on " .. table.concat(rr.names, ", ")) or ""
    s.recording[#s.recording + 1] = string.format("\xE2\x97\x8F %s is recording%s  %d:%02d", who, on, secs // 60, secs % 60)
  end
  for _, who in ipairs(names) do
    local p = people[who]
    local where = r.format_timestr_pos(p.pos or 0, "", -1)
    local state
    if p.rec then state = "\xE2\x97\x8F REC at " .. where
    elseif p.play then state = "\xE2\x96\xB6 playing " .. where
    else state = "\xE2\x96\xA0 stopped at " .. where end
    local sel = (p.sel and #p.sel > 0) and ("  |  on " .. table.concat(p.sel, ", ")) or ""
    local e = { name = who, color = p.color, rec = p.rec and true or false, line = string.format("%s   %s%s", who, state, sel) }
    if p.reh and #p.reh > 0 then
      local parts = {}
      for _, t in ipairs(p.reh) do parts[#parts + 1] = string.format("%s (%d held)", t.name, t.held or 0) end
      e.reh = "\xF0\x9F\x8E\xA7 rehearsing on " .. table.concat(parts, ", ")
    end
    local q = p.sync
    if q then
      if q.xfer then e.sync, e.sync_col = string.format("\xE2\x86\xBB receiving %s  %d%%  %s", q.xfer.name, q.xfer.pct, K.fmt_rate(q.xfer.rate)), { 0.75, 0.85, 1 }
      elseif (q.nmiss or 0) > 0 then e.sync, e.sync_col = string.format("missing %d: %s", q.nmiss, table.concat(q.miss or {}, ", ")), { 0.95, 0.6, 0.4 }
      elseif (q.pend or 0) > 0 or (q.held or 0) > 0 then e.sync, e.sync_col = string.format("\xE2\x86\xBB catching up (%d edit(s))", (q.pend or 0) + (q.held or 0)), { 0.95, 0.8, 0.4 }
      else e.sync, e.sync_col = "\xE2\x9C\x93 in sync", { 0.45, 0.9, 0.55 } end
    end
    if p.act and p.act ~= "" then
      local ago = math.floor(now - (p.act_t or now))
      e.last = string.format("last: %s  (%s)", p.act, ago < 60 and (ago .. "s ago") or (ago // 60 .. "m ago"))
    end
    s.people[#s.people + 1] = e
  end
  for i = 1, math.min(#feed, 5) do
    local f = feed[i]
    local ago = math.floor(now - f.t)
    s.feed[#s.feed + 1] = string.format("%s: %s  - %s", f.who, f.text, ago < 60 and (ago .. "s") or (ago // 60 .. "m"))
  end
  for i = math.max(1, #chat.msgs - 99), #chat.msgs do
    local m = chat.msgs[i]
    s.chat[#s.chat + 1] = { who = m.who, text = m.text, t = m.t, color = m.color }
  end
  for i = 0, r.CountTracks(0) - 1 do
    local tr = r.GetTrack(0, i)
    local g = r.GetTrackGUID(tr)
    local _, n = r.GetSetMediaTrackInfo_String(tr, "P_NAME", "", false)
    s.tracks[#s.tracks + 1] = { g = g, i = i + 1, name = (n ~= "" and n) or ("Track " .. (i + 1)), on = rehearsal_set[g] ~= nil,
                                held = held_counts[g] or 0, armed = r.GetMediaTrackInfo_Value(tr, "I_RECARM") == 1 }
  end
  local enc = json.encode(s)
  if enc ~= ui.ui_last then ui.ui_last = enc; write_atomic(BASE .. "/ui_state.json", enc) end
end

function K.track_by_guid(g)
  for i = 0, r.CountTracks(0) - 1 do
    local tr = r.GetTrack(0, i)
    if r.GetTrackGUID(tr) == g then return tr end
  end
end

local chat_send   -- (defined further down)
function K.panel_commands()
  local dirp = BASE .. "/ui_cmd"
  for _, fn in ipairs(list_files(dirp, ".json")) do
    local d = read_file(dirp .. "/" .. fn)
    os.remove(dirp .. "/" .. fn)
    local ok, c = pcall(json.decode, d or "")
    if ok and type(c) == "table" then
      if c.cmd == "chat" and type(c.text) == "string" then chat_send(c.text)
      elseif c.cmd == "chat_read" then chat.unread = 0
      elseif c.cmd == "full_res" then K.set_full_res(c.on)
      -- the launcher's sync buttons (it asks the user first for Push and Pull)
      elseif c.cmd == "push_full" then
        if online() then send_full("*"); ui.msg = "Sending your project to the server..." else ui.msg = "Not connected" end
      elseif c.cmd == "pull_full" then
        if online() then full_confirmed = true; send_ops({ { op = "request_full" } }); ui.msg = "Requested the server's project"
        else ui.msg = "Not connected" end
      elseif c.cmd == "pause" then
        local want = c.on and true or false
        if ui.paused ~= want then
          ui.paused = want
          reset_baseline()
          ui.msg = want and "Paused - local edits are not sent" or "Resumed - use Push/Pull in the launcher to catch up"
        end
      elseif c.cmd == "copy_mix" and type(c.user) == "string" then
        if not online() then ui.msg = "Not connected"
        elseif r.ShowMessageBox("Replace your own mix with " .. c.user .. "'s?\n\n(Only your faders, pans, mutes and solos;" ..
                                " Undo puts yours back.)", "ReaSync", 1) == 1 then
          send_ops({ { op = "mix_request", to = c.user } })
          ui.msg = "Getting " .. c.user .. "'s mix..."
        end
      elseif c.cmd == "rehearsal" and c.g then
        local tr = K.track_by_guid(c.g)
        if tr then
          local _, n = r.GetSetMediaTrackInfo_String(tr, "P_NAME", "", false)
          set_rehearsal(tr, c.on and true or false)
          ui.msg = c.on and (n .. ": rehearsal on - your takes on it stay with you")
                         or (n .. ": rehearsal off - your takes on it are being shared now")
        end
      end
    end
  end
end

-- open the Chat & progress / Rehearsal window (separate scripts) unless it's already open
K.PANELS = { chat = "ReaSync - Chat & progress.lua", rehearsal = "ReaSync - Rehearsal.lua" }
open_panel = function(key, user)
  local ok, a = pcall(json.decode, read_file(BASE .. "/panel_" .. key .. ".json") or "")
  if ok and type(a) == "table" and os.time() - (tonumber(a.t) or 0) < 3 then
    if user then ui.msg = "That window is already open (look for its tab in the docker)" end
    return
  end
  local path = SCRIPT_DIR .. K.PANELS[key]
  if not r.AddRemoveReaScript or not r.file_exists(path) then return end
  local id = r.AddRemoveReaScript(true, 0, path, true)
  rlog("opening the %s window (%s) - action id %s", key, path, tostring(id))
  if id and id ~= 0 then r.Main_OnCommand(id, 0) end
end

local function draw()
  gfx.set(0.12, 0.12, 0.14); gfx.rect(0, 0, gfx.w, gfx.h, 1)
  local click = (gfx.mouse_cap & 1) == 1 and (last_cap & 1) == 0
  last_cap = gfx.mouse_cap
  gfx.setfont(1)
  local live = online()
  if live then
    local pulse = 0.62 + 0.08 * math.sin(r.time_precise() * 3)
    gfx.set(pulse, 0.1, 0.1); gfx.rect(0, 0, gfx.w, P(30), 1)
    gfx.set(1, 1, 1)
    local label
    if st.server then
      local n = 0
      for _ in pairs(people) do n = n + 1 end
      label = string.format("\xE2\x97\x8F LIVE  -  %s  -  %d other%s here", st.project_name or session_name or "project",
                            n, n == 1 and "" or "s")
      if chat.unread > 0 then label = label .. string.format("  -  %d new message%s (chat is in the launcher)", chat.unread, chat.unread == 1 and "" or "s") end
    else
      local n = (st.role == "host") and (st.peers or 1) or 1
      label = string.format("\xE2\x97\x8F LIVE SESSION  -  %s  -  %d other%s", st.role == "host" and "hosting" or "joined",
                            n, n == 1 and "" or "s")
    end
    local tw = gfx.measurestr(label)
    gfx.x, gfx.y = (gfx.w - tw) / 2, P(7); gfx.drawstr(label)
  else
    gfx.set(0.25, 0.25, 0.28); gfx.rect(0, 0, gfx.w, P(30), 1)
    gfx.set(0.75, 0.75, 0.78)
    local label = "OFFLINE - not syncing"
    local tw = gfx.measurestr(label)
    gfx.x, gfx.y = (gfx.w - tw) / 2, P(7); gfx.drawstr(label)
  end
  if K.logo_ok then   -- the logo, at the left of the banner
    local iw, ih = gfx.getimgdim(K.LOGO_SLOT)
    if iw and iw > 0 then gfx.blit(K.LOGO_SLOT, P(26) / ih, 0, 0, 0, iw, ih, P(4), P(2)) end
  end
  -- text size: A- / A+ in the banner (also the - and + keys)
  if button(gfx.w - P(64), P(4), P(28), P(22), "A-", click) then set_zoom(ui_zoom - 0.1) end
  if button(gfx.w - P(32), P(4), P(28), P(22), "A+", click) then set_zoom(ui_zoom + 0.1) end
  local y = P(40)
  local function line(txt, rr, gg, bb)
    gfx.set(rr or 0.85, gg or 0.85, bb or 0.85); gfx.x, gfx.y = P(14), y; gfx.drawstr(txt)
    y = y + gfx.texth + P(6)
  end
  -- versions to choose between after (re)connecting: a pop-up window of its own, that scrolls
  if ui.compare and not ui.cmp then K.compare_window(true) elseif ui.cmp and not ui.compare then K.compare_window(false) end
  if ui.compare then
    local rows = ui.compare.rows
    line(string.format("Your copy differs from the server on %d track(s).", #rows), 1, 0.85, 0.5)
    line("Pick the version to keep for each track (nothing changes until you press Apply):", 0.9, 0.8, 0.6)
    local today = os.date("%Y%m%d")
    local function when(t)
      if not t then return "time unknown" end
      t = math.floor(t)
      return os.date("%Y%m%d", t) == today and os.date("%H:%M", t) or os.date("%d %b %H:%M", t)
    end
    local function n_items(n) return string.format("%d item%s", n, n == 1 and "" or "s") end
    local top, bottom = y, gfx.h - P(48)
    local rh = gfx.texth + P(40)
    local max_scroll = math.max(0, #rows * rh - (bottom - top))
    if gfx.mouse_wheel ~= 0 then
      ui.cmp.scroll = ui.cmp.scroll - gfx.mouse_wheel / 120 * rh
      gfx.mouse_wheel = 0
    end
    ui.cmp.scroll = math.max(0, math.min(ui.cmp.scroll, max_scroll))
    local bw = (gfx.w - P(52)) / 2
    y = top - ui.cmp.scroll
    for _, row in ipairs(rows) do
      if y + rh > top and y < bottom then   -- only the rows in view (and only they take clicks)
        local inview = y >= top - P(2) and y + rh <= bottom + P(2)
        gfx.set(0.95, 0.95, 0.95); gfx.x, gfx.y = P(14), y; gfx.drawstr(row.name)
        local by = y + gfx.texth + P(4)
        local ml = row.mine_deleted and ("Mine: deleted at " .. when(row.mine_time))
                   or string.format("Mine: %s, %s%s", n_items(row.mine_n), when(row.mine_time), row.mine_dirty and " (unsent)" or "")
        local sl = row.mine_only and "Server: doesn't have it"
                   or string.format("Server: %s, %s%s", n_items(row.server_n), when(row.server_time),
                                    row.server_by and (" by " .. row.server_by) or "")
        if button(P(14), by, bw, P(26), ml, click and inview, row.choice == "mine") then row.choice = "mine" end
        if button(P(24) + bw, by, bw, P(26), sl, click and inview, row.choice == "server") then row.choice = "server" end
      end
      y = y + rh
    end
    -- what's above/below, the scroll bar, and the buttons (always visible at the bottom)
    gfx.set(0.12, 0.12, 0.14); gfx.rect(0, P(30), gfx.w, top - P(30) - P(2), 1)
    gfx.set(0.3, 0.2, 0.06); gfx.rect(0, P(34), gfx.w, top - P(38), 1)
    y = P(40)
    line(string.format("Your copy differs from the server on %d track(s).", #rows), 1, 0.85, 0.5)
    line("Pick the version to keep for each track (nothing changes until you press Apply):", 0.9, 0.8, 0.6)
    if max_scroll > 0 then
      local th = bottom - top
      local kh = math.max(P(30), th * th / (#rows * rh))
      gfx.set(0.25, 0.25, 0.28); gfx.rect(gfx.w - P(10), top, P(6), th, 1)
      gfx.set(0.6, 0.6, 0.65); gfx.rect(gfx.w - P(10), top + (th - kh) * ui.cmp.scroll / max_scroll, P(6), kh, 1)
    end
    gfx.set(0.12, 0.12, 0.14); gfx.rect(0, bottom, gfx.w, gfx.h - bottom, 1)
    local yb = bottom + P(10)
    if button(P(14), yb, P(220), P(28), "Apply my choices", click, true) then apply_compare() end
    if button(P(244), yb, P(240), P(28), "Use the server's for all", click) then
      for _, row in ipairs(rows) do row.choice = "server" end
      apply_compare()
    end
    if button(P(494), yb, P(200), P(28), "Keep mine for all", click) then
      for _, row in ipairs(rows) do row.choice = "mine" end
    end
    gfx.setfont(2); gfx.set(0.6, 0.6, 0.65); gfx.x, gfx.y = P(710), yb + P(8)
    gfx.drawstr(max_scroll > 0 and "(scroll for more)" or "")
    gfx.setfont(1)
    gfx.update()
    return
  end
  -- an update offered by the host
  local up = st and st.update
  if up and online() then
    if up.state == "available" and not ui.update_dismissed then
      gfx.set(0.16, 0.3, 0.55); gfx.rect(0, y - P(4), gfx.w, P(62), 1)
      gfx.set(1, 1, 1); gfx.x, gfx.y = P(14), y
      gfx.drawstr(string.format("Update available from %s: ReaSync %s (you have %s)", up.from or "the host", up.version or "?", VERSION))
      y = y + gfx.texth + P(6)
      if button(P(14), y, P(220), P(24), "Update & restart", click, true) then
        send_ops({ { op = "_update", action = "accept" } })
        ui.msg = "Downloading the update..."
      end
      if button(P(244), y, P(120), P(24), "Not now", click) then ui.update_dismissed = true end
      y = y + P(36)
    elseif up.state == "downloading" then
      line(string.format("Downloading ReaSync %s from %s... %d%%", up.version or "", up.from or "the host", up.progress or 0), 0.6, 0.8, 1)
    elseif up.state == "permission" then
      line("Windows is asking for permission to update ReaSync (look for the prompt)...", 0.95, 0.8, 0.35)
    elseif up.state == "installed" then
      line("Update installed - restarting ReaSync...", 0.45, 0.9, 0.55)
      if not ui.restart_pending then ui.restart_pending = r.time_precise() + 1.5 end
    elseif up.state == "failed" then
      line("Update failed: " .. tostring(up.error or "?"), 0.95, 0.5, 0.35)
      if button(P(14), y, P(160), P(24), "Try again", click) then
        send_ops({ { op = "_update", action = "accept" } }); ui.msg = "Trying the update again..."
      end
      y = y + P(32)
    end
  end
  -- the connection: only when something's wrong (the LIVE banner and the launcher show the rest)
  if not (st and st.connected) or (os.time() - (st.t or 0)) > 5 then line(K.status_text()) end
  local ops = string.format("%d sent  \xC2\xB7  %d received", ui.sent, ui.recv)
  if ui.paused then line("Sync is paused - your edits aren't sent. Resume it in the launcher.", 0.95, 0.75, 0.35) end
  if (ui.proxies or 0) > 0 and not K.full_res() then
    line(string.format("%d take(s) play low-res proxies - a render would use them. Turn on Full-res audio before rendering.",
                       ui.proxies), 0.95, 0.75, 0.35)
  end
  local nmiss = 0
  for _ in pairs(ui.missing) do nmiss = nmiss + 1 end
  if nmiss > 0 then line(string.format("Missing media: %d file(s) - requesting them automatically...", nmiss), 0.95, 0.6, 0.4) end
  local now = r.time_precise()
  if online() then
    local nx = #(st.transfers or {})
    local sm = ui.sync_summary or ""
    local busy = sm:find("^Syncing")
    if nx > 0 then sm = string.format("\xE2\x86\xBB %d file transfer(s) - see Chat & progress", nx) end
    if sm ~= "" then   -- the sync state, with the edit counts after it in small grey
      if nx > 0 then gfx.set(0.75, 0.85, 1) elseif busy then gfx.set(0.95, 0.75, 0.35) else gfx.set(0.45, 0.9, 0.55) end
      gfx.x, gfx.y = P(14), y; gfx.drawstr(sm)
      gfx.setfont(2); gfx.set(0.5, 0.5, 0.55); gfx.y = y + P(2); gfx.drawstr("      " .. ops); gfx.setfont(1)
      y = y + gfx.texth + P(6)
    else
      line(ops, 0.5, 0.5, 0.55)
    end
  else
    line(ops, 0.5, 0.5, 0.55)
  end
  for who, rr in pairs(remote_rec) do
    local secs = math.floor(now - rr.start)
    local on = #rr.names > 0 and (" on " .. table.concat(rr.names, ", ")) or ""
    local blink = (math.floor(now * 2) % 2 == 0) and 1 or 0.55
    line(string.format("\xE2\x97\x8F %s is recording%s  %d:%02d", who, on, secs // 60, secs % 60), blink, 0.25, 0.25)
  end
  if (ui.copy_failed or 0) > 0 then
    line(string.format("%d audio file(s) couldn't be copied into the session folder (disk full / no access?)",
                       ui.copy_failed), 0.95, 0.6, 0.3)
  end
  if local_rec then
    line("\xE2\x97\x8F You're recording - syncing resumes when you stop", 1, 0.3, 0.3)
    if #deferred > 0 then line(string.format("   %d incoming change(s) waiting", #deferred), 0.85, 0.6, 0.5) end
  end
  if ui.msg ~= "" then line(ui.msg, 0.75, 0.75, 0.8) end

  y = y + P(4)
  -- the buttons: a grid that uses the window's width (more columns when it's wide). Your name, colour,
  -- invites and the connection's details are in the launcher, so they aren't repeated here.
  local B = {
    { "Group listen mode: " .. (ui.sync_transport and "ON" or "OFF"), ui.sync_transport, function() ui.sync_transport = not ui.sync_transport end },
    { "Mixing mode: " .. (mixmode and "ON" or "OFF"), mixmode, function()
        if online() then toggle_mixmode() else ui.msg = "Not connected" end end },
    { "Push my mix to the group mix", false, function()
        if not online() then ui.msg = "Not connected"
        elseif r.ShowMessageBox("Make your mix the group mix?\n\nEveryone hears it whenever Mixing mode is on" ..
                                (mixmode and " - right now." or "."), "ReaSync", 1) == 1 then
          K.push_my_mix()
        end end },
    { "Rehearsal", false, function() open_panel("rehearsal", true) end },
    { "Colour my new stuff: " .. (me.auto and "ON" or "OFF"), me.auto, function() me.auto = not me.auto; me.save() end },
    { "Colour my uncoloured stuff", false, function() K.colour_uncoloured() end },
    { "Record here: " .. (ui.rec_shared and "ON" or "OFF"), ui.rec_shared, function()
        ui.rec_shared = not ui.rec_shared
        r.SetExtState("ReaSync", "rec_shared", ui.rec_shared and "1" or "0", true)
        apply_record_path(ui.rec_shared)
        ui.msg = ui.rec_shared and "This project now records into the shared folder"
                                or "This project records to its usual folder again" end },
    { "Save project here", false, function() save_project_here() end },
    { "Open shared folder", false, function() K.open_folder(media_dir or MEDIA_ROOT) end },
    { "Change folder...", false, function()
        local p, unavailable = pick_folder("Folder for ReaSync sessions", MEDIA_ROOT)
        if not p and unavailable then
          local ok, v = r.GetUserInputs("ReaSync sessions folder", 1, "Folder for ReaSync sessions:,extrawidth=320", MEDIA_ROOT)
          if ok and v ~= "" then p = v:gsub("\\", "/"):gsub("/+$", "") end
        end
        if p then
          MEDIA_ROOT = p
          r.SetExtState("ReaSync", "media_root", MEDIA_ROOT, true)
          set_session(session_name or "Unsorted")
          ui.msg = "Sessions now go to " .. media_dir
        end end },
    { gfx.dock(-1) > 0 and "Undock" or "Dock", false, function() gfx.dock(gfx.dock(-1) > 0 and 0 or 1) end },
    { "Full-res audio: " .. (K.full_res() and "ON" or "OFF"), K.full_res(), function()
        if not online() then ui.msg = "Not connected" else K.set_full_res(not K.full_res()) end end },
  }
  -- grouped under small headings (by B's order above), at most 3 buttons a group so the strip stays short.
  -- Green means ON. Groups sit side by side when the window is wide and wrap when it's narrow. (Chat,
  -- sync controls, your name and colour are in the launcher.)
  local G = {
    { "MIX", { B[1], B[2], B[3] } },
    { "AUDIO", { B[12] } },
    { "COLOURS", { B[5], B[6] } },
    { "RECORDING", { B[7], B[8] } },
    { "FOLDERS", { B[9], B[10] } },
    { "WINDOWS", { B[4], B[11] } },
  }
  local bh, ggap = P(26), P(14)
  local avail = gfx.w - P(28)
  local gcols = math.max(1, math.min(#G, math.floor((avail + ggap) / (P(200) + ggap))))
  local gw = math.min(P(250), (avail - ggap * (gcols - 1)) / gcols)
  y = y + P(4)
  gfx.setfont(2)
  local th = gfx.texth
  gfx.setfont(1)
  for row0 = 1, #G, gcols do
    local tallest = 0
    for gi = row0, math.min(#G, row0 + gcols - 1) do
      local g, x = G[gi], P(14) + (gi - row0) * (gw + ggap)
      gfx.setfont(2); gfx.set(0.72, 0.72, 0.78); gfx.x, gfx.y = x + P(1), y; gfx.drawstr(g[1]); gfx.setfont(1)
      gfx.set(0.3, 0.3, 0.35); gfx.line(x, y + th + P(1), x + gw - 1, y + th + P(1))
      local by = y + th + P(5)
      for _, b in ipairs(g[2]) do
        if b then
          if button(x, by, gw, bh, b[1], click, b[2]) then b[3]() end
          by = by + bh + P(5)
        end
      end
      tallest = math.max(tallest, by - y)
    end
    y = y + tallest + P(8)
  end

  -- no scrolling: everything shrinks to fit the window (A-/A+ still set the size you prefer)
  local content_h = y + P(8)
  if gfx.h < content_h and gfx.dock(-1) == 0 and gfx.h < max_h and (ui.fit or 1) >= 1 then
    gfx.init("", gfx.w, math.min(content_h, max_h))   -- a floating window grows first
  end
  local fit = ui.fit or 1
  if content_h > gfx.h + 1 and fit > 0.45 then
    ui.fit = math.max(0.45, fit * math.max(0.8, (gfx.h - 2) / content_h))
  elseif content_h < gfx.h * 0.9 and fit < 1 then
    ui.fit = math.min(1, fit * math.min(1.1, gfx.h * 0.95 / content_h))
  end
  gfx.mouse_wheel = 0
  gfx.update()
end

---------------------------------------------------------------------------
-- Main
---------------------------------------------------------------------------
-- The per-track comparison opens as a pop-up window of its own (it has to scroll: one row per track);
-- the ReaSync window goes back where it was (docked or not) once it's settled.
function K.compare_window(on)
  if on then
    ui.cmp = { dock = gfx.dock(-1), w = gfx.w, h = gfx.h, scroll = 0, fit = ui.fit }
    ui.fit = 1; apply_scale(); gfx.setfont(1)
    local sx, sy, sw, sh = 0, 0, 1920, 1080
    if r.my_getViewport then
      local ok, a, b, c, d = pcall(r.my_getViewport, 0, 0, 0, 0, 0, 0, 0, 0, true)
      if ok and c and c > a then sx, sy, sw, sh = a, b, c - a, d - b end
    end
    local n = #ui.compare.rows
    local w = math.min(P(1000), sw - 80)
    local h = math.min(P(150) + n * (gfx.texth + P(40)), sh - 120, P(900))
    gfx.init("ReaSync - pick which version to keep", w, h, 0, sx + (sw - w) // 2, sy + (sh - h) // 2)
    rlog("comparison: %d track(s) differ - opened the pop-up", n)
  else
    local c = ui.cmp
    ui.cmp = nil
    ui.fit = c.fit
    gfx.init("ReaSync " .. VERSION, c.w, c.h, c.dock)
    apply_scale()
  end
end

function K.restart_script()
  restore_rec_icons(); stop_flash(); apply_record_path(false); set_live_tint(false)
  meta_save(0, true)
  gfx.quit()
  local ok, err = pcall(dofile, SCRIPT_DIR .. "ReaSync.lua")
  if not ok then r.ShowMessageBox("ReaSync couldn't restart after updating:\n" .. tostring(err) ..
                                  "\n\nRun it again from the Actions list.", "ReaSync", 0) end
end

local errs = { last = nil, count = 0, logged_at = 0, reported_at = {} }
local function report_error(where, err)
  local first = tostring(err):match("^[^\n]*")
  local now = r.time_precise()
  if first == errs.last then errs.count = errs.count + 1 else errs.last, errs.count, errs.logged_at = first, 1, 0 end
  if now - errs.logged_at > 30 then
    errs.logged_at = now
    rlog("ERROR in %s (x%d): %s", where, errs.count, tostring(err))
  end
  ui.msg = "Error (logged): " .. first
  -- tell the host, at most once a minute per distinct error
  if online() and now - (errs.reported_at[first] or -1e9) > 60 then
    errs.reported_at[first] = now
    send_ops({ { op = "error_report", source = "ReaSync " .. VERSION .. " " .. where, text = first,
                 trace = tostring(err):sub(1, 2000) } })
  end
end

chat_send = function(text)
  text = tostring(text or ""):gsub("^%s+", ""):gsub("%s+$", "")
  if text == "" then return end
  if not online() then ui.msg = "Offline - chat goes through the server"; return end
  text = text:sub(1, 500)
  send_ops({ { op = "chat", text = text, color = me.hex() } })
  chat.add({ who = me.name or "me", text = text, t = os.time(), color = me.hex() })
end

local function loop()
  if ui.stopped then rlog("ReaSync stopped: %s", tostring(ui.stopped)); return end   -- (atexit tidies up)
  if ui.restart_pending and r.time_precise() >= ui.restart_pending then
    K.restart_script()   -- the new version takes over; this loop ends here
    return
  end
  local ch = gfx.getchar()
  if ch < 0 and ui.cmp and ui.compare then
    -- the pop-up was closed before choosing: nothing syncs until it's settled, so it comes back
    local c = ui.cmp
    ui.cmp = nil
    K.compare_window(true)
    ui.cmp.dock, ui.cmp.w, ui.cmp.h, ui.cmp.fit = c.dock, c.w, c.h, c.fit
    ch = 0
  end
  if ch < 0 then return end
  if ch == 43 or ch == 61 then set_zoom(ui_zoom + 0.1) elseif ch == 45 then set_zoom(ui_zoom - 0.1) end
  local dpi = (gfx.ext_retina and gfx.ext_retina > 0) and gfx.ext_retina or 1
  if math.abs(dpi * ui_zoom * (ui.fit or 1) - S) > 0.001 then apply_scale() end -- other screen scaling / fit
  local now = r.time_precise()
  if now >= timers.next_tick then
    timers.next_tick = now + K.TICK
    local ok, err = xpcall(sync_step, debug.traceback, now)
    if not ok then pcall(report_error, "sync", err) end
    local okc, errc = xpcall(K.panel_commands, debug.traceback)
    if not okc then pcall(report_error, "panel command", errc) end
    if now >= (ui.next_publish or 0) then
      ui.next_publish = now + 0.4
      local okp, errp = xpcall(K.publish_ui, debug.traceback)
      if not okp then pcall(report_error, "panels", errp) end
    end
  end
  local d = gfx.dock(-1)
  if d ~= ui.dock and not ui.cmp then ui.dock = d; r.SetExtState("ReaSync", "dock_main", tostring(d), true) end
  local okd, errd = xpcall(draw, debug.traceback)
  if not okd then
    pcall(report_error, "window", errd)
    pcall(gfx.update)
  end
  r.defer(loop)
end

-- BEGIN EMBEDDED FILES (generated by embed.py - edit the files themselves, not this block)
K.EMBED = {
  ["reasync_panel.lua"] = [=[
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
]=],
  ["ReaSync - Chat & progress.lua"] = [=[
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
]=],
  ["ReaSync - Rehearsal.lua"] = [=[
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
]=],
  ["reasync_logo.png"] = "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAADEklEQVR42u1bu2obQRT1J+wfuA6oEBgUFOKgoBiBE4SwZRLCgrGruDFbpAsGQZoQXLhK0rgK6UOaVP6BNG7zAwGTIgKDMbgZ6yxas1pmZue9o/guXJB253XPfc5rZYUeerSf1QcPkxn1ZpTNaNIwZfOxJCGYRmfnM2KR0vl8jIlr5oH0NGLGq4SxTlww3o5c4ioa0bZhfrrEzJe1oX1fmTcDYcnVXmgOOg6P/ac0UQl13lS/237Mxp0e+/Bsk0v4hjKeTSGRAZC57hRMfX0+ZL9fvWSXu6kSoSzqoK4HELIgtn+4vqHFtAwMtOXdF8zV34nEXTDOA8KhRiQ8AHo2jbZa3VxtXTNeJfSBviwB6Dm1fwzo185O7eBR5tPgRa7SkGaZ8A7fVNuxBCFzFv4Ga0/Yn/S1cLD4Bg+v491RFnXq2kXfzsKhCQCQgmyQYMJGUqiLNmQgGLZvD4BM7fHeQjpcLZP1ZQCCHgB7j/rs3dPBwjuRwzvb2nbhpLiAo22RY/QKAJxUgXbhtETM+05nRSBohkh9EwjgmY1NDzkCtNQrADJnBzKx+cEozcnEJ5QjTBAnKFI90PfhyIj5q+ubnExAgMQtNE4fACQpMg0AQDp2OE7f3AGA341Pi+sAQBRQTVW5ttvpsx8/z9jn029CAPANZVA2OgBEnr/sBJHOitTy6P3xAsNVAMr/UTY6AJCe8jIxmIbIAcK2C2l+PPmiDADKFlpj4h+8ZYJlp1c3R98/eJszc/H3X86ILgCog7r4j7aiAACeV3VSU2VYFwCeRjQOgA4RAAQAAUAAhAYADlpxUuQfgJBhECEZobkI01EA4DsRQvKFJIw3S1UI1ZPge4IuUmGk2ZB23cqxwqQsPAAuJkOq+w7V5bsoAHA1HYZ0ZWsTIJhGMACglprLUU4WRMpOz2Bt0g0A5c2LJpbEZPsFXgGAxKsboE0uivLIKwCxLouDCnBqIoG9CcS8MYIoUOOXaGuMNkdpe5wOSNARGTokRcfk6KAkHZWlw9J0XJ4uTNCVGbo0Rdfm6OIkXZ2l574+t+sXRfyAz5fwAAAAAElFTkSuQmCC",
}
-- END EMBEDDED FILES
clear_dir(INBOX)
clear_dir(OUTBOX)
if launch and r.GetExtState("ReaSync", "launch_done") ~= tostring(launch.seq) then
  r.SetExtState("ReaSync", "launch_done", tostring(launch.seq), false)
  local rpp = launch.rpp
  local _, cur_fn = r.EnumProjects(-1)
  -- one project at a time: the session opens in the current tab (REAPER asks to save what was there)
  if launch.use_current then
    rlog("starting the project from the one open in REAPER")   -- it goes up to the (empty) server
  elseif rpp and rpp ~= "" and r.file_exists(rpp) then
    if norm_path(cur_fn or "") ~= norm_path(rpp) then r.Main_openProject(rpp) end
    local _, nfn = r.EnumProjects(-1)
    if norm_path(nfn or "") ~= norm_path(rpp) then
      ui.stopped = "the other project stayed open"
      r.ShowMessageBox("The session wasn't opened (the project that was open stayed), so ReaSync didn't start.\n\n" ..
                       "Open it again from the launcher.", "ReaSync", 0)
    end
  elseif (cur_fn or "") ~= "" or r.CountTracks(0) > 0 then
    r.Main_OnCommand(40023, 0)                   -- File: New project - a blank one for a project we don't have yet
    local _, nfn = r.EnumProjects(-1)
    if (nfn or "") ~= "" or r.CountTracks(0) > 0 then
      ui.stopped = "the other project stayed open"
      r.ShowMessageBox("The session wasn't opened (the project that was open stayed), so ReaSync didn't start.\n\n" ..
                       "Open it again from the launcher.", "ReaSync", 0)
    end
  end
  rlog("opened project \"%s\" (#%s) from the launcher", tostring(launch.project_name), tostring(launch.project_id))
end
if launch and launch.project_name and launch.project_name ~= "" then set_session(launch.project_name) end
K.clear_old_icons()
cur_proj = r.EnumProjects(-1)
ui.bound_fn = select(2, r.EnumProjects(-1)) or ""
reset_baseline()
gfx.ext_retina = 1  -- ask REAPER for the display scaling (HiDPI / 4K)
do
  local probe = (r.GetExtState("ReaSync", "dpi") ~= "" and tonumber(r.GetExtState("ReaSync", "dpi"))) or 1
  local z = probe * ui_zoom
  local dock = tonumber(r.GetExtState("ReaSync", "dock_main")) or 1   -- docked by default
  gfx.init("ReaSync " .. VERSION, math.floor(560 * z), math.floor(420 * z), dock)
  ui.dock = dock
end
-- files that newer versions add (the update list of older versions can't deliver them): written from here
for name, content in pairs(K.EMBED or {}) do
  local path = SCRIPT_DIR .. name
  local data = name:match("%.png$") and b64dec(content) or content
  if read_file(path) ~= data then
    local f = io.open(path, "wb")
    if f then f:write(data); f:close() end
  end
end
K.LOGO_SLOT = 7
K.logo_ok = gfx.loadimg and r.file_exists(SCRIPT_DIR .. "reasync_logo.png") and gfx.loadimg(K.LOGO_SLOT, SCRIPT_DIR .. "reasync_logo.png") >= 0
open_panel("rehearsal")   -- (Chat & progress is a tab in the launcher now)
apply_scale()
r.SetExtState("ReaSync", "dpi", tostring(gfx.ext_retina or 1), true)
if r.my_getViewport then  -- don't grow taller than the screen
  local _, top, _, bottom = r.my_getViewport(0, 0, 0, 0, 0, 0, 0, 0, true)
  if top and bottom and bottom - top > 200 then max_h = math.floor((bottom - top) * 0.9) end
end
r.atexit(function()
  rlog("ReaSync stopped")
  meta_save(0, true)
  write_atomic(BASE .. "/reasync_alive.json", json.encode({ t = 0, run = K.RUN }))   -- the panels close too
  K.leave("ReaSync stopped")
  restore_rec_icons(); stop_flash(); apply_record_path(false); set_live_tint(false); gfx.quit()
end)
rlog("ReaSync %s started - REAPER %s on %s - settings %s - script %s - sessions %s", VERSION, r.GetAppVersion(),
     r.GetOS(), BASE, SCRIPT_DIR, MEDIA_ROOT)
if REASYNC_TEST then -- hooks for the automated tests (not used inside REAPER)
  REASYNC_TEST.toggle_mixmode = toggle_mixmode
  REASYNC_TEST.push_my_mix = function() K.push_my_mix() end
  REASYNC_TEST.panel_commands = function() K.panel_commands() end
  REASYNC_TEST.save_project_here = save_project_here
  REASYNC_TEST.send_full = function(to) send_full(to) end
  REASYNC_TEST.reh_fx_index = reh_fx_index
  REASYNC_TEST.state = function() return { ui = ui, people = people, feed = feed, remote_rec = remote_rec,
                                            deferred = deferred, mixmode = mixmode, media_dir = media_dir,
                                            version = VERSION, session = session_name } end
  REASYNC_TEST.set_transport = function(on) ui.sync_transport = on end
  REASYNC_TEST.compare = function() return ui.compare end
  REASYNC_TEST.undo = function() return U end
  REASYNC_TEST.chat = function() return chat end
  REASYNC_TEST.chat_send = function(text) chat_send(text) end
  REASYNC_TEST.publish = function() K.publish_ui() end
  REASYNC_TEST.open_panel = function(k) open_panel(k, true) end
  REASYNC_TEST.set_color = function(hex) set_my_color(me.parse(hex)) end
  REASYNC_TEST.me = function() return me end
  REASYNC_TEST.colour_uncoloured = function() K.colour_uncoloured() end
  REASYNC_TEST.apply_compare = function() apply_compare() end
  REASYNC_TEST.localmeta = function() return localmeta end
  REASYNC_TEST.accept_update = function() send_ops({ { op = "_update", action = "accept" } }) end
  REASYNC_TEST.reported_color = function(name)  -- the colour this REAPER tells everyone else
    for _, t in pairs(last.tracks) do if t.name == name then return tostring(t.color) end end
  end
end
loop()
