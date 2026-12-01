#!/usr/bin/env python3
"""CCTV web/API server on Armbian, for every camera in cams.py.

Every camera-specific endpoint takes ``?cam=<id>`` (default: the first
camera, so old bookmarks and scripts keep working).

Serves:
  /                 -> UI (live view, recordings, PTZ, motion events)
  /api/cameras      -> the configured cameras
  /api/status       -> service & camera status
  /api/recordings   -> list recorded segments
  /api/snapshot     -> fresh JPEG snapshot
  /api/ptz/<dir>    -> PTZ move (POST)
  /api/events       -> motion events from Ezviz cloud
  /hls/<name>.m3u8  -> HLS proxy to go2rtc
  /snap/<file>      -> snapshot files
  /rec/<file>       -> recorded video files (Range supported)

Auth: HTTP Basic, user/pass from /opt/cctv/web.env
"""
import base64
import datetime
import glob
import hashlib
import hmac
import secrets
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cams  # noqa: E402
import camadmin  # noqa: E402

_camadmin_lock = threading.Lock()

GO2RTC = os.environ.get("GO2RTC_URL", "http://127.0.0.1:1984")
HLS_BASE = GO2RTC + "/api"
_HDD = os.environ.get("HDD_MOUNT", "/mnt/hdd")
SNAP_DIR = os.path.join(_HDD, "cctv/snap")
ENV_FILE = os.environ.get("CCTV_ENV_FILE", "/opt/cctv/web.env")

CAMS = cams.load()
CAM_BY_ID = {c["id"]: c for c in CAMS}
DEFAULT_CAM = CAMS[0]

USER = os.environ.get("CCTV_USER", "admin")
PASSWORD = os.environ.get("CCTV_PASS", "")
# Only for local development: serve without a password.
NO_AUTH = os.environ.get("CCTV_NO_AUTH") == "1"
BRAND = "CCTV"

PASS_HASH = os.environ.get("CCTV_PASS_HASH", "")


def load_env():
    global USER, PASSWORD, PASS_HASH
    if not os.path.exists(ENV_FILE):
        return
    try:
        fh = open(ENV_FILE, "r", encoding="utf-8")
    except OSError:
        return
    with fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            v = v.strip().strip('"').strip("'")
            if k.strip() == "CCTV_USER":
                USER = v
            elif k.strip() == "CCTV_PASS":
                PASSWORD = v
            elif k.strip() == "CCTV_PASS_HASH":
                PASS_HASH = v

load_env()


# ---- login ------------------------------------------------------------------
# A login page with a session cookie instead of HTTP Basic: the password is
# sent once (over HTTPS), stored only as a PBKDF2 hash in web.env, and
# guessing is rate limited. Basic auth still works for scripts (ptz.py, curl)
# and counts toward the same limit.
SESSION_COOKIE = "cctv_session"
SESSION_DAYS = 30
SESSION_FILE = os.environ.get("CCTV_SESSIONS", "/var/lib/cctv/sessions.json")
FAIL_WINDOW = 15 * 60      # seconds
FAIL_MAX_IP = 5            # failures per IP in the window -> locked for the window
FAIL_MAX_ALL = 30          # failures from everyone -> everyone locked (spread attacks)
_sessions = {}             # sha256(token) -> expiry (epoch seconds)
_fails = {}                # ip -> [timestamps]
_auth_lock = threading.Lock()


def hash_password(pw, iters=240000):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iters)
    return "pbkdf2_sha256${}${}${}".format(
        iters, base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


def check_password(user, pw):
    ok_u = hmac.compare_digest(user.encode(), USER.encode())
    if PASS_HASH:
        try:
            algo, iters, salt, want = PASS_HASH.split("$")
            dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), base64.b64decode(salt), int(iters))
            ok_p = algo == "pbkdf2_sha256" and hmac.compare_digest(dk, base64.b64decode(want))
        except (ValueError, TypeError):
            ok_p = False
    else:
        ok_p = bool(PASSWORD) and hmac.compare_digest(pw.encode(), PASSWORD.encode())
    return ok_u and ok_p


def _sessions_load():
    try:
        with open(SESSION_FILE) as fh:
            data = json.load(fh)
        now = time.time()
        _sessions.update({k: v for k, v in data.items() if v > now})
    except (OSError, ValueError):
        pass


def _sessions_save():
    try:
        os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
        tmp = SESSION_FILE + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(_sessions, fh)
        os.replace(tmp, SESSION_FILE)
    except OSError:
        pass


def session_new():
    tok = secrets.token_urlsafe(32)
    with _auth_lock:
        now = time.time()
        for k in [k for k, v in _sessions.items() if v <= now]:
            del _sessions[k]
        _sessions[hashlib.sha256(tok.encode()).hexdigest()] = now + SESSION_DAYS * 86400
        _sessions_save()
    return tok


def session_ok(tok):
    if not tok:
        return False
    exp = _sessions.get(hashlib.sha256(tok.encode()).hexdigest())
    return bool(exp and exp > time.time())


def session_end(tok):
    if tok:
        with _auth_lock:
            if _sessions.pop(hashlib.sha256(tok.encode()).hexdigest(), None):
                _sessions_save()


def login_locked(ip):
    """Seconds the IP must still wait, 0 when it may try."""
    now = time.time()
    with _auth_lock:
        for k in list(_fails):
            _fails[k] = [t for t in _fails[k] if now - t < FAIL_WINDOW]
            if not _fails[k]:
                del _fails[k]
        mine = _fails.get(ip, [])
        total = sum(len(v) for v in _fails.values())
        if len(mine) >= FAIL_MAX_IP:
            return int(FAIL_WINDOW - (now - mine[0])) + 1
        if total >= FAIL_MAX_ALL:
            return int(FAIL_WINDOW - (now - min(min(v) for v in _fails.values()))) + 1
    return 0


def login_failed(ip):
    with _auth_lock:
        _fails.setdefault(ip, []).append(time.time())
    print(f"login gagal dari {ip}", flush=True)


def login_ok(ip):
    with _auth_lock:
        _fails.pop(ip, None)


_sessions_load()

