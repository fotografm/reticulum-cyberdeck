#!/bin/bash
# install-owrx.sh — raspi84 reticulum-cyberdeck: OpenWebRX+ on port 8073
# Kept separate from install.sh on purpose (shorter scripts fail less).
# Run ON THE PI after install.sh, with the RTL-SDR plugged in:
#   sudo bash ~/reticulum-cyberdeck/install-owrx.sh
# (deploy.sh does this with:  ./deploy.sh 198.51.100.84 install-owrx.sh)
#
# Idempotent. Writes /var/lib/openwebrx/settings.json ONLY on first install;
# after that, change settings in the OpenWebRX+ admin pages.

set -euo pipefail

U=user
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OWRX_ADMIN=admin
SETTINGS=/var/lib/openwebrx/settings.json

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }
# Passwords live in secrets.env, which is not in git (see secrets.env.example).
[ -f "$APP_DIR/secrets.env" ] || { echo "Missing secrets.env: copy secrets.env.example and set the passwords"; exit 1; }
. "$APP_DIR/secrets.env"

# ── 1. Repo + package ────────────────────────────────────────────────────────
echo "[1/5] OpenWebRX+ repository and package"
export DEBIAN_FRONTEND=noninteractive
if [ ! -f /etc/apt/sources.list.d/openwebrx-plus.list ]; then
    curl -fsSL https://luarvique.github.io/ppa/openwebrx-plus.gpg \
        | gpg --yes --dearmor -o /etc/apt/trusted.gpg.d/openwebrx-plus.gpg
    echo "deb [signed-by=/etc/apt/trusted.gpg.d/openwebrx-plus.gpg] https://luarvique.github.io/ppa/trixie ./" \
        > /etc/apt/sources.list.d/openwebrx-plus.list
fi
apt-get update
FIRST_INSTALL=0
dpkg -s openwebrx >/dev/null 2>&1 || FIRST_INSTALL=1
apt-get install -y openwebrx rtl-sdr
apt-get clean

# ── 2. Keep the kernel DVB-T driver off the dongle ───────────────────────────
echo "[2/5] DVB-T driver blacklist, USB autosuspend off"
cat > /etc/modprobe.d/raspi84-rtlsdr-blacklist.conf << 'EOF'
blacklist dvb_usb_rtl28xxu
blacklist rtl2832_sdr
blacklist rtl2832
blacklist rtl2830
EOF
modprobe -r rtl2832_sdr dvb_usb_rtl28xxu rtl2832 2>/dev/null || true
cat > /etc/udev/rules.d/99-raspi84-rtlsdr-nosuspend.rules << 'EOF'
ACTION=="add", SUBSYSTEM=="usb", ATTR{idVendor}=="0bda", ATTR{idProduct}=="2838", ATTR{power/control}="on"
EOF
udevadm control --reload-rules
udevadm trigger --subsystem-match=usb --attr-match=idVendor=0bda || true

# ── 3. Settings (first install only) ─────────────────────────────────────────
# OpenWebRX+ rewrites settings.json on start, so write it while stopped.
echo "[3/5] settings.json"
if [ "$FIRST_INSTALL" = 1 ] || [ ! -s "$SETTINGS" ] || [ "$(tr -d ' \n' < "$SETTINGS")" = "{}" ]; then
    systemctl stop openwebrx
    install -o openwebrx -g openwebrx -m 644 "$APP_DIR/config/owrx-settings.json" "$SETTINGS"
    echo "     written: profile 869 (869.5 MHz, 2.0 MS/s), bias-tee OFF"
else
    echo "     exists — left unchanged"
fi

# ── 4. Admin user ────────────────────────────────────────────────────────────
echo "[4/5] admin user '$OWRX_ADMIN'"
if openwebrx admin --silent hasuser "$OWRX_ADMIN"; then
    echo "     exists"
else
    OWRX_PASSWORD="$OWRX_ADMIN_PASSWORD" openwebrx admin --noninteractive adduser "$OWRX_ADMIN"
fi

# ── 5. Start + cyberdeck pages ───────────────────────────────────────────────
echo "[5/5] Starting OpenWebRX+, reloading landing + services pages"
systemctl enable openwebrx
systemctl restart openwebrx
chown -R "$U:$U" "$APP_DIR"
systemctl restart cyberdeck-landing cyberdeck-services

sleep 5
echo
printf '     %-20s %s\n' openwebrx "$(systemctl is-active openwebrx || true)"
lsmod | grep -q dvb_usb_rtl28xxu && echo "     WARNING: DVB driver still loaded — reboot"
echo
echo "  OpenWebRX+  http://<pi>:8073/   admin: $OWRX_ADMIN / $OWRX_ADMIN_PASSWORD"
echo "  The dongle opens only while someone has the page open (always-on off)."
echo "  Bias-tee check while a page is open:  pgrep -af rtl_connector   (no -b)"
