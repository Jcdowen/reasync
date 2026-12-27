-- Minimal in-memory REAPER for testing ReaSync.lua outside REAPER.
local M = {}
-- behave like Windows: rename() fails if the destination already exists
local real_rename = os.rename
os.rename = function(a, b)
  if a ~= b then
    local f = io.open(b, "rb")
    if f then f:close(); return nil, b .. ": File exists" end
  end
  return real_rename(a, b)
end
__now = 1000.0
local P = { tracks = {}, items = {}, markers = {}, bpm = 120, num = 4, den = 4,
            ts = { 0, 0 }, lp = { 0, 0 }, rep = 0, play = 0, cursor = 0, playpos = 0, cc = 0, undo = nil,
            console = {} }
M.P = P
local guid_n = 0
local function newguid(prefix)
  guid_n = guid_n + 1
  return string.format("{%s-%s-%04d}", prefix, M.NAME or "X", guid_n)
end
local function bump(label) P.cc = P.cc + 1; if label then P.undo = label end end
local function tidx(tr) for i, t in ipairs(P.tracks) do if t == tr then return i end end end
local function iidx(it) for i, t in ipairs(P.items) do if t == it then return i end end end

local r = {}
reaper = r
function r.GetResourcePath() return RES end
function r.RecursiveCreateDirectory(p) os.execute('mkdir -p "' .. p .. '"') return 1 end
local enum_cache = {}
function r.EnumerateFiles(dir, i)
  if i == -1 then
    local l = {}
    local h = io.popen('ls -1 "' .. dir .. '" 2>/dev/null')
    for line in h:lines() do l[#l + 1] = line end
    h:close()
    enum_cache[dir] = l
    return nil
  end
  local l = enum_cache[dir] or {}
  return l[i + 1]
end
local sub_cache = {}
function r.EnumerateSubdirectories(dir, i)
  if i == -1 then
    local l = {}
    local h = io.popen('find "' .. dir .. '" -mindepth 1 -maxdepth 1 -type d -printf "%f\\n" 2>/dev/null')
    for line in h:lines() do l[#l + 1] = line end
    h:close()
    sub_cache[dir] = l
    return nil
  end
  return (sub_cache[dir] or {})[i + 1]
end
function r.file_exists(p) local f = io.open(p, "rb"); if f then f:close() return true end return false end
function r.time_precise() return __now end
function r.ShowConsoleMsg(s) P.console[#P.console + 1] = s; io.stderr:write("[" .. (M.NAME or "?") .. " console] " .. s) end
function r.ShowMessageBox(_, _, typ) if typ == 1 then return 1 end return 6 end
function r.defer(f) __loop = f end
function r.atexit(f) __atexit = f end
function r.format_timestr_pos(t) return string.format("%.2f", t) end
-- project tabs: the current one's contents live in P; the others are stashed
M.cmds = {}
M.tabs, M.cur, M.ntab = { { id = "proj1" } }, 1, 1
function r.EnumProjects(i)
  if i == -1 or i == nil then return M.tabs[M.cur].id, M.projfn or "" end
  local t = M.tabs[i + 1]
  if not t then return nil end
  if i + 1 == M.cur then return t.id, M.projfn or "" end
  return t.id, t.fn or ""
end
local function stash() local t = M.tabs[M.cur]; t.tracks, t.items, t.fn = P.tracks, P.items, M.projfn end
local function load_tab(k) M.cur = k; local t = M.tabs[k]; P.tracks = t.tracks or {}; P.items = t.items or {}; M.projfn = t.fn; P.cc = P.cc + 1 end
function r.SelectProjectInstance(id)
  for k, t in ipairs(M.tabs) do if t.id == id and k ~= M.cur then stash(); load_tab(k) end end
end
function r.ValidatePtr(p, kind)
  if kind == "ReaProject*" then for _, t in ipairs(M.tabs) do if t.id == p then return true end end return false end
  return true
end
function r.IsProjectDirty() return M.tabs[M.cur].dirty and 1 or 0 end
-- a "saved" .rpp written by the mock holds the track names, so opening it restores them
function r.Main_openProject(fn)
  fn = fn:gsub("^noprompt:", "")
  M.opened = fn
  M.projfn = fn
  for k = #P.tracks, 1, -1 do table.remove(P.tracks, k) end
  for k = #P.items, 1, -1 do table.remove(P.items, k) end
  local f = io.open(fn, "r")
  if f then
    local text = f:read("a")
    f:close()
    for guid, col, own, name in text:gmatch("TRACK (%S+) (%S+) ([^|%s]*)|([^\n]*)") do
      local t = M.add_track(name); t.guid = guid; t.color = tonumber(col)
      if own ~= "" then t.ext = t.ext or {}; t.ext["P_EXT:reasync_owner"] = own end
    end
    -- audio items, with paths relative to the project file (like a consolidated project)
    local dir = fn:match("^(.*)/[^/]*$") or "."
    for guid, pos, len, rel in text:gmatch("AUDIO (%S+) (%S+) (%S+) ([^\n]+)") do
      for _, t in ipairs(P.tracks) do
        if t.guid == guid then
          local it = M.newitem(t); it.pos, it.len = tonumber(pos), tonumber(len)
          it.take = { name = rel:match("[^/]+$"), midi = false, soffs = 0, rate = 1, src = { file = dir .. "/" .. rel } }
        end
      end
    end
  end
  P.cc = P.cc + 1
end
function r.GetAppVersion() return "7.86/test" end
function r.GetProjectPath() return RES .. "/proj" end
function r.GetProjectStateChangeCount() return P.cc end
function r.PreventUIRefresh() end
function r.UpdateTimeline() end
function r.UpdateArrange() end
function r.TrackList_AdjustWindows() end
-- scripts registered as actions, and the ones "run" (the harness starts them)
M.scripts, M.launch, M.next_script = {}, {}, 60000
function r.AddRemoveReaScript(add, section, path, commit)
  if not M.scripts[path] then M.next_script = M.next_script + 1; M.scripts[path] = M.next_script end
  return M.scripts[path]
end
function r.Main_OnCommand(id)
  M.cmds[#M.cmds + 1] = id
  for p, sid in pairs(M.scripts) do if sid == id then M.launch[#M.launch + 1] = p end end
  if id == 40029 and M.hist_on then M.native_undo() end
  if id == 40030 and M.hist_on then M.native_redo() end
  if id == 40859 then   -- new project tab: an empty project
    stash(); M.ntab = M.ntab + 1
    M.tabs[#M.tabs + 1] = { id = "proj" .. M.ntab, tracks = {}, items = {} }
    load_tab(#M.tabs)
  elseif id == 40860 then   -- close current project tab (a dirty one asks; M.cancel_close = the user says Cancel)
    if M.tabs[M.cur].dirty and M.cancel_close then return end
    if #M.tabs > 1 then table.remove(M.tabs, M.cur); load_tab(math.min(M.cur, #M.tabs))
    else M.tabs[1] = { id = "proj" .. (M.ntab + 1) }; M.ntab = M.ntab + 1; load_tab(1) end
  elseif id == 40023 then   -- new project in this tab
    for k = #P.tracks, 1, -1 do table.remove(P.tracks, k) end
    for k = #P.items, 1, -1 do table.remove(P.items, k) end
    M.projfn = nil; P.cc = P.cc + 1
  end
end
function r.Undo_BeginBlock2() end
-- a small undo history (item positions only) so tests can press REAPER's own Ctrl+Z / Ctrl+Shift+Z
M.hist, M.redo_hist = {}, {}
local function pos_snap() local s = {} for _, it in ipairs(P.items) do s[it] = it.pos end return s end
function M.mark(label) M.hist[#M.hist + 1] = { label = label, snap = pos_snap() }; M.redo_hist = {}; P.undo, P.redo = label, nil end
function r.Undo_EndBlock2(_, label) P.cc = P.cc + 1; M.mark(label) end
function M.native_undo()
  if #M.hist < 2 then return end
  local top = table.remove(M.hist)
  M.redo_hist[#M.redo_hist + 1] = top
  for it, p in pairs(M.hist[#M.hist].snap) do it.pos = p end
  P.undo, P.redo = M.hist[#M.hist].label, top.label; P.cc = P.cc + 1
end
function M.native_redo()
  local top = table.remove(M.redo_hist)
  if not top then return end
  M.hist[#M.hist + 1] = top
  for it, p in pairs(top.snap) do it.pos = p end
  P.undo = top.label; P.redo = M.redo_hist[#M.redo_hist] and M.redo_hist[#M.redo_hist].label or nil; P.cc = P.cc + 1
end
function r.Undo_CanUndo2() return P.undo end
function r.Undo_CanRedo2() return P.redo end
function r.ValidatePtr2(_, p, t)
  if t == "MediaTrack*" then return tidx(p) ~= nil end
  return iidx(p) ~= nil
end

local theme = { col_tl_bg = 111, col_trans_bg = 222 }
function r.GetThemeColor(k) return theme[k] or -1 end
function r.SetThemeColor(k, c) theme[k] = c; return c end
function r.ThemeLayout_RefreshAll() end
function r.ColorToNative(a, b, c) return a + b * 256 + c * 65536 end
M.theme = theme
-- track FX, track-panel FX controls and track state chunks
M.reloads = 0
local function fxl(tr) tr.fx = tr.fx or {}; return tr.fx end
function r.TrackFX_GetCount(tr) return #fxl(tr) end
local master = { name = "MASTER" }
function r.GetMasterTrack(_) return master end
-- plugins "installed" in this mock REAPER (M.installed can remove some to test a missing one)
M.stock = { ["VST: ReaEQ (Cockos)"] = { ident = "C:/Program Files/REAPER/Plugins/FX/reaeq.dll", n = 6 },
            ["VST: ReaComp (Cockos)"] = { ident = "C:/Program Files/REAPER/Plugins/FX/reacomp.dll", n = 5 },
            ["VST: ReaDelay (Cockos)"] = { ident = "C:/Program Files/REAPER/Plugins/FX/readelay.dll", n = 4 },
            ["JS:Utility/volume"] = { name = "JS: Volume Adjustment", n = 3 },
            ["VST: FabFilter Pro-Q 3 (FabFilter)"] = { ident = "C:/VST/Pro-Q 3.dll", n = 8 } }
M.not_installed = {}
function r.TrackFX_GetNamedConfigParm(tr, i, k)
  local f = fxl(tr)[i + 1]; if not f then return false, "" end
  if k == "fx_ident" then return true, f.ident end
  if k == "fx_name" then return f.name ~= nil, f.name or "" end
  return false, ""
end
function r.TrackFX_GetFXName(tr, i) local f = fxl(tr)[i + 1]; return f ~= nil, f and (f.name or ("JS: " .. f.ident)) or "" end
function r.TrackFX_AddByName(tr, name, rec, inst)
  local l = fxl(tr)
  local pos = #l + 1
  if inst and inst <= -1000 then pos = math.min(-inst - 1000 + 1, #l + 1) end
  local st = M.stock[name]
  local f
  if st and not M.not_installed[name] then
    f = { ident = st.ident or name:gsub("^JS:", ""), name = st.name or name, params = {}, enabled = true, floating = true, tcp = false }
    for k = 1, st.n do f.params[k] = 0.5 end
  else
    local ident = name:gsub("^JS:%s*", "")
    local fh = io.open(RES .. "/Effects/" .. ident, "rb")   -- the effect file must exist, like in REAPER
    if not fh then return -1 end
    fh:close()
    f = { ident = ident, name = "JS: ReaSync Rehearsal", val = 0, tcp = false, floating = true, enabled = true }
  end
  table.insert(l, pos, f); P.cc = P.cc + 1  -- "auto-float new FX" is on
  return pos - 1
end
function r.TrackFX_GetNumParams(tr, i) local f = fxl(tr)[i + 1]; return f and (f.params and #f.params or 1) or 0 end
function r.TrackFX_GetParamNormalized(tr, i, p) local f = fxl(tr)[i + 1]; if not f then return 0 end
  if f.params then return f.params[p + 1] or 0 end return f.val or 0 end
function r.TrackFX_SetParamNormalized(tr, i, p, v) local f = fxl(tr)[i + 1]; if not f then return false end
  if f.params then f.params[p + 1] = v else f.val = v end P.cc = P.cc + 1 return true end
function r.TrackFX_GetEnabled(tr, i) local f = fxl(tr)[i + 1]; return f ~= nil and f.enabled ~= false end
function r.TrackFX_SetEnabled(tr, i, on) local f = fxl(tr)[i + 1]; if f then f.enabled = on; P.cc = P.cc + 1 end end
function r.TrackFX_Delete(tr, i) table.remove(fxl(tr), i + 1); P.cc = P.cc + 1; return true end
function r.TrackFX_CopyToTrack(src, si, dst, di, move)
  local f = table.remove(fxl(src), si + 1)
  table.insert(fxl(dst), math.min(di + 1, #fxl(dst) + 1), f); P.cc = P.cc + 1
end
function M.add_fx(trname, name)   -- the user adds a plugin (and closes its window afterwards)
  local i = r.TrackFX_AddByName(M.track(trname), name, false, -1)
  if i >= 0 then fxl(M.track(trname))[i + 1].floating = false end
  return i
end
function M.fx_desc(trname)
  local o = {}
  for _, f in ipairs(fxl(M.track(trname))) do
    if f.params then
      local p = {} for _, v in ipairs(f.params) do p[#p + 1] = string.format("%.2f", v) end
      o[#o + 1] = (f.name or f.ident) .. (f.enabled == false and "(off)" or "") .. "[" .. table.concat(p, ",") .. "]"
    end
  end
  return table.concat(o, " ")
end
function r.TrackFX_Show(tr, i, flag) local f = fxl(tr)[i + 1]; if f and flag == 2 then f.floating = false end end
function r.TrackFX_SetOpen(tr, i, open) local f = fxl(tr)[i + 1]; if f and not open then f.floating = false end end
function M.open_fx_windows()
  local n = 0
  for _, tr in ipairs(P.tracks) do for _, f in ipairs(fxl(tr)) do if f.floating then n = n + 1 end end end
  return n
end
function r.TrackFX_GetParam(tr, i, p) local f = fxl(tr)[i + 1]; return f and f.val or 0, 0, 1 end
function r.TrackFX_SetParam(tr, i, p, v) local f = fxl(tr)[i + 1]; if f then f.val = v end return f ~= nil end
function r.CountTCPFXParms(_, tr) local n = 0 for _, f in ipairs(fxl(tr)) do if f.tcp then n = n + 1 end end return n end
function r.GetTCPFXParm(_, tr, k)
  local n = 0
  for i, f in ipairs(fxl(tr)) do if f.tcp then if n == k then return true, i - 1, 0 end n = n + 1 end end
  return false, -1, -1
end
function r.GetTrackStateChunk(tr)
  local o = { "<TRACK", "NAME \"" .. tr.name .. "\"", "<FXCHAIN", "SHOW 0", "LASTSEL 0", "DOCKED 0" }
  for _, f in ipairs(fxl(tr)) do
    o[#o + 1] = "BYPASS 0 0 0"; o[#o + 1] = "<JS " .. f.ident .. " \"\""; o[#o + 1] = tostring(f.val) .. " - - -"; o[#o + 1] = ">"
    o[#o + 1] = "FLOATPOS 0 0 0 0"; o[#o + 1] = "FXID {X}"
    if f.tcp then o[#o + 1] = "PARM_TCP 0" end
    o[#o + 1] = "WAK 0 0"
  end
  o[#o + 1] = ">"; o[#o + 1] = ">"
  return true, table.concat(o, "\n")
end
function r.SetTrackStateChunk(tr, chunk)
  M.reloads = M.reloads + 1
  local cur = 0
  for line in (chunk .. "\n"):gmatch("([^\n]*)\n") do
    if line:match("^%s*<JS") then cur = cur + 1 end
    if line:match("^%s*PARM_TCP") and fxl(tr)[cur] then fxl(tr)[cur].tcp = true end
  end
  return true
end
function r.get_action_context() return false, "", 0, 0 end
function r.SetToggleCommandState() end
function r.RefreshToolbar2() end
local ext = {}
function r.GetExtState(s, k) return ext[s .. k] or "" end
function r.SetExtState(s, k, v) ext[s .. k] = v end
function r.GetOS() return "Other" end
function r.GetUserInputs() return false, "" end
M.picks = 0
function r.ExecProcess(cmd)  -- the OS folder picker: "chooses" <RES>/Picked Sessions
  M.picks = M.picks + 1
  return "0\n" .. RES .. "/Picked Sessions\n"
end
function r.Main_SaveProjectEx(_, fn, opt)
  local f = io.open(fn, "w"); f:write("<REAPER_PROJECT>\n")
  for _, t in ipairs(P.tracks) do
    f:write(string.format("TRACK %s %d %s|%s\n", t.guid, math.floor(t.color or 0), (t.ext or {})["P_EXT:reasync_owner"] or "", t.name or ""))
  end
  f:close()
  if (opt or 0) & 8 == 8 then M.projfn = fn end   -- &8: becomes the project's file
end
function r.GetProjectName() return M.PROJNAME or "" end
function r.GetSetProjectInfo_String(_, k, v, set) if set then P[k] = v end return true, P[k] or "" end
function r.CountTakes(it) return it.take and 1 or 0 end
function r.GetTake(it) return it.take end

-- tracks
function r.CountTracks() return #P.tracks end
function r.GetTrack(_, i) return P.tracks[i + 1] end
function r.GetTrackGUID(tr) return tr.guid end
function r.InsertTrackAtIndex(idx)
  table.insert(P.tracks, idx + 1, { guid = newguid("T"), name = "", vol = 1, pan = 0, mute = 0, solo = 0,
                                    color = 0, depth = 0, recarm = 0, sel = false, icon = "" })
  bump()
end
function r.DeleteTrack(tr)
  for i = #P.items, 1, -1 do if P.items[i].track == tr then table.remove(P.items, i) end end
  table.remove(P.tracks, tidx(tr)); bump()
end
local tkeys = { D_VOL = "vol", D_PAN = "pan", B_MUTE = "mute", I_SOLO = "solo", I_CUSTOMCOLOR = "color", I_FOLDERCOMPACT = "compact", B_SHOWINTCP = "showtcp", B_SHOWINMIXER = "showmix",
                I_FOLDERDEPTH = "depth", I_RECARM = "recarm" }
function r.GetMediaTrackInfo_Value(tr, k)
  if k == "IP_TRACKNUMBER" then return tidx(tr) + 0.0 end
  return (tr[tkeys[k]] or 0) + 0.0
end
function r.SetMediaTrackInfo_Value(tr, k, v) tr[tkeys[k]] = v; bump() return true end
function r.GetSetMediaTrackInfo_String(tr, k, v, set)
  if k:sub(1, 6) == "P_EXT:" then
    tr.ext = tr.ext or {}
    if set then tr.ext[k] = v end
    return true, tr.ext[k] or ""
  end
  local f = ({ P_NAME = "name", GUID = "guid", P_ICON = "icon" })[k]
  if set then tr[f] = v; if k ~= "P_ICON" then bump() end end
  return true, tr[f]
end
function r.CountSelectedTracks() local n = 0 for _, t in ipairs(P.tracks) do if t.sel then n = n + 1 end end return n end
function r.GetSelectedTrack(_, i)
  local n = 0
  for _, t in ipairs(P.tracks) do if t.sel then if n == i then return t end n = n + 1 end end
end
function r.SetOnlyTrackSelected(tr) for _, t in ipairs(P.tracks) do t.sel = (t == tr) end end
function r.SetTrackSelected(tr, s) tr.sel = s end
function r.ReorderSelectedTracks(before)
  local sel, rest = {}, {}
  local beforeTrack = P.tracks[before + 1]
  for _, t in ipairs(P.tracks) do if t.sel then sel[#sel + 1] = t else rest[#rest + 1] = t end end
  local pos = #rest + 1
  if beforeTrack and not beforeTrack.sel then for i, t in ipairs(rest) do if t == beforeTrack then pos = i end end end
  for j, t in ipairs(sel) do table.insert(rest, pos + j - 1, t) end
  P.tracks = rest; bump() return true
end

-- items
function r.CountMediaItems() return #P.items end
function r.GetMediaItem(_, i) return P.items[i + 1] end
function r.GetMediaItem_Track(it) return it.track end
local ikeys = { D_POSITION = "pos", D_LENGTH = "len", B_MUTE = "mute", D_VOL = "vol", I_CUSTOMCOLOR = "color" }
function r.GetMediaItemInfo_Value(it, k) return (it[ikeys[k]] or 0) + 0.0 end
function r.SetMediaItemInfo_Value(it, k, v) it[ikeys[k]] = v; bump() return true end
function r.GetSetMediaItemInfo_String(it, k, v, set)
  if k == "GUID" then if set then it.guid = v end return true, it.guid end
  if k == "P_NOTES" then if set then it.notes = v end return true, it.notes or "" end
  if set then it.ext[k] = v end
  return true, it.ext[k] or ""
end
local function newitem(tr) local it = { guid = newguid("I"), track = tr, pos = 0, len = 1, mute = 0, vol = 1, ext = {} }; P.items[#P.items + 1] = it; bump() return it end
M.newitem = newitem
function r.AddMediaItemToTrack(tr) return newitem(tr) end
function r.AddTakeToMediaItem(it) it.take = { name = "", midi = false, soffs = 0, rate = 1 }; return it.take end
function r.CreateNewMIDIItemInProj(tr, s, e)
  local it = newitem(tr); it.pos, it.len = s, e - s
  it.take = { name = "", midi = true, evts = "", soffs = 0, rate = 1 }
  return it
end
function r.MoveMediaItemToTrack(it, tr) it.track = tr; bump() return true end
function r.DeleteTrackMediaItem(_, it) table.remove(P.items, iidx(it)); bump() return true end
function r.GetActiveTake(it) return it.take end
function r.TakeIsMIDI(t) return t.midi end
function r.GetSetMediaItemTakeInfo_String(t, k, v, set) if set then t.name = v end return true, t.name end
function r.GetMediaItemTakeInfo_Value(t, k) return (k == "D_STARTOFFS" and t.soffs or t.rate) + 0.0 end
function r.SetMediaItemTakeInfo_Value(t, k, v) if k == "D_STARTOFFS" then t.soffs = v else t.rate = v end return true end
function r.MIDI_GetAllEvts(t) return true, t.evts or "" end
function r.MIDI_SetAllEvts(t, b) t.evts = b; bump() return true end
function r.MIDI_Sort() end
function r.TimeMap2_timeToQN(_, t) return t * P.bpm / 60 end
function r.MIDI_SetItemExtents(it, qs, qe) it.pos = qs * 60 / P.bpm; it.len = (qe - qs) * 60 / P.bpm; bump() return true end
function r.GetMediaItemTake_Source(t) return t.src end
function r.GetMediaSourceParent() return nil end
-- older REAPERs require the (unused) string buffer argument: be as strict
function r.GetMediaSourceFileName(s, buf) assert(type(buf) == "string", "bad argument #2 to 'GetMediaSourceFileName' (string expected, got no value)") return s.file end
function r.PCM_Source_CreateFromFile(p) return { file = p } end
function r.PCM_Source_CreateFromType(t) return { file = "" } end
function r.SetMediaItemTake_Source(t, s) t.src = s; bump() return true end
function r.PCM_Source_Destroy() end

-- markers / tempo / loop / transport
function r.EnumProjectMarkers3(_, i)
  local m = P.markers[i + 1]
  if not m then return 0 end
  return i + 1, m.rgn, m.pos, m.rend, m.name, m.idx, m.color
end
local function findm(idx, rgn) for i, m in ipairs(P.markers) do if m.idx == idx and m.rgn == rgn then return i end end end
function r.SetProjectMarker3(_, idx, rgn, pos, rend, name, color)
  local i = findm(idx, rgn); if not i then return false end
  P.markers[i] = { idx = idx, rgn = rgn, pos = pos, rend = rend, name = name, color = color }; bump() return true
end
function r.AddProjectMarker2(_, rgn, pos, rend, name, idx, color)
  P.markers[#P.markers + 1] = { idx = idx, rgn = rgn, pos = pos, rend = rend, name = name, color = color }; bump() return idx
end
function r.DeleteProjectMarker(_, idx, rgn) local i = findm(idx, rgn); if i then table.remove(P.markers, i); bump() end return i ~= nil end
function r.TimeMap_GetTimeSigAtTime() return P.num, P.den, P.bpm + 0.0 end
function r.CountTempoTimeSigMarkers() return 0 end
function r.GetTempoTimeSigMarker() return false end
function r.SetTempoTimeSigMarker(_, _, _, _, _, bpm, num, den) P.bpm, P.num, P.den = bpm, num, den; bump() return true end
function r.SetCurrentBPM(_, bpm) P.bpm = bpm; bump() end
function r.GetSet_LoopTimeRange2(_, set, isloop, s, e)
  local t = isloop and P.lp or P.ts
  if set then t[1], t[2] = s, e end
  return t[1] + 0.0, t[2] + 0.0
end
function r.GetSetRepeat(v) if v >= 0 then P.rep = v end return P.rep end
function r.GetPlayState() return P.play end
function r.GetCursorPosition() return P.cursor + 0.0 end
function r.GetPlayPosition() return P.playpos + 0.0 end
function r.SetEditCurPos(t) P.cursor = t end
function r.OnPlayButton() P.play = 1 end
function r.OnStopButton() P.play = 0 end

gfx = { w = 520, h = 380, texth = 14, mouse_cap = 0, mouse_x = 0, mouse_y = 0, mouse_wheel = 0, r = 0, g = 0, b = 0, x = 0, y = 0 }
M.fonts = {}
function r.my_getViewport() return 0, 0, 3840, 2160 end
M.titles = {}
function gfx.init(name, w, h, dock)
  if name and name ~= "" then M.title = name; M.titles[#M.titles + 1] = name end
  if dock then M.dockv = dock end
  if gfx.ext_retina == 1 and M.DPI then gfx.ext_retina = M.DPI end  -- like REAPER on a scaled display
  if w then gfx.w = w end
  if h then gfx.h = h end
end
function gfx.setfont(i, face, size) if size then M.fonts[i] = size end end
function gfx.set(a, b, c) gfx.r, gfx.g, gfx.b = a, b, c end
function gfx.rect() end
function gfx.line() end
function gfx.drawstr(s) M.screen[#M.screen + 1] = s end
function gfx.measurestr(s) return #s * 7, 14 end
function gfx.getchar(a) if a == 65536 then return M.winflags or 0 end return 0 end
function gfx.update() end
function gfx.quit() end
function gfx.dock(v) if v and v >= 0 then M.dockv = v end return M.dockv or 0 end
M.screen = {}

-- "user actions" for tests
function M.add_track(name, idx)
  r.InsertTrackAtIndex(idx or #P.tracks); local t = P.tracks[(idx or #P.tracks - 1) + 1]
  t.name = name; P.undo = "Insert track"; return t
end
function M.track(name) for _, t in ipairs(P.tracks) do if t.name == name then return t end end end
function M.add_midi(trname, pos, len, evts)
  local it = r.CreateNewMIDIItemInProj(M.track(trname), pos, pos + len); it.take.evts = evts or ""; P.undo = "Insert MIDI item"; return it
end
function M.add_audio(trname, pos, len, file)
  local it = newitem(M.track(trname)); it.pos, it.len = pos, len
  it.take = { name = file:match("[^/]+$"), midi = false, soffs = 0, rate = 1, src = { file = file } }
  P.undo = "Record"; return it
end
function M.tick() M.screen = {}; __now = __now + 0.11; local f = __loop; __loop = function() end; f() end
function M.summary()
  local o = {}
  for _, t in ipairs(P.tracks) do
    o[#o + 1] = string.format("T[%s vol=%.2f mute=%d icon=%s]", t.name, t.vol, t.mute, t.icon ~= "" and "REC" or "-")
  end
  local its = {}
  for _, it in ipairs(P.items) do
    its[#its + 1] = string.format("I[%s@%.2f len=%.2f %s%s]", it.track.name, it.pos, it.len,
      it.take and (it.take.midi and ("midi:" .. #(it.take.evts or "")) or ("audio:" .. ((it.take.src and it.take.src.file or "MISSING"):match("[^/]+$")))) or "empty", "")
  end
  table.sort(its)
  for _, s in ipairs(its) do o[#o + 1] = s end
  for _, m in ipairs(P.markers) do o[#o + 1] = string.format("M[%s %.2f]", m.name, m.pos) end
  o[#o + 1] = string.format("bpm=%.1f ts=%.1f-%.1f lp=%.1f-%.1f rep=%d play=%d", P.bpm, P.ts[1], P.ts[2], P.lp[1], P.lp[2], P.rep, P.play)
  return table.concat(o, " ")
end
return M
