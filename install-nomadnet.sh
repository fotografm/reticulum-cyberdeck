#!/bin/bash
# install-nomadnet.sh — raspi84 reticulum-cyberdeck: NomadNet page server + LoRa map
# Kept separate from install.sh on purpose (shorter scripts fail less).
# Run ON THE PI after install.sh:
#   sudo bash ~/reticulum-cyberdeck/install-nomadnet.sh
# (deploy.sh does this with:  ./deploy.sh 198.51.100.84 install-nomadnet.sh)
#
# Both are clients of rnsd's shared instance; rnsd keeps the RNode.
#   nomadnet   pages index / rnstatus / sysinfo2 / map  (~/.nomadnetwork)
#   rns-map    LoRa dartboard http://<pi>:8085, feeds /page/map.mu
#
# Idempotent. Writes ~/.nomadnetwork/config and the index page TEXT only if
# missing; the page scripts are always refreshed.

set -euo pipefail

U=user
H=/home/$U
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NN=$H/.nomadnetwork
NN_ENV=$H/nomadnet-env
MAP=$H/rns-map

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }

# ── 1. Python venvs (same versions as vm169) ─────────────────────────────────
echo "[1/4] NomadNet + rns-map venvs"
[ -x $NN_ENV/bin/python ] || su - $U -c "python3 -m venv $NN_ENV"
su - $U -c "$NN_ENV/bin/pip install -q -U pip"
su - $U -c "$NN_ENV/bin/pip install -q nomadnet==1.4.4 lxmf==1.2.1 rns==1.5.7"

install -d -o $U -g $U $MAP $MAP/static
install -o $U -g $U -m 644 "$APP_DIR/rns-map/rns_map.py" $MAP/
# index.html gets the hostname in green before RNS LIVE and raspi84's text-size
# control inlined (rns-map has no static route)
# (+ rnsmap-zoomfix.js: keeps the hover tooltip next to the mouse when zoomed)
python3 - "$APP_DIR/rns-map/static/index.html" "$APP_DIR/static/textsize.js" $MAP/static/index.html "$APP_DIR/static/rnsmap-zoomfix.js" << 'EOT'
import sys
page, out = open(sys.argv[1]).read(), sys.argv[3]
js = open(sys.argv[2]).read() + open(sys.argv[4]).read()
assert page.count("</body>") == 1 and page.count("<div>RNS LIVE<") == 1
page = page.replace("<div>RNS LIVE<", '<div><span style="color:#66dd66;font-weight:bold;'
                    'font-size:18px;letter-spacing:1px">raspi84</span> RNS LIVE<')  # hostname
open(out, "w").write(page.replace("</body>", "<script>\n" + js + "</script>\n</body>"))
EOT
chown $U:$U $MAP/static/index.html
[ -x $MAP/venv/bin/python ] || su - $U -c "python3 -m venv $MAP/venv"
su - $U -c "$MAP/venv/bin/pip install -q -U pip"
su - $U -c "$MAP/venv/bin/pip install -q rns==1.5.7 aiohttp==3.11.11 msgpack==1.1.2"

# ── 2. NomadNet config + pages ───────────────────────────────────────────────
echo "[2/4] NomadNet config and pages"
install -d -o $U -g $U $NN $NN/storage $NN/storage/pages $NN/storage/pagetext
if [ -e $NN/config ]; then
    echo "     config exists — left unchanged"
else
    install -o $U -g $U -m 644 "$APP_DIR/nomadnet/config" $NN/config
fi
if [ -e $NN/storage/pagetext/index.body.mu ]; then
    echo "     index text exists — left unchanged"
else
    install -o $U -g $U -m 644 "$APP_DIR/nomadnet/pagetext/index.body.mu" $NN/storage/pagetext/
fi
for p in "$APP_DIR"/nomadnet/pages/*.mu; do
    install -o $U -g $U -m 755 "$p" $NN/storage/pages/
done

# ── 3. Services ──────────────────────────────────────────────────────────────
echo "[3/4] systemd units"
for unit in nomadnet rns-map; do
    install -m 644 "$APP_DIR/systemd/$unit.service" /etc/systemd/system/
done
systemctl daemon-reload
systemctl enable nomadnet rns-map
systemctl restart nomadnet rns-map

# ── 4. Cyberdeck pages (services list) ───────────────────────────────────────
echo "[4/4] Reloading landing + services pages"
chown -R "$U:$U" "$APP_DIR"
systemctl restart cyberdeck-landing cyberdeck-services

sleep 10
echo
for unit in rnsd meshchat nomadnet rns-map; do
    printf '     %-12s %s\n' $unit "$(systemctl is-active $unit || true)"
done
NODE=$(su - $U -c "$NN_ENV/bin/python -c 'import RNS; print(RNS.prettyhexrep(RNS.Destination.hash(RNS.Identity.from_file(\"$NN/storage/identity\"), \"nomadnetwork\", \"node\")))'" 2>/dev/null || echo "not yet created")
echo
echo "  NomadNet node   $NODE"
echo "  LoRa map        http://<pi>:8085/   (NomadNet /page/map.mu)"
echo "  Page text       $NN/storage/pagetext/index.body.mu"
