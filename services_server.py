"""
services_server.py  —  raspi84 reticulum-cyberdeck
Service control panel backend on port 8098.
Runs as root so it can call systemctl, set the clock and power off.

Based on raspi81 ism-wifi-monitor services_server.py (DB section dropped,
restart + config editor + browser time sync added).

Endpoints:
  GET  /                            — serves services.html
  GET  /config/<key>                — serves editor.html (key: rnsd, meshchat)
  GET  /api/services                — status of all services
  POST /api/service/<name>/<action> — start | stop | restart
  POST /api/mode/<49|mesh>          — 49 MHz mode (Reticulum services off) / Mesh mode
  GET  /api/config/<key>            — config file text
  POST /api/config/<key>            — save config (JSON: text, restart)
  POST /api/timesync                — set clock from browser (JSON: epoch_ms)
  POST /api/reboot                  — reboot the Pi
  POST /api/shutdown                — shut down the Pi
"""

import asyncio
import logging
import os
import pwd
import shutil
import subprocess
import time
from pathlib import Path

from aiohttp import web

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [services] %(levelname)s %(message)s',
    datefmt='%Y-%m-%dT%H:%M:%S',
)
log = logging.getLogger('services')

PORT    = 8098
APP_DIR = Path('/home/user/reticulum-cyberdeck')
USER    = 'user'

# ── Service definitions ───────────────────────────────────────────────────────
# start = enable --now, stop = disable --now (stays off after reboot, as on
# raspi81), restart = restart. NetworkManager carries the hotspot, so it can
# only be restarted — stopping it would lock out every hotspot client.

ALL_ACTIONS = ['start', 'stop', 'restart']

SERVICES = [
    {'name': 'rnsd',               'label': 'Reticulum rnsd (owns RNode)', 'port': None, 'actions': ALL_ACTIONS},
    {'name': 'meshchat',           'label': 'MeshChat',                    'port': 8000, 'actions': ALL_ACTIONS},
    {'name': 'nomadnet',           'label': 'NomadNet page server',        'port': None, 'actions': ALL_ACTIONS},
    {'name': 'rns-map',            'label': 'RNS LoRa map',                'port': 8085, 'actions': ALL_ACTIONS},
    {'name': 'openwebrx',          'label': 'OpenWebRX+ (RTL-SDR)',        'port': 8073, 'actions': ALL_ACTIONS},
    {'name': 'cyberdeck-49mon',    'label': '49 MHz FM watch (recorder)',  'port': None, 'actions': ALL_ACTIONS},
    {'name': 'nginx',              'label': '49 MHz watch web page',       'port': 8049, 'actions': ALL_ACTIONS},
    {'name': 'cyberdeck-terminal', 'label': 'Terminal Server',             'port': 8096, 'actions': ALL_ACTIONS},
    {'name': 'cyberdeck-landing',  'label': 'Landing Page',                'port': 80,   'actions': ALL_ACTIONS},
    {'name': 'NetworkManager',     'label': 'NetworkManager (hotspot)',    'port': None, 'actions': ['restart']},
    {'name': 'cyberdeck-services', 'label': 'Services Control (this page)','port': 8098, 'actions': []},
    {'name': 'rfkill-unblock',     'label': 'RF Kill Unblock',             'port': None, 'actions': []},
]
SVC_BY_NAME = {s['name']: s for s in SERVICES}

# Modes (49 MHz monitoring on battery): the four Reticulum services off, or
# back on. Like the per-service buttons: stop = disable --now, start =
# enable --now. rnsd last off / first on (MeshChat + NomadNet wait for it).
MESH_SERVICES = ['meshchat', 'nomadnet', 'rns-map', 'rnsd']
MODES = {
    '49':   [['systemctl', 'disable', '--now'] + MESH_SERVICES,
             ['systemctl', 'enable', '--now', 'openwebrx', 'cyberdeck-49mon', 'nginx']],
    'mesh': [['systemctl', 'enable', '--now'] + MESH_SERVICES[::-1]],
}

# ── Config files editable from the browser ────────────────────────────────────

CONFIGS = {
    'rnsd': {
        'label':    'Reticulum config (rnsd)',
        'path':     Path('/home/user/.reticulum/config'),
        'restart':  'rnsd',          # meshchat follows via PartOf=rnsd.service
        'validate': 'configobj',
    },
    'meshchat': {
        'label':    'MeshChat options',
        'path':     Path('/home/user/.config/meshchat.env'),
        'restart':  'meshchat',
        'validate': 'env',
    },
}
BACKUPS_KEPT = 10

# ── Helpers ───────────────────────────────────────────────────────────────────

