#!/bin/sh
# The container's entry point, and its command line:
#   reasync run                      the server (what the container runs)
#   reasync code | web-password | list | new "Song title"
# e.g.  docker exec reasync reasync code
# Settings come from the environment (see docker-compose.yml): PORT, WEB_PORT, ADVERTISE, and EXTRA
# for any other 'run' option (e.g. EXTRA="--no-upnp --name 'Home'").
set -e
APP="${REASYNC_APP:-/opt/reasync}"
DATA="${REASYNC_DATA:-/data}"
PY="${PYTHON:-python3}"
PORT="${PORT:-9340}"
WEB_PORT="${WEB_PORT:-8080}"
[ $# -gt 0 ] || set -- run
case "$1" in
  run|code|web-password|list|new) ;;
  *) echo "usage: reasync run | code | web-password | list | new \"Song title\""; exit 1 ;;
esac
if [ "$1" = run ]; then
  shift
  # (EXTRA is split like a command line on purpose: EXTRA="--no-upnp --name Home")
  eval "set -- run --web-port \"\$WEB_PORT\" ${EXTRA:-} \"\$@\""
fi
if [ -n "${ADVERTISE:-}" ]; then
  set -- --advertise "$ADVERTISE" "$@"
fi
exec "$PY" "$APP/reasync_server.py" --data "$DATA" --port "$PORT" "$@"
