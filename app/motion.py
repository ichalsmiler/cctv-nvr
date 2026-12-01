#!/usr/bin/env python3
"""Local motion detection for CCTV (continuous, pixel-difference based).

Why this was rewritten
----------------------
The previous version ran ffmpeg in 20 s bursts and used ffmpeg's `scene` filter
with THRESH=0.08. Both choices were measured and both were wrong:

  * The scene filter is a whole-frame change metric. On this camera a static
    scene scores 0.016 and a slow pan only ~0.02, so THRESH=0.08 fired only when
    almost the entire frame changed. Measured with a PTZ pan as a stimulus, 5 of
    8 motions produced no event at all, and the ones that did took 5.8-12.7 s.

  * Bursts created blind windows. Cycle was analyse ~21 s -> die -> 1 s sleep ->
    reopen RTSP (~2-4 s) -> discard WARMUP=4 s. Effective detection time was
    66% of wall clock, and the 4 s warmup sat right at the start of every burst.

  * The 1 Hz scene detector also missed short crossings: at 1 Hz a person can
    pass between samples.

What this version does instead
------------------------------
One long-lived ffmpeg decoder (verified to run 200 s / 985 frames without
wedging) downscales to 160x90 grey at 5 fps and pipes raw frames. Each frame is
compared with the previous one and the fraction of pixels that moved more than
DELTA is the motion score. That metric is far sharper than `scene`:

    static scene    median 0.0000, p90 0.0001, p99 0.0074
    full pan        max    0.6595

No burst cycle, no RTSP reopen, no warmup discard. Detection is continuous.

Constraints that still hold
---------------------------
* The camera accepts only TWO concurrent RTSP sessions and go2rtc holds both,
  so this reads go2rtc's relay (127.0.0.1:8554), never the camera.
* Snapshots come from go2rtc's /api/frame.jpeg, which opens no new session.
* Events keep the same events.jsonl format, so the panel needs no change.
"""
import collections
import datetime
import glob
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cams  # noqa: E402

# Which camera this process watches: $CAM_ID (the cctv-motion@<id> instance),
# else the first one -- the original cctv-motion service. Every path and
# stream below follows from it; see cams.py.
CAM = cams.get()
_ST = CAM["streams"]
RTSP = os.environ.get("MOTION_RTSP", f"rtsp://127.0.0.1:8554/{_ST['sub']}")
SNAP_URL = os.environ.get("MOTION_SNAP_URL",
                          f"http://127.0.0.1:1984/api/frame.jpeg?src={_ST['sd']}")
# Fallback for the evidence photo. Both sources return the same 768x432 MJPEG
# frame (measured MAD 0.0014 between them), but h6c_mse answers in ~0.8 s while
# h6c_sub takes ~4.0 s because it has to start a consumer on the camera. Since
# the snapshot no longer blocks frame reading (it runs in a worker thread) this
# is a fallback only.
SNAP_URL_FALLBACK = os.environ.get("MOTION_SNAP_URL_FALLBACK",
                                   f"http://127.0.0.1:1984/api/frame.jpeg?src={_ST['sub']}")
OUTDIR = os.environ.get("MOTION_OUTDIR", CAM["motion_dir"])
# "V380: Orang terdeteksi ..." once there is more than one camera
CAM_LABEL = cams.label(CAM)
EVENTS = os.path.join(OUTDIR, "events.jsonl")

# --- analysis resolution ---------------------------------------------------
W, H = 160, 90
# The camera substream is natively 10 fps. fps=5 does NOT give 5 frames/s: it was
# measured delivering 3.83 fps, because ffmpeg drops unevenly when resampling
# downwards. Asking for 10 keeps every frame the camera actually sends (measured
# 8.6 fps) at the same CPU cost, and halves the worst-case detection delay.
FPS = 10
DELTA = 18            # grey-level change that counts as "this pixel moved"

# --- detection thresholds --------------------------------------------------
# Measured on this camera (160x90 grey, DELTA=18, 5 fps):
#
#   scenario                     per-frame ratio
#   noise floor, p99                 0.00028
#   person at 5 m  (8x26 px)         0.0108   = 39x noise
#   person at 3 m  (13x42 px)        0.0233   = 83x noise
#   person at 2 m  (20x60 px)        0.0434
#   full PTZ pan                     0.66-0.75
#
# TRIG sits at 0.0025: ~9x above the measured noise floor (p99 = 0.00028) and
# within reach of a person walking slowly. At 10 fps a person moving 1 px per
# frame produces 0.0036-0.0063 depending on distance, so anything higher misses
# slow walkers -- which is exactly the complaint this rewrite is fixing.
TRIG = 0.0025

