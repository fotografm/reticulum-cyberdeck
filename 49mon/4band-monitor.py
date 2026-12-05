#!/usr/bin/env python3
"""
4-band FM activity monitor + recorder (ct130, x12-3).

Generalisation of ct108's pmr446watch.py to four OpenWebRX+ receivers
(vm131-134), one fixed band each. The bands, their FM channels and their
ignore lists live in CONFIG (bands.json), so a new unwanted carrier is one
line there plus a restart - no code change.

Per band, connections to that band's OpenWebRX:

1. The WATERFALL TAP is strictly read-only: the only message it ever sends is
   the handshake line (same rule as ct108 / ct119).

2. RECORDERS (default 2, user-approved like ct108's): each runs its own NFM
   demodulator, exactly like a browser listener. They send the handshake,
   connectionproperties and dspcontrol - nothing else. selectprofile, setsdr,
   setfrequency and sendmessage are absent from this file, so a receiver is
   never moved off its profile. Up to two transmissions per band are
   recorded at the same time; a third is detected and logged only.

Detection (per band, from ct108):
  - only FFT bins inside the watched FM channels (channel centre +- chan_tol)
    and windows, minus the ignore list and the DC line at the centre
  - frames averaged into 1 s rows, smoothed over smooth_hz; per-bin running
    median floor over 10 min; "on" = thresh_db over the floor
  - an over-threshold block counts only if its local peak or power centroid
    is in a watched bin (adjacent-channel skirts never do), and it is
    assigned to the nearest channel centre
  - the first "on" row starts a free recorder on that channel; not still on
    after min_secs rows = discarded; ends gap_secs after it was last seen
  - optional neighbour test (local_db > 0): a NEW signal must also stand
    local_db above the median of the spectrum within +-local_hz around it
    (its own channel left out). Wideband noise lifts the neighbours and the
    gaps between channels too, so it never passes (ct126 2026-11-03).
  - storm guard: storm_min new signals in one row, or (storm_window > 0)
    within storm_window seconds, are interference, not traffic

FM check (per FFT frame, for each tracked signal):
  - carrier fraction = power in the strongest 3 bins / channel power, and
    asymmetry = (upper - lower half power) / channel power
  - AM keeps >= 2/3 of its power in the carrier, SSB sits on one side of the
    channel, voice FM spreads around the centre, so the label over the last
    ~3 s is "ssb" (|asym| > fm_asym_max), "carrier" (AM or unmodulated,
    carrier > fm_carrier_max) or "fm"
  - fm_check "log": label shown in mails, log and page only;
    "enforce": ON AIR mail waits until the signal looks like FM, and a
    transmission that never did is dropped (no MP3, no mail, logged as
    REJECTED and counted on the page)

Noise check (per over, on the recorded audio, 2026-11-14):
  - with no carrier an FM demodulator puts out steady full-scale hiss
    (about -11 to -14 dBFS here, it hardly varies); a real FM signal
    quietens the receiver, so its pauses fall to -21 dBFS or lower
  - quiet = level of the quietest 10% of 0.1 s blocks (300 Hz up), dBFS;
    spread = dB between the loudest and quietest 10%
  - noise_check "log": figures in the log and recordings.jsonl only;
    "enforce": an over with quiet above noise_quiet_db is noise only:
    no MP3, no daily mix, no mail, logged as NOISE ONLY and counted on the
    page; "off": not measured

Mails are NOT sent from here. Each one is a file in OUTBOX (line 1 = subject,
optional line 2 "Attach: <path under WWW>", rest = body); a timer on the
x12-3 host sends them with send-gmail, so the Gmail credentials never enter
this container.

  4band-monitor.py                run the monitor
  4band-monitor.py --probe BAND   30 s of floor / steady-carrier figures for one band
  4band-monitor.py --check        show what each band watches at its configured centre
  4band-monitor.py --page         rebuild the web pages and exit
"""
import asyncio, html, json, os, re, shutil, subprocess, sys, time
from collections import Counter, deque
import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

CONFIG     = os.environ.get("FOURBAND_CONFIG", "/etc/4band-monitor/bands.json")
STATE_DIR  = os.environ.get("FOURBAND_STATE", "/var/lib/4band-monitor")
OUTBOX     = f"{STATE_DIR}/outbox"
LOG        = f"{STATE_DIR}/detections.log"
RECIDX     = f"{STATE_DIR}/recordings.jsonl"
WWW        = f"{STATE_DIR}/www"
RECDIR     = f"{WWW}/rec"
STATUS     = f"{WWW}/status.json"
ARCHIVE    = f"{STATE_DIR}/archive"    # daily_mix: <band>/<day>/<file>.mp3 (hard links) + <band>/<day>.jsonl
DAILYDIR   = f"{WWW}/daily"            # daily_mix: <band>/<day>.mp3 + <band>/<day>.json (over offsets)
BEEP       = f"{STATE_DIR}/quindar.mp3"
MP3_FRAME_S = 576 / 16000             # one MPEG-2 layer III frame at 16 kHz (save_mp3's output)
DELETE_PORT = int(os.environ.get("FOURBAND_DELETE_PORT", "8130"))   # 127.0.0.1 only; nginx proxies POST /delete here

DEFAULTS = dict(
    thresh_db=6.0, min_secs=2, gap_secs=5, max_event_secs=300,
    smooth_hz=2500, peak_hz=1250, edge_hz=10000,
    chan_tol_hz=2500,                 # a signal belongs to a channel within +- this
    group_hz=12500,                   # window bands: signals this close are one transmission
    dc_notch_hz=6000,                 # RTL DC line at the receiver centre, always ignored
    recorders=2, nfm_cut=4000,
    fm_check="log", fm_check_hz=6250, fm_carrier_max=0.45, fm_asym_max=0.35,
    mail_per_hour=24,
    mail=True,                        # false = this band records and logs but never mails
    storm_min=4,                      # this many NEW signals in one row = overload/interference/gain step
    storm_window=0,                   # > 0: storm_min new signals within this many s is a storm too
    local_db=0,                       # > 0: a new signal must stand this far above its neighbours
    local_hz=50000,                   # ... the spectrum within +- this (own channel excluded)
    session_secs=0,                   # > 0: overs on one channel = one session: ON AIR mail at its first over,
                                      # one summary mail after this many s of quiet (no per-over mails)
    noise_check="off",                # "log" / "enforce": see Noise check above
    noise_quiet_db=-17.0,             # enforce: quiet above this (dBFS) = hiss only, not recorded
    env_column=True,                  # false: no "SSB/FM test" column / note on the page (figures still logged)
    daily_mix=False,                  # true: every over is also kept in a per-day archive and joined into
                                      # one MP3 per day, a Quindar beep before each over; kept for good,
                                      # deleting an over from the page never touches it
)
FLOOR_ROWS = 600                      # 10 min of 1 s rows
FLOOR_MIN_ROWS = 30                   # don't detect until the floor has settled
AUDIO_RATE = 12000                    # OpenWebRX output_rate (nfm)
TAIL_SECS  = 1.0                      # audio kept after the signal was last seen
RETUNE_SKIP = 0.25                    # s of audio dropped after a retune
CLASS_FRAMES = 27                     # FM check looks at the last ~3 s of frames
CLASS_MIN  = 5                        # fewer usable frames than this = no label yet
ENV_MAX    = 4000                     # SSB/FM figures: raw frames kept per over (~7 min at 9 fps)
ENV_DIP_DB = 10                       # a "dip" = frame more than this far below the over's strong level
PAGE_ROWS  = 50                       # per band on the main page; all on <band>.html
STALE_SECS = 120                      # page shows a band red after this long without frames


# --- IMA ADPCM, exactly as OpenWebRX's client decodes its streams ------------
IMA_INDEX = [-1,-1,-1,-1,2,4,6,8,-1,-1,-1,-1,2,4,6,8]
IMA_STEP = [7,8,9,10,11,12,13,14,16,17,
            19,21,23,25,28,31,34,37,41,45,
            50,55,60,66,73,80,88,97,107,118,
            130,143,157,173,190,209,230,253,279,307,
            337,371,408,449,494,544,598,658,724,796,
            876,963,1060,1166,1282,1411,1552,1707,1878,2066,
            2272,2499,2749,3024,3327,3660,4026,4428,4871,5358,
            5894,6484,7132,7845,8630,9493,10442,11487,12635,13899,
            15289,16818,18500,20350,22385,24623,27086,29794,32767]
PAD = 10   # COMPRESS_FFT_PAD_N

def decode_fft(data):
    """ADPCM nibbles -> dB floats. Codec state resets per frame.
    Plain loop as in ct108: ~2 ms per fft 8192 frame, ~8 % of a core for
    four bands at 9 frames/s (a numpy version measured no faster)."""
    si = 0; pred = 0; step = 0
    out = np.empty(len(data) * 2, dtype=np.float32)
    o = 0
    for b in data:
        for nib in (b & 0x0F, b >> 4):
            si += IMA_INDEX[nib]
            si = 0 if si < 0 else (88 if si > 88 else si)
            diff = step >> 3
            if nib & 1: diff += step >> 2
            if nib & 2: diff += step >> 1
            if nib & 4: diff += step
            if nib & 8: diff = -diff
            pred += diff
            pred = -32768 if pred < -32768 else (32767 if pred > 32767 else pred)
            step = IMA_STEP[si]
            out[o] = pred; o += 1
    return out[PAD:] / 100.0


class SyncAdpcm:
    """OpenWebRX audio stream: 'SYNC' + int16 stepIndex + int16 predictor,
    then 1000 bytes of nibbles, repeated. State persists across frames
    (port of ImaAdpcmCodec.decodeWithSync in htdocs/lib/AudioEngine.js).
    reset() drops sync; decoding resumes at the next SYNC block."""
    def __init__(self):
        self.reset()

    def reset(self):
        self.phase = 0; self.matched = 0; self.sbuf = bytearray()
        self.si = 0; self.pred = 0; self.step = 0; self.count = 0

    def decode(self, data):
        out = []
        si, pred, step = self.si, self.pred, self.step
        for b in data:
            if self.phase == 0:
                self.matched = self.matched + 1 if b == b"SYNC"[self.matched] else 0
                if self.matched == 4:
                    self.phase = 1; self.sbuf = bytearray()
            elif self.phase == 1:
                self.sbuf.append(b)
                if len(self.sbuf) == 4:
                    si, pred = np.frombuffer(bytes(self.sbuf), "<i2").tolist()
                    self.count = 1000; self.phase = 2
            else:
                for nib in (b & 0x0F, b >> 4):
                    si += IMA_INDEX[nib]
                    si = 0 if si < 0 else (88 if si > 88 else si)
                    diff = step >> 3
                    if nib & 1: diff += step >> 2
                    if nib & 2: diff += step >> 1
                    if nib & 4: diff += step
                    if nib & 8: diff = -diff
                    pred += diff
                    pred = -32768 if pred < -32768 else (32767 if pred > 32767 else pred)
                    step = IMA_STEP[si]
                    out.append(pred)
                self.count -= 1
                if self.count < 0:
                    self.matched = 0; self.phase = 0
        self.si, self.pred, self.step = si, pred, step
        return np.array(out, dtype=np.int16)


def log(line):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"{ts} {line}", flush=True)
    with open(LOG, "a") as f:
        f.write(f"{ts} {line}\n")


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


MAIL_OFF = f"{STATE_DIR}/mail_off"    # exists = "Email alerts" switch on the page is OFF (2026-11-06, user)
MAIL_JSON = f"{WWW}/mail.json"         # the page reads the switch state from here


def mail_on():
    return not os.path.exists(MAIL_OFF)