LOGIN_HTML = """<!doctype html><html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Masuk · CCTV</title>
<meta name="theme-color" content="#0E1013">
<link rel="manifest" href="/manifest.webmanifest"><link rel="icon" href="/icon-192.png">
<style>
:root{--bg:#EEF0F3;--grid:rgba(17,19,22,.05);--card:#fff;--ink:#111316;--muted:#5A606A;--line:#DCDFE4;
--field:#F6F7F9;--acc:#1F6FEB;--acc-ink:#fff;--bad:#C62828;--bad-bg:#FDECEC;--rec:#E5484D;--shadow:0 10px 40px rgba(17,19,22,.10)}
@media(prefers-color-scheme:dark){:root{--bg:#0B0D10;--grid:rgba(255,255,255,.04);--card:#15181C;--ink:#E8EAED;--muted:#9AA1AB;
--line:#2A2E35;--field:#0F1215;--acc:#4C8DFF;--acc-ink:#0B0D10;--bad:#FF8A80;--bad-bg:rgba(255,138,128,.10);--shadow:0 10px 40px rgba(0,0,0,.45)}}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;min-height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:18px;padding:24px 16px;
background:var(--bg);background-image:linear-gradient(var(--grid) 1px,transparent 1px),linear-gradient(90deg,var(--grid) 1px,transparent 1px);
background-size:32px 32px;color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
.card{position:relative;background:var(--card);border:1px solid var(--line);border-radius:20px;padding:28px 26px 24px;width:min(380px,100%);box-shadow:var(--shadow)}
.head{display:flex;align-items:center;gap:14px;margin-bottom:22px}
.logo{flex:none;width:48px;height:48px;border-radius:14px;display:grid;place-items:center;background:var(--ink);color:var(--card)}
.logo svg{width:26px;height:26px}
h1{margin:0;font-size:20px;line-height:1.2;letter-spacing:-.01em}
.sub{margin:2px 0 0;color:var(--muted);font-size:13px}
.live{position:absolute;top:18px;right:18px;display:flex;align-items:center;gap:6px;font-size:11px;font-weight:700;letter-spacing:.08em;color:var(--muted)}
.live i{width:8px;height:8px;border-radius:50%;background:var(--rec);animation:blink 1.6s ease-in-out infinite}
@keyframes blink{50%{opacity:.25}}
@media(prefers-reduced-motion:reduce){.live i{animation:none}}
label{display:block;font-size:13px;font-weight:600;margin:14px 0 6px}
.field{position:relative}
input{width:100%;height:46px;padding:0 14px;border:1px solid var(--line);border-radius:12px;background:var(--field);color:inherit;font:inherit}
input:focus{outline:none;border-color:var(--acc);box-shadow:0 0 0 3px color-mix(in srgb,var(--acc) 25%,transparent)}
.field input{padding-right:48px}
.eye{position:absolute;top:3px;right:3px;width:40px;height:40px;border:0;border-radius:10px;background:transparent;color:var(--muted);cursor:pointer;display:grid;place-items:center}
.eye:hover{color:var(--ink)}.eye svg{width:20px;height:20px}
.eye:focus-visible,.go:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
.caps{display:none;margin-top:6px;font-size:12px;color:var(--muted)}.caps.on{display:block}
.go{margin-top:22px;width:100%;height:48px;border:0;border-radius:12px;background:var(--acc);color:var(--acc-ink);font:inherit;font-weight:700;cursor:pointer;
display:flex;align-items:center;justify-content:center;gap:10px}
.go:hover{filter:brightness(1.07)}.go:disabled{cursor:wait;filter:saturate(.6)}
.spin{display:none;width:16px;height:16px;border:2px solid currentColor;border-right-color:transparent;border-radius:50%;animation:rot .7s linear infinite}
.go:disabled .spin{display:block}
@keyframes rot{to{transform:rotate(360deg)}}
#m{display:none;margin-top:14px;padding:10px 12px;border-radius:10px;background:var(--bad-bg);color:var(--bad);font-size:13px}
#m.on{display:block}
.foot{color:var(--muted);font-size:12px;display:flex;align-items:center;gap:6px}
.foot svg{width:14px;height:14px}
</style></head><body>
<form class="card" id="f" autocomplete="on" novalidate>
  <div class="live" aria-hidden="true"><i></i>LIVE</div>
  <div class="head">
    <div class="logo" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7h11a2 2 0 0 1 2 2v6a2 2 0 0 1-2 2H3z"/><path d="m16 11 5-3v8l-5-3"/><circle cx="7.5" cy="12" r="1.6"/></svg></div>
    <div><h1>CCTV</h1><p class="sub">Masuk untuk melihat kamera dan rekaman</p></div>
  </div>
  <label for="u">Username</label>
  <input id="u" name="username" autocomplete="username" autocapitalize="none" spellcheck="false" required autofocus>
  <label for="p">Password</label>
  <div class="field">
    <input id="p" name="password" type="password" autocomplete="current-password" required>
    <button class="eye" id="e" type="button" aria-label="Tampilkan password" aria-pressed="false">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/><path id="slash" d="M4 4l16 16" style="display:none"/></svg>
    </button>
  </div>
  <div class="caps" id="c">Caps Lock aktif</div>
  <button class="go" id="b" type="submit"><span class="spin" aria-hidden="true"></span><span id="bt">Masuk</span></button>
  <div id="m" role="alert" aria-live="assertive"></div>
</form>
<div class="foot"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>Koneksi terenkripsi · sesi berlaku 30 hari</div>
<script>
const $ = id => document.getElementById(id);
const p = $('p'), m = $('m'), b = $('b');
function msg(t){ m.textContent = t || ''; m.classList.toggle('on', !!t); }
$('e').addEventListener('click', () => {
  const show = p.type === 'password';
  p.type = show ? 'text' : 'password';
  $('e').setAttribute('aria-pressed', show);
  $('e').setAttribute('aria-label', show ? 'Sembunyikan password' : 'Tampilkan password');
  $('slash').style.display = show ? '' : 'none';
  p.focus();
});
p.addEventListener('keyup', e => $('c').classList.toggle('on', !!(e.getModifierState && e.getModifierState('CapsLock'))));
$('f').addEventListener('submit', async e => {
  e.preventDefault();
  if(!$('u').value.trim() || !p.value){ msg('Isi username dan password'); return; }
  b.disabled = true; $('bt').textContent = 'Memeriksa...'; msg('');
  try{
    const r = await fetch('/api/login', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({user: $('u').value, pass: p.value})});
    const j = await r.json().catch(() => ({}));
    if(r.ok && j.ok){ $('bt').textContent = 'Berhasil'; location.replace('/'); return; }
    msg(j.error || 'Gagal masuk');
  }catch(_){ msg('Server tidak menjawab. Periksa koneksi lalu coba lagi.'); }
  b.disabled = false; $('bt').textContent = 'Masuk'; p.select();
});
</script></body></html>"""


# ---- root-only work ------------------------------------------------------------
# cctv-web runs as the user `cctv`; the handful of root jobs go through the
# sudo helper cctv-priv.py. Running as root (old installs, or the helper
# itself importing this module with CCTV_PRIV=1) does the work in-process.
PRIV_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cctv-priv.py")


def as_root():
    return os.geteuid() == 0 or os.environ.get("CCTV_PRIV") == "1"


def priv(action, arg="", payload=None, timeout=90):
    cmd = ["sudo", "-n", "/usr/bin/python3", PRIV_SCRIPT, action] + ([arg] if arg else [])
    try:
        r = subprocess.run(cmd, input=json.dumps(payload or {}), capture_output=True,
                           text=True, timeout=timeout)
        return json.loads(r.stdout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "helper tidak menjawab (timeout)"}
    except (OSError, ValueError):
        err = (locals().get("r") and (r.stderr or "").strip()) or "helper gagal"
        return {"ok": False, "error": err[-160:]}


def http_get(url, timeout=8, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read(), dict(r.headers)


def go2rtc_streams():
    try:
        _, body, _ = http_get(GO2RTC + "/api/streams")
        return json.loads(body.decode())
    except Exception:
        return {}


# ----------------------------------------------------------------------------
# On-demand HLS muxer.
#
# Keeping a libx264 HLS muxer alive 24/7 costs ~50% of one core on this S905x
# even with zero viewers. With the MSE transcode and the motion detector also
# running, the 4 cores get oversubscribed and live view stutters or freezes.
# So the muxer is started by the first HLS request and stopped by the janitor
# once nobody has touched HLS for HLS_IDLE_SECS.
# ----------------------------------------------------------------------------
HLS_IDLE_SECS = 120
_hls_last_use = {}      # camera id -> last /hls/ request
_hls_lock = threading.Lock()


def hls_touch(cam):
    _hls_last_use[cam["id"]] = time.time()


def hls_running(cam):
    try:
        out = subprocess.run(["systemctl", "is-active", cam["hls_unit"]],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() == "active"
    except Exception:
        return os.path.exists(os.path.join(cam["hls_dir"], "index.m3u8"))


def hls_start(cam):
    """Start the muxer once; concurrent callers do not stack up."""
    with _hls_lock:
        if hls_running(cam):
            return
        try:
            if as_root():
                subprocess.run(["systemctl", "start", cam["hls_unit"]],
                               capture_output=True, timeout=20)
            else:
                priv("hls-start", cam["id"], timeout=30)
        except Exception:
            pass


def hls_stop_if_idle():
    for cam in CAMS:
        last = _hls_last_use.get(cam["id"], 0.0)
        if not last:
            # Nothing used HLS since this process started -- but a muxer may
            # still be running from before a restart, and with no timestamp it
            # was never stopped (found running on the box after a deploy).
            # Give it one idle period from now, then stop it like any other.
            if hls_running(cam):
                _hls_last_use[cam["id"]] = time.time()
            continue
        if time.time() - last < HLS_IDLE_SECS:
            continue
        with _hls_lock:
            try:
                if as_root():
                    subprocess.run(["systemctl", "stop", cam["hls_unit"]],
                                   capture_output=True, timeout=20)
                else:
                    priv("hls-stop", cam["id"], timeout=30)
            except Exception:
                pass


_MOOV_CACHE = {}


def mp4_closed(path, size, mtime):
    """An MP4 is playable only once its moov atom is written (file closed)."""
    key = (path, size, mtime)
    if key in _MOOV_CACHE:
        return _MOOV_CACHE[key]
    # Read the atom headers at the START of the file instead of scanning the
    # tail for b"moov". The scan read the last 2 MB of every file: listing one
    # day (~570 segments) pulled over 1 GB off the HDD and took > 60 s; walking
    # to the moov at the end still cost a random seek per file (18 s cold).
    #
    # Measured on this recorder: a closed segment is ftyp, free, mdat(<size>),
    # moov. One still being written -- or cut off by a power loss -- has
    # mdat with size 0, because ffmpeg only fills the mdat size in when it
    # writes the trailer. So the first ~64 bytes decide it.
    closed = False
    try:
        with open(path, "rb") as fh:
            head = fh.read(256)
        off = 0
        while off + 8 <= len(head):
            n = int.from_bytes(head[off:off + 4], "big")
            kind = head[off + 4:off + 8]
            if n == 1 and off + 16 <= len(head):
                n = int.from_bytes(head[off + 8:off + 16], "big")
            if kind == b"moov":            # faststart layout: moov up front
                closed = True
                break
            if kind == b"mdat":
                # 0 = "runs to end of file", i.e. no trailer written yet
                closed = n >= 8 and off + n < size
                break
            if n < 8:
                break
            off += n
    except OSError:
        closed = False
    if len(_MOOV_CACHE) > 4000:
        _MOOV_CACHE.clear()
    _MOOV_CACHE[key] = closed
    return closed


# --- playback cache ------------------------------------------------------
# Browsers cannot decode HEVC, so a clip is transcoded once and cached.
#
# Measured on this S905X with live view running: the 2304x1296 main stream
# transcodes at ~0.85x real time (a 2-minute clip ~2.5 min), and every click
# used to start its own job that was never cancelled -- four ran at once (load
# 7.9) and none finished. Hence:
#   * the source is the substream recording when there is one (~7x real
#     time, ~17 s per clip), the main stream only for older clips;
#   * at most PLAY_JOBS conversions at a time;
#   * a job nobody has polled for PLAY_STALE seconds (the viewer clicked
#     another clip or closed the tab) is killed.
PLAY_CACHE = os.path.join(_HDD, "cctv/playcache")
PLAY_JOBS = 1
PLAY_STALE = 12.0
_play_lock = threading.Lock()
_play_jobs = {}     # cached path -> {"proc", "seen", "dur", "prog", "part"}


def playback_key(full):
    """Stable cache name from path + size + mtime (changes when re-recorded)."""
    st = os.stat(full)
    raw = f"{os.path.realpath(full)}|{st.st_size}|{int(st.st_mtime)}"
    import hashlib
    return hashlib.sha1(raw.encode()).hexdigest()[:20]


def playback_source(full):
    """The file to convert for ``full``: its substream twin if usable.

    The twin lives in the camera's rec-sub/, the sibling of the rec/ that
    holds ``full`` (rec/<day>/<name> -> rec-sub/<day>/...).
    """
    rec_sub_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(full))), "rec-sub")
    # The two recorders cut on their own keyframes, so a segment's name can
    # differ by a few seconds between streams (main 13:00:02, sub 13:00:00).
    # Match the sub segment whose start is nearest, within SUB_MATCH seconds.
    m = _SEG_RE.fullmatch(os.path.basename(full))
    if not m:
        return full, False
    t0 = datetime.datetime.strptime(m.group(1), "%Y%m%d-%H%M%S")
    day = os.path.basename(os.path.dirname(full))
    best = None
    for p in glob.glob(os.path.join(rec_sub_dir, day, t0.strftime("%Y%m%d-%H") + "*.mp4")) + \
            glob.glob(os.path.join(rec_sub_dir, day, (t0 - datetime.timedelta(minutes=1)).strftime("%Y%m%d-%H%M") + "*.mp4")):
        sm = _SEG_RE.fullmatch(os.path.basename(p))
        if not sm:
            continue
        dt = abs((datetime.datetime.strptime(sm.group(1), "%Y%m%d-%H%M%S") - t0).total_seconds())
        if dt <= SUB_MATCH and (best is None or dt < best[0]):
            best = (dt, p)
    if best:
        sub = best[1]
        try:
            st = os.stat(sub)
            if st.st_size > 1024 and mp4_closed(sub, st.st_size, int(st.st_mtime)):
                return sub, True
        except OSError:
            pass
    return full, False