# Confirmation is over a short WINDOW, not consecutive frames. The distinction
# matters: a decoder glitch or a light flick produces ONE frame above TRIG,
# while a person walking produces a sustained run. Requiring 4 frames above TRIG
# within the last 15 (1.5 s at 10 fps) lets a slow subject accumulate evidence
# over several frames without letting a single spike through.
CONFIRM_FRAMES = 4
CONFIRM_WINDOW = 15
# A weaker secondary path: a frame far above the running baseline is also
# evidence, if it repeats. 2 such frames inside the window is enough.
RISE_MULT = 6.0
RISE_FRAMES = 2

# A single frame is never enough evidence. Two things produce exactly one huge
# frame and nothing else: an HEVC keyframe recovery (measured 0.83, once per
# connection) and a lighting switch. These gates make that impossible to fake
# when the frame changes EVERYTHING.
SCENE_RATIO = 0.25    # a frame this different is a scene change, not a subject
SCENE_FILL = 0.85     # ...and it fills its bounding box completely
GLITCH_SECS = 3.0     # ignore frames while the decoder resyncs

# Fill gate. A subject changes a solid blob; decoder speckle changes scattered
# pixels, so its bounding box is huge and mostly empty. Measured at 1 px
# displacement: person 0.10-0.22, real speckle 0.003-0.014, random noise
# accumulated over a full frame 0.01-0.06.
MIN_FILL = 0.10

COOLDOWN = 20         # seconds between saved events
# Events (and their photos) are kept as long as the recordings they point at.
# A fixed 500 lines used to hold barely half a day on a busy day, so the panel
# showed yesterday with 0 events next to 479 recorded clips.
KEEP_DAYS = 14
MAX_EVENTS = 100_000     # hard cap, only against a runaway detector
TRIM_EVERY = 3600        # seconds between trims; each one rereads the file
SETTLE_SECS = 2.0     # after firing, let the scene settle before re-arming
SAVE_PIXEL_DELTA = 25 # delta used when comparing saved snapshots
# The snapshot comparison is informational only: it is shown in the event log so
# the difference from the previous event is visible, but it no longer discards
# events. A camera that pans away and back returns to an identical scene, and
# gating on that silently dropped 3 of 8 real detections.

# --- evidence photo ("ring") ------------------------------------------------
# Asking go2rtc for a snapshot costs 1-5 s: /api/frame.jpeg has to start a
# consumer for that stream, and a fresh RTSP connection needs ~3 s before its
# first keyframe. Measured snapshots therefore landed 2-5 s AFTER the movement
# had already finished -- the saved photo showed an empty scene, and the
# de-duplication then rejected 2 of 6 real events.
#
# Fix: one long-lived low-rate muxer keeps the newest full-resolution JPEG on
# disk at all times, so the evidence photo is simply copied at fire time.
#
# Measured cost: ~20% of one core regardless of frame rate (it is dominated by
# decoding the 768x432 HEVC, not by JPEG encoding), so 2 fps is taken as it
# halves the photo's age to ~0.5 s for free. q:v 6 keeps the file at 51 kB with
# no visible loss for evidence purposes.
EVIDENCE_FPS = 2
EVIDENCE_QUALITY = 6          # ffmpeg -q:v, lower is better
EVIDENCE_JPEG = os.path.join(OUTDIR, ".latest.jpg")
EVIDENCE_MAX_AGE = 3.0        # older than this -> fall back to a live snapshot
# The "EZVIZ" logo the camera burns into its picture: x, y, w, h as
# fractions of the frame (measured x 1.6-15 %, y 4-9.6 %, with a margin).
# Only the Ezviz has it; another camera's corner would be blurred for nothing.
HIDE_LOGO = os.environ.get("HIDE_LOGO", "1" if CAM["hide_logo"] else "0") == "1"
LOGO = (0.008, 0.025, 0.155, 0.095)

STALL_SECS = 10       # no frame for this long -> restart the decoder
# Every fresh RTSP connection delivers one frame that is wildly different from
# the previous one (decoder warmup / keyframe seek). Measured: ratio 0.66 on the
# first frame of a connection, against a static-scene median of 0.0000. Without
# this guard every reconnect produced a fake motion event.
WARMUP_FRAMES = 6
# MOTION_DEBUG=1 prints the highest per-frame ratio of each second. Used to
# calibrate against real events instead of guessing thresholds.
DEBUG = os.environ.get("MOTION_DEBUG") == "1"

# --- PTZ ----------------------------------------------------------------------
# Panning changes the whole picture, so every press of an arrow used to be saved
# as "motion" (README trap 14). ptzd writes the moment until which the picture
# is still moving into this file -- motor time plus the ~2.4 s the image lags
# behind the motor -- and the detector ignores frames until then.
_PTZ_RUN = os.path.dirname(CAM["ptz_sock"])     # this camera's ptzd
PTZ_BUSY = os.environ.get("PTZ_BUSY_FILE", os.path.join(_PTZ_RUN, "busy_until"))
PTZ_SEEN = os.environ.get("PTZ_SEEN_FILE", os.path.join(_PTZ_RUN, "person_seen"))