def _svc_status(name: str) -> str:
    """Returns 'active', 'inactive', 'failed', 'activating' or 'unknown'."""
    try:
        r = subprocess.run(
            ['systemctl', 'is-active', name],
            capture_output=True, text=True, timeout=3
        )
        return r.stdout.strip() or 'unknown'
    except Exception:
        return 'unknown'


def _validate(cfg: dict, text: str):
    """Returns an error string, or None if the text is acceptable."""
    if cfg['validate'] == 'configobj':
        # Same parser rnsd uses; a parse error here would crash-loop rnsd.
        try:
            from RNS.vendor.configobj import ConfigObj
            c = ConfigObj(text.splitlines())
        except Exception as e:
            return f'Config does not parse: {e}'
        if 'reticulum' not in c or 'interfaces' not in c:
            return 'Missing [reticulum] or [interfaces] section'
        return None
    if cfg['validate'] == 'env':
        if not any(l.strip().startswith('MESHCHAT_ARGS=') for l in text.splitlines()):
            return 'MESHCHAT_ARGS= line is missing'
        return None
    return None


def _save_config(key: str, text: str) -> dict:
    cfg  = CONFIGS[key]
    path = cfg['path']
    err  = _validate(cfg, text)
    if err:
        return {'ok': False, 'message': err}

    if not text.endswith('\n'):
        text += '\n'
    pw = pwd.getpwnam(USER)

    if path.exists():
        stamp  = time.strftime('%Y%m%d-%H%M%S')
        backup = path.with_name(f'{path.name}.bak-{stamp}')
        shutil.copy2(path, backup)
        os.chown(backup, pw.pw_uid, pw.pw_gid)
        old = sorted(path.parent.glob(f'{path.name}.bak-*'))
        for b in old[:-BACKUPS_KEPT]:
            b.unlink(missing_ok=True)

    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(text)
    os.chown(tmp, pw.pw_uid, pw.pw_gid)
    os.chmod(tmp, 0o644)
    tmp.replace(path)
    log.info('Saved %s (%d bytes)', path, len(text))
    return {'ok': True, 'message': 'Saved'}


def _ntp_synced() -> bool:
    try:
        r = subprocess.run(['timedatectl', 'show', '-p', 'NTPSynchronized', '--value'],
                           capture_output=True, text=True, timeout=3)
        return r.stdout.strip() == 'yes'
    except Exception:
        return False


def json_resp(data, status=200):
    return web.json_response(data, status=status)


# ── Handlers ──────────────────────────────────────────────────────────────────

async def handle_root(request):
    path = APP_DIR / 'templates' / 'services.html'
    return web.Response(text=path.read_text(), content_type='text/html')


async def handle_editor(request):
    if request.match_info['key'] not in CONFIGS:
        raise web.HTTPNotFound()
    path = APP_DIR / 'templates' / 'editor.html'
    return web.Response(text=path.read_text(), content_type='text/html')


async def api_services(request):
    loop = asyncio.get_event_loop()
    result = []
    for svc in SERVICES:
        status = await loop.run_in_executor(None, _svc_status, svc['name'])
        result.append({**svc, 'status': status})
    return json_resp(result)


async def api_service_action(request):
    name   = request.match_info['name']
    action = request.match_info['action']
    svc    = SVC_BY_NAME.get(name)
    if not svc or action not in svc['actions']:
        return json_resp({'ok': False, 'message': 'Not allowed'}, 403)
    cmd = {
        'start':   ['systemctl', 'enable', '--now', name],
        'stop':    ['systemctl', 'disable', '--now', name],
        'restart': ['systemctl', 'restart', name],
    }[action]
    try:
        loop = asyncio.get_event_loop()
        r = await loop.run_in_executor(None, lambda: subprocess.run(
            cmd, capture_output=True, text=True, timeout=90))
        ok = r.returncode == 0
        log.info('%s %s → %s', action.upper(), name, 'ok' if ok else r.stderr.strip())
        return json_resp({'ok': ok, 'message': r.stderr.strip() or action + 'ed'})
    except Exception as e:
        return json_resp({'ok': False, 'message': str(e)}, 500)


async def api_mode(request):
    mode = request.match_info['mode']
    if mode not in MODES:
        return json_resp({'ok': False, 'message': 'Unknown mode'}, 404)
    loop = asyncio.get_event_loop()
    for cmd in MODES[mode]:
        r = await loop.run_in_executor(None, lambda c=cmd: subprocess.run(
            c, capture_output=True, text=True, timeout=120))
        if r.returncode != 0:
            log.info('MODE %s failed: %s', mode, r.stderr.strip())
            return json_resp({'ok': False, 'message': r.stderr.strip()})
    log.info('MODE %s set', mode)
    return json_resp({'ok': True, 'message': f'{mode} mode set'})