def set_mail(on):
    if on:
        try:
            os.remove(MAIL_OFF)
        except FileNotFoundError:
            pass
    else:
        open(MAIL_OFF, "w").close()
    write_json(MAIL_JSON, {"on": mail_on()})
    log(f"email alerts switched {'ON' if on else 'OFF'} (from the web page)")
    return 200, "on" if on else "off"


def queue_mail(subject, body, attach=None):
    if not mail_on():
        print(f"(no mail: email alerts OFF on the page) {subject}", flush=True)
        return
    name = time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}-{time.monotonic_ns()}.mail"
    tmp = f"{OUTBOX}/.{name}"
    with open(tmp, "w") as f:
        f.write(subject + "\n" + (f"Attach: {attach}\n" if attach else "") + body)
    os.replace(tmp, f"{OUTBOX}/{name}")


def fmt(f):
    """MHz with as many decimals as a channel needs (27.60125, 145.2125, 446.15)."""
    s = f"{f/1e6:.5f}".rstrip("0")
    return s + "0" if s.endswith(".") else s


def load_config(path=CONFIG):
    with open(path) as fh:
        raw = json.load(fh)
    defaults = dict(DEFAULTS, **raw.get("defaults", {}))
    return raw, [Band(dict(defaults, **b), raw) for b in raw["bands"]]


class Band:
    """One receiver: its config, channels, recorders and live state."""
    def __init__(self, c, raw):
        self.c = c
        self.id = c["id"]
        self.title = c["title"]
        self.short = c.get("short", self.id)
        self.vm = c["vm"]
        self.owrx = c["owrx"].rstrip("/")
        self.uri = re.sub(r"^http", "ws", self.owrx) + "/ws/"
        self.host = raw.get("host", "ct130")
        # page / MP3 wording (defaults = ct130 4band-monitor)
        self.page_title = raw.get("page_title", "4-Band FM Watch")
        self.page_sub = raw.get("page_sub", "FM activity on four receivers, every transmission recorded.")
        self.all_link = raw.get("all_link", "all four bands")
        self.mp3_artist = raw.get("mp3_artist", "ct130 4band-monitor")
        self.web_url = raw.get("web_url", "")
        self.windows = [(lo * 1e6, hi * 1e6) for lo, hi in c.get("windows", [])]
        self.windows += [((s["f"] - s["khz"] / 1e3) * 1e6, (s["f"] + s["khz"] / 1e3) * 1e6)
                         for s in c.get("spots", [])]
        ch = set()
        chans = c.get("channels", {})
        for f in chans.get("list", []):
            ch.add(round(f * 1e6))
        for lo, hi, step in chans.get("ranges", []):
            n = int(round((hi - lo) / step))
            for k in range(n + 1):
                ch.add(round((lo + k * step) * 1e6))
        self.channels = np.array(sorted(ch), float)
        self.ignore = [(i["f"] * 1e6, i["khz"] * 1e3, i.get("note", "")) for i in c.get("ignore", [])]
        self.recs = [Recorder(self, i) for i in range(int(c["recorders"]))]
        self.geo = None
        self.det = None
        self.cfg = {}
        self.mails = deque()
        self.rejected = 0
        self.noise = 0              # noise-only overs not recorded (noise_check enforce)
        self.st = dict(connected=False, watching=False, note="starting", last_frame=0)

    def free_recorder(self):
        for r in self.recs:
            if r.connected and r.cf is not None and r.active is None:
                return r
        return None

    def mail(self, subject, body, attach=None):
        """Queue a mail unless this band has mail switched off or has used up
        its hourly allowance."""
        if not self.c["mail"]:
            return
        now = time.time()
        while self.mails and now - self.mails[0] > 3600:
            self.mails.popleft()
        if len(self.mails) >= self.c["mail_per_hour"]:
            log(f"{self.id}   (no mail: {self.c['mail_per_hour']}/h cap reached) {subject}")
            return
        self.mails.append(now)
        queue_mail(subject, body, attach)

    def watch_text(self):
        parts = []
        if len(self.channels):
            parts.append(f"{len(self.channels)} FM channels {fmt(self.channels[0])}–{fmt(self.channels[-1])} MHz")
        parts += [f"{fmt(lo)}–{fmt(hi)} MHz" for lo, hi in self.windows]
        ign = [f"{fmt(f)} ±{h/1e3:g} kHz" + (f" ({n})" if n else "") for f, h, n in self.ignore]
        ign.append(f"the DC line at the centre ±{self.c['dc_notch_hz']/1e3:g} kHz")
        return "; ".join(parts) + ". Ignoring " + ", ".join(ign) + "."

    def status(self):
        d = dict(self.st)
        d.update(title=self.title, vm=self.vm, owrx=self.owrx, rejected=self.rejected, noise=self.noise,
                 recorders=[dict(ready=r.connected and r.cf is not None, busy=r.active is not None)
                            for r in self.recs],
                 active=[] if self.det is None else
                 [dict(f=t.tune, ex=round(t.ex, 1), label=t.label, confirmed=t.confirmed,
                       recording=t.rec is not None) for t in self.det.tracks.values()])
        return d


class Geometry:
    """Which FFT bins to watch, for one (center_freq, samp_rate, fft_size)."""
    def __init__(self, band, cf, sr, n):
        c = band.c
        self.band = band
        self.key = (cf, sr, n)
        self.cf = cf
        self.bin_hz = sr / n
        freqs = cf - sr / 2 + (np.arange(n) + 0.5) * self.bin_hz
        tol = c["chan_tol_hz"]
        ch = band.channels
        los = [lo for lo, _ in band.windows] + ([ch[0] - tol] if len(ch) else [])
        his = [hi for _, hi in band.windows] + ([ch[-1] + tol] if len(ch) else [])
        # One CONTIGUOUS block of bins from the lowest to the highest watched
        # frequency (plus edge_hz), so the smoothing never joins non-adjacent
        # bins; everything unwatched inside it is masked out instead.
        lo, hi = min(los) - c["edge_hz"], max(his) + c["edge_hz"]
        sel = (freqs >= lo) & (freqs <= hi)
        self.covered = bool(sel.any()) and freqs[0] <= lo and freqs[-1] >= hi
        self.idx = np.nonzero(sel)[0]
        self.i0 = int(self.idx[0]) if len(self.idx) else 0
        self.freqs = freqs[self.idx]
        mask = np.zeros(len(self.freqs), bool)
        for wlo, whi in band.windows:
            mask |= (self.freqs >= wlo) & (self.freqs <= whi)
        if len(ch):
            mask |= np.abs(self.freqs - self.nearest(self.freqs)) <= tol
        for f, h, _ in band.ignore:
            mask &= np.abs(self.freqs - f) > h
        mask &= np.abs(self.freqs - cf) > c["dc_notch_hz"]
        self.mask = mask
        self.k = max(1, int(round(c["smooth_hz"] / self.bin_hz)))
        self.p = max(1, int(round(c["peak_hz"] / self.bin_hz)))

    def nearest(self, f):
        ch = self.band.channels
        j = np.clip(np.searchsorted(ch, f), 1, len(ch) - 1) if len(ch) > 1 else np.zeros_like(f, int)
        if len(ch) == 1:
            return np.full_like(f, ch[0], dtype=float)
        a, b = ch[j - 1], ch[j]
        return np.where(np.abs(f - a) <= np.abs(f - b), a, b)

    def key_of(self, f, over, excess):
        """(channel key, frequency to record on) for a signal at f."""
        if len(self.band.channels):
            c = float(self.nearest(np.array([f]))[0])
            if abs(f - c) <= self.band.c["chan_tol_hz"]:
                return c, c
        g = self.band.c["group_hz"]
        near = over & (np.abs(self.freqs - f) <= g / 2)
        w = 10 ** (excess[near] / 10)
        tune = float(np.sum(self.freqs[near] * w) / np.sum(w)) if near.any() else f
        return round(f / g) * g, tune

    def signals(self, excess, level):
        """{key: signal} for the over-threshold blocks centred in watched bins.
        A block counts if it has a local peak in a watched bin, or its
        power-weighted centre is in one. The skirt of a stronger signal next
        door rises towards the mask edge, so it has neither and is ignored
        (ct108: PMR ch 13 bleeding into the 446.150 spot)."""
        over = excess > self.band.c["thresh_db"]
        if not (over & self.mask).any():
            return {}
        pad = np.pad(excess, self.p, constant_values=-np.inf)
        peak = over & self.mask & (excess >= sliding_window_view(pad, 2 * self.p + 1).max(axis=1))
        block = np.cumsum(over & ~np.concatenate(([False], over[:-1]))) * over
        found = {}

        def add(f, j):
            key, tune = self.key_of(f, over, excess)
            if key not in found or excess[j] > found[key]["ex"]:
                found[key] = dict(f=float(f), tune=tune, ex=float(excess[j]), lvl=float(level[j]),
                                  loc=self.contrast(excess, f, j))

        for j in np.nonzero(peak)[0]:
            add(self.freqs[j], j)
        w = 10 ** (excess / 10)
        for b in np.unique(block[over & self.mask]):
            sel = block == b
            if (peak & sel).any():
                continue
            c = np.sum(self.freqs[sel] * w[sel]) / np.sum(w[sel])
            jc = int(np.argmin(np.abs(self.freqs - c)))
            if self.mask[jc]:
                add(c, int(np.nonzero(sel)[0][np.argmax(excess[sel])]))
        return found

    def contrast(self, excess, f, j):
        """dB the signal stands above the median of the spectrum around it
        (within local_hz, its own channel +- chan_tol_hz left out)."""
        c = self.band.c
        d = np.abs(self.freqs - f)
        sel = (d <= c["local_hz"]) & (d > c["chan_tol_hz"])
        if sel.sum() < 8:
            return float(excess[j])
        return float(excess[j] - np.median(excess[sel]))


class Track:
    """One transmission on one channel: candidate, then confirmed event."""
    def __init__(self, key, sg, ts, geo, hz):
        self.key = key
        self.tune = sg["tune"]
        self.first = self.last = ts
        self.run = 0
        self.confirmed = False
        self.mailed_on = False
        self.rec = None
        self.f, self.ex, self.lvl = sg["f"], sg["ex"], sg["lvl"]
        near = np.nonzero(np.abs(geo.freqs - self.tune) <= hz)[0]
        self.sl = slice(int(near[0]), int(near[-1]) + 1) if len(near) else slice(0, 0)
        self.car = deque(maxlen=CLASS_FRAMES)
        self.asym = deque(maxlen=CLASS_FRAMES)
        self.votes = Counter()
        self.label = "?"
        self.env = []               # (frame time, channel power over floor, power centre Hz or None,
                                    #  strongest-bin offset Hz or None)
        self.nfl = None             # channel noise power (floor), same units

    def seen(self, sg, ts):
        self.last = ts
        self.run += 1
        if sg["ex"] > self.ex:
            self.f, self.ex, self.lvl = sg["f"], sg["ex"], sg["lvl"]