# --- notification (optional) -------------------------------------------------
# Off unless both are set, e.g. in /opt/cctv/notify.env. Sends the evidence
# photo to a Telegram chat, at most once per NOTIFY_GAP seconds.
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
NOTIFY_GAP = float(os.environ.get("NOTIFY_GAP", "120"))
NOTIFY_PAUSE_FILE = os.environ.get("NOTIFY_PAUSE_FILE", "/opt/cctv/notify-paused")
# Cameras that send (panel: Notifikasi Telegram). Unset = every camera.
_NC = os.environ.get("NOTIFY_CAMS")
NOTIFY_THIS_CAM = _NC is None or CAM["id"] in {x.strip() for x in _NC.split(",")}

try:
    import numpy as np   # ~100x faster frame scoring; present on the box
except ImportError:      # pragma: no cover - plain-python fallback
    np = None

# --- person check (optional) --------------------------------------------------
# YOLOX-nano on each event photo (see person.py). Without onnxruntime or the
# model the detector works exactly as before, just without the label.
# Notifications go out for people only, unless NOTIFY_ON=all.
try:
    import person
    if not person.available():
        person = None
except Exception:        # pragma: no cover
    person = None
PERSON_FRAMES = int(os.environ.get("PERSON_FRAMES", "3"))
PERSON_GAP = 1.0         # seconds between the checked photos
PERSON_SURE = 0.5        # stop checking further photos above this
NOTIFY_ON = os.environ.get("NOTIFY_ON", "person")
_person_lock = threading.Lock()   # one inference at a time on this box


# --- zones -------------------------------------------------------------------
# Rectangles the detector ignores (a TV, a window with moving trees, a mirror),
# drawn in the panel and stored as fractions of the frame:
#     {"ignore": [[x0, y0, x1, y1], ...]}      0..1, top-left origin
# Ratios stay relative to the WHOLE frame, so TRIG/MIN_FILL keep their
# calibrated meaning: a person is the same number of pixels with or without a
# zone elsewhere. The file is re-read when it changes; no restart needed.
ZONES_FILE = os.environ.get("MOTION_ZONES", CAM["zones"])


def load_zones(path=ZONES_FILE):
    """List of (x0, y0, x1, y1) fractions, or [] when absent/invalid."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        out = []
        for r in d.get("ignore", []):
            x0, y0, x1, y1 = (min(1.0, max(0.0, float(v))) for v in r)
            if x1 > x0 and y1 > y0:
                out.append((x0, y0, x1, y1))
        return out
    except (OSError, ValueError, TypeError):
        return []


def zone_mask(zones, w=W, h=H):
    """bytearray of w*h: 1 = watched, 0 = ignored. None when nothing ignored."""
    if not zones:
        return None
    m = bytearray(b"\x01" * (w * h))
    for x0, y0, x1, y1 in zones:
        c0, c1 = int(x0 * w), min(w, int(round(x1 * w)))
        r0, r1 = int(y0 * h), min(h, int(round(y1 * h)))
        for y in range(r0, r1):
            m[y * w + c0:y * w + c1] = b"\x00" * (c1 - c0)
    return m


def signal_person(boxes):
    """Wake ptzd's "Ikuti orang" with where the person was seen."""
    try:
        tmp = PTZ_SEEN + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), "boxes": boxes}))
        os.replace(tmp, PTZ_SEEN)
    except OSError:
        pass


def ptz_busy():
    try:
        with open(PTZ_BUSY, "r", encoding="utf-8") as fh:
            return time.time() < float(fh.read().strip() or 0)
    except (OSError, ValueError):
        return False


_last_notify = 0.0


def notify(photo, caption):
    """Send the evidence photo to Telegram. Never raises, never blocks detection."""
    global _last_notify
    if not (TG_TOKEN and TG_CHAT and NOTIFY_THIS_CAM) or os.path.exists(NOTIFY_PAUSE_FILE):
        return
    now = time.time()
    if now - _last_notify < NOTIFY_GAP:
        return
    _last_notify = now
    try:
        with open(photo, "rb") as fh:
            img = fh.read()
        boundary = "----cctv" + str(int(now * 1000))
        parts = []
        for k, v in (("chat_id", TG_CHAT), ("caption", caption)):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; '
                     f'filename="motion.jpg"\r\nContent-Type: image/jpeg\r\n\r\n'.encode() + img + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto", data=b"".join(parts),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
    except Exception as e:
        log(f"notifikasi gagal: {type(e).__name__}")


def log(msg):
    print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


_last_trim = 0.0


