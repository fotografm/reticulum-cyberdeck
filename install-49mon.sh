#!/bin/bash
# install-49mon.sh — raspi84 reticulum-cyberdeck: 49 MHz FM monitor + recorder
# Kept separate from install.sh / install-owrx.sh on purpose (shorter scripts fail less).
# Run ON THE PI after install-owrx.sh:
#   sudo bash ~/reticulum-cyberdeck/install-49mon.sh
# (deploy.sh does this with:  ./deploy.sh 198.51.100.84 install-49mon.sh)
#
# No internet on the hotspot? Give apt a SOCKS proxy from the desktop:
#   ssh -R 1080 user@10.42.0.1      (keep it open), then
#   sudo APT_SOCKS=1080 bash ~/reticulum-cyberdeck/install-49mon.sh
#
# What it does (idempotent):
#   1. python3-websockets python3-numpy ffmpeg nginx-light
#   2. OpenWebRX+: profile "49" FIRST (default), 869 kept second; bot ban OFF;
#      fft.py frame-split patch (vm113, 2026-10-29) + apt-mark hold on the OWRX packages
#   3. 4band-monitor.py as cyberdeck-49mon (user bandmon), band uk49 from 49mon/bands.json
#   4. nginx on :8049 (port 80 stays with cyberdeck-landing); mail never sent (no relay)
#   5. 49mon-watchdog.timer: wedged RTL (no FFT frames 90 s) -> USB reset + OWRX restart

set -euo pipefail

U=user
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$APP_DIR/49mon"
SETTINGS=/var/lib/openwebrx/settings.json
FFT=/usr/lib/python3/dist-packages/owrx/fft.py
FFT_ORIG_MD5=8fb2ef5aed4e43a24e2810191fec36b2
STATE=/var/lib/4band-monitor
STAMP=$(date +%Y%m%d-%H%M%S)

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }
dpkg -s openwebrx >/dev/null 2>&1 || { echo "OpenWebRX+ missing: run install-owrx.sh first"; exit 1; }

# ── 1. Packages ──────────────────────────────────────────────────────────────
echo "[1/5] Packages"
PKGS="python3-websockets python3-numpy ffmpeg nginx-light"
MISSING=""
for p in $PKGS; do dpkg -s "$p" >/dev/null 2>&1 || MISSING="$MISSING $p"; done
if [ -n "$MISSING" ]; then
    APT_OPTS=()
    if [ -n "${APT_SOCKS:-}" ]; then
        APT_OPTS=(-o "Acquire::http::Proxy=socks5h://127.0.0.1:$APT_SOCKS"
                  -o "Acquire::https::Proxy=socks5h://127.0.0.1:$APT_SOCKS")
    fi
    export DEBIAN_FRONTEND=noninteractive
    # nginx would try to start on port 80, which cyberdeck-landing owns: keep
    # every service from starting during the install, set the site up after.
    printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d
    chmod 755 /usr/sbin/policy-rc.d
    trap 'rm -f /usr/sbin/policy-rc.d' EXIT
    apt-get "${APT_OPTS[@]}" update
    # shellcheck disable=SC2086
    apt-get "${APT_OPTS[@]}" install -y --no-install-recommends $MISSING
    apt-get clean
    rm -f /usr/sbin/policy-rc.d
    trap - EXIT
else
    echo "     all present"
fi
rm -f /etc/nginx/sites-enabled/default

# ── 2. OpenWebRX+ ────────────────────────────────────────────────────────────
echo "[2/5] OpenWebRX+: profile 49, bot ban off, fft.py patch, holds"
systemctl stop cyberdeck-49mon 2>/dev/null || true
systemctl stop openwebrx
cp -p "$SETTINGS" "$SETTINGS.bak-$STAMP-pre49mon"
python3 - "$SETTINGS" << 'EOF'
import json, sys
path = sys.argv[1]
s = json.load(open(path))
dev = s["sdrs"]["rtlsdr"]
profs = dev["profiles"]
if "49" not in profs:
    new = {"49": {
        "name": "49",
        "center_freq": 50020000,       # DC spike at 50.02, 30 kHz above the watched band
        "samp_rate": 1000000,          # 49.52-50.52 MHz; RTL fine at 1.0 (not 2.048/2.4)
        "start_freq": 49850000,
        "start_mod": "nfm",
        "tuning_step": 5000,
        "rf_gain": 29.7,               # PROVISIONAL until a gain sweep on site
        "bias_tee": False,
    }}
    new.update(profs)                  # existing profiles (869) after it
    dev["profiles"] = new
    print("     profile 49 added first")
