# reticulum-cyberdeck (raspi84)

A standalone Reticulum box: Raspberry Pi 4B + Heltec WiFi LoRa 32 V4 RNode.
The Pi serves a 2.4 GHz Wi-Fi hotspot; a laptop joins it and uses the
browser as the terminal. No display needed, no internet needed.

## Hardware / OS

| Item | Value |
|---|---|
| Board | Raspberry Pi 4B (4 or 8 GB — both are plenty) |
| OS | Raspberry Pi OS Lite 64-bit, Trixie (Debian 13), headless |
| Hostname / user | `raspi84` / `user` |
| Ethernet | DHCP (home router reserves 198.51.100.84) — programming + internet passthrough |
| Hotspot | onboard wlan0, SSID `raspi84`, WPA2 password from `secrets.env`, 2.4 GHz ch 6, Pi = 10.42.0.1 |
| RNode | Heltec V4, RNode firmware `heltec32_v4`, NL parameters 869.463 MHz / 125 kHz / SF8 / CR5 |
| Clock | no RTC: fake-hwclock + NTP over Ethernet + set from the laptop browser |

In Raspberry Pi Imager set hostname, user and SSH key only. **Do not set up
Wi-Fi** in Imager: wlan0 is the hotspot (install.sh deletes any Wi-Fi client
profile it finds).

## Architecture

```
laptop ──Wi-Fi── wlan0 10.42.0.1 ─┐
                                  │  :80   landing page (user)
                                  │  :8000 MeshChat (user) ──┐
                                  │  :8096 terminal (user)   │ shared-instance
                                  │  :8098 services (root)   │ client
                                  │                          ▼
   eth0 (DHCP) ── NAT ──┘                 rnsd (user) ── RNode Heltec V4 (USB)
```

- **rnsd owns the radio.** MeshChat, `rnstatus`, NomadNet etc. attach to it
  as shared-instance clients, so they can all run at once and restarting
  MeshChat never resets the radio.
- meshchat.service waits (ExecStartPre) until `rnstatus` reaches rnsd. If
  MeshChat started first it would become the shared instance and grab the
  RNode. `rnstatus` itself requires a shared instance, so it never opens the
  radio.
- `PartOf=rnsd.service`: restarting rnsd restarts MeshChat too.
- **Interfaces: RNode only.** No AutoInterface (it would reach LAN Reticulum
  nodes, and through them the internet, over Ethernet), no TCP. Transport
  enabled.
- **Internet passthrough** comes free with NetworkManager `ipv4.method shared`:
  when Ethernet has a default route, hotspot clients are NATed out of it.
  `nftables.service` must stay disabled — its ruleset flush would wipe NM's
  NAT rules.

## Versions (pinned, do not float)

- MeshChat commit `df5aea94eab7` = v2.4.0 + "Stop message progress loop when
  message is rejected". Plain v2.4.0 rewrites a rejected message to the
  database every second, forever.
- One venv `~/meshchat-venv`: `rns==1.3.7 lxmf==1.0.1 aiohttp==3.13.3
  websockets==16.0 peewee>=3.18.1,<4.0.0 msgpack` (the MeshChat v2.4.0 set;
  peewee 4 breaks datetime fields). Used by rnsd, MeshChat and the cyberdeck
  servers. `~/requirements.lock.txt` records what was installed.
- Frontend built with `npm run build-frontend` (not `build`, which runs the
  cx_freeze desktop build). Node is installed for the build, then purged.

## Landing page (port 80)

Clock (the Pi's time), status badges (rnsd, RNode up/noise floor/airtime,
MeshChat, power/undervoltage, hotspot clients, Ethernet IP), and buttons that
open in new tabs:

| Button | Where |
|---|---|
| MeshChat | `:8000` (normal grid button since 2026-10-24, was double width) |
| LoRa map | `:8085` — rns-map dartboard of nodes heard (NomadNet add-on, see below) |
| rnstatus | `/rnstatus` — `rnstatus -a`, refreshed every 5 s |
| Terminal | `:8096` — xterm.js (bundled, works offline), bright green |
| Services | `:8098` — start / stop / restart each service, live status |
| rnsd config | `:8098/config/rnsd` — edits `~/.reticulum/config` |
| MeshChat config | `:8098/config/meshchat` — edits `~/.config/meshchat.env` (start-up options) |
| OpenWebRX+ | `:8073` — RTL-SDR waterfall (add-on, see below) |
| Restart / Power off | with confirm dialog |

Config editor: the rnsd config is parsed with Reticulum's own ConfigObj before
saving (a bad file would crash-loop rnsd); every save keeps a timestamped
`.bak-YYYYmmdd-HHMMSS` copy (last 10). MeshChat's own settings (display name,
propagation node …) are in its database and set in the MeshChat web UI.

