-- ReaSync - Toggle rehearsal on selected tracks
-- Rehearsal mode keeps your recordings and edits on a track to yourself until you
-- switch it off; then they're shared with everyone. ReaSync.lua must be running.
-- Tip: add this action to the track right-click menu (Options > Customize menus/toolbars
-- > "Track control panel context") or to a toolbar.
local r = reaper
local n = r.CountSelectedTracks(0)
if n == 0 then
  r.ShowMessageBox("Select the track(s) you want to rehearse on first.", "ReaSync rehearsal", 0)
  return
end
local function fx_of(tr)
  for i = 0, r.TrackFX_GetCount(tr) - 1 do
    local ok, ident = r.TrackFX_GetNamedConfigParm(tr, i, "fx_ident")
    if ok and ident:lower():find("reasync_rehearsal", 1, true) then return i end
  end
  return -1
end
local function is_on(tr)
  local fx = fx_of(tr)
  if fx >= 0 then return r.TrackFX_GetParam(tr, fx, 0) >= 0.5 end
  local _, v = r.GetSetMediaTrackInfo_String(tr, "P_EXT:reasync_rehearsal", "", false)
  return v == "1"
end
-- if any selected track isn't rehearsing yet, switch them all on; otherwise all off
local any_off = false
for i = 0, n - 1 do if not is_on(r.GetSelectedTrack(0, i)) then any_off = true end end
for i = 0, n - 1 do
  local tr = r.GetSelectedTrack(0, i)
  local fx = fx_of(tr)
  if fx >= 0 then r.TrackFX_SetParam(tr, fx, 0, any_off and 1 or 0) end
  r.GetSetMediaTrackInfo_String(tr, "P_EXT:reasync_rehearsal", any_off and "1" or "", true)
end
local _, _, section, cmd = r.get_action_context()
r.SetToggleCommandState(section, cmd, any_off and 1 or 0)
r.RefreshToolbar2(section, cmd)