else:
    print("     profile 49 exists, left as it is")
dev["bias_tee"] = False
s["bot_ban_enabled"] = False
json.dump(s, open(path, "w"), indent=4)
EOF
chown openwebrx:openwebrx "$SETTINGS"

CUR=$(md5sum "$FFT" | cut -d' ' -f1)
PATCHED=$(md5sum "$SRC/fft.py.patched-1.2.125" | cut -d' ' -f1)
if [ "$CUR" = "$PATCHED" ]; then
    echo "     fft.py already patched"
elif [ "$CUR" = "$FFT_ORIG_MD5" ]; then
    VER=$(dpkg-query -W -f '${Version}' openwebrx)
    cp -p "$FFT" "/root/fft.py.orig-$VER"
    install -m 644 "$SRC/fft.py.patched-1.2.125" "$FFT"
    echo "     fft.py patched (original kept as /root/fft.py.orig-$VER)"
else
    echo "     WARNING: fft.py is neither the known original nor the patch - NOT patched"
fi

# Hold every installed package that comes from the luarvique repo, so an
# upgrade can't overwrite the patch (as on vm113 / vm131-134).
HOLD=$(comm -12 \
    <(grep -h '^Package: ' /var/lib/apt/lists/*luarvique*_Packages | cut -d' ' -f2 | sort -u) \
    <(dpkg-query -W -f '${Package} ${db:Status-Status}\n' | awk '$2=="installed"{print $1}' | sort -u))
# shellcheck disable=SC2086
apt-mark hold $HOLD > /dev/null
echo "     held $(echo "$HOLD" | wc -w) OpenWebRX+ packages"
systemctl start openwebrx

# ── 3. Monitor ───────────────────────────────────────────────────────────────
echo "[3/5] 4band-monitor as cyberdeck-49mon"
id bandmon >/dev/null 2>&1 || useradd --system --home-dir "$STATE" --shell /usr/sbin/nologin bandmon
install -d -m 755 /opt/4band-monitor /etc/4band-monitor
install -m 755 "$SRC/4band-monitor.py" /opt/4band-monitor/4band-monitor.py
if [ -f /etc/4band-monitor/bands.json ]; then
    echo "     /etc/4band-monitor/bands.json exists - left unchanged (repo copy: $SRC/bands.json)"
else
    install -m 644 "$SRC/bands.json" /etc/4band-monitor/bands.json
fi
install -d -m 755 "$STATE" "$STATE/outbox" "$STATE/www" "$STATE/www/rec"
ln -sfn ../detections.log "$STATE/www/detections.log"
touch "$STATE/mail_off"              # page "Email alerts" switch shows OFF; no relay exists anyway
chown -R bandmon:bandmon "$STATE"
install -m 644 "$APP_DIR/systemd/cyberdeck-49mon.service" /etc/systemd/system/
systemctl daemon-reload
sudo -u bandmon FOURBAND_CONFIG=/etc/4band-monitor/bands.json python3 /opt/4band-monitor/4band-monitor.py --check

# ── 4. nginx :8049 ───────────────────────────────────────────────────────────
echo "[4/5] nginx on :8049"
install -m 644 "$SRC/nginx-49mon" /etc/nginx/sites-available/49mon
ln -sfn ../sites-available/49mon /etc/nginx/sites-enabled/49mon
nginx -t
systemctl enable nginx
systemctl restart nginx

# ── 5. Start + cyberdeck pages ───────────────────────────────────────────────
echo "[5/5] Starting cyberdeck-49mon + RTL stall watchdog, reloading landing + services pages"
systemctl enable --now cyberdeck-49mon
# Watchdog: no FFT frames for 90 s = wedged dongle -> USB reset + OWRX restart
install -m 755 "$SRC/49mon-watchdog.sh" /usr/local/sbin/49mon-watchdog
install -m 644 "$APP_DIR/systemd/49mon-watchdog.service" "$APP_DIR/systemd/49mon-watchdog.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now 49mon-watchdog.timer
chown -R "$U:$U" "$APP_DIR"
systemctl restart cyberdeck-landing cyberdeck-services

sleep 8
echo
for s in openwebrx cyberdeck-49mon nginx; do
    printf '     %-18s %s\n' "$s" "$(systemctl is-active "$s" || true)"
done
echo
echo "  49 MHz watch  http://10.42.0.1:8049/"
echo "  Battery: Services page -> '49 MHz mode' stops rnsd, MeshChat, NomadNet, rns-map."
echo "  Gain is PROVISIONAL (29.7): sweep it on site."