def env_figures(t):
    """SSB-vs-FM figures of one over, from its raw frames (measuring only, nothing is filtered).
    dips  = share of frames more than ENV_DIP_DB below the over's strong level (90th percentile):
            FM keeps constant power (dips ~0), SSB power drops between words (dips high)
    range = dB between the 90th and 10th percentile power (floored at 20 dB under the noise)
    cent  = median power centre vs the channel in Hz (upper sideband speech sits above 0)
    pmode = share of the stronger frames whose strongest bin is the over's commonest one
            (FM carrier ~1, SSB lower); pspan = p90 - p10 of that bin's offset, Hz;
            pbins = distinct bins used; pn = frames judged (2026-11-14)
    snr   = strong level over the channel noise, dB; n = frames used"""
    fr = [e for e in t.env if t.first <= e[0] < t.last + 1]
    if len(fr) < 10 or not t.nfl:
        return None
    pw = np.array([e[1] for e in fr])
    ref = float(np.percentile(pw, 90))
    out = dict(n=len(fr), snr=round(10 * np.log10(max(ref, 1e-30) / t.nfl), 1))
    if ref <= t.nfl:
        return out                  # too weak to judge
    lo = max(float(np.percentile(pw, 10)), t.nfl * 0.01)
    out.update(dips=round(float(np.mean(pw < ref / 10 ** (ENV_DIP_DB / 10))), 2),
               range=round(10 * np.log10(ref / lo), 1))
    cs = [e[2] for e in fr if e[2] is not None]
    if cs:
        out["cent"] = int(round(float(np.median(cs))))
    # peak movement (measure only, 2026-11-14): an FM carrier keeps its strongest bin, SSB's moves with
    # the voice. Judged on the stronger half of the frames that stand above the channel noise.
    pk = [(e[1], e[3]) for e in fr if len(e) > 3 and e[3] is not None]
    if len(pk) >= 10:
        pp = np.array([a for a, _ in pk])
        po = np.array([b for a, b in pk])[pp >= np.median(pp)]
        vals, cnt = np.unique(po, return_counts=True)
        out.update(pmode=round(float(cnt.max() / len(po)), 2),          # share of frames in the commonest bin
                   pspan=int(round(float(np.percentile(po, 90) - np.percentile(po, 10)))),  # Hz, p90 - p10
                   pbins=int(len(vals)), pn=int(len(po)))
    return out


def quiet_figures(pcm):
    """Noise-check figures of one over's audio (see Noise check): quiet and
    spread in dBFS / dB from 0.1 s blocks above 300 Hz, or None if < 0.5 s."""
    n = AUDIO_RATE // 10
    k = len(pcm) // n
    if k < 5:
        return None
    x = pcm[:k * n].astype(np.float64).reshape(k, n) / 32768.0
    sp = np.abs(np.fft.rfft(x, axis=1)) ** 2
    f = np.fft.rfftfreq(n, 1 / AUDIO_RATE)
    ms = 2 * sp[:, f >= 300].sum(axis=1) / n ** 2          # Parseval: mean square above 300 Hz
    db = 10 * np.log10(ms + 1e-12)
    q, l = float(np.percentile(db, 10)), float(np.percentile(db, 90))
    return dict(quiet=round(q, 1), spread=round(l - q, 1))


def env_text(e):
    if not e:
        return "–"
    if "dips" not in e:
        return f"too weak ({e['snr']:+.0f} dB)"
    return (f"dips {e['dips'] * 100:.0f}% · {e['range']:.0f} dB"
            + (f" · {e['cent']:+d} Hz" if "cent" in e else "")
            + (f" · peak {e['pmode'] * 100:.0f}% / {e['pspan']} Hz" if "pmode" in e else ""))


class Recorder:
    """An OpenWebRX connection with its own NFM demodulator, parked when idle
    and moved onto a channel while it is recorded."""
    def __init__(self, band, i):
        self.band = band
        self.name = f"{band.host}-{band.id}-rec{i + 1}"
        self.ws = None
        self.cf = None
        self.connected = False
        self.active = None
        self.dec = SyncAdpcm()

    def park(self):
        p = self.band.c.get("park_mhz")
        return p * 1e6 if p else self.cf

    def _send(self, obj):
        if self.ws is not None:
            asyncio.get_running_loop().create_task(self._send_safe(json.dumps(obj)))

    async def _send_safe(self, text):
        try:
            await self.ws.send(text)
        except Exception:
            pass

    def _tune(self, f):
        self._send({"type": "dspcontrol", "params": {"offset_freq": int(round(f - self.cf))}})

    def start(self, f, ts):
        self.dec.reset()
        self.active = dict(f=f, ts=ts, chunks=[], skip_until=time.time() + RETUNE_SKIP)
        self._tune(f)

    def discard(self):
        if self.active is not None:
            self.active = None
            if self.connected:
                self._tune(self.park())

    def stop(self, cut_wall):
        a, self.active = self.active, None
        if a is None:
            return None
        if self.connected:
            self._tune(self.park())
        parts = [pcm for t, pcm in a["chunks"] if t <= cut_wall]
        return np.concatenate(parts) if parts else np.zeros(0, np.int16)

    async def run(self):
        import websockets
        backoff = 2.0
        cut = self.band.c["nfm_cut"]
        while True:
            try:
                async with websockets.connect(self.band.uri, max_size=None,
                                              open_timeout=15, close_timeout=5,
                                              ping_interval=None) as ws:
                    self.ws = ws
                    await ws.send(f"SERVER DE CLIENT client={self.name} type=receiver")
                    await ws.send(json.dumps({"type": "connectionproperties",
                                              "params": {"output_rate": AUDIO_RATE,
                                                         "hd_output_rate": 48000}}))
                    started = False
                    while True:
                        msg = await asyncio.wait_for(ws.recv(), timeout=30)
                        if isinstance(msg, str):
                            try:
                                j = json.loads(msg)
                            except ValueError:
                                continue
                            if j.get("type") == "config":
                                cf = j.get("value", {}).get("center_freq")
                                if cf:
                                    self.cf = cf
                                if self.cf and not started:
                                    await ws.send(json.dumps({"type": "dspcontrol", "params": {
                                        "mod": "nfm", "low_cut": -cut, "high_cut": cut,
                                        "offset_freq": int(self.park() - self.cf),
                                        "squelch_level": -150}}))
                                    await ws.send(json.dumps({"type": "dspcontrol", "action": "start"}))
                                    started = True
                            continue
                        # Ready only once audio actually flows: a receiver without
                        # its dongle sends config but no audio, and must not look
                        # usable (or reset the backoff and log every 30 s).
                        if msg[0] == 2 and started and not self.connected:
                            self.connected = True
                            backoff = 2.0
                            log(f"{self.band.id} {self.name} connected, parked at "
                                f"{fmt(self.park())} MHz")
                        a = self.active
                        # Idle recorders don't decode at all; start() resets
                        # the decoder and it picks up at the next SYNC block.
                        if msg[0] != 2 or a is None:
                            continue
                        pcm = self.dec.decode(msg[1:])
                        now = time.time()
                        if now >= a["skip_until"] and len(pcm):
                            a["chunks"].append((now, pcm))
            except Exception as e:
                if self.connected:
                    log(f"{self.band.id} {self.name} disconnected: {type(e).__name__}: {e}"[:200])
                self.connected = False
                self.ws = None
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)


def save_mp3(pcm, path, title, artist="ct130 4band-monitor"):
    # highpass 300 Hz removes CTCSS sub-tones; 16 kHz output plays everywhere
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-f", "s16le", "-ar", str(AUDIO_RATE), "-ac", "1", "-i", "pipe:0",
                    "-af", "highpass=f=300", "-ar", "16000",
                    "-c:a", "libmp3lame", "-b:a", "32k",
                    "-metadata", f"title={title}", "-metadata", f"artist={artist}",
                    "-y", path], input=pcm.tobytes(), check=True, timeout=60)


def make_beep(path):
    """Apollo "Quindar" intro tone: 2525 Hz for 250 ms, 0.4 s of quiet either side,
    about as loud as the CB audio (mean ~-16 dB). Same format as save_mp3."""
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "sine=frequency=2525:duration=0.25:sample_rate=16000",
                    "-af", "volume=1.6,afade=t=in:d=0.01,afade=t=out:st=0.24:d=0.01,adelay=400,apad=pad_dur=0.4",
                    "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "32k",
                    "-y", "-f", "mp3", path], check=True, timeout=30)


def mp3_frames(path):
    """Frames in an MP3: exact length once the files are joined frame by frame."""
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-count_packets",
                          "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", path],
                         capture_output=True, text=True, check=True, timeout=30)
    return int(out.stdout.strip().strip(","))


def read_jsonl(path):
    rows = []
    try:
        with open(path) as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    except FileNotFoundError:
        pass
    return rows


def archive_over(band_id, row, build=True):
    """daily_mix: hard-link a new over into its day's archive (a page delete only
    removes the rec/ link) and rebuild that day's MP3. Returns the day.
    An over removed from the daily on the page (listed in <day>.removed) never comes back."""
    base = os.path.basename(row["file"])
    day = base[:10]
    if base in daily_removed(band_id, day):
        return day
    d = f"{ARCHIVE}/{band_id}/{day}"
    os.makedirs(d, exist_ok=True)
    dst = f"{d}/{base}"
    if not os.path.exists(dst):
        try:
            os.link(f"{RECDIR}/{row['file']}", dst)
        except OSError:
            shutil.copy2(f"{RECDIR}/{row['file']}", dst)
    idx = f"{ARCHIVE}/{band_id}/{day}.jsonl"
    if not any(r["file"] == row["file"] for r in read_jsonl(idx)):
        with open(idx, "a") as fh:
            fh.write(json.dumps(dict(row, frames=mp3_frames(dst))) + "\n")
    if build:
        build_daily(band_id, day)
    return day


def daily_removed(band_id, day):
    """Names of overs removed from a day's daily recording on the page (2026-11-09, user)."""
    try:
        with open(f"{ARCHIVE}/{band_id}/{day}.removed") as fh:
            return {l.strip() for l in fh if l.strip()}
    except FileNotFoundError:
        return set()


def delete_daily(names):
    """Page 'Remove from daily': names are band/<file>.mp3. Deletes the archived copy for
    good, drops its line from <day>.jsonl, notes it in <day>.removed (so start-up backfill
    never re-adds it from rec/) and rebuilds the day; a day left empty is removed. The
    over's own entry in the recordings list (rec/) is not touched."""
    names = [n for n in dict.fromkeys(names) if n]
    if not names or len(names) > 2000 or not all(recname_ok(n, BANDS) for n in names):
        return 400, "bad name"
    daily = {b.id for b in BANDS if b.c["daily_mix"]}
    per = {}
    for n in names:
        band, base = n.split("/")
        if band not in daily:
            return 400, "band has no daily recording"
        per.setdefault((band, base[:10]), set()).add(base)
    hit = 0
    for (band, day), gone in sorted(per.items()):
        idx = f"{ARCHIVE}/{band}/{day}.jsonl"
        rows = read_jsonl(idx)
        keep = [r for r in rows if os.path.basename(r["file"]) not in gone]
        found = len(rows) - len(keep)
        if not found:
            continue
        hit += found
        with open(f"{ARCHIVE}/{band}/{day}.removed", "a") as fh:
            fh.writelines(g + "\n" for g in sorted(gone))
        tmp = idx + ".tmp"
        with open(tmp, "w") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in keep)
        os.replace(tmp, idx)
        for g in gone:
            try:
                os.remove(f"{ARCHIVE}/{band}/{day}/{g}")
            except FileNotFoundError:
                pass
            log(f"{band}   removed {g} from the daily {day} (from the web page)")
        if keep:
            build_daily(band, day)
        else:
            for p in (idx, f"{DAILYDIR}/{band}/{day}.mp3", f"{DAILYDIR}/{band}/{day}.json"):
                try:
                    os.remove(p)
                except FileNotFoundError:
                    pass
            try:
                os.rmdir(f"{ARCHIVE}/{band}/{day}")
            except OSError:
                pass
            log(f"{band}   daily {day} now empty, removed")
    if not hit:
        return 404, "not found"
    render_page(BANDS)
    return 200, f"removed {hit}"


