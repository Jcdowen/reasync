-- ReaSync: undo only YOUR changes in a live session (it's in the Actions list - bind a key if you like).
-- Plain Ctrl+Z works too: in a session ReaSync makes sure it only takes back your own changes.
-- Without ReaSync running this is REAPER's normal undo.
local r = reaper
if r.set_action_options then r.set_action_options(1) end   -- pressed again quickly: no "already running" question
local alive = tonumber(r.GetExtState("ReaSync", "alive")) or 0
if r.time_precise() - alive < 3 then
  r.SetExtState("ReaSync", "undo_cmd", "undo:" .. tostring(r.time_precise()), false)
else
  r.Main_OnCommand(40029, 0)
end
r.defer(function() end)   -- (no extra "ReaScript" undo point)