Services: STOP also disables the unit (stays off after reboot, as on raspi81).
NetworkManager can only be restarted, never stopped — it carries the hotspot.

### Page size control

Brave/Chrome keep ONE zoom level per host and ignore the port, so zooming
one raspi84 page zooms all of them. Every page we serve therefore has its own
small **A− 100% A+** control (bottom right; click the % for 100 %); the size
is kept in localStorage, which IS per port. Leave the browser zoom at 100 %.
Same control as ct168.

- `static/textsize.js` — the control; CSS `zoom` on `<html>`, plus `--pz`
  (the factor) so `min-height: calc(100vh / var(--pz, 1))` still means one
  screen. Loaded from `/static/` by landing, rnstatus (:80), services +
  editors (:8098) and the terminal (:8096). The terminal sets
  `PAGEZOOM_APPLY` to change xterm's font size and refit instead (page zoom
  breaks xterm's measurements).
- LoRa map (:8085): install-nomadnet.sh inlines textsize.js +
  `static/rnsmap-zoomfix.js` into the installed `index.html` (rns-map has no
  static route; its code is untouched). The fix keeps the hover tooltip next
  to the mouse when zoomed.
- MeshChat (:8000) and OpenWebRX+ (:8073) are not covered (not our code).

### Hostname on every page

Every page we serve starts with **raspi84** in 18 px bold bright green
(`#66dd66`, CSS class `.host`), then the page name: landing (22 px),
rnstatus, Services, config editors, Terminal. install-nomadnet.sh adds it
before "RNS LIVE" on the LoRa map when it copies `index.html`.

## Time

The Pi 4 has no battery-backed clock. Reticulum does not need correct time;
wrong time only gives wrong message timestamps in MeshChat.

1. fake-hwclock: on boot the clock resumes from the last saved time.
2. NTP (systemd-timesyncd) whenever Ethernet has internet — always wins.
3. Each time the landing page loads it POSTs the browser's time to
   `:8098/api/timesync`; if NTP is not synced and the Pi is more than 5 s off,
   the Pi sets its clock from the laptop and saves fake-hwclock.

## Install / update

From the desktop, with the Pi on Ethernet. First, once:

```
cp secrets.env.example secrets.env && nano secrets.env   # hotspot + OpenWebRX+ passwords
```

`secrets.env` is in `.gitignore`; deploy.sh copies it to the Pi with the rest.

```
./deploy.sh 198.51.100.84
```

This copies the repo to `~/reticulum-cyberdeck` on the Pi and runs
`sudo bash install.sh`. install.sh is idempotent and **never overwrites**
`~/.reticulum/config` or `~/.config/meshchat.env` once they exist. On first
install it writes the Reticulum config with the first `/dev/serial/by-id/*`
device as the RNode port (plug the RNode in first). Reboot after the first
install.

## OpenWebRX+ add-on (RTL-SDR, port 8073)

Separate script, run after the base install with the dongle plugged in:

```
./deploy.sh 198.51.100.84 install-owrx.sh
```

- Package `openwebrx` from the luarvique PPA (`trixie`, arm64), admin
  user `admin`, password from `secrets.env`.
- One profile, copied from vm171 on x12-4: **869** — centre 869.500 MHz,
  **2.0 MS/s** (2.048/2.4 break Meshtastic decoding), start 869.525 MHz AM,
  gain auto.
- **Bias-tee OFF** at device and profile level. Check while a page is open:
  `pgrep -a rtl_connector` must show no `-b`.
- `always-on` off and background decoders off: the dongle only runs while
  someone has the page open (saves CPU and battery). MQTT, PSKReporter off.
- The kernel DVB-T driver (`dvb_usb_rtl28xxu`) grabs the dongle by default:
  blacklisted in `/etc/modprobe.d/raspi84-rtlsdr-blacklist.conf`.
- settings.json is written only on first install (OpenWebRX+ rewrites it
  on start, so it is written while the service is stopped). Later changes:
  OpenWebRX+ admin pages.

## NomadNet page server + LoRa map add-on

Separate script, run after the base install:

```
./deploy.sh 198.51.100.84 install-nomadnet.sh
```

- **rnsd stays the only owner of the RNode.** NomadNet and rns-map are
  shared-instance clients like MeshChat: `Requires=`/`PartOf=rnsd.service`,
  ExecStartPre waits until `rnstatus` reaches rnsd. `rnstatus` then shows
  "Serving: 3 programs".
- NomadNet 1.4.4 / lxmf 1.2.1 / rns 1.5.7 in `~/nomadnet-env` (same as
  vm169). rnsd stays on rns 1.3.7 in `~/meshchat-venv`; the newer client
  works with it.
