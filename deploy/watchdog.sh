#!/bin/sh
# Restart the service only if /health fails 3 times in a row (a hung process; systemd already restarts a crashed one).
for i in 1 2 3; do
  curl -sf -m 5 http://127.0.0.1:8000/health >/dev/null && exit 0
  sleep 5
done
logger -t nw-watchdog "health failed 3 times, restarting nightwatch"
systemctl restart nightwatch
