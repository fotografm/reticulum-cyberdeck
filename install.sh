#!/bin/bash
# install.sh — raspi84 reticulum-cyberdeck
# Raspberry Pi 4B, Raspberry Pi OS Lite 64-bit (Trixie / Debian 13), user "user".
#
# Run ON THE PI from the unpacked repo (deploy.sh on the desktop does this):
#   sudo bash ~/reticulum-cyberdeck/install.sh
#
# Idempotent: safe to re-run. Never overwrites ~/.reticulum/config or
# ~/.config/meshchat.env once they exist (edit those from the landing page).
# Needs internet over Ethernet for apt, pip and the MeshChat git clone.

set -euo pipefail

# ── Settings ─────────────────────────────────────────────────────────────────
U=user
H=/home/$U
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV=$H/meshchat-venv
MC_DIR=$H/reticulum-meshchat
MC_REPO=https://github.com/liamcottle/reticulum-meshchat.git
MC_COMMIT=df5aea94eab7      # v2.4.0 + "Stop message progress loop when message is rejected"
PY_PINS=(rns==1.3.7 lxmf==1.0.1 aiohttp==3.13.3 websockets==16.0 "peewee>=3.18.1,<4.0.0" msgpack)
HOTSPOT_CON=raspi84-hotspot
HOTSPOT_SSID=raspi84
HOTSPOT_CHANNEL=6
WIFI_COUNTRY=DE

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }
# Passwords live in secrets.env, which is not in git (see secrets.env.example).
[ -f "$APP_DIR/secrets.env" ] || { echo "Missing secrets.env: copy secrets.env.example and set the passwords"; exit 1; }
. "$APP_DIR/secrets.env"
id "$U" >/dev/null 2>&1 || { echo "User '$U' does not exist"; exit 1; }
[ "$APP_DIR" = "$H/reticulum-cyberdeck" ] || { echo "Unpack the repo to $H/reticulum-cyberdeck first"; exit 1; }

as_user() { runuser -u "$U" -- "$@"; }

# ── 1. Packages ──────────────────────────────────────────────────────────────
echo "[1/9] Installing system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y python3-venv python3-dev build-essential git curl ca-certificates \
    rfkill iw nftables fake-hwclock systemd-timesyncd

# NetworkManager's shared mode does the hotspot NAT itself using the nft
# binary. nftables.service would flush those rules at boot, so keep it off.
if systemctl is-enabled nftables >/dev/null 2>&1; then
    echo "     nftables.service was enabled — disabling (it would flush NM's NAT rules)"
    systemctl disable nftables
fi

# ── 2. System tweaks ─────────────────────────────────────────────────────────
echo "[2/9] Wi-Fi country, rfkill, serial access, journal size, NTP"
if command -v raspi-config >/dev/null; then
    raspi-config nonint do_wifi_country "$WIFI_COUNTRY" || true
fi
rfkill unblock all 2>/dev/null || true

# SSH from the desktop forwards LANG/LC_* (de_DE + en_US): generate them so
# logins and perl/apt don't warn "cannot change locale"
sed -i -E 's/^# *(de_DE.UTF-8 UTF-8|en_GB.UTF-8 UTF-8|en_US.UTF-8 UTF-8)/\1/' /etc/locale.gen
locale-gen >/dev/null

# ModemManager probes every new ttyACM and can grab the RNode
if systemctl list-unit-files ModemManager.service >/dev/null 2>&1; then
    systemctl disable --now ModemManager 2>/dev/null || true
    systemctl mask ModemManager 2>/dev/null || true
fi
usermod -aG dialout "$U"

mkdir -p /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/50-raspi84-size.conf << 'EOF'
[Journal]
SystemMaxUse=100M
EOF
systemctl restart systemd-journald

# No RTC: fake-hwclock keeps time moving forward across reboots, NTP corrects
# it when Ethernet has internet, the landing page corrects it from the laptop.
timedatectl set-ntp true || true
systemctl enable fake-hwclock 2>/dev/null || true

# ── 3. Python venv (shared by rnsd, MeshChat and the cyberdeck servers) ──────
echo "[3/9] Python venv $VENV"
[ -x "$VENV/bin/python" ] || as_user python3 -m venv "$VENV"
as_user "$VENV/bin/pip" install --upgrade pip
as_user "$VENV/bin/pip" install "${PY_PINS[@]}"
as_user sh -c "'$VENV/bin/pip' freeze > '$H/requirements.lock.txt'"

# ── 4. MeshChat, pinned commit ───────────────────────────────────────────────
echo "[4/9] MeshChat $MC_COMMIT"
if [ ! -d "$MC_DIR/.git" ]; then
    as_user git clone "$MC_REPO" "$MC_DIR"
fi
as_user git -C "$MC_DIR" fetch --quiet origin
as_user git -C "$MC_DIR" checkout --quiet "$MC_COMMIT"

# Build only the frontend (build-frontend, NOT build: that also runs the
# cx_freeze desktop build). Node is removed again afterwards.
MARK="$MC_DIR/.cyberdeck-built"
if [ ! -f "$MC_DIR/public/index.html" ] || [ "$(cat "$MARK" 2>/dev/null)" != "$MC_COMMIT" ]; then
    NODE_WAS_INSTALLED=1
    dpkg -s nodejs >/dev/null 2>&1 || NODE_WAS_INSTALLED=0
    apt-get install -y nodejs npm
    as_user sh -c "cd '$MC_DIR' && npm ci && npm run build-frontend"
    rm -rf "$MC_DIR/node_modules"
    echo "$MC_COMMIT" > "$MARK"
    chown "$U:$U" "$MARK"
    if [ "$NODE_WAS_INSTALLED" = 0 ]; then
        apt-get purge -y nodejs npm
        apt-get autoremove -y
    fi