def build_daily(band_id, day):
    """Join a day's archived overs (start order), a beep before each, frame by
    frame (no re-encode), and write the offsets the page player jumps to."""
    rows = sorted(read_jsonl(f"{ARCHIVE}/{band_id}/{day}.jsonl"), key=lambda r: r["start"])
    if not rows:
        return
    if not os.path.exists(BEEP):
        make_beep(BEEP)
    bf = mp3_frames(BEEP)
    out = f"{DAILYDIR}/{band_id}"
    os.makedirs(out, exist_ok=True)
    lst = f"{ARCHIVE}/{band_id}/{day}.concat"
    with open(lst, "w") as fh:
        for r in rows:
            fh.write(f"file '{BEEP}'\nfile '{ARCHIVE}/{band_id}/{day}/{os.path.basename(r['file'])}'\n")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
                    "-i", lst, "-c", "copy", "-map_metadata", "-1",
                    "-metadata", f"title={band_id} {day} ({len(rows)} overs)",
                    "-y", "-f", "mp3", f"{out}/{day}.mp3.tmp"], check=True, timeout=120)
    os.replace(f"{out}/{day}.mp3.tmp", f"{out}/{day}.mp3")
    os.remove(lst)
    t, overs = 0, []
    for r in rows:
        overs.append(dict(at=round(t * MP3_FRAME_S, 2), start=r["start"], f=r["f"], dur=r["dur"],
                          peak_db=r["peak_db"], file=os.path.basename(r["file"])))
        t += bf + r["frames"]
    write_json(f"{out}/{day}.json", dict(day=day, band=band_id, length=round(t * MP3_FRAME_S, 1),
                                         overs=overs, built=time.time()))


def archive_backfill(bands):
    """Start-up: archive any indexed over the archive doesn't have yet."""
    for b in bands:
        if not b.c["daily_mix"]:
            continue
        days = set()
        for r in read_index():
            if r.get("band") != b.id or not os.path.exists(f"{RECDIR}/{r['file']}"):
                continue
            base = os.path.basename(r["file"])
            if (not os.path.exists(f"{ARCHIVE}/{b.id}/{base[:10]}/{base}")
                    and base not in daily_removed(b.id, base[:10])):
                try:
                    days.add(archive_over(b.id, r, build=False))
                except Exception as ex:
                    log(f"{b.id}   daily archive FAILED for {r['file']}: {type(ex).__name__}: {ex}"[:200])
        for day in sorted(days):
            try:
                build_daily(b.id, day)
                log(f"{b.id}   daily {day} rebuilt (backfill)")
            except Exception as ex:
                log(f"{b.id}   daily {day} build FAILED: {type(ex).__name__}: {ex}"[:200])


def daily_days(band_id):
    """[(day, json)] newest first, for the page's day picker."""
    out = []
    d = f"{DAILYDIR}/{band_id}"
    try:
        names = sorted((n for n in os.listdir(d) if re.fullmatch(r"\d{4}-\d\d-\d\d\.json", n)), reverse=True)
    except FileNotFoundError:
        return out
    for n in names:
        try:
            with open(f"{d}/{n}") as fh:
                out.append((n[:10], json.load(fh)))
        except (OSError, ValueError):
            pass
    return out