def trim_events(force=False):
    """Drop events older than KEEP_DAYS, and their photos."""
    global _last_trim
    now = time.time()
    if not force and now - _last_trim < TRIM_EVERY:
        return
    _last_trim = now
    cutoff = now - KEEP_DAYS * 86400
    try:
        with open(EVENTS, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except FileNotFoundError:
        lines = []
    keep = []
    for line in lines:
        try:
            ts = json.loads(line).get("ts") or 0
        except Exception:
            continue
        if ts >= cutoff:
            keep.append(line)
    keep = keep[-MAX_EVENTS:]
    if len(keep) != len(lines):
        tmp = EVENTS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.writelines(keep)
        os.replace(tmp, EVENTS)
    for p in glob.glob(os.path.join(OUTDIR, "motion-*.jpg")):
        try:
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
        except OSError:
            pass


def grab_snapshot(path):
    """Put an evidence JPEG at `path` as fast as possible.

    Preferred: copy the newest frame kept by the ring muxer (sub-millisecond, and
    at most ~0.6 s old). Fallback: ask go2rtc, which costs 1-5 s because it must
    start a consumer, and open a direct RTSP grab as a last resort.
    """
    # 1. the pre-decoded ring frame
    try:
        age = time.time() - os.path.getmtime(EVIDENCE_JPEG)
        if age <= EVIDENCE_MAX_AGE:
            shutil.copyfile(EVIDENCE_JPEG, path)
            if os.path.getsize(path) > 1000:
                return True
            log(f"ring frame terlalu kecil ({os.path.getsize(path)} B)")
        else:
            log(f"ring frame basi ({age:.1f}s), pakai snapshot langsung")
    except FileNotFoundError:
        log("ring frame belum ada, pakai snapshot langsung")
    except Exception as e:
        log(f"ring frame gagal: {str(e)[:100]}")

    # 2. go2rtc
    for url in (SNAP_URL, SNAP_URL_FALLBACK):
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                data = r.read()
            if len(data) < 1000:
                continue
            tmp = path + ".part"
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
            return True
        except Exception as e:
            log(f"snapshot gagal dari {url}: {str(e)[:100]}")
    return False


def pixel_changed(a, b):
    """Count how many of 2304 downscaled pixels differ meaningfully."""
    cmd = ["ffmpeg", "-v", "error", "-i", a, "-i", b,
           "-filter_complex",
           "[0][1]blend=all_mode=difference,scale=64:36,format=gray",
           "-f", "rawvideo", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=20).stdout
    except Exception:
        return None
    if len(out) < 64 * 36:
        return None
    return sum(1 for v in out[:64 * 36] if v > SAVE_PIXEL_DELTA)


def seed_reference():
    """Reference frame for the snapshot de-duplication, from saved history."""
    try:
        import glob
        saved = sorted(glob.glob(os.path.join(OUTDIR, "motion-*.jpg")))
        if saved:
            return saved[-1]
    except Exception:
        pass
    return None


class Detector:
    def __init__(self):
        self.proc = None
        self.W, self.H = W, H
        self.frame_bytes = W * H
        self.last_frame = time.time()
        self.frames = 0
        self.prev = None
        self.recent = collections.deque(maxlen=30)   # baseline of ratios
        self.hits = collections.deque(maxlen=CONFIRM_WINDOW)
        self.strong_hits = collections.deque(maxlen=CONFIRM_WINDOW)
        self.last_event = -1e9
        self.settle_until = 0.0
        self.glitch_until = 0.0
        self.last_good = seed_reference()
        self.evidence_lock = threading.Lock()
        self.ring = None
        self.mask = None          # bytearray, 1 = watched (see zone_mask)
        self.mask_np = None
        self._zones_key = None
        self._zones_checked = 0.0
        self.refresh_zones(force=True)

    def refresh_zones(self, force=False):
        """Pick up zone edits from the panel, checked at most every 3 s."""
        now = time.time()
        if not force and now - self._zones_checked < 3:
            return
        self._zones_checked = now
        try:
            st = os.stat(ZONES_FILE)
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            key = None
        if key == self._zones_key and not force:
            return
        self._zones_key = key
        zones = load_zones() if key else []
        self.mask = zone_mask(zones, self.W, self.H)
        self.mask_np = (np.frombuffer(bytes(self.mask), np.uint8).astype(bool)
                        if (self.mask is not None and np is not None) else None)
        # a new mask changes every ratio: start the baseline and evidence over
        self.recent.clear()
        self.hits.clear()
        self.strong_hits.clear()
        log(f"zona diabaikan: {len(zones)}"
            + (f" ({100 - 100 * sum(self.mask) // len(self.mask)}% frame)" if self.mask else ""))

    # ---------------------------------------------------------------- ffmpeg
    def start(self):
        # ONE decoder feeds both the detector frames and the evidence photo.
        # They used to be two ffmpeg processes on the same relay, each decoding
        # the substream on its own (~15 % of a core apiece, measured).
        os.makedirs(OUTDIR, exist_ok=True)
        # Latency flags, measured against a PTZ move: with only nobuffer +
        # low_delay the evidence photo changed 3.6 s after the motor did; a
        # reader with -probesize 32 -analyzeduration 0 -threads 1 on the same
        # relay saw it after 0.6-1.0 s. Frame-threaded decoding (the default,
        # one frame per thread) and input probing were the difference, and a
        # single thread is plenty for 768x432 at 10 fps.
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
               "-rtsp_transport", "tcp", "-fflags", "nobuffer",
               "-flags", "low_delay", "-probesize", "32", "-analyzeduration", "0",
               "-threads", "1", "-i", RTSP, "-an",
               "-filter_complex",
               f"[0:v]split=2[d][e];[d]scale={W}:{H},format=gray,fps={FPS}[g];"
               + (f"[e]fps={EVIDENCE_FPS},split[e0][e1];"
                  # blur the camera's burned-in EZVIZ logo in evidence photos
                  # (no ONVIF switch for it; cheap at 2 fps)
                  f"[e1]crop=w=iw*{LOGO[2]}:h=ih*{LOGO[3]}:x=iw*{LOGO[0]}:y=ih*{LOGO[1]},"
                  f"boxblur=8:1[lb];[e0][lb]overlay=x=W*{LOGO[0]}:y=H*{LOGO[1]}[j]"
                  if HIDE_LOGO else f"[e]fps={EVIDENCE_FPS}[j]"),
               "-map", "[g]", "-f", "rawvideo", "pipe:1",
               "-map", "[j]", "-q:v", str(EVIDENCE_QUALITY),
               "-f", "image2", "-update", "1", EVIDENCE_JPEG]
        # stderr MUST NOT be a pipe nobody reads. This camera emits a steady
        # stream of "PPS id out of range" warnings; an unread pipe fills (64 kB)
        # and ffmpeg blocks writing to it, stops producing video, and the
        # detector sits on a silent read() forever -- zero frames, no error.
        # That is exactly what happened on the first run of this rewrite.
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
        self.prev = None
        self.last_frame = time.time()
        self.warmup_left = WARMUP_FRAMES
        log(f"decoder started (pid {self.proc.pid}) {W}x{H}@{FPS}fps + bukti {EVIDENCE_FPS} fps")
        # Stall watchdog. read() blocks while ffmpeg is alive but silent (the
        # camera relay can hang without closing), so the old in-loop check
        # could never run -- and it compared last_frame with the time it had
        # just been set to. A separate thread kills the decoder instead, which
        # turns the blocked read() into EOF and a clean reconnect.
        proc = self.proc

        def watch():
            while proc.poll() is None:
                time.sleep(2)
                if time.time() - self.last_frame > STALL_SECS:
                    log(f"decoder diam {STALL_SECS}s, dihentikan untuk menyambung ulang")
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    return
        threading.Thread(target=watch, daemon=True).start()

    def stop(self):
        if not self.proc:
            return
        try:
            self.proc.kill()
            self.proc.wait(timeout=5)
        except Exception:
            pass
        self.proc = None

    # ----------------------------------------------------------- evidence ring
    # The evidence photo ("ring") is now the second output of the detector's
    # own decoder (see start()), so it lives and dies with it. These remain so
    # the shutdown path and the orphan sweep keep working.
    def ring_start(self):
        self._ring_kill_orphans()

    def ring_stop(self):
        pass

    def ring_ok(self):
        try:
            return time.time() - os.path.getmtime(EVIDENCE_JPEG) <= EVIDENCE_MAX_AGE
        except OSError:
            return False

    def _ring_kill_orphans(self):
        """Kill ring muxers left behind by an earlier process.

        A previous version handled SIGTERM by simply being killed, so its ring
        ffmpeg survived and kept writing the very same .latest.jpg. Two muxers
        then ran side by side, each costing ~20% of a core, and nothing reported
        an error because they produced a valid file. This sweeps any leftover
        before starting a new one, so a restart can never double the cost.
        """
        needle = f"-update 1 {EVIDENCE_JPEG}"
        try:
            out = subprocess.run(["ps", "-eo", "pid=,args="],
                                 capture_output=True, text=True,
                                 timeout=10).stdout
        except Exception:
            return
        mine = os.getpid()
        for line in out.splitlines():
            line = line.strip()
            if not line or needle not in line:
                continue
            try:
                pid = int(line.split(None, 1)[0])
            except (ValueError, IndexError):
                continue
            if pid == mine:
                continue
            try:
                os.kill(pid, signal.SIGKILL)
                log(f"ring yatim dibunuh (pid {pid})")
            except OSError:
                pass

    # -------------------------------------------------------------- scoring
    def ratio(self, a, b):
        n = 0
        for x, y in zip(a, b):
            if x - y > DELTA or y - x > DELTA:
                n += 1
        return n / self.frame_bytes

    def ratio_spread(self, a, b):
        """Fraction changed plus the bounding-box fill of the changed pixels.

        The ratio alone cannot separate a real subject from a decoder glitch:
        a HEVC keyframe recovery changes 83 % of the frame for ONE frame, which
        looks exactly like a full-scene pan. Fill can: a glitch or a pan changes
        the whole bounding box, while a person changes a compact, sparse region.

        Returns (fraction, fill) where fill = changed / bounding_box_area.
        """
        W, H = self.W, self.H
        if np is not None:
            # Same arithmetic as the loop below, vectorised: the pure-Python loop
            # cost ~19 % of a core at 10 fps (measured), this costs well under 1 %.
            d = np.abs(np.frombuffer(a, np.uint8).astype(np.int16)
                       - np.frombuffer(b, np.uint8).astype(np.int16)) > DELTA
            if self.mask_np is not None:
                d &= self.mask_np
            n = int(d.sum())
            if n == 0:
                return 0.0, 0.0
            m = d.reshape(H, W)
            rows = np.flatnonzero(m.any(axis=1))
            cols = np.flatnonzero(m.any(axis=0))
            area = (cols[-1] - cols[0] + 1) * (rows[-1] - rows[0] + 1)
            return n / self.frame_bytes, (n / area if area else 0.0)
        n = 0
        xmin, xmax = W, -1
        ymin, ymax = H, -1
        mask = self.mask
        for i, (x, y) in enumerate(zip(a, b)):
            if (x - y > DELTA or y - x > DELTA) and (mask is None or mask[i]):
                n += 1
                px, py = i % W, i // W
                if px < xmin:
                    xmin = px
                if px > xmax:
                    xmax = px
                if py < ymin:
                    ymin = py
                if py > ymax:
                    ymax = py
        if n == 0:
            return 0.0, 0.0
        area = (xmax - xmin + 1) * (ymax - ymin + 1)
        return n / self.frame_bytes, (n / area if area else 0.0)

    def consider(self, r, fill):
        """Decide whether this frame is motion. Returns (fire, reason)."""
        if self.settle_until and time.time() < self.settle_until:
            return False, ""

        # A scene-change / decoder glitch changes the entire bounding box in one
        # frame. Measured on a keyframe recovery: ratio 0.83, fill ~1.0.
        scene_change = r >= SCENE_RATIO and fill >= SCENE_FILL
        if scene_change:
            self.hits.clear()
            self.strong_hits.clear()
            self.glitch_until = time.time() + GLITCH_SECS
            if DEBUG:
                log(f"  scene-change diabaikan r={r:.4f} fill={fill:.2f}")
            return False, ""

        # Right after a glitch the decoder needs time to resync; the measured
        # noise floor was 0.005-0.01 for ~60 s on a fresh connection.
        if time.time() < self.glitch_until:
            return False, ""

        baseline = (sorted(self.recent)[len(self.recent) // 2]
                    if len(self.recent) >= 10 else 0.0)
        strong = (baseline > 0 and r > baseline * RISE_MULT
                  and r > TRIG * 2 and fill >= MIN_FILL)
        weak = r >= TRIG and fill >= MIN_FILL

        self.hits.append(1 if weak else 0)
        self.strong_hits.append(1 if strong else 0)

        n_weak = sum(self.hits)
        n_strong = sum(self.strong_hits)
        if n_weak >= CONFIRM_FRAMES or n_strong >= RISE_FRAMES:
            return True, (f"r={r:.4f} fill={fill:.2f} baseline={baseline:.4f} "
                          f"weak={n_weak}/{CONFIRM_WINDOW} strong={n_strong}")
        return False, ""

    def fire(self, reason):
        """Record an event, OFF the frame-reading thread.

        This used to run inline and it was the real cause of the user's "deteksi
        lambat": fire() waited ~4.0 s for go2rtc's snapshot plus 0.6 s for the
        ffmpeg compare, and during that time no frames were read at all. The
        pixel spike itself arrives within 0.0-0.4 s of the movement (measured),
        so the whole delay was this bookkeeping.

        Now the event is timestamped immediately and the slow work happens in a
        worker thread. COOLDOWN is claimed up front so two frames cannot both
        start a snapshot.
        """
        now = time.time()
        if now - self.last_event < COOLDOWN:
            return
        self.last_event = now
        self.settle_until = now + SETTLE_SECS
        self.hits.clear()
        self.strong_hits.clear()
        log(f"motion terdeteksi ({reason}) -> menyimpan bukti")
        t = threading.Thread(target=self._save_evidence,
                             args=(now, reason), daemon=True)
        t.start()

    def _save_evidence(self, now, reason):
        """Snapshot + de-duplicate + append the event. Runs in its own thread."""
        os.makedirs(OUTDIR, exist_ok=True)
        # A unique temp name per call. Sharing one ".candidate.jpg" broke when
        # two fires overlapped: the second os.replace() found the file already
        # moved away and raised FileNotFoundError, losing the event.
        cand = os.path.join(OUTDIR, f".candidate-{int(now*1000)}-{id(self) % 10000}.jpg")
        t0 = time.time()
        try:
            self._save_evidence_inner(now, reason, cand, t0)
        finally:
            try:
                if os.path.exists(cand):
                    os.unlink(cand)
            except OSError:
                pass

    def _person_check(self, cand, t0):
        """Is there a person? Returns (score, boxes); may replace `cand`.

        The photo at the trigger often shows someone only entering the frame
        (an arm, legs at the edge), so up to PERSON_FRAMES photos are checked,
        ~1 s apart, and the best one becomes the evidence photo. Stops early
        once a frame is unambiguous.
        """
        if person is None:
            return None, [], None
        best, best_boxes, best_path = -1.0, [], cand
        vbest = (0.0, None, [])
        extra = []
        try:
            for k in range(PERSON_FRAMES):
                path = cand
                if k:
                    wait = t0 + k * PERSON_GAP - time.time()
                    if wait > 0:
                        time.sleep(wait)
                    path = cand.replace(".jpg", f"-{k}.jpg")
                    if not grab_snapshot(path):
                        break
                    extra.append(path)
                with _person_lock:
                    if hasattr(person, "detect_all"):
                        found, vfound, _ = person.detect_all(path)
                    else:
                        found, vfound = person.detect(path), []
                if vfound and vfound[0]["score"] > vbest[0]:
                    vbest = (vfound[0]["score"], vfound[0]["label"], vfound)
                score = found[0]["score"] if found else 0.0
                if score >= person.CONF and best < person.CONF:
                    # wake the PTZ tracker now, not after the remaining
                    # photos (~2 s later); it re-detects on fresh frames
                    signal_person([{"box": f["box"], "score": f["score"]} for f in found[:5]])
                if score > best:
                    best, best_boxes, best_path = score, found, path
                if best >= PERSON_SURE:
                    break
        except Exception as e:
            log(f"deteksi orang gagal: {str(e)[:120]}")
            return None, [], None
        if best_path != cand:
            os.replace(best_path, cand)
        for p in extra:
            try:
                os.unlink(p)
            except OSError:
                pass
        return round(max(best, 0.0), 3), best_boxes, vbest

    def _save_evidence_inner(self, now, reason, cand, t0):
        if not grab_snapshot(cand):
            return
        snap_ms = (time.time() - t0) * 1000
        pscore, pboxes, vbest = self._person_check(cand, t0)

        # Serialise: this reads and writes self.last_good.
        with self.evidence_lock:
            # Record how much the scene differs from the last saved photo. This
            # is informational only.
            #
            # It used to be a gate that discarded the event when the difference
            # was small. That was inherited from the old burst design and it was
            # wrong: a camera that pans away and back returns to an identical
            # scene, so 3 of 8 genuine detections were being thrown away. The
            # detection gates themselves are strong enough -- 240 s of idle
            # produced exactly zero events -- so every detected motion is now
            # kept and the number is just recorded.
            changed = None
            if self.last_good and os.path.isfile(self.last_good):
                changed = pixel_changed(self.last_good, cand)

            stamp = datetime.datetime.fromtimestamp(now)
            name = stamp.strftime("motion-%Y%m%d-%H%M%S.jpg")
            path = os.path.join(OUTDIR, name)
            os.replace(cand, path)
            ev = {
                "time": stamp.strftime("%Y-%m-%d %H:%M:%S"),
                "ts": int(now),
                "img": name,
                "changed": changed,
                # How long the evidence photo lagged the actual motion. Useful
                # when judging whether a saved picture shows the trigger.
                "snap_delay_ms": round(snap_ms),
                "detail": reason,
            }
            if pscore is not None:
                # person: best YOLOX score over the checked frames (0 = none)
                ev["person"] = pscore
                ev["boxes"] = [b["box"] for b in pboxes[:5]]
            if vbest is not None:
                # vehicle: best YOLOX vehicle score (0 = none), its label
                ev["vehicle"] = round(vbest[0], 3)
                if vbest[1]:
                    ev["vehicle_label"] = vbest[1]
                    ev["vboxes"] = [b["box"] for b in vbest[2][:5]]
            with open(EVENTS, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(ev) + "\n")
            log(f"motion tersimpan -> {name} (snapshot {snap_ms:.0f} ms, "
                f"piksel berubah {changed}, orang {pscore}, "
                f"kendaraan {ev.get('vehicle_label') or ev.get('vehicle')})")
            trim_events()
            self.last_good = path
        is_person = pscore is not None and pscore >= person.CONF
        is_vehicle = bool(vbest and vbest[1])
        # NOTIFY_ON: person (default) | vehicle | both | all (every motion)
        if is_person and NOTIFY_ON in ("person", "both", "all"):
            notify(path, f"{CAM_LABEL}Orang terdeteksi {ev['time']}")
        elif is_vehicle and NOTIFY_ON in ("vehicle", "both", "all"):
            notify(path, f"{CAM_LABEL}Kendaraan terdeteksi ({vbest[1]}) {ev['time']}")
        elif NOTIFY_ON == "all" or pscore is None:
            notify(path, f"{CAM_LABEL}Gerakan terdeteksi {ev['time']}")

    # ------------------------------------------------------------------ run
    def run_once(self):
        """Consume frames until the decoder dies or wedges."""
        self.start()
        stall_check = time.time()
        dbg_second = time.time()
        dbg_max = 0.0
        dbg_fill = 0.0
        while True:
            buf = self.proc.stdout.read(self.frame_bytes)
            if len(buf) < self.frame_bytes:
                return "eof"
            now = time.time()
            self.last_frame = now
            self.frames += 1

            self.refresh_zones()
            if self.prev is not None:
                r, fill = self.ratio_spread(self.prev, buf)
                if self.warmup_left > 0:
                    # First frames of a fresh connection are not real motion.
                    self.warmup_left -= 1
                    self.prev = buf
                    continue
                if ptz_busy():
                    # The camera itself is turning: the whole picture moves.
                    # Forget the evidence gathered so far and do not let the
                    # pan into the baseline either.
                    self.hits.clear()
                    self.strong_hits.clear()
                    self.ptz_quiet = True
                    self.prev = buf
                    continue
                if getattr(self, "ptz_quiet", False):
                    self.ptz_quiet = False
                    self.warmup_left = 2     # first frames after the stop
                self.recent.append(r)
                if DEBUG:
                    if r > dbg_max:
                        dbg_max = r
                        dbg_fill = fill
                fire, reason = self.consider(r, fill)
                if fire:
                    self.fire(reason)
            self.prev = buf

            if now - dbg_second >= 1.0:
                if DEBUG and self.recent:
                    base = sorted(self.recent)[len(self.recent) // 2]
                    log(f"  max ratio 1s = {dbg_max:.4f} fill={dbg_fill:.2f} "
                        f"baseline={base:.4f}")
                dbg_second = now
                dbg_max = 0.0
                dbg_fill = 0.0

            if now - stall_check > 2:
                stall_check = now
                if now - self.last_frame > STALL_SECS:
                    return "wedge"

    def loop(self):
        os.makedirs(OUTDIR, exist_ok=True)
        log(f"detector starting [{CAM['id']}]: {RTSP} {W}x{H}@{FPS}fps "
            f"trig={TRIG} confirm={CONFIRM_FRAMES} cooldown={COOLDOWN}s")
        log("deteksi orang: " + (f"aktif ({os.path.basename(person.MODEL)}, ambang {person.CONF}, "
                                 f"{PERSON_FRAMES} foto)" if person else "nonaktif (onnxruntime/model tidak ada)"))
        if self.last_good:
            log(f"frame pembanding: {os.path.basename(self.last_good)}")
        self.ring_start()
        while True:
            try:
                why = self.run_once()
                self.stop()
                log(f"decoder berhenti ({why}) setelah {self.frames} frame, "
                    f"menyambung ulang")
            except Exception as e:
                log(f"decoder error: {str(e)[:140]}")
                self.stop()
            # The ring holds its own camera-relay connection and can outlive a
            # detector reconnect, but restart it if it died so evidence never
            # silently falls back to the slow path.
            if not self.ring_ok():
                try:
                    self.ring_start()
                except Exception as e:
                    log(f"ring restart gagal: {str(e)[:120]}")
            self.frames = 0
            time.sleep(1)


def main():
    d = Detector()

    # systemd stops us with SIGTERM, which does NOT raise KeyboardInterrupt and
    # does NOT run the finally block if we let the default handler kill us. The
    # ring ffmpeg is a child process, so every restart used to leave an orphan
    # writing the same .latest.jpg -- two muxers, ~20% of a core each, doubling
    # the ring cost for nothing. Measured: two ring processes alive at once.
    def terminate(signum, frame):
        d.ring_stop()
        d.stop()
        os._exit(0)

    signal.signal(signal.SIGTERM, terminate)
    try:
        d.loop()
    except KeyboardInterrupt:
        pass
    finally:
        d.ring_stop()
        d.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
