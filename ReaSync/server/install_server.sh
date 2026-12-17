#!/bin/sh
# ReaSync server installer for Ubuntu (also Debian and friends).
#   sudo sh install_server.sh                 install or update, default port 9340
#   sudo sh install_server.sh --port 9400     another port
#   sudo sh install_server.sh --advertise my.ddns.net   name/IP put into project codes
# Run it again any time to update: your projects are kept.
set -eu

PORT=9340
ADVERTISE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --port) PORT="$2"; shift 2 ;;
    --advertise) ADVERTISE="$2"; shift 2 ;;
    *) echo "unknown option: $1"; exit 1 ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then echo "Run with sudo:  sudo sh $0"; exit 1; fi
HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$HERE"
[ -f "$SRC/reasync_server.py" ] || SRC="$(dirname "$HERE")"
[ -f "$SRC/reasync_server.py" ] || { echo "reasync_server.py not found next to this script"; exit 1; }

command -v python3 >/dev/null || { apt-get update && apt-get install -y python3; }
command -v openssl >/dev/null || { apt-get update && apt-get install -y openssl; }   # (for the encryption certificate)
command -v ffmpeg >/dev/null || { apt-get update && apt-get install -y ffmpeg; }     # (makes the small proxies of big audio files)
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' || { echo "Python 3.8 or newer is needed"; exit 1; }

echo "== ReaSync server: installing to /opt/reasync, data in /var/lib/reasync"
id reasync >/dev/null 2>&1 || useradd --system --home-dir /var/lib/reasync --shell /usr/sbin/nologin reasync
mkdir -p /opt/reasync /var/lib/reasync
# the server, plus the client files it hands out as updates
for f in reasync_server.py reasync_web.py reasync_bridge.py reasync_discord.py reasync_launcher.py ReaSync.lua \
         "ReaSync - Toggle rehearsal on selected tracks.lua" "ReaSync - Undo my last change.lua" \
         "ReaSync - Redo my last change.lua" ReaSync.bat README.md reasync_panel.lua \
         "ReaSync - Chat & progress.lua" "ReaSync - Rehearsal.lua" reasync_logo.png reasync.ico; do
  [ -f "$SRC/$f" ] && install -m 0644 "$SRC/$f" "/opt/reasync/$f"
done
chown -R reasync:reasync /var/lib/reasync
chmod 0750 /var/lib/reasync

if [ ! -f /etc/default/reasync ] || [ -n "$ADVERTISE" ] || [ "$PORT" != 9340 ]; then
  cat > /etc/default/reasync <<CONF
# ReaSync server settings (then: sudo systemctl restart reasync)
PORT=$PORT
# the web dashboard (stats, projects); 0 = off
WEB_PORT=8080
# the address people's codes point at; blank = your public IP, looked up automatically
ADVERTISE_OPT="${ADVERTISE:+--advertise $ADVERTISE}"
CONF
fi
. /etc/default/reasync

cat > /etc/systemd/system/reasync.service <<'UNIT'
[Unit]
Description=ReaSync server (live REAPER project sync)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=reasync
Group=reasync
EnvironmentFile=/etc/default/reasync
ExecStart=/usr/bin/python3 /opt/reasync/reasync_server.py --data /var/lib/reasync --port ${PORT} $ADVERTISE_OPT run --web-port ${WEB_PORT}
Restart=always
RestartSec=3
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/var/lib/reasync
ProtectKernelTunables=yes
ProtectControlGroups=yes

[Install]
WantedBy=multi-user.target
UNIT

cat > /usr/local/bin/reasync <<'WRAP'
#!/bin/sh
# reasync code | web-password | new "Song title" | list | status | log
[ "$(id -u)" -eq 0 ] || exec sudo "$0" "$@"
. /etc/default/reasync
case "${1:-}" in
  status) exec systemctl status reasync --no-pager ;;
  log)    exec journalctl -u reasync -f ;;
  code|web-password|new|list) ;;
  *) echo "usage: reasync code | web-password | new \"Song title\" | list | status | log"; exit 1 ;;
esac
exec runuser -u reasync -- /usr/bin/python3 /opt/reasync/reasync_server.py --data /var/lib/reasync --port "$PORT" $ADVERTISE_OPT "$@"
WRAP
chmod 0755 /usr/local/bin/reasync

WEB_PORT="${WEB_PORT:-8080}"
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow "$PORT/tcp" comment "ReaSync" >/dev/null && echo "== firewall (ufw): opened TCP $PORT"
  if [ "$WEB_PORT" != 0 ]; then   # the dashboard: home network only
    for net in 192.168.0.0/16 10.0.0.0/8 172.16.0.0/12; do
      ufw allow from "$net" to any port "$WEB_PORT" proto tcp comment "ReaSync dashboard (LAN)" >/dev/null
    done
    echo "== firewall (ufw): dashboard port $WEB_PORT open to your home network only"
  fi
fi

systemctl daemon-reload
systemctl enable reasync >/dev/null 2>&1
systemctl restart reasync
sleep 2
systemctl is-active --quiet reasync && echo "== the server is running (sudo reasync status / sudo reasync log)" \
  || { echo "!! the server didn't start - see: journalctl -u reasync -n 50"; exit 1; }

grep -q '^WEB_PORT=' /etc/default/reasync || echo "WEB_PORT=8080" >> /etc/default/reasync
SCODE="$(/usr/local/bin/reasync code)"
WPW="$(/usr/local/bin/reasync web-password)"
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo
echo "SERVER CODE  (everyone pastes it into their ReaSync launcher once):"
echo "    $SCODE"
echo "  Anyone with it can create projects on this server - only give it to people you work with."
echo "  Show it again with:  sudo reasync code"
echo
if [ "$WEB_PORT" != 0 ]; then
  echo "DASHBOARD:  http://$IP:$WEB_PORT/    password: $WPW   (sudo reasync web-password)"
  echo "  Stats, who's working on what, project titles/codes/sizes, new projects."
  echo "  To update ReaSync later: drag the new ReaSync-x.y.z.zip onto the dashboard."
  echo "  Keep it on your home network: do NOT port-forward $WEB_PORT."
  echo
fi
echo "From outside your home network people reach TCP port $PORT on your router."
echo "The server tries UPnP; if your router doesn't allow it, forward TCP $PORT to this machine"
echo "($IP)."