SUB_MATCH = 10


def _clip_seconds(path):
    m = _SEG_RE.fullmatch(os.path.basename(path))
    try:
        start = datetime.datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").timestamp()
        d = os.path.getmtime(path) - start
        return d if 5 <= d <= 900 else 120.0
    except Exception:
        return 120.0


def _job_progress(job):
    """0..99 from ffmpeg's -progress file (out_time_us of the last block)."""
    try:
        with open(job["prog"], "r", encoding="utf-8") as fh:
            txt = fh.read()[-2000:]
        us = [int(x) for x in re.findall(r"out_time_us=(\d+)", txt)]
        if us:
            return max(0, min(99, int(us[-1] / 1e6 / job["dur"] * 100)))
    except (OSError, ValueError):
        pass
    return 0


def _kill_job(cached, job):
    try:
        job["proc"].kill()
    except Exception:
        pass
    for p in (job["part"], job["prog"]):
        try:
            os.remove(p)
        except OSError:
            pass
    _play_jobs.pop(cached, None)


def reap_play_jobs():
    """Finish completed jobs and kill abandoned ones. Called often."""
    now = time.time()
    with _play_lock:
        for cached, job in list(_play_jobs.items()):
            rc = job["proc"].poll()
            if rc is not None:
                if rc == 0 and os.path.isfile(job["part"]) and os.path.getsize(job["part"]) > 10000:
                    os.replace(job["part"], cached)
                _kill_job(cached, job)
            elif now - job["seen"] > PLAY_STALE:
                _kill_job(cached, job)


_codec_cache = {}