class Detector:
    def __init__(self, band, geo):
        self.b = band
        self.g = geo
        self.hist = deque(maxlen=FLOOR_ROWS)
        self.tracks = {}
        self.floor_lin = None
        self.blocked = {}           # key -> last seen, see storm()
        self.storm_until = 0
        self.storm_logged = 0
        self.recent = {}            # key -> ts it first appeared, see storm_window
        self.sessions = {}          # key -> session, see session_secs
        self.noise_logged = 0

    def smooth(self, row):
        k = self.g.k
        return np.convolve(row, np.ones(k) / k, mode="same")

    def frame(self, fft, now=None):
        """FM check figures for every tracked signal, from one raw FFT frame."""
        if self.floor_lin is None or not self.tracks:
            return
        g = self.g
        for t in self.tracks.values():
            sl = t.sl
            fl = self.floor_lin[sl]
            sig = np.clip(10 ** (fft[g.i0 + sl.start:g.i0 + sl.stop] / 10.0) - fl, 0, None)
            p = sig.sum()
            # SSB/FM figures (measure only, 2026-11-06): FM has constant power, SSB follows the voice
            if now is not None and len(t.env) < ENV_MAX:
                t.nfl = float(fl.sum())
                cen = float((sig * (g.freqs[sl] - t.tune)).sum() / p) if p > fl.sum() else None
                pko = float(g.freqs[sl][int(np.argmax(sig))] - t.tune) if p > fl.sum() else None
                t.env.append((now, float(p), cen, pko))
            if p <= fl.sum():        # below 0 dB SNR in the channel: no shape to judge
                continue
            k = int(np.argmax(sig))
            t.car.append(float(sig[max(0, k - 1):k + 2].sum() / p))
            rel = g.freqs[sl] - t.tune
            t.asym.append(float((sig[rel > 300].sum() - sig[rel < -300].sum()) / p))

    def classify(self, t):
        c = self.b.c
        if len(t.car) < CLASS_MIN:
            return "?"
        if abs(float(np.median(t.asym))) > c["fm_asym_max"]:
            return "ssb"
        if float(np.median(t.car)) > c["fm_carrier_max"]:
            return "carrier"
        return "fm"

    def feed(self, row_db, ts):
        g = self.g
        s = self.smooth(row_db[g.idx])
        if len(self.hist) >= FLOOR_MIN_ROWS:
            floor = np.median(np.asarray(self.hist), axis=0)
            self.floor_lin = 10 ** (floor / 10)
            excess = s - floor
            loud = (excess > self.b.c["thresh_db"]) & g.mask
            self.update(g.signals(excess, s), ts)
            # Bins that are currently "on" don't feed the floor, so a long
            # transmission does not drag the floor up underneath itself.
            s = np.where(loud, floor, s)
        self.hist.append(s)

    def storm(self, sigs, ts):
        """Many NEW signals at once are not many transmissions: a strong nearby
        transmitter overloading the dongle (spurs all over the band, 2026-11-03
        vm134), a gain change lifting the floor everywhere, or broadband
        interference. At the onset only the strongest new signal is followed;
        then, for as long as any of the blocked signals is still seen (plus
        gap_secs), nothing new may start - overload spurs flicker in a few
        seconds apart, so a per-row count alone lets them through one by one."""
        c = self.b.c
        for k in [k for k, t0 in self.blocked.items() if ts - t0 > c["gap_secs"]]:
            del self.blocked[k]
        new = {k: sg for k, sg in sigs.items() if k not in self.tracks and k not in self.blocked}
        in_storm = ts < self.storm_until
        win = c["storm_window"]
        if win and not in_storm:
            # Interference that builds up over a few seconds crosses the
            # threshold one channel at a time, so the per-row count misses it
            # (ct126 2026-11-03: 7 channels in 18 s, 14 mails).
            for k in [k for k, t0 in self.recent.items() if ts - t0 > win]:
                del self.recent[k]
            for k in new:
                self.recent.setdefault(k, ts)
            if len(new) < c["storm_min"] and len(self.recent) >= c["storm_min"]:
                self.window_storm(sigs, ts)
                in_storm = True
                new = {k: sg for k, sg in sigs.items() if k not in self.tracks and k not in self.blocked}
        if not in_storm and len(new) >= c["storm_min"]:
            # Follow the strongest one only if it stands clear of the rest (the
            # overloading transmitter itself) and nothing has just started (if
            # it has, that track IS the transmitter). A gain step lifts every
            # channel by the same few dB, so nothing is followed then.
            keep = max(new, key=lambda k: new[k]["ex"])
            rest = sorted(sg["ex"] for k, sg in new.items() if k != keep)
            recent = any(ts - t.first <= c["gap_secs"] for t in self.tracks.values())
            if recent or new[keep]["ex"] - rest[len(rest) // 2] < 10:
                keep = None
            for k in new:
                if k != keep:
                    self.blocked[k] = ts
            in_storm = True
            if ts - self.storm_logged > 60:
                self.storm_logged = ts
                log(f"{self.b.id} STORM {len(new)} new signals at once ({fmt(min(new))}–{fmt(max(new))} MHz): "
                    f"overload, gain change or interference - "
                    + (f"only {fmt(new[keep]['tune'])} MHz is followed" if keep else "none of them is followed"))
        elif in_storm:
            for k in new:
                self.blocked[k] = ts
        seen = [k for k in sigs if k in self.blocked]
        for k in seen:
            self.blocked[k] = ts
        if in_storm and (seen or ts >= self.storm_until):
            self.storm_until = ts + c["gap_secs"]
        return {k: sg for k, sg in sigs.items() if k not in self.blocked}

    def window_storm(self, sigs, ts):
        """storm_min new signals within storm_window s. The ones that already
        started are part of it: cancelled (recording thrown away, no ended
        mail) unless one stands >= 10 dB clear of the rest (a real, strong
        transmitter whose overload makes the others)."""
        c = self.b.c
        keys = list(self.recent)
        self.recent = {}
        ex = {k: (sigs[k]["ex"] if k in sigs else self.tracks[k].ex if k in self.tracks else None) for k in keys}
        ex = {k: v for k, v in ex.items() if v is not None}
        keep = max(ex, key=ex.get) if ex else None
        if keep is not None:
            rest = sorted(v for k, v in ex.items() if k != keep)
            if not rest or ex[keep] - rest[len(rest) // 2] < 10:
                keep = None
        cancelled = []
        for k in keys:
            if k == keep:
                continue
            self.blocked[k] = ts
            t = self.tracks.pop(k, None)
            if t is not None:
                if t.rec is not None:
                    t.rec.discard()
                cancelled.append(f"{fmt(t.tune)}{'' if t.confirmed else '?'}")
        self.storm_until = ts + c["gap_secs"]
        if ts - self.storm_logged > 60:
            self.storm_logged = ts
            log(f"{self.b.id} STORM {len(keys)} new signals within {c['storm_window']:.0f} s "
                f"({fmt(min(keys))}–{fmt(max(keys))} MHz): interference - "
                + (f"only {fmt(keep)} MHz is followed" if keep is not None else "none of them is followed"))
        if cancelled:
            log(f"{self.b.id}   cancelled as part of the storm (no MP3, no ended mail): {', '.join(cancelled)} MHz")

    def neighbours(self, sigs, ts):
        """Drop NEW signals that don't stand local_db above their neighbours
        (wideband noise). Confirmed transmissions are never cut off by this."""
        c = self.b.c
        if not c["local_db"]:
            return sigs
        out, flat = {}, []
        for k, sg in sigs.items():
            t = self.tracks.get(k)
            if (t is not None and t.confirmed) or sg["loc"] >= c["local_db"]:
                out[k] = sg
            else:
                flat.append((k, sg))
        if flat and ts - self.noise_logged > 60:
            self.noise_logged = ts
            ks = [k for k, _ in flat]
            log(f"{self.b.id} NOISE {len(flat)} signal(s) {fmt(min(ks))}–{fmt(max(ks))} MHz up to "
                f"+{max(sg['ex'] for _, sg in flat):.1f} dB but not above their neighbours "
                f"(best {max(sg['loc'] for _, sg in flat):+.1f} dB < {c['local_db']:.0f}): wideband noise, ignored")
        return out

    def sticky(self, sigs):
        """Window bands key a signal by a fixed group_hz grid (key_of), so one
        that sits near a grid edge flips between two keys from row to row and
        looked like a second signal: duplicate candidates, a second recording of
        the same over (raspi84 2026-11-18, walkie at 49.9438 = 40 Hz from the
        49.94375 edge). A signal within group_hz/2 of a tracked one IS that one:
        it keeps the track's key. Channel bands are untouched (fixed centres)."""
        if len(self.b.channels) or not self.tracks:
            return sigs
        half = self.b.c["group_hz"] / 2
        out = {}
        for key, sg in sigs.items():
            if key not in self.tracks:
                near = [(abs(t.tune - sg["f"]), k) for k, t in self.tracks.items()
                        if abs(t.tune - sg["f"]) <= half]
                if near:
                    key = min(near)[1]
            if key not in out or sg["ex"] > out[key]["ex"]:
                out[key] = sg
        return out

    def update(self, sigs, ts):
        b, c = self.b, self.b.c
        sigs = self.sticky(sigs)
        sigs = self.neighbours(sigs, ts)
        sigs = self.storm(sigs, ts)
        if self.sessions:
            self.close_sessions(ts)
        for key, sg in sigs.items():
            t = self.tracks.get(key)
            if t is None:
                t = self.tracks[key] = Track(key, sg, ts, self.g, c["fm_check_hz"])
                t.rec = b.free_recorder()
                if t.rec is not None:
                    t.rec.start(t.tune, ts)
            t.seen(sg, ts)
        for key, t in list(self.tracks.items()):
            if key in sigs:
                t.label = self.classify(t)
                if t.confirmed:
                    t.votes[t.label] += 1
            else:
                t.run = 0
                if not t.confirmed:
                    # first sign of a signal did not last: throw the audio away
                    if t.rec is not None:
                        log(f"{b.id}   candidate {fmt(t.tune)} MHz did not last, recording discarded")
                        t.rec.discard()
                    del self.tracks[key]
                    continue
            if not t.confirmed and t.run >= c["min_secs"]:
                t.confirmed = True
                t.votes[t.label] += 1
                self.on_start(t)
            elif t.confirmed and not t.mailed_on and t.label == "fm":
                self.mail_start(t)
            if t.confirmed:
                ended = ts - t.last > c["gap_secs"]
                if ended or ts - t.first >= c["max_event_secs"]:
                    del self.tracks[key]
                    self.finish(t, ended)

    def on_start(self, t):
        b = self.b
        rec = f"recording {fmt(t.tune)}" if t.rec else "NOT recorded, both recorders busy"
        log(f"{b.id} START {fmt(t.tune)} MHz +{t.ex:.1f} dB, looks {t.label} ({rec})")
        if b.c["fm_check"] != "enforce" or t.label == "fm":
            self.mail_start(t)
        else:
            log(f"{b.id}   waiting for FM modulation before mailing")

    def mail_start(self, t):
        b = self.b
        t.mailed_on = True
        if b.c["session_secs"]:
            ss = self.sessions.get(t.key)
            if ss is not None:
                ss["active"] = True
                return              # same conversation: no mail, the over goes into the summary
            self.sessions[t.key] = dict(f=t.tune, first=t.first, last=t.last, overs=[], active=True)
        b.mail(
            f"{b.host} {b.short}: ON AIR {fmt(t.tune)} MHz +{t.ex:.0f} dB",
            f"Transmission started on {b.vm} ({b.owrx}), {b.title}.\n\n"
            f"Frequency      : {fmt(t.tune)} MHz (strongest bin {fmt(t.f)})\n"
            f"Level          : +{t.ex:.1f} dB above noise floor ({t.lvl:.1f} dB)\n"
            f"Started        : {time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(t.first))}\n"
            f"Recording      : {'in progress at ' + fmt(t.tune) + ' MHz' if t.rec else 'not possible (no free recorder)'}\n\n"
            + (f"Further overs on this channel are collected: one summary mail with the recordings follows "
               f"after {b.c['session_secs'] // 60:.0f} min of quiet.\n" if b.c["session_secs"] else
               f"A second mail with the MP3 follows when the transmission ends.\n") +
            f"Listen live: {b.owrx}   All recordings: {b.web_url}/\n")

    def add_over(self, t, ended, dur, fname):
        ss = self.sessions.get(t.key)
        if ss is None:              # session closed meanwhile (cannot normally happen): start a new one
            ss = self.sessions[t.key] = dict(f=t.tune, first=t.first, last=t.last, overs=[], active=True)
        ss["overs"].append(dict(first=t.first, dur=dur, ex=t.ex, fname=fname, ended=ended,
                                label=t.votes.most_common(1)[0][0] if t.votes else "?"))
        ss["last"] = max(ss["last"], t.last)
        ss["active"] = False

    def close_sessions(self, ts):
        """Send the summary of every session that has been quiet for session_secs."""
        b, c = self.b, self.b.c
        for key, ss in list(self.sessions.items()):
            if key in self.tracks:
                ss["last"] = max(ss["last"], self.tracks[key].last)
                continue
            if ts - ss["last"] <= c["session_secs"]:
                continue
            del self.sessions[key]
            overs = ss["overs"]
            if not overs:
                log(f"{b.id}   session {fmt(ss['f'])} MHz closed with no overs kept (storm), no summary")
                continue
            total = sum(o["dur"] for o in overs)
            span = ss["last"] - ss["first"] + 1
            hm = lambda x: time.strftime("%H:%M:%S", time.localtime(x))
            with_rec = [o for o in overs if o["fname"]]
            best = max(with_rec, key=lambda o: o["dur"]) if with_rec else None
            lines = [f"  {hm(o['first'])} {time.strftime('%Z', time.localtime(o['first']))}  {o['dur']:4.0f} s  +{o['ex']:4.1f} dB  "
                     + (f"{b.web_url}/rec/{o['fname']}" if o["fname"] else "(not recorded)")
                     for o in overs]
            log(f"{b.id} SESSION {fmt(ss['f'])} MHz ended: {len(overs)} over(s), {total:.0f} s on air in {span:.0f} s")
            b.mail(
                f"{b.host} {b.short}: ended {fmt(ss['f'])} MHz, {len(overs)} over{'s' if len(overs) > 1 else ''}, "
                f"{total:.0f} s, {hm(ss['first'])[:5]}-{hm(ss['last'])[:5]} {time.strftime('%Z', time.localtime(ss['last']))}",
                f"Activity ended on {b.vm} ({b.owrx}), {b.title}.\n\n"
                f"Frequency      : {fmt(ss['f'])} MHz\n"
                f"Session        : {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ss['first']))} - {hm(ss['last'])} {time.strftime('%Z', time.localtime(ss['last']))} "
                f"({span / 60:.1f} min, quiet for {c['session_secs'] // 60:.0f} min since)\n"
                f"Overs          : {len(overs)}, {total:.0f} s on air in total, peak "
                f"+{max(o['ex'] for o in overs):.1f} dB above noise floor\n"
                + (f"Attached       : the longest over, {best['fname']}\n" if best else "Recording      : none\n")
                + "\nEach over (start, length, level, recording):\n" + "\n".join(lines) + "\n"
                f"\nWatching {b.watch_text()}\n"
                f"All recordings: {b.web_url}/\n",
                f"rec/{best['fname']}" if best else None)

    def finish(self, t, ended):
        b, c = self.b, self.b.c
        dur = t.last - t.first + 1
        votes = ", ".join(f"{k} {v} s" for k, v in t.votes.most_common())
        log(f"{b.id} {'END' if ended else 'LONG'} {fmt(t.tune)} MHz peak +{t.ex:.1f} dB, {dur:.0f} s ({votes})")
        # row t.last covers [last, last+1); keep TAIL_SECS of audio after it
        pcm = t.rec.stop(t.last + 1 + TAIL_SECS) if t.rec else None

        if c["fm_check"] == "enforce" and not t.votes["fm"]:
            b.rejected += 1
            log(f"{b.id}   REJECTED: never looked like FM ({votes}), no recording, no mail")
            return

        nq = quiet_figures(pcm) if c["noise_check"] != "off" and pcm is not None else None
        if nq:
            log(f"{b.id}   noise check: quiet {nq['quiet']:+.1f} dBFS, spread {nq['spread']:.1f} dB")
            if c["noise_check"] == "enforce" and nq["quiet"] > c["noise_quiet_db"]:
                b.noise += 1
                log(f"{b.id}   NOISE ONLY: quiet {nq['quiet']:+.1f} > {c['noise_quiet_db']:+.1f} dBFS, "
                    "no recording, no mail")
                return

        fname = None
        if pcm is not None and len(pcm) > AUDIO_RATE // 4:
            stamp = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(t.first))
            fname = f"{b.id}/{stamp}_{fmt(t.tune)}MHz.mp3"
            try:
                save_mp3(pcm, f"{RECDIR}/{fname}", f"{b.short} {fmt(t.tune)} MHz {stamp}", b.mp3_artist)
                row = dict(file=fname, band=b.id, start=t.first, f=t.tune,
                           peak_f=t.f, peak_db=round(t.ex, 1), dur=dur,
                           label=t.votes.most_common(1)[0][0] if t.votes else "?",
                           audio_s=round(len(pcm) / AUDIO_RATE, 1))
                if nq:
                    row["nsq"] = nq
                ef = env_figures(t)
                if ef:
                    row["env"] = ef
                    log(f"{b.id}   SSB/FM figures: {env_text(ef)} (snr {ef['snr']:+.1f} dB, {ef['n']} frames)")
                with open(RECIDX, "a") as fh:
                    fh.write(json.dumps(row) + "\n")
                log(f"{b.id}   saved rec/{fname} ({len(pcm)/AUDIO_RATE:.1f} s audio)")
                if c["daily_mix"]:
                    try:
                        archive_over(b.id, row)
                    except Exception as ex:
                        log(f"{b.id}   daily archive FAILED: {type(ex).__name__}: {ex}"[:200])
                render_page(BANDS)
            except Exception as ex:
                log(f"{b.id}   MP3 save FAILED: {type(ex).__name__}: {ex}"[:200])
                fname = None
        else:
            log(f"{b.id}   no audio captured ({'recorder lost' if t.rec else 'no free recorder'})")

        if not t.mailed_on:
            return      # never announced (cannot happen once FM was seen), so no "ended" either
        if c["session_secs"]:
            self.add_over(t, ended, dur, fname)
            return
        b.mail(
            f"{b.host} {b.short}: ended {fmt(t.tune)} MHz, {dur:.0f} s, +{t.ex:.0f} dB",
            f"Transmission {'ended' if ended else 'still on air after ' + str(c['max_event_secs']) + ' s (recording split)'} "
            f"on {b.vm} ({b.owrx}), {b.title}.\n\n"
            f"Frequency      : {fmt(t.tune)} MHz (strongest bin {fmt(t.f)})\n"
            f"Peak level     : +{t.ex:.1f} dB above noise floor ({t.lvl:.1f} dB)\n"
            f"Started        : {time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(t.first))}\n"
            f"Duration       : {dur:.0f} s{'' if ended else ' (still on air when this was written)'}\n"
            + (f"Recording      : {fname} (attached)\n"
               f"                 {b.web_url}/rec/{fname}\n" if fname else
               "Recording      : none\n")
            + f"\nWatching {b.watch_text()}\n"
            f"Threshold {c['thresh_db']:.0f} dB for {c['min_secs']} s.\n"
            f"All recordings: {b.web_url}/\n",
            f"rec/{fname}" if fname else None)


class Tap:
    """The read-only waterfall connection of one band."""
    def __init__(self, band):
        self.b = band
        self.acc = None
        self.nacc = 0
        self.row_end = None
        self.rows = None            # --probe collects rows here instead of detecting

    def on_config(self, value):
        b = self.b
        b.cfg.update({k: v for k, v in value.items() if v is not None})
        cf, sr, n = b.cfg.get("center_freq"), b.cfg.get("samp_rate"), b.cfg.get("fft_size")
        if not (cf and sr and n) or (b.geo is not None and b.geo.key == (cf, sr, n)):
            return
        if b.det is not None:
            for t in b.det.tracks.values():
                if t.rec is not None:
                    t.rec.discard()
            b.det.tracks.clear()
            b.det.close_sessions(float("inf"))      # open sessions: send their summaries now
        b.geo = Geometry(b, cf, sr, n)
        b.det = Detector(b, b.geo) if b.geo.covered else None
        b.st.update(watching=b.det is not None, center_freq=cf, samp_rate=sr, fft_size=n)
        self.acc = None; self.row_end = None
        log(f"{b.id} geometry cf={fmt(cf)} sr={sr} fft={n} bin={b.geo.bin_hz:.0f} Hz "
            f"profile={b.cfg.get('profile_id')} -> {'WATCHING' if b.geo.covered else 'band not covered, idle'}")

    def process_frame(self, fft, now):
        b = self.b
        if b.geo is None or len(fft) != b.geo.key[2]:
            return
        b.st["last_frame"] = now
        if b.det is not None:
            b.det.frame(fft, now)
        if self.row_end is None:
            self.row_end = (now // 1) + 1
            self.acc = fft.astype(np.float64); self.nacc = 1
        elif now >= self.row_end:
            row = (self.acc / self.nacc).astype(np.float32)
            if self.rows is not None:
                self.rows.append(row)
            elif b.det is not None:
                b.det.feed(row, self.row_end - 1)
            self.row_end = (now // 1) + 1
            self.acc = fft.astype(np.float64); self.nacc = 1
        else:
            self.acc += fft; self.nacc += 1

    async def run(self):
        import websockets
        b = self.b
        backoff = 2.0
        while True:
            try:
                # ping_interval=None: OpenWebRX stalls its websocket thread when
                # its SDR source fails; wait_for(recv) gives data-based liveness.
                async with websockets.connect(b.uri, max_size=None,
                                              open_timeout=15, close_timeout=5,
                                              ping_interval=None) as ws:
                    # The one and only message the waterfall tap ever sends.
                    await ws.send(f"SERVER DE CLIENT client={b.host}-{b.id}-tap type=receiver")
                    b.st.update(connected=True, note="ok")
                    # Start from a fresh noise floor on every (re)connect: a gain
                    # change restarts OpenWebRX, and the old floor would make the
                    # whole band look "on" (2026-11-03 vm133 sweep). The config
                    # that follows rebuilds the geometry and the detector.
                    b.geo = None
                    self.acc = None; self.row_end = None
                    while True:
                        msg = await asyncio.wait_for(ws.recv(), timeout=30)
                        if isinstance(msg, str):
                            try:
                                j = json.loads(msg)
                            except ValueError:
                                continue
                            # config arrives across several progressive messages
                            if j.get("type") == "config":
                                self.on_config(j.get("value", {}))
                            continue
                        if msg[0] == 1:
                            backoff = 2.0
                            self.process_frame(decode_fft(msg[1:]), time.time())
            except Exception as e:
                b.st.update(connected=False, note=f"{type(e).__name__}: {e}"[:160]
                            if not isinstance(e, asyncio.TimeoutError) else "no data from the receiver")
                if backoff < 60:
                    print(f"{b.id} disconnected: {b.st['note']}", flush=True)
                # Back off politely; OpenWebRX bans clients that hammer it.
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)


PAGE_CSS = """
:root { color-scheme: dark; --bg:#0b0c0d; --card:#15171a; --border:#2a2d31;
        --t1:#f0efec; --t2:#c3c2b7; --t3:#8d8c85; --ok:#3dff6e; --bad:#ff5d5d; --link:#00ff00; }
@media (prefers-color-scheme: light) { :root:not([data-theme="dark"]) {
        color-scheme: light; --bg:#f3f3f1; --card:#fcfcfb; --border:#dddcd7;
        --t1:#0b0b0b; --t2:#52514e; --t3:#7a7974; --ok:#10b33f; --bad:#c62828; --link:#0a7d0a; } }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--t1);
       font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }
main { max-width:1200px; margin:0 auto; padding:16px; }
.host { font-size:22px; font-weight:bold; color:#66dd66; }
h1 { font-size:22px; margin:4px 0 2px; font-weight:650; }
h2 { font-size:17px; margin:0 0 4px; }
.sub { color:var(--t2); margin:0 0 12px; }
.muted { color:var(--t3); font-size:12.5px; }
a { color:var(--link); }
.card { background:var(--card); border:1px solid var(--border); border-radius:10px;
        padding:14px 16px; margin-bottom:14px; overflow-x:auto; }
.st { margin:6px 0 10px; }
table { border-collapse:collapse; width:100%; }
th, td { text-align:left; padding:6px 8px; border-bottom:1px solid var(--border); white-space:nowrap; }
th { color:var(--t2); font-weight:600; font-size:13px; }
td.num { font-variant-numeric:tabular-nums; }
audio { height:32px; width:240px; vertical-align:middle; }
td.au { width:100%; } td.au audio { width:100%; min-width:360px; }
.ok { color:var(--ok); } .bad { color:var(--bad); }
button.del { background:none; border:1px solid var(--border); border-radius:6px;
             color:var(--bad); font:inherit; font-size:12.5px; padding:2px 8px; cursor:pointer; }
button.del:hover, button.delsel:hover:enabled { border-color:var(--bad); }
button.delsel { background:none; border:1px solid var(--border); border-radius:6px; color:var(--bad);
                font:inherit; font-size:13px; padding:3px 10px; cursor:pointer; }
button.delsel:disabled { color:var(--t3); cursor:default; }
p.ctl { margin:0 0 6px; }
p.mailctl { margin:2px 0 10px; }
.offband { background:#3a0d0d; border:2px solid #ff3030; color:#ff5050; border-radius:8px;
           padding:10px 14px; margin:6px 0 10px; font-size:16px; font-weight:700; }
@media (prefers-color-scheme: light) { :root:not([data-theme="dark"]) .offband {
           background:#fde8e8; border-color:#c62828; color:#c62828; } }
button.mailsw { background:none; border:1px solid var(--border); border-radius:6px; color:inherit;
  padding:3px 10px; font-weight:600; cursor:pointer; margin-left:4px; }
button.mailsw:disabled { color:var(--t3); cursor:default; }
.mailst.on { color:var(--ok); font-weight:700; } .mailst.off { color:var(--bad); font-weight:700; }
input.sel, input.selall { width:16px; height:16px; cursor:pointer; vertical-align:middle; }
table.recs tr:has(input.sel) td { cursor:pointer; }
.daily { margin:0 0 14px; }
.daily audio { width:100%; max-width:560px; }
.daily select { font:inherit; background:var(--card); color:var(--t1); border:1px solid var(--border);
                border-radius:6px; padding:3px 6px; }
.daily .ctl { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin:4px 0 6px; }
.daily .list { max-height:260px; overflow-y:auto; }
.daily tr.jump { cursor:pointer; } .daily tr.jump:hover td { color:var(--link); }
.daily tr.now td { color:var(--ok); font-weight:600; }
"""

PAGE_JS = """
// Recording players load their file only near the screen and let go of it far away (2026-11-14):
// browsers stop creating audio players after ~1000 on one page (Chromium), so on the long
// <band>.html list every row past the 1000th showed 0:00 with a greyed-out play button.
(function(){
 const aus=[...document.querySelectorAll('audio[data-src]')];
 const on=a=>{if(!a.getAttribute('src')){a.preload='metadata';a.src=a.dataset.src;}};
 const off=a=>{if(a.getAttribute('src')&&a.paused){a.removeAttribute('src');a.preload='none';a.load();}};
 if(!('IntersectionObserver' in window)){aus.slice(0,900).forEach(on);return;}
 const io=new IntersectionObserver(es=>es.forEach(e=>e.isIntersecting?on(e.target):off(e.target)),
                                   {rootMargin:'1500px 0px'});
 aus.forEach(a=>io.observe(a));
})();
function fm(f){let s=(f/1e6).toFixed(5).replace(/0+$/,'');return s.endsWith('.')?s+'0':s;}
function st(){fetch('status.json',{cache:'no-store'}).then(r=>r.json()).then(all=>{
 const now=Date.now()/1000;
 // new or deleted recording: reload, but never while something is playing
 if(all.page&&all.page>PAGE_TS&&![...document.querySelectorAll('audio')].some(a=>!a.paused)&&!document.querySelector('input.sel:checked,input.dsel:checked'))location.reload();
 document.querySelectorAll('.offband').forEach(el=>{const s=all.bands[el.dataset.band];
  const off=!!(s&&now-all.updated<60&&s.connected&&!s.watching&&s.center_freq);
  el.hidden=!off; if(off)el.querySelector('.obf').textContent='(receiver now tuned to '+fm(s.center_freq)+' MHz)';});
 document.querySelectorAll('.st').forEach(el=>{
  const s=all.bands[el.dataset.band]; if(!s){el.innerHTML='<b class="bad">no status</b>';return;}
  const age=now-all.updated, fresh=age<60, fage=now-(s.last_frame||0);
  const w=fresh&&s.connected&&s.watching&&fage<"""+str(STALE_SECS)+""";
  const tap=w?'watching '+fm(s.center_freq)+' MHz':(!fresh?'monitor not running':
    (!s.connected?'not connected':(!s.watching?(s.center_freq?'connected, receiver NOT on this band':'connected, no waterfall from the receiver (dongle missing?)'):'no data for '+Math.round(fage)+' s')));
  const ready=s.recorders.filter(r=>r.ready).length, busy=s.recorders.filter(r=>r.busy).length;
  const on=s.active.filter(a=>a.confirmed);
  el.innerHTML='Waterfall tap: <b class="'+(w?'ok':'bad')+'">'+tap+'</b>'+
   ' &nbsp;·&nbsp; Recorders: <b class="'+(ready==s.recorders.length?'ok':'bad')+'">'+ready+'/'+s.recorders.length+' ready</b>'+
   (busy?' ('+busy+' busy)':'')+
   (on.length?' &nbsp;·&nbsp; <b class="ok">on air: '+on.map(a=>fm(a.f)+' +'+Math.round(a.ex)+' dB').join(', ')+'</b>':'')+
   (s.rejected?' &nbsp;·&nbsp; <span class="muted">'+s.rejected+' AM/SSB/carrier rejected since start</span>':'')+
   (s.noise?' &nbsp;·&nbsp; <span class="muted">'+s.noise+' noise-only bursts not recorded since start</span>':'')+
   ' <span class="muted">('+Math.round(age)+' s ago)</span>';
 });
}).catch(()=>{document.querySelectorAll('.st').forEach(el=>el.innerHTML='<b class="bad">status unavailable</b>');});}
st(); setInterval(st,10000);
function hms(s){s=Math.round(s);const h=Math.floor(s/3600),m=Math.floor(s/60)%60,x=String(s%60).padStart(2,'0');
 return h?h+':'+String(m).padStart(2,'0')+':'+x:m+':'+x;}
document.querySelectorAll('.daily[data-band]').forEach(el=>{
 const band=el.dataset.band, sel=el.querySelector('select'), au=el.querySelector('audio'),
       dl=el.querySelector('a.dl'), list=el.querySelector('.list'); let overs=[], key='daily-'+band;
 function load(keep){
  const o=sel.selectedOptions[0], base='daily/'+band+'/'+o.value;
  try{sessionStorage.setItem(key,o.value);}catch(e){}
  au.src=base+'.mp3?v='+o.dataset.v; dl.href=au.src; dl.download=band+'-'+o.value+'.mp3';
  fetch(base+'.json?v='+o.dataset.v).then(r=>r.json()).then(j=>{
   overs=j.overs;
   list.innerHTML='<table><tr><th><input type=checkbox class=dselall title="select all"></th><th>Start</th><th>MHz</th><th>Length</th><th>dB over floor</th><th>At</th></tr>'+
    overs.map((v,i)=>'<tr class="jump" data-i="'+i+'"><td><input type=checkbox class=dsel value="'+band+'/'+v.file+'"></td><td class=num>'+new Date(v.start*1000).toLocaleTimeString('en-GB')+
     '</td><td class=num>'+fm(v.f)+'</td><td class=num>'+Math.round(v.dur)+' s</td><td class=num>+'+v.peak_db.toFixed(1)+
     '</td><td class=num>'+hms(v.at)+'</td></tr>').join('')+'</table>';
   list.querySelectorAll('tr.jump').forEach(tr=>tr.onclick=e=>{if(e.target.closest('input'))return;
    au.currentTime=overs[+tr.dataset.i].at;au.play();});
   anchor=null; upd();
  }).catch(()=>{list.innerHTML='<p class="bad">day list unavailable</p>';});
 }
 au.ontimeupdate=()=>{let k=-1;overs.forEach((v,i)=>{if(au.currentTime>=v.at)k=i;});
  list.querySelectorAll('tr.jump').forEach(tr=>tr.classList.toggle('now',+tr.dataset.i===k));};
 // 'Remove from daily' (2026-11-09, user): tick overs (shift+click = range), cut them out of the day for good
 const btn=el.querySelector('button.dailydel'); let anchor=null;
 const boxes=()=>[...list.querySelectorAll('input.dsel')], ticked=()=>boxes().filter(x=>x.checked);
 function upd(){const n=ticked().length, a=list.querySelector('input.dselall');
  btn.textContent='Remove from daily ('+n+')'; btn.disabled=!n; if(a)a.checked=n>0&&n===boxes().length;}
 list.addEventListener('mousedown',e=>{if(e.shiftKey&&e.target.closest('input.dsel'))e.preventDefault();});
 list.addEventListener('click',e=>{const x=e.target.closest('input.dsel,input.dselall'); if(!x)return;
  if(x.classList.contains('dselall')){boxes().forEach(y=>y.checked=x.checked);}
  else if(e.shiftKey&&anchor&&anchor.isConnected){const b=boxes(),i=b.indexOf(anchor),j=b.indexOf(x);
   b.slice(Math.min(i,j),Math.max(i,j)+1).forEach(y=>y.checked=true);}
  else anchor=x;
  upd();});
 btn.onclick=()=>{const t=ticked(), n=t.length; if(!n)return;
  if(!confirm('Remove '+n+' over'+(n>1?'s':'')+' from the daily recording of '+sel.value+' for good?'+NL+'(This cannot be undone. The recordings list below is not changed.)'))return;
  btn.disabled=true;
  fetch('delete',{method:'POST',headers:{'X-Delete':'daily'},body:t.map(x=>x.value).join(NL)}).then(r=>r.text().then(m=>{
   if(r.ok)location.reload(); else{alert('Remove failed: '+m);upd();}})).catch(()=>{alert('Remove failed');upd();});};
 try{const d=sessionStorage.getItem(key);if(d&&[...sel.options].some(o=>o.value===d))sel.value=d;}catch(e){}
 sel.onchange=()=>load(); load();
});
const NL=String.fromCharCode(10);
// Email alerts switch under the heading (2026-11-06, user): state in mail.json, POST /mail on|off
(()=>{const b=document.querySelector('button.mailsw'), s=document.querySelector('.mailst'); if(!b)return;
 const show=on=>{s.textContent=on?'ON':'OFF'; s.className='mailst '+(on?'on':'off');
  b.textContent=on?'Turn off':'Turn on'; b.dataset.on=on?'1':''; b.disabled=false;};
 const get=()=>fetch('mail.json',{cache:'no-store'}).then(r=>r.json()).then(j=>show(j.on))
  .catch(()=>{s.textContent='unknown'; s.className='mailst';});
 b.onclick=()=>{b.disabled=true;
  fetch('mail',{method:'POST',headers:{'X-Mail':'1'},body:b.dataset.on?'off':'on'}).then(r=>r.text().then(t=>{
   if(!r.ok)alert('Switch failed: '+t); get();})).catch(()=>{alert('Switch failed'); get();});};
 get(); setInterval(get,10000);})();
function lt(t){return new Date(t*1000).toLocaleString('sv-SE');}
document.querySelectorAll('[data-t]').forEach(el=>el.textContent=lt(+el.dataset.t));
try{const z=new Intl.DateTimeFormat('en-GB',{timeZoneName:'short'}).formatToParts(new Date()).find(p=>p.type==='timeZoneName');
 document.querySelectorAll('.tz').forEach(el=>el.textContent='('+z.value+')');}catch(e){}
document.querySelectorAll('table.recs').forEach(tb=>{
 const all=tb.querySelector('input.selall'), btn=tb.previousElementSibling.querySelector('button.delsel');
 const boxes=()=>[...tb.querySelectorAll('input.sel')], ticked=()=>boxes().filter(x=>x.checked);
 const upd=()=>{const n=ticked().length;btn.textContent='Delete selected ('+n+')';btn.disabled=!n;
  all.checked=n>0&&n===boxes().length;};
 all.onchange=()=>{boxes().forEach(x=>x.checked=all.checked);upd();};
 tb.addEventListener('change',e=>{if(e.target.classList.contains('sel'))upd();});
 // click a row (or its box) = toggle it; shift+click = tick every row from the last clicked one
 // to this one; ctrl/cmd+click = toggle just that row (2026-11-04, user)
 let anchor=null;
 tb.addEventListener('mousedown',e=>{if(e.shiftKey&&!e.target.closest('audio'))e.preventDefault();});
 tb.addEventListener('click',e=>{
  if(e.target.closest('audio,a,button,input.selall'))return;
  const tr=e.target.closest('tr'), x=tr&&tr.querySelector('input.sel'); if(!x)return;
  if(e.shiftKey&&anchor&&anchor.isConnected){const b=boxes(),i=b.indexOf(anchor),j=b.indexOf(x);
   b.slice(Math.min(i,j),Math.max(i,j)+1).forEach(y=>y.checked=true);}
  else{if(e.target!==x)x.checked=!x.checked; anchor=x;}
  upd();});
 btn.onclick=()=>{const t=ticked(), n=t.length; if(!n)return;
  if(!confirm('Delete '+n+' recording'+(n>1?'s':'')+(btn.dataset.keep?' from this list?'+NL+'(They stay in the daily recording.)':' for good?')))return;
  btn.disabled=true;
  fetch('delete',{method:'POST',headers:{'X-Delete':'1'},body:t.map(x=>x.value).join(NL)}).then(r=>r.text().then(m=>{
   if(r.ok)t.forEach(x=>x.closest('tr').remove()); else alert('Delete failed: '+m);
   upd();})).catch(()=>{alert('Delete failed');upd();});};
 upd();
});
// DEL key = press 'Delete selected' (same confirm); ignored while typing in a field (2026-11-06, user)
document.addEventListener('keydown',e=>{
 if(e.key!=='Delete'||e.repeat||e.ctrlKey||e.altKey||e.metaKey)return;
 if(e.target.closest&&e.target.closest('input:not([type=checkbox]),textarea,select,[contenteditable]'))return;
 const b=[...document.querySelectorAll('button.delsel')].filter(x=>!x.disabled); if(!b.length)return;
 e.preventDefault(); b.forEach(x=>x.click());});
document.querySelectorAll('button.del').forEach(b=>b.onclick=()=>{
 const f=b.dataset.f;
 if(!confirm(b.dataset.keep?'Delete '+f+' from this list?\\n(It stays in the daily recording.)':'Delete '+f+' for good?'))return;
 b.disabled=true;
 fetch('delete',{method:'POST',headers:{'X-Delete':'1'},body:f}).then(r=>r.text().then(t=>{
  if(r.ok){const tr=b.closest('tr');tr.parentNode.removeChild(tr);}
  else{alert('Delete failed: '+t);b.disabled=false;}
 })).catch(()=>{alert('Delete failed');b.disabled=false;});
});
"""

FAVICON = ("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E"
           "%3Crect width='16' height='16' rx='3' fill='%23199e70'/%3E%3Cpath d='M2 11h2l2-6 2 8 2-5 1 3h3' "
           "stroke='white' stroke-width='1.6' fill='none'/%3E%3C/svg%3E")


def read_index():
    rows = []
    try:
        with open(RECIDX) as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    except FileNotFoundError:
        pass
    return rows


def recname_ok(name, bands):
    ids = "|".join(re.escape(b.id) for b in bands)
    return re.fullmatch(rf"(?:{ids})/\d{{4}}-\d\d-\d\d_\d\d-\d\d-\d\d_\d+\.\d+MHz\.mp3", name) is not None


def delete_recording(name):
    return delete_recordings([name])


def delete_recordings(names):
    """Remove one MP3 and its index line, then rebuild the pages. Runs in the
    monitor's own event loop, so it never races finish() writing the index."""
    names = [n for n in dict.fromkeys(names) if n]
    if not names or len(names) > 2000 or not all(recname_ok(n, BANDS) for n in names):
        return 400, "bad name"
    gone = set(names)
    rows = read_index()
    keep = [r for r in rows if r["file"] not in gone]
    if len(keep) == len(rows):
        return 404, "not found"
    tmp = RECIDX + ".tmp"
    with open(tmp, "w") as fh:
        fh.writelines(json.dumps(r) + "\n" for r in keep)
    os.replace(tmp, RECIDX)
    hit = [r["file"] for r in rows if r["file"] in gone]
    for name in hit:
        try:
            os.remove(f"{RECDIR}/{name}")
        except FileNotFoundError:
            pass
        log(f"{name.split('/')[0]}   deleted rec/{name} (from the web page)")
    render_page(BANDS)
    return 200, f"deleted {len(hit)}"


async def serve_delete(reader, writer):
    """Tiny HTTP endpoint behind nginx: POST /delete, body = band/file name.
    The X-Delete header makes a plain cross-site form post impossible."""
    code, text = 400, "bad request"
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        lines = head.decode("latin-1").split("\r\n")
        hdr = {k.strip().lower(): v.strip() for k, _, v in (l.partition(":") for l in lines[1:] if l)}
        n = int(hdr.get("content-length", "0"))
        body = (await asyncio.wait_for(reader.readexactly(n), 10)).decode() if 0 < n < 200000 else ""
        if lines[0].split(" ")[:2] == ["POST", "/delete"] and hdr.get("x-delete") == "1":
            code, text = delete_recordings(body.split())
        elif lines[0].split(" ")[:2] == ["POST", "/delete"] and hdr.get("x-delete") == "daily":
            code, text = delete_daily(body.split())
        elif lines[0].split(" ")[:2] == ["POST", "/mail"] and hdr.get("x-mail") == "1" and body in ("on", "off"):
            code, text = set_mail(body == "on")
    except Exception as e:
        code, text = 500, f"{type(e).__name__}"
    writer.write(f"HTTP/1.0 {code} X\r\nContent-Type: text/plain\r\n"
                 f"Content-Length: {len(text)}\r\n\r\n{text}".encode())
    try:
        await writer.drain()
        writer.close()
    except Exception:
        pass


def daily_card(b):
    days = daily_days(b.id)
    if not days:
        return ('<div class="daily"><h3 style="font-size:14px;margin:0 0 6px">Daily recording</h3>'
                '<p class="muted">Starts with the next recorded over.</p></div>')
    opts = "".join(
        f'<option value="{d}" data-v="{int(j.get("built", 0))}">{d} · {len(j["overs"])} '
        f'over{"" if len(j["overs"]) == 1 else "s"} · {hms(j["length"])}</option>' for d, j in days)
    return (f'<div class="daily" data-band="{b.id}"><h3 style="font-size:14px;margin:0 0 2px">Daily recording</h3>'
            f'<p class="muted">Every over of the day back to back, a beep before each. Kept for good: deleting '
            f'an over below does not remove it here. Click a row to jump to it; tick boxes (shift+click = range) '
            f'and <i>Remove from daily</i> cuts overs out of the day for good.</p>'
            f'<div class="ctl"><select>{opts}</select><a class="dl" href="#">mp3</a>'
            f'<button class="delsel dailydel" disabled>Remove from daily (0)</button></div>'
            f'<audio controls preload=metadata></audio><div class="list"></div></div>')


def hms(s):
    s = int(round(s))
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def rec_table(rows, keep=False, env=True):
    if not rows:
        return '<p class="muted">No recordings yet.</p>'
    tr = []
    for r in rows:
        f = html.escape(r["file"])
        tr.append(
            f"<tr><td><input type=checkbox class=sel value=\"{f}\"></td>"
            f"<td class=num data-t=\"{r['start']}\">{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(r['start']))}</td>"
            f"<td class=num>{fmt(r['f'])}</td><td class=num>{r['dur']:.0f} s</td>"
            f"<td class=num>+{r['peak_db']:.1f}</td>"
            + (f"<td class=num title=\"snr {r.get('env', {}).get('snr', '–')} dB, {r.get('env', {}).get('n', 0)} frames\">{env_text(r.get('env'))}</td>" if env else "") +
            f"<td class=au><audio controls preload=none data-src=\"rec/{f}\"></audio></td>"
            f"<td><a href=\"rec/{f}\" download>mp3</a></td>"
            f"<td><button class=del data-f=\"{f}\"{' data-keep=1' if keep else ''}>delete</button></td></tr>")
    return (f'<p class="ctl"><button class="delsel"{" data-keep=1" if keep else ""} disabled>Delete selected (0)</button></p>'
            "<table class=recs><tr><th><input type=checkbox class=selall title=\"select all shown\"></th>"
            "<th>Start <span class=tz></span></th><th>MHz</th><th>Length</th><th>dB over floor</th>"
            + ("<th title=\"measuring only, nothing is filtered\">SSB/FM test</th>" if env else "") + "<th>Play</th><th></th><th></th></tr>" + "".join(tr) + "</table>")


def band_card(b, rows, limit):
    shown = rows[:limit] if limit else rows
    more = (f' · <a href="{b.id}.html">all {len(rows)}</a>' if limit and len(rows) > limit else "")
    return (f'<div class="card" id="{b.id}"><h2>{html.escape(b.title)}</h2>'
            f'<p class="muted">{html.escape(b.watch_text())} Source: {b.vm} '
            f'<a href="{b.owrx}" target="_blank">OpenWebRX+</a>. Trigger: '
            f'{b.c["thresh_db"]:.0f} dB over the noise floor for {b.c["min_secs"]} s'
            f'{", FM only (AM/SSB/carriers dropped)" if b.c["fm_check"] == "enforce" else ""}'
            f'{", noise-only bursts not recorded" if b.c["noise_check"] == "enforce" else ""}.</p>'
            f'<div class="st" data-band="{b.id}">status…</div>'
            + (daily_card(b) if b.c["daily_mix"] else "") +
            ('<p class="muted envnote">SSB/FM test (measuring only, nothing is filtered): <b>dips</b> = share of the '
            f'over\'s waterfall frames more than {ENV_DIP_DB} dB below its strong level (FM keeps steady power, about 0%; '
            'SSB drops between words); then the strong-to-weak spread in dB; then where the power sits against the '
            'channel centre (upper-sideband speech is above 0 Hz, FM near 0).</p>' if b.c["env_column"] else "") +
            f'<h3 style="font-size:14px;margin:0 0 6px">Recordings ({len(rows)}, newest first){more}</h3>'
            f'{rec_table(shown, b.c["daily_mix"], b.c["env_column"])}</div>')


PAGE_TS = [0.0]     # when the pages were last rebuilt; the browser reloads when status.json says newer


def mail_note(bands):
    """Which bands the switch covers (bands.json "mail" per band)."""
    if len(bands) < 2:
        return "" if bands[0].c["mail"] else ' <span class="muted">(mail is off in bands.json)</span>'
    on = [html.escape(b.short) for b in bands if b.c["mail"]]
    return ' <span class="muted">(when ON: ' + (", ".join(on) if on else "no band has mail set in bands.json") + ")</span>"


def offband_html(bands):
    """Red banner per band with bands.json "offband_warn" (2026-11-08, user, ct107): shown by the
    page JS while connected but the receiver is on another band (no data for this monitor)."""
    return "".join(f'<div class="offband" data-band="{b.id}" hidden>{html.escape(b.c["offband_warn"])}'
                   f' <span class="obf"></span></div>' for b in bands if b.c.get("offband_warn"))


def page(bands, title, body, host):
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} ({host})</title>
<link rel="icon" href="{FAVICON}">
<style>{PAGE_CSS}</style><script>const PAGE_TS={PAGE_TS[0]};</script></head><body><main>
<h1><span class="host">{host}</span> {html.escape(title)} ({host})</h1>
{offband_html(bands)}<p class="mailctl">Email alerts: <b class="mailst">…</b><button class="mailsw" disabled>…</button>{mail_note(bands)}</p>
{body}
<p class="muted">Full detection log: <a href="detections.log">detections.log</a> ·
page rebuilt {time.strftime('%Y-%m-%d %H:%M:%S')}</p>
</main><script>{PAGE_JS}</script></body></html>
"""


def write_page(name, text):
    tmp = f"{WWW}/{name}.tmp"
    with open(tmp, "w") as fh:
        fh.write(text)
    os.replace(tmp, f"{WWW}/{name}")


def render_page(bands):
    PAGE_TS[0] = time.time()
    rows = read_index()
    rows.sort(key=lambda r: r["start"], reverse=True)
    host = bands[0].host
    per = {b.id: [r for r in rows if r.get("band") == b.id] for b in bands}
    nav = " · ".join(f'<a href="index.html#{b.id}">{html.escape(b.short)}</a>' for b in bands)
    write_page("index.html", page(bands, bands[0].page_title,
               f'<p class="sub">{html.escape(bands[0].page_sub)} {nav}</p>'
               + "".join(band_card(b, per[b.id], PAGE_ROWS) for b in bands), host))
    for b in bands:
        write_page(f"{b.id}.html", page(bands, f"{b.title}",
                   f'<p class="sub"><a href="index.html">{html.escape(b.all_link)}</a></p>'
                   + band_card(b, per[b.id], 0), host))


async def write_status(bands):
    while True:
        try:
            write_json(STATUS, dict(updated=time.time(), page=PAGE_TS[0], bands={b.id: b.status() for b in bands}))
        except Exception as e:
            print(f"status write failed: {e}", flush=True)
        await asyncio.sleep(5)


async def run(bands):
    os.makedirs(OUTBOX, exist_ok=True)
    write_json(MAIL_JSON, {"on": mail_on()})
    for b in bands:
        os.makedirs(f"{RECDIR}/{b.id}", exist_ok=True)
    archive_backfill(bands)
    render_page(bands)
    loop = asyncio.get_running_loop()
    for b in bands:
        loop.create_task(Tap(b).run())
        for r in b.recs:
            loop.create_task(r.run())
    loop.create_task(write_status(bands))
    await asyncio.start_server(serve_delete, "127.0.0.1", DELETE_PORT)
    await asyncio.Event().wait()


async def probe(b, secs=30):
    """Collect rows for secs and print the floor and the steady carriers
    inside the watched bins - candidates for the ignore list."""
    import websockets
    tap = Tap(b)
    tap.rows = []
    async with websockets.connect(b.uri, max_size=None, open_timeout=15, ping_interval=None) as ws:
        await ws.send(f"SERVER DE CLIENT client={b.host}-{b.id}-probe type=receiver")
        t0 = time.time()
        while time.time() - t0 < secs:
            msg = await asyncio.wait_for(ws.recv(), timeout=30)
            if isinstance(msg, str):
                try:
                    j = json.loads(msg)
                except ValueError:
                    continue
                if j.get("type") == "config":
                    tap.on_config(j.get("value", {}))
            elif msg[0] == 1:
                tap.process_frame(decode_fft(msg[1:]), time.time())
    g = b.geo
    if g is None or not tap.rows:
        print("no data"); return
    a = np.asarray(tap.rows)
    print(f"{b.id}: rows={len(a)} cf={fmt(g.cf)} bin={g.bin_hz:.0f} Hz covered={g.covered} smooth k={g.k}")
    full = np.median(a, axis=0)
    print(f"full span: median {np.median(full):.1f} dB, min {full.min():.1f}, max {full.max():.1f}")
    if not g.covered:
        return
    sm = np.array([np.convolve(r[g.idx], np.ones(g.k) / g.k, mode="same") for r in a])
    med = np.median(sm, axis=0)
    base = np.median(med[g.mask])
    print(f"watched bins: median floor {base:.1f} dB, p95 {np.percentile(med[g.mask], 95):.1f}")
    # bins that stay well above the floor in most rows are carriers, not traffic
    steady = (np.percentile(sm, 25, axis=0) - base) > b.c["thresh_db"]
    inner = np.zeros(len(g.freqs), bool)      # the smoothing's zero padding lifts the end bins
    inner[g.k:len(g.freqs) - g.k] = True
    hits = np.nonzero(steady & inner)[0]      # masked ones are reported too, marked
    if not len(hits):
        print("no steady carriers inside the watched block")
    shown = set()
    for j in hits[np.argsort(-med[hits])]:
        key = round(g.freqs[j] / 2e3)
        if key in shown or len(shown) >= 15:
            continue
        shown.add(key)
        print(f"  steady {fmt(g.freqs[j])} MHz  +{med[j] - base:.1f} dB  "
              f"{'watched' if g.mask[j] else 'already masked'}")


def check(bands):
    """What each band watches at its configured centre (no receiver needed)."""
    for b in bands:
        cf = b.c.get("center_mhz", 0) * 1e6
        sr = b.c.get("samp_rate", 2400000)
        n = b.c.get("fft_size", 8192)
        g = Geometry(b, cf, sr, n)
        print(f"{b.id} {b.title}: cf {fmt(cf)} MHz, span {fmt(cf - sr/2)}-{fmt(cf + sr/2)}, "
              f"bin {g.bin_hz:.0f} Hz, covered={g.covered}")
        print(f"  {b.watch_text()}")
        print(f"  watched block {fmt(g.freqs[0])}-{fmt(g.freqs[-1])} MHz, {len(g.freqs)} bins, "
              f"{int(g.mask.sum())} watched; fm_check={b.c['fm_check']}, recorders={b.c['recorders']}")
        edge = min(abs(g.freqs[0] - (cf - sr / 2)), abs((cf + sr / 2) - g.freqs[-1]))
        if edge < 0.1 * sr:
            print(f"  WARNING: watched block only {edge/1e3:.0f} kHz from the span edge (filter roll-off)")
        for f in b.channels:
            if abs(f - cf) <= b.c["dc_notch_hz"]:
                print(f"  WARNING: channel {fmt(f)} is inside the DC notch")


BANDS = []

if __name__ == "__main__":
    RAW, BANDS = load_config()
    if "--page" in sys.argv:
        render_page(BANDS)
    elif "--check" in sys.argv:
        check(BANDS)
    elif "--probe" in sys.argv:
        want = sys.argv[sys.argv.index("--probe") + 1]
        asyncio.run(probe(next(b for b in BANDS if b.id == want)))
    else:
        asyncio.run(run(BANDS))
