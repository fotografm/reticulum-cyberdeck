#!/bin/bash
# 49mon-watchdog — raspi84: recover a wedged RTL-SDR (run every 60 s by 49mon-watchdog.timer)
#
# 2026-11-18: an openwebrx restart left the dongle wedged ("rtlsdr_cancel_async
# failed"): rtl_connector and OpenWebRX ran, but no samples came, so no FFT frames,
# frozen waterfall, nothing recorded - and every service still looked "active".
# Restarting openwebrx alone did not help; resetting the dongle's USB port did.
#
# Every run (does nothing unless cyberdeck-49mon has run for GRACE s):
#   - monitor status.json not rewritten for STALE s  -> restart cyberdeck-49mon
#   - no FFT frame for STALE s (on any OWRX profile) -> stop monitor + openwebrx,
#     reset the dongle's USB port (found by 0bda:2838, the Heltec is never touched),
#     start openwebrx, then the monitor
# At most MAX_RESETS recoveries per hour, then it only logs (no endless loops).
# Logs to the journal (tag 49mon-watchdog) and to the monitor's detections.log.

set -u
STATUS=/var/lib/4band-monitor/www/status.json
DETLOG=/var/lib/4band-monitor/detections.log
STATE=/run/49mon-watchdog
GRACE=120
STALE=90
MAX_RESETS=3

say() {
    logger -t 49mon-watchdog "$*"
    echo "$(date '+%Y-%m-%d %H:%M:%S') uk49 WATCHDOG $*" >> "$DETLOG"
}

systemctl -q is-active cyberdeck-49mon || exit 0
systemctl -q is-active openwebrx || exit 0          # down = systemd's job, not ours

since=$(systemctl show -p ActiveEnterTimestampMonotonic --value cyberdeck-49mon)
up_s=$(( ($(awk '{print int($1*1000000)}' /proc/uptime) - since) / 1000000 ))
[ "$up_s" -ge "$GRACE" ] || exit 0

read -r status_age frame_age < <(python3 - "$STATUS" << 'EOF' 2>/dev/null
import json, sys, time
s = json.load(open(sys.argv[1]))
b = s["bands"]["uk49"]
now = time.time()
lf = b.get("last_frame") or 0
print(int(now - s.get("updated", 0)), int(now - lf) if lf else 999999)
EOF
) || { status_age=999999; frame_age=0; }

mkdir -p "$STATE"
recent=$(find "$STATE" -name 'reset-*' -mmin -60 | wc -l)
find "$STATE" -name 'reset-*' -mmin +60 -delete

if [ "$status_age" -gt "$STALE" ]; then
    [ "$recent" -lt "$MAX_RESETS" ] || { logger -t 49mon-watchdog "monitor stalled, reset limit reached - not acting"; exit 0; }
    touch "$STATE/reset-$(date +%s)"
    say "monitor status not updated for ${status_age} s - restarting the monitor"
    systemctl restart cyberdeck-49mon
    exit 0
fi

[ "$frame_age" -gt "$STALE" ] || exit 0

if [ "$recent" -ge "$MAX_RESETS" ]; then
    logger -t 49mon-watchdog "no FFT frames for ${frame_age} s, ${recent} resets in the last hour - not acting"
    exit 0
fi
touch "$STATE/reset-$(date +%s)"

dev=""
for d in /sys/bus/usb/devices/*; do
    [ "$(cat "$d/idVendor" 2>/dev/null)" = 0bda ] && [ "$(cat "$d/idProduct" 2>/dev/null)" = 2838 ] && { dev=$d; break; }
done

say "no FFT frames for ${frame_age} s - resetting the RTL-SDR (${dev:-NOT ON USB}) and restarting OpenWebRX"
systemctl stop cyberdeck-49mon openwebrx
sleep 2
if [ -n "$dev" ]; then
    echo 0 > "$dev/authorized"; sleep 2; echo 1 > "$dev/authorized"; sleep 3
else
    say "the RTL-SDR is not on USB at all - check cable and power (the reset cannot help)"
fi
systemctl start openwebrx
sleep 10
systemctl start cyberdeck-49mon