def clip_codec(path):
    """'h264' | 'hevc' | None, from the sample description in the moov.

    The recorder writes moov at the END of each segment (measured layout: ftyp,
    free, mdat, moov ~9 kB), so the last 64 kB always hold the stsd entry. A
    closed segment never changes, hence the cache.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_size, int(st.st_mtime))
    if key in _codec_cache:
        return _codec_cache[key]
    codec = None
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, st.st_size - 65536))
            tail = fh.read()
        if b"avc1" in tail or b"avc3" in tail:
            codec = "h264"
        elif b"hvc1" in tail or b"hev1" in tail:
            codec = "hevc"
    except OSError:
        pass
    if len(_codec_cache) > 20000:
        _codec_cache.clear()
    _codec_cache[key] = codec
    return codec


def playback_state(full):
    """("ready", path) | ("working", pct) | ("queued", 0) for one clip."""
    # The camera records H.264 since 29 Nov (switched over ONVIF from H.265):
    # every browser decodes that, so the recording itself is the playback file
    # -- no conversion, instant, seekable, and the next clip can be preloaded
    # for gapless play. Only older HEVC clips still go through the converter.
    if clip_codec(full) == "h264":
        return "ready", full
    src, is_sub = playback_source(full)
    cached = os.path.join(PLAY_CACHE, playback_key(src) + ".mp4")
    if os.path.isfile(cached) and os.path.getsize(cached) > 10000:
        return "ready", cached
    reap_play_jobs()
    with _play_lock:
        job = _play_jobs.get(cached)
        if job:
            job["seen"] = time.time()
            return "working", _job_progress(job)
        if len(_play_jobs) >= PLAY_JOBS:
            return "queued", 0
        os.makedirs(PLAY_CACHE, exist_ok=True)
        part = cached + ".part.mp4"
        prog = cached + ".progress"
        cmd = [
            "nice", "-n", "19", "ionice", "-c", "3",
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-threads", "2",
            "-i", src, "-an",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
            "-vf", "scale='min(854,iw)':-2",
            "-movflags", "+faststart",
            "-progress", prog,
            "-f", "mp4", part,
        ]
        if not is_sub:
            # main stream only: the cheaper HEVC decode modes buy ~20 %
            cmd[cmd.index("-i"):cmd.index("-i")] = ["-flags2", "+fast", "-skip_loop_filter", "all"]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _play_jobs[cached] = {"proc": proc, "seen": time.time(), "part": part,
                              "prog": prog, "dur": _clip_seconds(src)}
        return "working", 0


def _play_reaper():
    # Leftovers of jobs killed by a restart can never complete.
    for p in glob.glob(os.path.join(PLAY_CACHE, "*.part.mp4")) + \
            glob.glob(os.path.join(PLAY_CACHE, "*.progress")):
        try:
            os.remove(p)
        except OSError:
            pass
    while True:
        try:
            reap_play_jobs()
        except Exception:
            pass
        time.sleep(3)


def prune_play_cache(max_gb=8):
    """Keep the cache bounded; oldest files go first."""
    try:
        files = []
        for p in glob.glob(os.path.join(PLAY_CACHE, "*.mp4")):
            try:
                files.append((os.path.getmtime(p), os.path.getsize(p), p))
            except OSError:
                continue
        total = sum(f[1] for f in files)
        limit = max_gb * 1024 ** 3
        for _, size, p in sorted(files):
            if total <= limit:
                break
            try:
                os.remove(p)
                total -= size
            except OSError:
                pass
    except Exception:
        pass


def rec_list(cam, limit=200):
    rec_dir = cam["rec_dir"]
    items = []
    for p in glob.glob(os.path.join(rec_dir, "**", "*.mp4"), recursive=True):
        try:
            st = os.stat(p)
        except OSError:
            continue
        if st.st_size < 1024:
            continue
        rel = os.path.relpath(p, rec_dir)
        items.append({
            "file": rel,
            "size": st.st_size,
            "mtime": int(st.st_mtime),
            "when": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            "active": not mp4_closed(p, st.st_size, int(st.st_mtime)),
        })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items[:limit]


_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_SEG_RE = re.compile(r"(\d{8}-\d{6})\.mp4")


def rec_day(cam, day):
    """Every segment of one day, oldest first, with its real START time.

    The recorder names each segment after the moment it began
    (``%Y%m%d-%H%M%S.mp4``), while mtime is when it was last written, i.e. its
    end. The timeline needs the start, so it comes from the name.
    """
    items = []
    for p in _day_files(cam, day):
        m = _SEG_RE.fullmatch(os.path.basename(p))
        try:
            st = os.stat(p)
        except OSError:
            continue
        if st.st_size < 1024:
            continue
        start = datetime.datetime.strptime(m.group(1), "%Y%m%d-%H%M%S")
        closed = mp4_closed(p, st.st_size, int(st.st_mtime))
        # An unclosed file is "being recorded" only while ffmpeg still writes
        # it. One that stopped growing minutes ago lost its trailer (power cut,
        # killed ffmpeg) and will never become playable -- say so instead of
        # showing "sedang direkam" forever.
        live = not closed and time.time() - st.st_mtime < STALE_SECS
        items.append({
            "file": os.path.relpath(p, cam["rec_dir"]),
            "size": st.st_size,
            "start": start.strftime("%H:%M:%S"),
            "start_ts": int(start.timestamp()),
            "end_ts": int(st.st_mtime),
            "active": live,
            "broken": not closed and not live,
        })
    items.sort(key=lambda x: x["start_ts"])
    return items


STALE_SECS = 180   # a segment is 120 s; no write for longer means ffmpeg is gone


def _day_files(cam, day):
    """Segments that BELONG to ``day``, wherever they were filed.

    The recorder used to keep writing into the previous day's folder after
    midnight, so a day's morning can sit in yesterday's folder. The segment
    name carries the real date, so select by name across both folders.
    """
    stamp = day.replace("-", "")
    prev = (datetime.date.fromisoformat(day) - datetime.timedelta(days=1)).isoformat()
    out = []
    for d in (prev, day):
        for p in glob.glob(os.path.join(cam["rec_dir"], d, stamp + "-*.mp4")):
            if _SEG_RE.fullmatch(os.path.basename(p)):
                out.append(p)
    return out


_ev_cache = {}     # camera id -> {"key", "items"}


def _read_events(cam):
    """All local events of one camera, parsed once per change of the file.

    The file now holds 14 days (thousands of lines) and the panel polls it
    every 30 s, so parsing it on every request would be wasted CPU on the STB.
    """
    path = os.path.join(cam["motion_dir"], "events.jsonl")
    side = os.path.join(cam["motion_dir"], "persons.jsonl")
    cache = _ev_cache.setdefault(cam["id"], {"key": None, "items": []})
    try:
        st = os.stat(path)
    except OSError:
        return []
    try:
        ss = os.stat(side)
        skey = (ss.st_mtime_ns, ss.st_size)
    except OSError:
        skey = None
    key = (st.st_mtime_ns, st.st_size, skey)
    if cache["key"] == key:
        return cache["items"]
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return []
    # person labels added later by `person.py --backfill` for events that
    # predate the person check (kept in a sidecar, see person.backfill)
    labels = {}
    if skey:
        try:
            with open(side, "r", encoding="utf-8") as fh:
                for l in fh:
                    try:
                        r = json.loads(l)
                        labels[r["img"]] = r
                    except (ValueError, KeyError):
                        continue
        except OSError:
            pass
    cache["key"] = key
    cache["items"] = out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except Exception:
            continue
        r = labels.get(e.get("img"))
        # backfill labels fill gaps; "override" records (person.py
        # --relabel-ir: night photos re-checked with the IR threshold) win
        if r and ("person" not in e or r.get("override")):
            e["person"], e["boxes"] = r.get("person"), r.get("boxes", [])
        out.append(e)
    return out


PERSON_CONF = float(os.environ.get("PERSON_CONF", "0.18"))   # same as person.py


def is_person(e):
    p = e.get("person")
    return p is not None and p >= PERSON_CONF


def days_list(cam, limit=14):
    """Days that have recordings or motion, newest first, with counts."""
    counts = {}
    rec_dir = cam["rec_dir"]
    try:
        for d in os.listdir(rec_dir):
            if not _DAY_RE.fullmatch(d):
                continue
            # count by the date in the segment NAME (see _day_files)
            for p in glob.glob(os.path.join(rec_dir, d, "*.mp4")):
                m = _SEG_RE.fullmatch(os.path.basename(p))
                if m:
                    s = m.group(1)
                    k = f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
                    counts.setdefault(k, [0, 0])[0] += 1
    except OSError:
        pass
    persons = {}
    for e in _read_events(cam):
        d = str(e.get("time", ""))[:10]
        if _DAY_RE.fullmatch(d):
            counts.setdefault(d, [0, 0])[1] += 1
            if is_person(e):
                persons[d] = persons.get(d, 0) + 1
    days = sorted(counts, reverse=True)[:limit]
    return [{"day": d, "clips": counts[d][0], "events": counts[d][1],
             "persons": persons.get(d, 0)} for d in days]


def unit_active(unit):
    try:
        r = subprocess.run(["systemctl", "is-active", unit],
                           capture_output=True, text=True, timeout=5)
        return r.stdout.strip() == "active"
    except Exception:
        return False


def motion_info(cam):
    """Motion service status + counters for one camera."""
    out = {"active": unit_active(cam["motion_unit"]), "events": 0, "last": None}
    events = _read_events(cam)
    out["events"] = len(events)
    if events:
        out["last"] = events[-1].get("time")
    return out


def disk_info():
    # The HDD may not be mounted yet (e.g. right after boot). Report it instead
    # of raising: a missing mount must not take down the whole status endpoint.
    try:
        st = os.statvfs(_HDD)
    except OSError:
        return {"total_gb": 0, "free_gb": 0, "mounted": False}
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    return {"total_gb": round(total / 1024**3, 1),
            "free_gb": round(free / 1024**3, 1),
            "mounted": True}


def take_snapshot(cam):
    """Grab a JPEG via go2rtc instead of spawning a new ffmpeg + RTSP session.

    The camera allows only 2 RTSP sessions, and go2rtc already holds both, so
    opening another connection from here used to break the live stream and the
    motion detector.
    """
    os.makedirs(SNAP_DIR, exist_ok=True)
    tag = "" if cam["legacy"] else cam["id"] + "-"
    name = datetime.datetime.now().strftime(f"snap-{tag}%Y%m%d-%H%M%S.jpg")
    path = os.path.join(SNAP_DIR, name)
    url = f"{GO2RTC}/api/frame.jpeg?src={cam['streams']['main']}"
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            data = r.read()
        if len(data) < 1000:
            return None
        with open(path, "wb") as fh:
            fh.write(data)
    except Exception:
        return None
    return name


PTZ_DIRS = ("up", "down", "left", "right")


def ptz_sock(cam):
    # PTZ_SOCK overrides only the first camera's socket (local development)
    if cam is DEFAULT_CAM and os.environ.get("PTZ_SOCK"):
        return os.environ["PTZ_SOCK"]
    return cam["ptz_sock"]


def ptz_raw(cam, req, timeout=6.0):
    """Send one request to this camera's PTZ daemon."""
    sock = ptz_sock(cam)
    if not cam.get("ptz"):
        return {"ok": False, "error": f"{cam['name']} tidak punya PTZ"}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(sock)
            s.sendall((json.dumps(req) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
        return json.loads(buf.decode("utf-8", "replace") or "{}")
    except Exception:
        return {"ok": False,
                "error": f"daemon PTZ tidak berjalan ({sock})"}


def ptz(cam, dirname, action="start", speed=5, ms=900):
    """PTZ through the always-on ONVIF daemon.

    Two things had to change here:

    * The old helper logged in to the Ezviz cloud on every press (~3.2 s before
      the camera moved) and, worse, the cloud API answers 200 whether or not the
      motor actually runs -- and on this camera it never runs. Measured against
      a no-command control group, a 12 s cloud pan changed exactly as many
      pixels as doing nothing.
    * ONVIF over the LAN does move it, in one round trip. ``action="hold"``
      starts the motor and leaves it running until a stop arrives, so the panel
      can move while the button is held instead of only on release.

    ``home`` (and its legacy name ``center``) is not a single command: the
    camera has no absolute position, so the daemon steers on the picture.
    """
    if dirname == "stop":
        req = {"cmd": "stop"}
    elif dirname in ("center", "home"):
        req = {"cmd": "home"}
    elif action == "hold":
        req = {"cmd": "move", "dir": dirname, "speed": speed, "hold": True}
    else:
        req = {"cmd": "move", "dir": dirname, "speed": speed, "ms": ms}

    timeout = 300.0 if req["cmd"] == "home" else 6.0
    return ptz_raw(cam, req, timeout=timeout)


def motion_events(cam, limit=20, day=None):
    """Local motion events (preferred), fallback to Ezviz cloud alarms.

    With ``day`` only that day's local events are returned and there is no
    cloud fallback: an empty day is a real answer, not a missing detector.
    The cloud fallback exists only for the original (Ezviz) camera.
    """
    items = []
    events = _read_events(cam)
    if day:
        events = [e for e in events if str(e.get("time", "")).startswith(day)]
    q = "?cam=" + urllib.parse.quote(cam["id"])
    for e in reversed(events[-limit:]):
        items.append({"time": e.get("time"), "ts": e.get("ts"),
                      "pic": "/motion/" + urllib.parse.quote(e.get("img", "")) + q,
                      "detail": e.get("detail"), "src": "lokal",
                      # None = not checked (no model / not backfilled yet)
                      "person": e.get("person"), "boxes": e.get("boxes") or [],
                      "is_person": is_person(e),
                      "vehicle": e.get("vehicle"), "vboxes": e.get("vboxes") or [],
                      "vehicle_label": e.get("vehicle_label"),
                      "is_vehicle": bool(e.get("vehicle_label"))})
    if items or day or not cam["legacy"]:
        return items

    script = "/opt/cctv/events.py"
    if not os.path.exists(script):
        return []
    try:
        if as_root():
            r = subprocess.run(["python3", script, str(limit)],
                               capture_output=True, text=True, timeout=40)
            cloud = json.loads(r.stdout or "[]")
        else:   # events.py reads ezviz.env (root only)
            cloud = priv("events", str(limit), timeout=50).get("items") or []
        for c in cloud:
            c["src"] = "cloud"
        return cloud
    except Exception:
        return []


# The panel lives in its own file next to this one so it can be edited as HTML.
# Re-read when its mtime changes, so a deploy needs no restart for UI tweaks.
APP_DIR = os.path.dirname(os.path.abspath(__file__))
PANEL_FILE = os.path.join(APP_DIR, "panel.html")
# installable panel (see app/manifest.webmanifest, app/sw.js)
HLS_JS = os.environ.get("CCTV_HLS_JS", "/opt/cctv/static/hls.min.js")
PWA_FILES = {
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/icon-maskable-512.png": ("icon-maskable-512.png", "image/png"),
}
_panel_cache = {"mtime": None, "html": ""}


def panel_html():
    try:
        mtime = os.path.getmtime(PANEL_FILE)
        if mtime != _panel_cache["mtime"]:
            with open(PANEL_FILE, "r", encoding="utf-8") as fh:
                _panel_cache["html"] = fh.read().replace("BRAND", BRAND)
            _panel_cache["mtime"] = mtime
    except OSError:
        return "<!doctype html><title>CCTV</title><p>panel.html tidak ditemukan</p>"
    return _panel_cache["html"]


MANUAL_MARK = "/opt/cctv/manual-record"

# ---- Telegram notification settings ------------------------------------------
# Edited from the panel (Sistem -> Notifikasi Telegram). motion.py reads them
# from notify.env at start, so saving restarts the motion units. The token is
# never sent back to the browser in full.
NOTIFY_ENV = os.environ.get("NOTIFY_ENV_FILE", "/opt/cctv/notify.env")
NOTIFY_PAUSE = os.environ.get("NOTIFY_PAUSE_FILE", "/opt/cctv/notify-paused")
_TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")
_CHAT_RE = re.compile(r"^(-?\d{1,20}|@[A-Za-z0-9_]{5,64})$")


def _group_cctv(path):
    """chgrp cctv + 0640 when that group exists (files the panel must read)."""
    try:
        import grp
        os.chown(path, 0, grp.getgrnam("cctv").gr_gid)
        os.chmod(path, 0o640)
    except (KeyError, OSError, ImportError):
        pass


def read_notify():
    out = {}
    try:
        with open(NOTIFY_ENV) as fh:
            for line in fh:
                k, sep, v = line.strip().partition("=")
                if sep and not k.startswith("#"):
                    out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def notify_public():
    env = read_notify()
    tok = env.get("TELEGRAM_BOT_TOKEN", "")
    try:
        gap = int(float(env.get("NOTIFY_GAP") or 120))
    except ValueError:
        gap = 120
    return {
        "token_set": bool(tok),
        "token_hint": (tok.split(":")[0] + ":…" + tok[-4:]) if tok else "",
        "chat_id": env.get("TELEGRAM_CHAT_ID", ""),
        "gap": gap,
        "on": env.get("NOTIFY_ON", "person") or "person",
        "enabled": not os.path.exists(NOTIFY_PAUSE),
        # NOTIFY_CAMS absent = every camera (installs from before the option)
        "cams": notify_cams(env),
        "all_cams": [{"id": c["id"], "name": c["name"]} for c in CAMS],
    }


def notify_cams(env=None):
    env = read_notify() if env is None else env
    ids = [c["id"] for c in CAMS]
    if "NOTIFY_CAMS" not in env:
        return ids
    want = {x.strip() for x in env["NOTIFY_CAMS"].split(",") if x.strip()}
    return [i for i in ids if i in want]


def write_notify(body):
    """Save the Telegram form; as `cctv` through the root helper."""
    if as_root():
        return write_notify_local(body)
    j = priv("notify-save", "", body)
    if not j.get("ok"):
        raise ValueError(j.get("error") or "gagal menyimpan")
    j.pop("ok", None)
    return j


def write_notify_local(body):
    """Validate and save the panel form, then restart motion. Raises ValueError."""
    env = read_notify()
    tok = str(body.get("token") or "").strip()
    if tok:
        if not _TOKEN_RE.match(tok):
            raise ValueError("format token bot tidak dikenali (contoh 123456789:AAH…)")
        env["TELEGRAM_BOT_TOKEN"] = tok
    chat = str(body.get("chat_id") or "").strip()
    if chat and not _CHAT_RE.match(chat):
        raise ValueError("chat ID harus angka (grup diawali -) atau @namachannel")
    env["TELEGRAM_CHAT_ID"] = chat
    try:
        gap = int(body.get("gap", 120))
    except (TypeError, ValueError):
        raise ValueError("jeda harus angka detik")
    env["NOTIFY_GAP"] = str(max(10, min(gap, 3600)))
    on = body.get("on", "person")
    env["NOTIFY_ON"] = on if on in ("person", "vehicle", "both", "all") else "person"
    if "cams" in body:
        want = body.get("cams")
        if not isinstance(want, list):
            raise ValueError("daftar kamera salah")
        ids = {c["id"] for c in CAMS}
        env["NOTIFY_CAMS"] = ",".join(sorted(str(x) for x in want if str(x) in ids))

    keys = ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "NOTIFY_GAP", "NOTIFY_ON", "NOTIFY_CAMS"]
    lines = [f"{k}={env.get(k, '')}" for k in keys if k != "NOTIFY_CAMS" or k in env]
    lines += [f"{k}={v}" for k, v in env.items() if k not in keys]
    tmp = NOTIFY_ENV + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    _group_cctv(tmp)               # the panel (user cctv) reads it back
    os.replace(tmp, NOTIFY_ENV)

    if body.get("enabled", True):
        try:
            os.remove(NOTIFY_PAUSE)
        except FileNotFoundError:
            pass
    else:
        open(NOTIFY_PAUSE, "a").close()

    for unit in sorted({c["motion_unit"] for c in CAMS if c.get("motion_unit")}):
        subprocess.run(["systemctl", "restart", unit], capture_output=True, timeout=30)
    return notify_public()


# ---- panel password ------------------------------------------------------------
# Sistem -> Ganti password. web.env gets the new PBKDF2 hash (what web.py
# checks) and /opt/cctv-src/.env the plain value, because install.sh rebuilds
# web.env from .env on every update and would otherwise bring the old
# password back. .env is sourced by bash, hence the forbidden characters.
SRC_ENV = os.environ.get("CCTV_SRC_ENV", "/opt/cctv-src/.env")
_PW_BAD = re.compile(r"[\s'\"\\$`]")


def check_new_password(pw):
    if not 6 <= len(pw) <= 64:
        raise ValueError("password baru harus 6-64 karakter")
    if _PW_BAD.search(pw):
        raise ValueError("password tidak boleh berisi spasi, tanda kutip, \\, $ atau `")


def _set_env_line(path, key, value):
    """Replace (or add) KEY=value in an env file, keeping owner and mode."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        st = os.stat(path)
    except FileNotFoundError:
        lines, st = [], None
    out, found = [], False
    for ln in lines:
        if ln.split("=", 1)[0].strip() == key:
            if not found:
                out.append(f"{key}={value}")
            found = True
        else:
            out.append(ln)
    if not found:
        out.append(f"{key}={value}")
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")
    if st is not None:
        try:
            os.chown(tmp, st.st_uid, st.st_gid)
        except OSError:
            pass
        os.chmod(tmp, st.st_mode & 0o777)
    os.replace(tmp, path)


def write_password_local(body):
    pw = str(body.get("new") or "")
    check_new_password(pw)
    _set_env_line(ENV_FILE, "CCTV_PASS_HASH", hash_password(pw))
    if os.path.isfile(SRC_ENV):
        _set_env_line(SRC_ENV, "CCTV_PASS", f"'{pw}'")
    return {}


def change_password(old, new, keep_token):
    """Check the old password, save the new one, sign out other devices."""
    global PASS_HASH, PASSWORD
    if not check_password(USER, old):
        raise PermissionError("password lama salah")
    check_new_password(new)
    if new == old:
        raise ValueError("password baru sama dengan yang lama")
    if as_root():
        write_password_local({"new": new})
    else:
        j = priv("pass-save", "", {"new": new})
        if not j.get("ok"):
            raise ValueError(j.get("error") or "gagal menyimpan")
    PASSWORD, PASS_HASH = "", ""
    load_env()
    if not check_password(USER, new):          # never leave a half-changed state silently
        raise OSError("password tersimpan tapi belum terbaca ulang; restart cctv-web")
    keep = hashlib.sha256(keep_token.encode()).hexdigest() if keep_token else None
    with _auth_lock:
        for k in [k for k in _sessions if k != keep]:
            del _sessions[k]
        _sessions_save()


# ---- recording mode ------------------------------------------------------------
# Sistem -> Rekaman. recorder.py re-reads the file every minute (no restart).
REC_SETTINGS = os.environ.get("CCTV_REC_SETTINGS", "/opt/cctv/record.json")
REC_MODES = ("always", "motion", "person")


def read_rec_settings():
    d = {"mode": "always", "pre": 30, "post": 60, "keep_days": 0, "since": 0}
    try:
        with open(REC_SETTINGS, encoding="utf-8") as fh:
            got = json.load(fh)
        if isinstance(got, dict):
            d.update({k: got[k] for k in d if k in got})
    except (OSError, ValueError):
        pass
    return d


def write_rec_settings(body):
    if as_root():
        return write_rec_settings_local(body)
    j = priv("rec-save", "", body)
    if not j.get("ok"):
        raise ValueError(j.get("error") or "gagal menyimpan")
    j.pop("ok", None)
    return j


def write_rec_settings_local(body):
    """Validate and save the recording form. Raises ValueError (Indonesian)."""
    cur = read_rec_settings()
    mode = body.get("mode", cur["mode"])
    if mode not in REC_MODES:
        raise ValueError("mode rekam tidak dikenal")

    def num(key, lo, hi):
        try:
            v = int(body.get(key, cur[key]))
        except (TypeError, ValueError):
            raise ValueError(f"{key} harus angka")
        if not lo <= v <= hi:
            raise ValueError(f"{key} harus {lo}-{hi}")
        return v

    new = {"mode": mode, "pre": num("pre", 0, 600), "post": num("post", 0, 600),
           "keep_days": num("keep_days", 0, 365),
           "since": int(time.time()) if mode != cur["mode"] else int(cur.get("since") or 0)}
    tmp = REC_SETTINGS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(new, fh)
    os.chmod(tmp, 0o644)
    os.replace(tmp, REC_SETTINGS)
    return new


def tg_call(token, method, params=None):
    """Call the Telegram Bot API. Returns (ok, result-or-error-text)."""
    if not token:
        return False, "token bot belum diisi"
    data = urllib.parse.urlencode(params or {}).encode() if params else None
    try:
        with urllib.request.urlopen(
                f"https://api.telegram.org/bot{token}/{method}", data=data, timeout=15) as r:
            j = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read().decode())
        except Exception:
            return False, f"Telegram HTTP {e.code}"
    except Exception as e:
        return False, f"tidak bisa menghubungi Telegram: {str(e)[:80]}"
    if not j.get("ok"):
        return False, j.get("description", "ditolak Telegram")
    return True, j.get("result")


def tg_chats(token):
    """Chats that recently messaged the bot, for picking the chat ID."""
    ok, res = tg_call(token, "getUpdates", {"limit": 100})
    if not ok:
        return ok, res
    seen = {}
    for u in res or []:
        for key in ("message", "channel_post", "my_chat_member", "edited_message"):
            ch = (u.get(key) or {}).get("chat")
            if ch:
                name = ch.get("title") or " ".join(
                    x for x in (ch.get("first_name"), ch.get("last_name")) if x) \
                    or ch.get("username") or str(ch["id"])
                seen[ch["id"]] = {"id": str(ch["id"]), "name": name, "type": ch.get("type", "")}
    return True, list(seen.values())

# Areas the motion detector ignores; motion.py re-reads the file on change.
MAX_ZONES = 20


def zones_file(cam):
    # MOTION_ZONES overrides only the first camera's file (local development)
    if cam is DEFAULT_CAM and os.environ.get("MOTION_ZONES"):
        return os.environ["MOTION_ZONES"]
    return cam["zones"]


def read_zones(cam):
    try:
        with open(zones_file(cam), "r", encoding="utf-8") as fh:
            return json.load(fh).get("ignore", [])
    except (OSError, ValueError):
        return []


def write_zones(cam, rects):
    """Store the zones; as `cctv` through the root helper."""
    if as_root():
        return write_zones_local(cam, rects)
    j = priv("zones", cam["id"], {"ignore": rects})
    if not j.get("ok"):
        raise ValueError(j.get("error") or "gagal menyimpan zona")
    return j.get("ignore", [])


def write_zones_local(cam, rects):
    """Validate [[x0,y0,x1,y1], ...] in 0..1 and store them atomically."""
    if not isinstance(rects, list) or len(rects) > MAX_ZONES:
        raise ValueError(f"maksimal {MAX_ZONES} zona")
    out = []
    for r in rects:
        if not isinstance(r, list) or len(r) != 4:
            raise ValueError("setiap zona harus [x0, y0, x1, y1]")
        x0, y0, x1, y1 = (round(min(1.0, max(0.0, float(v))), 4) for v in r)
        if x1 - x0 < 0.01 or y1 - y0 < 0.01:
            continue                       # a click, not a rectangle
        out.append([x0, y0, x1, y1])
    path = zones_file(cam)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"ignore": out}, fh)
    os.replace(tmp, path)
    return out


def cam_from(qs):
    """The camera a request is about: ?cam=<id>, default the first one.

    None for an unknown id (-> 404), never a silent fallback: a viewer who
    asked for one camera must not be shown another camera's recordings.
    """
    cid = (qs.get("cam") or [""])[0]
    if not cid:
        return DEFAULT_CAM
    return CAM_BY_ID.get(cid)


def public_cam(c):
    """What the panel needs to know about a camera. No paths, no secrets."""
    return {"id": c["id"], "name": c["name"], "ptz": bool(c.get("ptz")),
            "hide_logo": bool(c.get("hide_logo")),
            "sd": c["streams"]["sd"], "hd": c["streams"]["hd"],
            "sd_label": c.get("sd_label") or "", "hd_label": c.get("hd_label") or ""}


def cam_status(cam, streams):
    """Is this camera's recording still being written?"""
    today = datetime.date.today()
    today_files = _day_files(cam, today.isoformat())
    # "recorder: active" only says the python process runs. What the viewer
    # needs to know is whether segments are still being written: the age of
    # the newest file says that.
    newest = 0.0
    for p in today_files or _day_files(cam, (today - datetime.timedelta(days=1)).isoformat()):
        try:
            newest = max(newest, os.path.getmtime(p))
        except OSError:
            pass
    return {"camera": bool(streams.get(cam["streams"]["main"])),
            "files_today": len(today_files),
            "last_write_age": round(time.time() - newest) if newest else None}


def safe_join(base, rel):
    """``base/rel`` if it really lies inside ``base`` (symlinks resolved).

    A plain ``startswith`` on the string let ``/rec/../rec_x`` through to a
    sibling directory, and comparing a normpath with a realpath refused every
    file when the HDD mount point was itself a symlink.
    """
    root = os.path.realpath(base)
    full = os.path.realpath(os.path.join(root, rel.lstrip("/")))
    if full == root or os.path.commonpath([root, full]) != root:
        return None
    return full


class Handler(BaseHTTPRequestHandler):
    server_version = "cctv"

    def log_message(self, fmt, *args):
        pass

    def _client_ip(self):
        # nginx sets X-Real-IP; only trust it from the local proxy
        if self.client_address[0] in ("127.0.0.1", "::1"):
            return self.headers.get("X-Real-IP") or self.client_address[0]
        return self.client_address[0]

    def _cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return ""

    def _auth_ok(self):
        # Fail closed. This panel is published through the tunnel, so a missing
        # web.env or an empty password must lock it, not open it to everyone.
        # Local development opts out explicitly with CCTV_NO_AUTH=1.
        if not (PASSWORD or PASS_HASH):
            return NO_AUTH
        if session_ok(self._cookie(SESSION_COOKIE)):
            return True
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Basic "):
            return False
        ip = self._client_ip()
        if login_locked(ip):
            return False
        try:
            raw = base64.b64decode(hdr[6:]).decode()
        except Exception:
            return False
        u, _, p = raw.partition(":")
        if check_password(u, p):
            return True
        login_failed(ip)
        return False

    def _gate(self):
        """True when the request may proceed; otherwise the reply is sent."""
        if self._auth_ok():
            return True
        if not (PASSWORD or PASS_HASH) and not NO_AUTH:
            self._send(503, json.dumps({
                "error": "password panel belum diset di /opt/cctv/web.env"}))
            return False
        path = urllib.parse.urlparse(self.path).path
        if self.command in ("GET", "HEAD") and path in ("/", "/login"):
            self._send(200, LOGIN_HTML, "text/html; charset=utf-8")
            return False
        self._send(401, json.dumps({"error": "login", "login": "/"}))
        return False

    def _login(self):
        ip = self._client_ip()
        wait = login_locked(ip)
        if wait:
            return self._send(429, json.dumps({
                "ok": False, "error": f"Terlalu banyak percobaan. Coba lagi {wait // 60 + 1} menit lagi."}),
                extra={"Retry-After": str(wait)})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(n, 4096)).decode("utf-8") or "{}")
            user, pw = str(body.get("user", "")), str(body.get("pass", ""))
        except (ValueError, TypeError, AttributeError):
            return self._send(400, json.dumps({"ok": False, "error": "format salah"}))
        if not (PASSWORD or PASS_HASH) or not check_password(user, pw):
            login_failed(ip)
            time.sleep(1.0)                    # slows a guesser, not a person
            return self._send(401, json.dumps({"ok": False, "error": "Username atau password salah"}))
        login_ok(ip)
        tok = session_new()
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        cookie = (f"{SESSION_COOKIE}={tok}; Path=/; HttpOnly; SameSite=Strict; "
                  f"Max-Age={SESSION_DAYS * 86400}{secure}")
        print(f"login berhasil dari {ip}", flush=True)
        return self._send(200, json.dumps({"ok": True}), extra={"Set-Cookie": cookie})

    def _logout(self):
        session_end(self._cookie(SESSION_COOKIE))
        return self._send(200, json.dumps({"ok": True}), extra={
            "Set-Cookie": f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"})

    def _same_origin(self):
        """Reject cross-site POSTs (CSRF).

        The browser re-sends cached Basic credentials on a form POST from any
        site, so without this a page the viewer opens could pan the camera or
        switch recording off. A request with no Origin/Referer is not a
        browser form (curl, ptz.py) and is allowed.
        """
        if self.headers.get("Sec-Fetch-Site", "") == "cross-site":
            return False
        src = self.headers.get("Origin") or self.headers.get("Referer")
        if not src or src == "null":
            return not src
        want = urllib.parse.urlparse("//" + (self.headers.get("Host") or "")).hostname
        got = urllib.parse.urlparse(src).hostname
        return bool(got) and got == want

    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _need_auth(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="CCTV"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _serve_file(self, path, ctype=None):
        if not os.path.isfile(path):
            return self._send(404, json.dumps({"error": "not found"}))
        size = os.path.getsize(path)
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        partial = False
        if rng:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = min(int(m.group(2)), size - 1)
                else:
                    # suffix form "bytes=-N": the last N bytes
                    start = max(0, size - int(m.group(2)))
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                partial = True
            # anything else (multi-range, garbage) -> ignore it, send it all
        length = end - start + 1
        self.send_response(206 if partial else 200)
        if ctype is None:
            ctype = "video/mp4" if path.endswith(".mp4") else (
                "image/jpeg" if path.endswith(".jpg") else
                "application/vnd.apple.mpegurl" if path.endswith(".m3u8") else
                "application/octet-stream")
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                remaining -= len(chunk)

    def _stream_transcode(self, full):
        """Play a HEVC recording in the browser.

        The camera only records HEVC, which browsers cannot decode, so a
        transcode is unavoidable. Doing it *per request* was the bug: every
        play started a fresh multiprocess libx264 job that saturated all four
        cores for minutes (2 min of 1080p HEVC ≈ 3 min of CPU), which starved
        the live HLS muxer.

        Instead the result is cached once on disk, and the transcode itself is
        capped to 1-2 threads at low priority so live streaming keeps running.
        Repeat views become a plain Range-served file with no CPU at all.
        See playback_state() for the source choice, queue and cancellation.

        While not ready the reply is 503 with X-Play-State (working|queued)
        and X-Play-Progress (0-99) headers, so a HEAD poll can show progress.
        """
        if not os.path.isfile(full):
            return self._send(404, json.dumps({"error": "not found"}))

        state, info = playback_state(full)
        if state == "ready":
            return self._serve_file(info, ctype="video/mp4")
        return self._send(503, json.dumps({
            "error": "sedang menyiapkan video, coba lagi sebentar",
            "state": state, "progress": info, "retry": 3,
        }), extra={"Retry-After": "3", "X-Play-State": state,
                   "X-Play-Progress": str(info)})

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path

        # PWA files are served WITHOUT the login: browsers fetch the manifest's
        # icons (and check installability) without sending Basic credentials,
        # so behind auth the panel could not be installed. They hold nothing
        # private -- a name, colours, three icons and a service worker that
        # caches nothing.
        if path in PWA_FILES:
            name, ctype = PWA_FILES[path]
            try:
                with open(os.path.join(APP_DIR, name), "rb") as fh:
                    data = fh.read()
            except OSError:
                return self._send(404, json.dumps({"error": "not found"}))
            extra = {"Cache-Control": "no-cache"} if name == "sw.js" else {"Cache-Control": "max-age=86400"}
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            return

        if path == "/static/hls.min.js":
            return self._serve_file(HLS_JS, "text/javascript; charset=utf-8")

        # nginx auth_request for the go2rtc WebSocket: 204 = logged in
        if path == "/api/auth":
            return self._send(204, b"") if self._auth_ok() else self._send(401, b"")

        if not self._gate():
            return

        if path in ("/", "/login"):
            return self._send(200, panel_html(), "text/html; charset=utf-8")

        qs = urllib.parse.parse_qs(u.query)
        cam = cam_from(qs)
        if cam is None:
            return self._send(404, json.dumps({"error": "kamera tidak dikenal",
                                               "cameras": [c["id"] for c in CAMS]}))

        if path == "/api/notify":
            return self._send(200, json.dumps(notify_public()))
        if path == "/api/recsettings":
            return self._send(200, json.dumps(read_rec_settings()))
        if path == "/api/cameras/manage":
            return self._send(200, json.dumps(
                camadmin.listing() if as_root() else priv("cam-list")))
        if path == "/api/cameras":
            return self._send(200, json.dumps({"items": [public_cam(c) for c in CAMS]}))

        if path == "/api/status":
            streams = go2rtc_streams()
            rec_active = unit_active("cctv-recorder")
            st = cam_status(cam, streams)
            others = [{"id": c["id"], "name": c["name"],
                       "camera": bool(streams.get(c["streams"]["main"]))}
                      for c in CAMS]
            return self._send(200, json.dumps({
                **st,
                "cam": cam["id"],
                # The box's own clock and date: the panel draws "now" and picks
                # "today" from this, not from the viewer's device, which may be
                # in another time zone or simply wrong.
                "now": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "recorder": rec_active,
                "disk": disk_info(),
                "motion": motion_info(cam),
                "manual_record": os.path.exists(MANUAL_MARK),
                "cameras": others,
            }))

        if path == "/api/ptz/home/status":
            return self._send(200, json.dumps(
                ptz_raw(cam, {"cmd": "home/status"}, timeout=30.0)))

        if path == "/api/live/persons":
            # person boxes for the live picture; asking keeps detection on
            return self._send(200, json.dumps(
                ptz_raw(cam, {"cmd": "live/persons"}, timeout=3.0)))

        if path == "/api/ptz/track/status":
            return self._send(200, json.dumps(
                ptz_raw(cam, {"cmd": "track/status"}, timeout=5.0)))

        def qint(name, default, lo, hi):
            try:
                return max(lo, min(int(qs.get(name, [default])[0]), hi))
            except ValueError:
                return default

        day = qs.get("day", [""])[0]
        if day and not _DAY_RE.fullmatch(day):
            return self._send(400, json.dumps({"error": "day harus YYYY-MM-DD"}))

        if path == "/api/recordings":
            if day:
                return self._send(200, json.dumps({"items": rec_day(cam, day)}))
            limit = qint("limit", 200, 1, 2000)
            return self._send(200, json.dumps({"items": rec_list(cam, limit)}))

        if path == "/api/days":
            return self._send(200, json.dumps({"items": days_list(cam)}))

        if path == "/api/motion/zones":
            return self._send(200, json.dumps({"ignore": read_zones(cam)}))

        if path == "/api/events":
            limit = qint("limit", 20, 1, 2000)
            return self._send(200, json.dumps(
                {"items": motion_events(cam, limit, day or None)}))

        if path.startswith("/motion/"):
            name = os.path.basename(urllib.parse.unquote(path[8:]))
            return self._serve_file(os.path.join(cam["motion_dir"], name))

        if path.startswith("/snap/"):
            name = os.path.basename(path[6:])
            return self._serve_file(os.path.join(SNAP_DIR, name))

        if path.startswith("/rec/"):
            full = safe_join(cam["rec_dir"], path[5:])
            if not full:
                return self._send(403, json.dumps({"error": "forbidden"}))
            return self._serve_file(full)

        if path.startswith("/play/"):
            full = safe_join(cam["rec_dir"], path[6:])
            if not full:
                return self._send(403, json.dumps({"error": "forbidden"}))
            if os.path.isfile(full) and not mp4_closed(
                    full, os.path.getsize(full), int(os.path.getmtime(full))):
                if time.time() - os.path.getmtime(full) >= STALE_SECS:
                    return self._send(410, json.dumps(
                        {"error": "segmen tidak lengkap: perekaman terputus "
                                  "sebelum file ditutup"}))
                return self._send(409, json.dumps(
                    {"error": "segmen masih direkam, coba lagi nanti"}))
            return self._stream_transcode(full)

        if path.startswith("/hls/"):
            name = os.path.basename(path[5:])
            if name == "stream.m3u8":
                name = "index.m3u8"

            # ------------------------------------------------------------------
            # On-demand HLS.
            #
            # The HLS muxer used to run 24/7: a second libx264 transcode eating
            # ~50% of a core even with nobody watching, on top of the MSE
            # transcode and the motion detector. On this 4-core S905x that
            # oversubscribed the CPU and the live view would stutter/freeze.
            #
            # Now the muxer only runs while somebody actually uses the HLS
            # fallback (iOS Safari, or the manual "HLS" button): first request
            # starts it, and the janitor stops it after HLS_IDLE_SECS of no use.
            # ------------------------------------------------------------------
            hls_touch(cam)
            if not hls_running(cam):
                hls_start(cam)
                return self._send(503, json.dumps({
                    "error": "stream belum siap", "retry": 3,
                }), extra={"Retry-After": "3"})

            full = os.path.join(cam["hls_dir"], name)
            if not re.fullmatch(r"(index\.m3u8|seg\d+\.ts)", name):
                return self._send(404, json.dumps({"error": "not found"}))
            if not os.path.isfile(full):
                return self._send(503, json.dumps({"error": "stream belum siap"}))
            if name.endswith(".m3u8"):
                try:
                    with open(full, "r", encoding="utf-8") as fh:
                        txt = fh.read()
                except OSError as e:
                    return self._send(503, json.dumps({"error": str(e)[:120]}))
                q = "?cam=" + urllib.parse.quote(cam["id"])
                txt = re.sub(r"^(seg\d+\.ts)$", r"/hls/\1" + q, txt, flags=re.M)
                return self._send(200, txt, "application/vnd.apple.mpegurl")
            return self._serve_file(full)

        return self._send(404, json.dumps({"error": "not found", "path": path}))

    def do_POST(self):
        p0 = urllib.parse.urlparse(self.path).path
        if p0 in ("/api/login", "/api/logout"):
            if not self._same_origin():
                return self._send(403, json.dumps({"error": "permintaan lintas situs ditolak"}))
            return self._login() if p0 == "/api/login" else self._logout()
        if not self._gate():
            return
        if not self._same_origin():
            return self._send(403, json.dumps({"error": "permintaan lintas situs ditolak"}))
        u = urllib.parse.urlparse(self.path)
        path = u.path
        qs = urllib.parse.parse_qs(u.query)

        if path in ("/api/cameras/save", "/api/cameras/delete", "/api/cameras/test"):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 8192:
                    raise ValueError("terlalu besar")
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                if not isinstance(body, dict):
                    raise ValueError("format salah")
                if not as_root():
                    act = {"/api/cameras/test": "cam-test", "/api/cameras/save": "cam-save",
                           "/api/cameras/delete": "cam-delete"}[path]
                    j = priv(act, "", body, timeout=120)
                    code = 400 if (not j.get("ok") and j.get("bad_request")) else 200
                    if act == "cam-test":
                        code = 200
                    return self._send(code, json.dumps(j))
                if path == "/api/cameras/test":
                    return self._send(200, json.dumps(camadmin.probe(body)))
                with _camadmin_lock:
                    if path == "/api/cameras/save":
                        cid = camadmin.save(body)
                        return self._send(200, json.dumps({"ok": True, "id": cid}))
                    camadmin.remove(str(body.get("id") or ""))
                    return self._send(200, json.dumps({"ok": True}))
            except ValueError as e:
                return self._send(400, json.dumps({"ok": False, "error": str(e)}))
            except (OSError, subprocess.SubprocessError) as e:
                return self._send(500, json.dumps({"ok": False, "error": str(e)[:160]}))

        if path == "/api/password":
            ip = self._client_ip()
            wait = login_locked(ip)
            if wait:
                return self._send(429, json.dumps({
                    "ok": False, "error": f"Terlalu banyak percobaan. Coba lagi {wait // 60 + 1} menit lagi."}))
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 4096:
                    raise ValueError("terlalu besar")
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                if not isinstance(body, dict):
                    raise ValueError("format salah")
                change_password(str(body.get("old") or ""), str(body.get("new") or ""),
                                self._cookie(SESSION_COOKIE))
                print(f"password panel diganti dari {ip}", flush=True)
                return self._send(200, json.dumps({"ok": True}))
            except PermissionError as e:
                login_failed(ip)
                time.sleep(1.0)
                return self._send(400, json.dumps({"ok": False, "error": str(e)}))
            except ValueError as e:
                return self._send(400, json.dumps({"ok": False, "error": str(e)}))
            except OSError as e:
                return self._send(500, json.dumps({"ok": False, "error": str(e)[:160]}))

        if path == "/api/recsettings":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 4096:
                    raise ValueError("terlalu besar")
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                if not isinstance(body, dict):
                    raise ValueError("format salah")
                return self._send(200, json.dumps({"ok": True, **write_rec_settings(body)}))
            except ValueError as e:
                return self._send(400, json.dumps({"ok": False, "error": str(e)}))
            except OSError as e:
                return self._send(500, json.dumps({"ok": False, "error": str(e)[:120]}))

        if path.startswith("/api/notify"):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 4096:
                    raise ValueError("terlalu besar")
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                if not isinstance(body, dict):
                    raise ValueError("format salah")
            except (ValueError, TypeError) as e:
                return self._send(400, json.dumps({"ok": False, "error": str(e)}))
            saved = read_notify()
            token = str(body.get("token") or "").strip() or saved.get("TELEGRAM_BOT_TOKEN", "")
            if path == "/api/notify":
                try:
                    return self._send(200, json.dumps({"ok": True, **write_notify(body)}))
                except ValueError as e:
                    return self._send(400, json.dumps({"ok": False, "error": str(e)}))
                except OSError as e:
                    return self._send(500, json.dumps({"ok": False, "error": str(e)[:120]}))
            if path == "/api/notify/chats":
                ok, res = tg_chats(token)
                if not ok:
                    return self._send(200, json.dumps({"ok": False, "error": res}))
                return self._send(200, json.dumps({"ok": True, "chats": res}))
            if path == "/api/notify/test":
                chat = str(body.get("chat_id") or "").strip() or saved.get("TELEGRAM_CHAT_ID", "")
                if not chat:
                    return self._send(200, json.dumps({"ok": False, "error": "chat ID belum diisi"}))
                ok, res = tg_call(token, "sendMessage", {
                    "chat_id": chat,
                    "text": "✅ Tes notifikasi CCTV berhasil. Foto akan dikirim ke sini "
                            "saat ada orang terdeteksi."})
                return self._send(200, json.dumps({"ok": ok, "error": None if ok else res}))
            return self._send(404, json.dumps({"error": "not found"}))

        cam = cam_from(qs)
        if cam is None:
            return self._send(404, json.dumps({"error": "kamera tidak dikenal"}))

        if path.startswith("/api/ptz/"):
            d = path[len("/api/ptz/"):].strip("/")
            try:
                speed = int(qs.get("speed", ["5"])[0])
            except ValueError:
                speed = 5
            try:
                ms = int(qs.get("ms", ["900"])[0])
            except ValueError:
                ms = 900
            ms = max(150, min(ms, 4000))
            speed = max(0.5, min(float(speed), 7))   # 0..7 scale -> ONVIF 0..1
            hold = qs.get("hold", ["0"])[0] in ("1", "true", "yes")

            # Drive back to the saved "front" view. This camera cannot report
            # or accept an absolute position, so the daemon closes the loop on
            # the picture; it takes several seconds, hence the long timeout.
            if d == "home":
                return self._send(200, json.dumps(ptz_raw(cam, {"cmd": "home"},
                                                          timeout=300.0)))
            if d == "home/save":
                return self._send(200, json.dumps(
                    ptz_raw(cam, {"cmd": "home/save"}, timeout=30.0)))
            if d == "home/status":
                return self._send(200, json.dumps(
                    ptz_raw(cam, {"cmd": "home/status"}, timeout=30.0)))
            if d == "home/clear":
                return self._send(200, json.dumps(
                    ptz_raw(cam, {"cmd": "home/clear"}, timeout=15.0)))
            if d in ("track/on", "track/off"):
                return self._send(200, json.dumps(ptz_raw(cam, {"cmd": d}, timeout=5.0)))

            if d == "stop":
                return self._send(200, json.dumps(ptz(cam, "stop")))
            if d == "center":
                # Legacy alias. GotoHomePosition is a no-op on this camera,
                # so this now runs the picture-feedback version.
                return self._send(200, json.dumps(ptz(cam, "center")))
            if d not in PTZ_DIRS:
                return self._send(400, json.dumps({
                    "ok": False, "error": f"arah tidak didukung: {d}",
                    "valid": list(PTZ_DIRS) + ["stop", "center", "home",
                                               "home/save", "home/status"]}))
            return self._send(200, json.dumps(
                ptz(cam, d, action="hold" if hold else "start", speed=speed, ms=ms)))

        if path == "/api/motion/zones":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 16384:
                    raise ValueError("terlalu besar")
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                zones = write_zones(cam, body.get("ignore", []))
            except (ValueError, TypeError, AttributeError) as e:
                return self._send(400, json.dumps({"ok": False, "error": f"zona tidak valid: {e}"}))
            except OSError as e:
                return self._send(500, json.dumps({"ok": False, "error": str(e)[:120]}))
            return self._send(200, json.dumps({"ok": True, "ignore": zones}))

        if path == "/api/snapshot":
            name = take_snapshot(cam)
            if not name:
                return self._send(500, json.dumps({"ok": False, "error": "snapshot failed"}))
            return self._send(200, json.dumps({"ok": True, "url": "/snap/" + name}))

        if path.startswith("/api/record/"):
            mode = path[len("/api/record/"):]
            if not os.path.exists("/opt/cctv/recmanual.sh"):
                return self._send(500, json.dumps({"ok": False, "error": "helper missing"}))
            if mode not in ("on", "off"):
                return self._send(400, json.dumps({"ok": False, "error": "mode harus on/off"}))
            if not as_root():
                return self._send(200, json.dumps(priv("record", mode)))
            r = subprocess.run(["/opt/cctv/recmanual.sh", mode],
                              capture_output=True, text=True, timeout=25)
            return self._send(200, json.dumps({"ok": r.returncode == 0,
                                              "out": (r.stdout or "")[:300]}))

        return self._send(404, json.dumps({"error": "not found"}))


def _cache_janitor():
    """Trim the playback cache on start and every 30 minutes."""
    while True:
        prune_play_cache()
        hls_stop_if_idle()
        time.sleep(1800)


def _hls_janitor():
    """Stop the HLS muxer shortly after the last viewer goes away."""
    time.sleep(20)
    while True:
        try:
            hls_stop_if_idle()
        except Exception:
            pass
        time.sleep(30)


def main():
    port = int(os.environ.get("CCTV_PORT", "8090"))
    threading.Thread(target=_cache_janitor, daemon=True).start()
    threading.Thread(target=_hls_janitor, daemon=True).start()
    threading.Thread(target=_play_reaper, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"cctv web server on 127.0.0.1:{port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
