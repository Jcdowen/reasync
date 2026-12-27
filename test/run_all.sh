#!/bin/sh
# Every test suite. Each prints "N/M passed" last. The full run takes ~15 minutes (e2e is most of it).
cd "$(dirname "$0")" || exit 1
sh check_globals.sh || exit 1
for t in e2e test_migrate test_launcher_update test_launcher_gui test_web_update test_cancel_send test_conn_stats test_titles test_discord test_security test_leave test_multi_server test_tls test_transfers test_restore test_proxies test_web_download test_discord_posts test_docker test_delete test_web_upgrade test_open_links test_installs test_plugins test_same_name; do
  printf '%-22s ' "$t"; timeout 1800 python3 "$t.py" 2>&1 | tail -1
done