else
    echo "     frontend already built for $MC_COMMIT"
fi
apt-get clean

# ── 5. Reticulum config (only if missing) ────────────────────────────────────
echo "[5/9] Reticulum config"
as_user mkdir -p "$H/.reticulum" "$H/.config" "$H/meshchat-storage"
if [ ! -f "$H/.reticulum/config" ]; then
    mapfile -t PORTS < <(ls /dev/serial/by-id/* 2>/dev/null || true)
    if [ "${#PORTS[@]}" -ge 1 ]; then
        RNODE_PORT="${PORTS[0]}"
        [ "${#PORTS[@]}" -gt 1 ] && echo "     WARNING: ${#PORTS[@]} serial devices, using ${PORTS[0]} — check rnsd config"
    else
        RNODE_PORT=/dev/ttyACM0
        echo "     WARNING: no RNode plugged in — port set to $RNODE_PORT, check rnsd config"
    fi
    sed "s|@RNODE_PORT@|$RNODE_PORT|" "$APP_DIR/config/reticulum.config" > "$H/.reticulum/config"
    chown "$U:$U" "$H/.reticulum/config"
    echo "     written with port $RNODE_PORT"
else
    echo "     exists — left unchanged"
fi
if [ ! -f "$H/.config/meshchat.env" ]; then
    install -o "$U" -g "$U" -m 644 "$APP_DIR/config/meshchat.env" "$H/.config/meshchat.env"
fi

# ── 6. Hotspot: 2.4 GHz, NetworkManager shared mode on 10.42.0.1 ─────────────
# Shared mode runs dnsmasq for DHCP/DNS and NATs hotspot clients out of
# Ethernet whenever Ethernet has a default route (internet passthrough).
echo "[6/9] Hotspot $HOTSPOT_SSID on wlan0"
# Remove Wi-Fi client profiles (e.g. from Imager) — wlan0 is the hotspot only
nmcli -t -f NAME,TYPE connection show | while IFS=: read -r name type; do
    if [ "$type" = "802-11-wireless" ] && [ "$name" != "$HOTSPOT_CON" ]; then
        echo "     deleting Wi-Fi client profile '$name'"
        nmcli connection delete "$name" || true
    fi
done
if ! nmcli -t -f NAME connection show | grep -qx "$HOTSPOT_CON"; then
    nmcli connection add type wifi ifname wlan0 con-name "$HOTSPOT_CON" ssid "$HOTSPOT_SSID"
fi
# WPA2-PSK/CCMP with PMF off: brcmfmac AP mode is unreliable with WPA3/PMF
nmcli connection modify "$HOTSPOT_CON" \
    connection.autoconnect yes connection.autoconnect-priority 100 \
    802-11-wireless.mode ap 802-11-wireless.band bg 802-11-wireless.channel "$HOTSPOT_CHANNEL" \
    ipv4.method shared ipv4.addresses 10.42.0.1/24 ipv6.method disabled \
    wifi-sec.key-mgmt wpa-psk wifi-sec.proto rsn wifi-sec.pairwise ccmp wifi-sec.group ccmp \
    wifi-sec.pmf disable wifi-sec.psk "$HOTSPOT_PSK"
nmcli connection up "$HOTSPOT_CON" || echo "     WARNING: hotspot did not come up yet — check after reboot"

# ── 7. systemd units ─────────────────────────────────────────────────────────
echo "[7/9] systemd units"
UNITS=(rfkill-unblock rnsd meshchat cyberdeck-landing cyberdeck-terminal cyberdeck-services)
for u in "${UNITS[@]}"; do
    install -m 644 "$APP_DIR/systemd/$u.service" "/etc/systemd/system/$u.service"
done
systemctl daemon-reload
systemctl enable "${UNITS[@]}"

# ── 8. (Re)start ─────────────────────────────────────────────────────────────
echo "[8/9] Starting services"
chown -R "$U:$U" "$APP_DIR"
systemctl restart rfkill-unblock rnsd
systemctl restart meshchat cyberdeck-landing cyberdeck-terminal cyberdeck-services || true

# ── 9. Summary ───────────────────────────────────────────────────────────────
sleep 5
echo "[9/9] Status"
for u in "${UNITS[@]}"; do printf '     %-22s %s\n' "$u" "$(systemctl is-active "$u" || true)"; done
echo
echo "  Hotspot   SSID $HOTSPOT_SSID  password $HOTSPOT_PSK  ->  http://10.42.0.1/"
ETH_IP=$(ip -4 -o addr show eth0 2>/dev/null | awk '{print $4}' | cut -d/ -f1)
[ -n "$ETH_IP" ] && echo "  Ethernet  http://$ETH_IP/"
echo "  MeshChat  port 8000 (first start can take a minute)"
echo
echo "  Back up the LXMF identity once MeshChat has created it:"
echo "    $H/meshchat-storage/identity"
echo
echo "  A reboot is recommended after the first install (dialout group, Wi-Fi country)."