async def api_config_get(request):
    key = request.match_info['key']
    cfg = CONFIGS.get(key)
    if not cfg:
        return json_resp({'ok': False, 'message': 'Unknown config'}, 404)
    try:
        text = cfg['path'].read_text()
    except FileNotFoundError:
        text = ''
    return json_resp({'ok': True, 'label': cfg['label'], 'path': str(cfg['path']),
                      'restart': cfg['restart'], 'text': text})


async def api_config_save(request):
    key = request.match_info['key']
    cfg = CONFIGS.get(key)
    if not cfg:
        return json_resp({'ok': False, 'message': 'Unknown config'}, 404)
    try:
        body = await request.json()
        text = str(body['text'])
    except Exception:
        return json_resp({'ok': False, 'message': 'Bad request'}, 400)

    loop   = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, _save_config, key, text)
    if not result['ok'] or not body.get('restart'):
        return json_resp(result)

    svc = cfg['restart']
    r = await loop.run_in_executor(None, lambda: subprocess.run(
        ['systemctl', 'restart', svc], capture_output=True, text=True, timeout=90))
    if r.returncode != 0:
        return json_resp({'ok': False, 'message': f'Saved, but restart of {svc} failed: {r.stderr.strip()}'})
    log.info('Restarted %s after config save', svc)
    return json_resp({'ok': True, 'message': f'Saved and restarted {svc}'})


async def api_timesync(request):
    """Set the clock from the browser's clock. The Pi 4 has no RTC; NTP wins
    whenever Ethernet has internet, so this only acts when NTP is not synced."""
    try:
        body  = await request.json()
        epoch = float(body['epoch_ms']) / 1000.0
    except Exception:
        return json_resp({'ok': False, 'message': 'Bad request'}, 400)
    if epoch < 1.7e9:
        return json_resp({'ok': False, 'message': 'Browser clock looks wrong'}, 400)

    loop = asyncio.get_event_loop()
    if await loop.run_in_executor(None, _ntp_synced):
        return json_resp({'ok': True, 'action': 'ntp', 'drift_s': round(epoch - time.time(), 1)})

    drift = epoch - time.time()
    if abs(drift) < 5:
        return json_resp({'ok': True, 'action': 'none', 'drift_s': round(drift, 1)})

    r = subprocess.run(['date', '-u', '-s', f'@{epoch:.3f}'], capture_output=True, text=True, timeout=5)
    if r.returncode != 0:
        return json_resp({'ok': False, 'message': r.stderr.strip()}, 500)
    subprocess.run(['fake-hwclock', 'save', 'force'], capture_output=True, timeout=5)
    log.info('Clock set from browser %s (drift was %.1f s)', request.remote, drift)
    return json_resp({'ok': True, 'action': 'set', 'drift_s': round(drift, 1)})


async def api_reboot(request):
    log.info('Reboot requested')
    subprocess.Popen(['systemctl', 'reboot'])
    return json_resp({'ok': True, 'message': 'Rebooting…'})


async def api_shutdown(request):
    log.info('Shutdown requested')
    subprocess.Popen(['systemctl', 'poweroff'])
    return json_resp({'ok': True, 'message': 'Shutting down…'})


# ── CORS + app ────────────────────────────────────────────────────────────────

@web.middleware
async def cors_mw(request, handler):
    if request.method == 'OPTIONS':
        return web.Response(headers={
            'Access-Control-Allow-Origin':  '*',
            'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type',
        })
    resp = await handler(request)
    resp.headers['Access-Control-Allow-Origin'] = '*'
    return resp


def build_app():
    app = web.Application(middlewares=[cors_mw])
    app.router.add_get('/',                                  handle_root)
    app.router.add_get('/config/{key}',                      handle_editor)
    app.router.add_get('/api/services',                      api_services)
    app.router.add_post('/api/service/{name}/{action}',      api_service_action)
    app.router.add_post('/api/mode/{mode}',                  api_mode)
    app.router.add_get('/api/config/{key}',                  api_config_get)
    app.router.add_post('/api/config/{key}',                 api_config_save)
    app.router.add_post('/api/timesync',                     api_timesync)
    app.router.add_post('/api/reboot',                       api_reboot)
    app.router.add_post('/api/shutdown',                     api_shutdown)
    app.router.add_static('/static', APP_DIR / 'static')
    return app


if __name__ == '__main__':
    log.info('Services server starting on port %d', PORT)
    web.run_app(build_app(), host='0.0.0.0', port=PORT, access_log=None)
