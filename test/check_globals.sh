#!/bin/sh
# Fail if ReaSync.lua doesn't compile, or touches any global other than the expected ones.
# Needs a Lua 5.4 compiler: luac5.4, luac or texluac.
cd "$(dirname "$0")/../ReaSync" || exit 1
LUAC=$(command -v luac5.4 || command -v luac || command -v texluac) || { echo "no luac (install lua5.4)"; exit 1; }
for f in ReaSync.lua "ReaSync - Toggle rehearsal on selected tracks.lua"; do
  "$LUAC" -p "$f" || { echo "COMPILE ERROR in $f"; exit 1; }
done
bad=$("$LUAC" -p -l -l ReaSync.lua 2>&1 | grep -oE 'TABUP.*_ENV "[A-Za-z_0-9]+"' | grep -oE '"[A-Za-z_0-9]+"$' | tr -d '"' | sort -u \
  | grep -vxE 'REASYNC_TEST|debug|error|getmetatable|gfx|io|ipairs|math|os|pairs|next|select|pcall|xpcall|dofile|reaper|setmetatable|string|table|tonumber|tostring|type|utf8')
if [ -n "$bad" ]; then echo "UNEXPECTED GLOBALS: $bad"; exit 1; fi
echo "globals OK"