- rns-map (copy of github fotografm/rns-map ebccd83) in `~/rns-map`, own venv
  (rns 1.5.7, aiohttp 3.11.11, msgpack 1.1.2), web dartboard on `:8085`,
  JSON at `/api/nodes`. No interface filter: rnsd has only the RNode, so
  everything on the map was heard by radio. Hops 0 = raspi84's own
  destinations (MeshChat, NomadNet).
- Config `~/.nomadnetwork/config` (from `nomadnet/config`, written only if
  missing): node `raspi84-nomadnet`, announce every 15 min + at start,
  propagation off, max transfer 64 KB, client announce at start off.
- Pages (`nomadnet/pages/`, always refreshed by the script), headings end
  `(raspi84)`:

  | Page | What |
  |---|---|
  | `index.mu` | vm169's counter script; text in `storage/pagetext/index.body.mu` (written only if missing — edit that with nano). Links ONLY to the three pages below |
  | `rnstatus.mu` | `meshchat-venv/bin/rnstatus` (same version as rnsd) |
  | `sysinfo2.mu` | system info, rnsd version |
  | `map.mu` | LoRa map from rns-map `/api/nodes`, grouped by hops. **One row per entry**: name (20 chars), kind, age, destination hash. NomadNet hashes are links to that node's index. Old two-row version: `storage/page-backups/map.mu.bak-20261024-tworow` |

- Services page has rows for `nomadnet` and `rns-map`.
- Verified end to end by requesting `/page/index.mu` over an RNS link from
  the Pi itself (RNS client script recalling the node identity).

**Addresses** (node identity in `~/.nomadnetwork/storage/identity`):

| What | Address | Name |
|---|---|---|
| NomadNet page server | `770cc7d3c8b63f67e95d2e0c8f0a358f` | `raspi84-nomadnet` |
| NomadNet chat (LXMF) | `3aa3370afc17d1899bcaad3b8da7fff7` | `dummy-ignore` |
| NomadNet propagation (disabled) | `df0ea547374dfeee46efa268e01a3330` | — |
| MeshChat chat (LXMF) | `8fa4e1be64ba6934dfeb2b041f7d2fd5` | `raspi84` |

- Only the **page-server** announce gives other nodes a route to the pages;
  it must keep announcing every 15 min.
- NomadNet's own chat address is unused (MeshChat is the messenger). With no
  name it shows everywhere as "Anonymous Peer", so it was named
  `dummy-ignore` (key `display_name` in `storage/peersettings`, msgpack, edit
  only while nomadnet is stopped), announced once by setting
  `[client] announce_at_start = yes` for one start, then back to `no`.
  Backups `~/.nomadnetwork/peersettings.bak-20261024-name`,
  `config.bak-20261024-name`. vm169 is set up the same way.
- The nameless "prop" entry is NomadNet's propagation address. It announces
  even with `disable_propagation = Yes`; harmless.

## Files on the Pi

| Path | What |
|---|---|
| `~/reticulum-cyberdeck/` | this repo (servers, templates, static) |
| `~/meshchat-venv/` | Python venv |
| `~/reticulum-meshchat/` | MeshChat at the pinned commit + built `public/` |
| `~/.reticulum/config` | Reticulum config (rnsd) |
| `~/.config/meshchat.env` | MeshChat start-up options |
| `~/meshchat-storage/identity` | **LXMF identity = your address. Back it up.** |
| `~/nomadnet-env/` | NomadNet venv |
| `~/.nomadnetwork/` | NomadNet config, identity, pages (`storage/pages/`), page text, counters |
| `~/rns-map/` | rns-map code, venv, `nodes.db` |

## Gotchas carried over from earlier Pi projects

- Port 80 via `AmbientCapabilities=CAP_NET_BIND_SERVICE`, not setcap (a
  Python update dropped setcap on raspi20).
- ModemManager is masked: it probes new ttyACM devices and can grab the RNode.
- `rfkill-unblock.service` and Wi-Fi country DE so the hotspot is not blocked.
- Hotspot uses WPA2-PSK/CCMP with PMF off: brcmfmac AP mode is unreliable with
  WPA3/PMF.
- Journal capped at 100 MB.
- Powering through the GPIO 5 V pins bypasses the Pi's input fuse; use a solid
  3 A+ supply. The Power badge shows under-voltage (`vcgencmd get_throttled`).
- Never image the SD card over Wi-Fi (hung raspi20); back up settings only.

## Site addresses

No real IP addresses are kept in this repository: the examples use the
documentation ranges 192.0.2.x / 198.51.100.x / 203.0.113.x. Give your own
addresses on the command line, or copy `site.env.example` to `site.env` next
to the scripts and fill it in once. `site.env` is listed in `.gitignore`, so it
never ends up in git.

## License

MIT
