#!/usr/bin/env python3
"""PTZ daemon for the Ezviz CS-H6C: ONVIF over the LAN, run over a unix socket.

Two separate problems were fixed here.

1. Latency. The old path was a one-shot script that imported pyezviz, logged in
   to the Ezviz cloud and sent one command, every time a button was pressed:

       import pyezviz   1.19 s
       login()          1.87 s
       PTZ START        0.13 s
       PTZ STOP         0.13 s

   Only 0.26 s of that was the camera command; the motor started moving ~3.2 s
   after the click. Now the daemon holds a discovered ONVIF session and a move
   costs one HTTP round trip on the LAN (~15 ms).

2. It did not move at all. The cloud API answers meta.code=200 to every command
   while the picture stays identical, and rejects CENTER with code 4. ONVIF does
   move it. See ptz_onvif.py for the evidence and for the SpaceNotSupported trap
   that made ContinuousMove look broken.

Protocol: one line of JSON per request on the unix socket.

    {"cmd": "move", "dir": "left", "speed": 5, "ms": 400}
        Start the motor, auto-stop after ms. Returns immediately.
    {"cmd": "move", "dir": "left", "hold": true}
        Start the motor and leave it running (panel press-and-hold).
    {"cmd": "stop"}
    {"cmd": "home"}          drive back to the saved "front" view, by picture
    {"cmd": "home/save"}     save the current view as "front"
    {"cmd": "home/status"}   how far from "front", and whether it is saved
    {"cmd": "home/clear"}    forget the saved view
    {"cmd": "center"}        legacy alias for home (GotoHomePosition is a no-op)
    {"cmd": "status"}
    {"cmd": "ping"}

Why home is picture-driven: this camera has no absolute position of any kind.
It advertises velocity spaces only, rejects AbsoluteMove, reports no Position in
GetStatus, and its own preset does not land (six calls in a row left the view
0.38-0.50 different from the saved one, oscillating). What it does have is a
precise motor, so "look forward" is closed-loop on the image instead.

Auto-stop matters: if a STOP is lost mid-network-twitch the camera would pan
into its end stop and sit there.
"""
import base64
import json
import os
import shutil
import socketserver
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cams  # noqa: E402
import ptz_onvif  # noqa: E402

# One daemon per camera: $CAM_ID (cctv-ptzd@<id>), else the first camera --
# the original cctv-ptzd. Its socket, saved "front", tracking switch and
# frame source all follow from it (cams.py).
CAM = cams.get()
STATE_DIR = CAM["state_dir"]
SOCK = os.environ.get("PTZ_SOCK", CAM["ptz_sock"])
SPEED_MAX = 7.0
# A hold is force-stopped after this even if the release never arrives.
HOLD_MAX_MS = 60000
# A hold lasts this long unless the panel renews it (it does every ~0.8 s).
HOLD_LEASE_MS = 2500
# a move that shifted the picture by no more than this many pixels (of 160x90)
# "did nothing": the motor is at a limit
NO_EFFECT_PX = 1
# A timed move is capped lower: nobody means to pan for more than this in one tap.
MAX_MOVE_MS = 8000
# The camera stops a ContinuousMove on its own after a moment (measured: a single
# hold dropped to IDLE at 0.6 s, 6.4 s and 8.2 s while the button was still
# down). Re-sending the same ContinuousMove keeps it running, which is what makes
# press-and-hold feel continuous instead of stuttering.
#
# The V380 (macro-video firmware) needs this far more: one ContinuousMove
# barely moves it (2 px of 160, measured 30 Nov), re-sent every 0.5 s it
# moves jerkily and then keeps going ~2 s after a Stop, and only re-sent
# every 0.25 s does it pan smoothly (~0.43 of the frame per second, whatever
# the speed value) and stop when told. So the interval is per camera, and
# PTZ_TIMED_KEEPALIVE=1 makes timed moves (taps, tracking steps, the "Depan"
# replay) re-send too instead of sending one command and a Stop.
HOLD_KEEPALIVE_S = float(os.environ.get("PTZ_HOLD_KEEPALIVE_S", "0.5"))
TIMED_KEEPALIVE = os.environ.get("PTZ_TIMED_KEEPALIVE", "0") == "1"
RECONNECT_SECS = 5.0

# ---------------------------------------------------------------- home lock
# This camera reports no absolute position (velocity spaces only, AbsoluteMove
# rejected, GetStatus without Position), and neither GotoHomePosition nor
# GotoPreset actually lands. "Look forward" is therefore done by measuring the
# picture and steering on it, which needs these knobs.
HOME_FILE = os.environ.get("PTZ_HOME_FILE", os.path.join(STATE_DIR, "ptz_home.json"))
HOME_CURRENT = os.environ.get("PTZ_HOME_CURRENT", os.path.join(CAM["motion_dir"], ".latest.jpg"))
HOME_TMP = os.environ.get("PTZ_HOME_TMP", f"/tmp/.ptz_home_cur-{CAM['id']}.jpg")
HOME_W, HOME_H = 160, 90
HOME_DELTA = 18          # pixel counts as changed above this grey difference
# Fraction of pixels allowed to differ while still counting as "on target".
# Calibrated on this camera: identical frame 0.000, one 125 ms nudge 0.28, one
# 250 ms nudge 0.57, a full pan 0.84. So 0.10 is "visually the same view" and
# the ratio only behaves as a gradient below roughly 0.5.
HOME_TOL = float(os.environ.get("PTZ_HOME_TOL", "0.15"))
# A polish step must improve the ratio by at least this much to be kept.
HOME_GAIN = float(os.environ.get("PTZ_HOME_GAIN", "0.03"))
# The polish starts LARGE and halves. A large step gives an unambiguous "worse"
# when it goes the wrong way; a 125 ms step is under the motor's ~130 ms dead
# time and often produces no detectable change at all, which stalls the search.
HOME_STEP_START = int(os.environ.get("PTZ_HOME_STEP_START", "700"))
HOME_MIN_STEP = int(os.environ.get("PTZ_HOME_MIN_STEP", "150"))
HOME_SPEED = float(os.environ.get("PTZ_HOME_SPEED", "5"))
# The ring image lags the motor by ~2.4 s (measured), so never sample faster.
HOME_SETTLE = float(os.environ.get("PTZ_HOME_SETTLE", "2.7"))
HOME_MAX_ITER = int(os.environ.get("PTZ_HOME_MAX_ITER", "24"))

# The motion detector reads this to ignore frames while the camera itself
# turns (a pan moves the whole picture and used to be saved as "motion"). The
# value is the time until which the picture is still moving: motor time plus
# the ~2.4 s the ring image lags the motor (measured).
BUSY_FILE = os.environ.get("PTZ_BUSY_FILE", os.path.join(os.path.dirname(SOCK), "busy_until"))
IMAGE_LAG = 3.0

try:
    import numpy as np
except ImportError:      # pragma: no cover
    np = None


def mark_busy(seconds=0.0):
    try:
        tmp = BUSY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(f"{time.time() + seconds + IMAGE_LAG:.2f}")
        os.replace(tmp, BUSY_FILE)
    except OSError:
        pass


class Aborted(Exception):
    """home() was cancelled by a stop."""


# ---------------------------------------------------------------- tracking
# "Ikuti orang": turn towards a person the detector found. What the numbers
# allow on this camera (tools/ptz_calib.py, measured):
#   * the evidence photo trails the motor by ~3.2-3.7 s, and a person check
#     costs ~1.5 s, so a correction can be made every ~4-5 s -- a slow
#     follow, not smooth tracking;
#   * one frame width of pan is ~3400 ms at speed 5 (0.093 px/ms on 320 px).
# Each step re-centres the person by a fraction (GAIN < 1) so a moving person
# is not overshot, and the next step waits for the picture to show the move.
TRACK_FILE = os.environ.get("PTZ_TRACK_FILE", os.path.join(STATE_DIR, "ptz_track.json"))
SEEN_FILE = os.environ.get("PTZ_SEEN_FILE", os.path.join(os.path.dirname(SOCK), "person_seen"))
TRACK_TMP = f"/tmp/.ptz_track-{CAM['id']}.jpg"
# The evidence JPEG trails the motor by 1.2-3.6 s, but a dedicated
# low-latency reader on the same relay sees a move after ~0.6 s (measured),
# so the tracker reads its own frames (FrameReader) and waits only this long
# after a move: dead time + reader lag + a margin for the motor to stop.
TRACK_LAG = 1.3
TRACK_SRC = os.environ.get("PTZ_TRACK_SRC", f"rtsp://127.0.0.1:8554/{CAM['streams']['sd']}")
TRACK_W, TRACK_H = 416, 234      # the 16:9 substream scaled to the model
TRACK_FPS = 5
READER_LINGER = 90               # s to keep the reader open after a session
# Motor speed differs per camera model, so these are per-camera settings
# (PTZ_TRACK_FULL_PAN_MS etc. in the camera's env file). Defaults: the H6C.
TRACK_FULL_PAN_MS = int(os.environ.get("PTZ_TRACK_FULL_PAN_MS", "3400"))   # ms for one frame width
TRACK_FULL_TILT_MS = int(os.environ.get("PTZ_TRACK_FULL_TILT_MS", "1900"))  # same rate, 16:9
TRACK_GAIN = 0.7
TRACK_DEAD_X = 0.15        # |offset| from centre that needs no move (of width)
TRACK_DEAD_Y = 0.25
TRACK_MIN_MS = 200                                   # <~130 ms is dead time (README #20/#23)
TRACK_MAX_MS = int(os.environ.get("PTZ_TRACK_MAX_MS", "1500"))
# "step": turn a computed amount, stop, look again (fast motor: the H6C).
# "continuous": keep turning while re-detecting, stop when centred (slow
# motor: the V380). See _track_follow.
TRACK_MODE = os.environ.get("PTZ_TRACK_MODE", "step")
TRACK_SPEED = float(os.environ.get("PTZ_TRACK_SPEED", "5"))
TRACK_CHECK_S = 0.3        # continuous: between checks while turning
TRACK_STOP_X = 0.07        # continuous: stop once this close to the centre
TRACK_STOP_Y = 0.12
TRACK_RUN_MAX_S = 15.0     # continuous: re-plan after this long in one direction
TRACK_RUN_LOST_S = 1.2     # continuous: stop when the person is gone this long
TRACK_SETTLE_S = 0.8       # continuous: let the picture catch up after a stop
# continuous: how old the picture a decision is made on really is (reader
# lag ~0.6 s + detection ~0.3 s + the check interval). The stop is decided on
# where the person WILL be after this long, from how fast they moved across
# the picture during the run. Deciding on where they were made the V380
# swing left-right for a minute (30 Nov 14:17-14:19): it stopped at x=0.42,
# kept turning ~0.2 of the frame, and the next look said "go back".
#
# Second round, same afternoon (14:33): with a 1.0 s lead it still swung,
# every 4-6 s. After the stop decision the picture kept moving 0.2-0.3 of
# the frame (~1.5 s of motor), and the rate itself was measured too low
# (0.10/s against ~0.17/s) because the first ~0.7 s of a run -- the motor
# turning but the picture not yet showing it -- was counted. Now: samples
# from that first TRACK_VIS_S are not used for the rate; until there are
# usable ones the known motor speed (PTZ_TRACK_FULL_*_MS) stands in; the
# lead is 1.5 s; and damping covers 8 s.
TRACK_LEAD_S = float(os.environ.get("PTZ_TRACK_LEAD_S", "1.5"))
TRACK_VIS_S = 0.7          # continuous: a run's first picture change shows after this
TRACK_REVERSE_S = 8.0      # continuous: after a stop, turning back...
TRACK_REVERSE_X = 0.28     # ...needs the person this far off-centre (damping)
TRACK_REVERSE_Y = 0.34
TRACK_LOST_S = 6.0         # s without a person end a session
TRACK_CONF = float(os.environ.get("PTZ_TRACK_CONF", "0.40"))   # to MOVE the camera
TRACK_MAX_AREA = 0.5       # a "person" covering half the frame is not one to follow
TRACK_NO_EFFECT = 0.03     # target moved less than this after a move: no effect
MANUAL_PAUSE = 45          # s: any button press from a person wins over tracking
try:
    import person as person_det
    if not person_det.available():
        person_det = None
except Exception:          # pragma: no cover
    person_det = None


def track_cfg():
    d = {"enabled": False, "return_after": 120}
    try:
        with open(TRACK_FILE, "r", encoding="utf-8") as fh:
            d.update(json.load(fh))
    except (OSError, ValueError):
        pass
    return d


def track_cfg_save(**kw):
    d = track_cfg()
    d.update(kw)
    tmp = TRACK_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(d, fh)
    os.replace(tmp, TRACK_FILE)
    return d


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


class Ptz:
    def __init__(self):
        self.client = None
        self.error = None
        self.lock = threading.Lock()      # serialises SOAP calls
        self.timer = None                 # pending auto-stop
        self.started_at = 0.0
        self.direction = None
        # Every move since 'front' was saved, so home can mirror it exactly.
        # Persisted next to the saved view, so a daemon restart no longer
        # forgets how to get back (README: "kalau cctv-ptzd di-restart,
        # catatan gerakan hilang").
        self.ledger = self._ledger_load()
        # bottom tilt limit, relative to front in ledger ms (None = not seen yet)
        self.tilt_floor = self._home_data().get("tilt_floor")
        self.held = None
        self.keepalive = None
        self.measuring = False     # pauses the hold keep-alive during home()
        self.homing = False        # home() running: arrows are refused
        self.abort = False         # a stop during home() cancels it
        self.manual_at = 0.0       # last press by a person (pauses tracking)
        self.tracking = False      # a follow session is running
        self.track_moved = False   # tracking turned the camera since "front"
        self.track_last_person = 0.0
        self.track_target = None
        self.track_last_move = None
        self.track_blocked = set()
        self.last_move_end = 0.0  # when the last manual move stopped

    # ------------------------------------------------------------- session
    def ensure(self):
        with self.lock:
            if self.client is not None:
                return self.client
            c = ptz_onvif.Onvif()
            info = c.discover()
            self.client = c
            self.error = None
            log(f"ONVIF siap: ptz={info['ptz']} profile={info['profile']}")
            return c

    def drop(self, why):
        log(f"sesi ONVIF dibuang ({why}), akan discovery ulang")
        self.client = None
        self.error = why

    def call(self, fn, *a, **kw):
        """Run one ONVIF call, rediscovering once if the session went stale."""
        for attempt in (1, 2):
            try:
                c = self.ensure()
                with self.lock:
                    return fn(c, *a, **kw)
            except ptz_onvif.OnvifError as e:
                if attempt == 1:
                    self.drop(str(e)[:120])
                    continue
                self.error = str(e)[:200]
                raise
        raise RuntimeError("unreachable")

    # ------------------------------------------------------------ stopping
    def _cancel_timer(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None

    def _arm(self, ms):
        self._cancel_timer()

        def fire():
            self.timer = None
            if self.held:
                # A hold whose lease ran out: the panel stopped renewing it
                # (button released without a stop arriving, tab closed,
                # network gone). This used to stop the motor ONCE and leave
                # the keep-alive thread re-sending the move every 0.5 s for
                # ever -- the camera kept pushing in the last direction.
                log("hold: sewa habis, berhenti")
                self.stop()
                return
            self._keepalive_stop()          # a timed move's re-sends (TIMED_KEEPALIVE)
            try:
                self.call(lambda c: c.stop())
                log("auto-stop")
            except Exception as e:
                log(f"auto-stop gagal: {str(e)[:120]}")
        t = threading.Timer(max(0.05, ms / 1000.0), fire)
        t.daemon = True
        self.timer = t
        t.start()

    def _keepalive_start(self, direction, speed):
        """Re-send the move while the button is held.

        The camera ends a ContinuousMove by itself after a short while -- a single
        hold measured IDLE at 0.6 s, 6.4 s and 8.2 s with the button still down,
        which is exactly the stutter the user sees. Re-sending the same velocity
        restarts motion without a visible jump, so the pan continues.
        """
        self._keepalive_stop()
        stop = threading.Event()
        self.keepalive = stop

        def run():
            while not stop.wait(HOLD_KEEPALIVE_S):
                if not self.measuring:
                    mark_busy(HOLD_KEEPALIVE_S * 2)
                    try:
                        self.call(lambda c: c.move_dir(direction, speed))
                    except Exception:
                        pass
        t = threading.Thread(target=run, daemon=True)
        t.start()

    def _keepalive_stop(self):
        ka = getattr(self, "keepalive", None)
        if ka is not None:
            ka.set()
            self.keepalive = None

    def stop(self):
        if self.homing:
            # cancel "menuju depan"; home() notices between steps
            self.abort = True
        self._cancel_timer()
        self._keepalive_stop()
        mark_busy(0)
        self.last_move_end = time.time()
        # A hold's duration is only known now: log what it actually travelled
        # -- if it travelled at all (see _check_effect).
        held = getattr(self, "held", None)
        if held:
            self.held = None
            direction, t0, before = held
            ms = int((time.time() - t0) * 1000)
            idx = len(self.ledger)
            self._ledger_add(direction, ms)
            if len(self.ledger) > idx:
                threading.Thread(target=self._check_effect,
                                 args=(idx, self.ledger[idx], before), daemon=True).start()
        err = None
        for _ in range(2):
            try:
                self.call(lambda c: c.stop())
                self.direction = None
                return {"ok": True, "stopped": True}
            except Exception as e:
                err = str(e)[:160]
        return {"ok": False, "error": err}

    def _check_effect(self, idx, entry, before):
        """Drop a ledger entry whose move did not change the picture.

        This camera sits at its bottom tilt limit, so "down" is usually a
        no-op -- but the hold's duration was still logged, and "Depan" (or
        tracking's return to front) replayed it as the same time of tilt UP:
        the camera was pushed up out of a position it never left. Compare the
        picture before the press with the picture once the ring photo has
        caught up (~3.5 s, README #37); unchanged = nothing moved.
        """
        if before is None:
            log(f"ledger: {entry} dicatat tanpa cek (gambar awal tidak ada / belum stabil)")
            return
        # The ring photo trails the motor by up to ~3.6 s, plus the move's own
        # length: reading it after 4 s took a real 1 s move back down as "no
        # shift" (measured dy=1 instead of ~-17). Wait it out, then insist on
        # two photos that agree.
        time.sleep(6.0)
        after = self._settled_gray(min_s=0.0, max_s=4.0)
        if after is None:
            return
        # Whole-picture SHIFT, not "how many pixels changed": a person moving in
        # the room changed 7.6 % of the pixels during a down-press at the
        # limit (measured), which a ratio test reads as "it moved". A motor
        # move shifts everything; a person does not shift the scene.
        dx, dy = self._shift(before, after)
        # either axis: on this mount a tilt also shifts the picture sideways
        # (measured: up -> dx=-9 dy=6, back down -> dx=8 dy=0)
        moved = max(abs(dx), abs(dy))
        log(f"ledger: cek {entry}: geser dx={dx} dy={dy}")
        if moved <= NO_EFFECT_PX and idx < len(self.ledger) and self.ledger[idx] == entry:
            del self.ledger[idx]
            self._ledger_save()
            log(f"ledger: {entry} tidak mengubah gambar (batas motor), tidak dicatat")
            if entry[0] == "tilt" and entry[1] < 0:
                self._set_floor()

    @staticmethod
    def _shift(a, b):
        """(dx, dy) pixels the scene moved from a to b (phase correlation)."""
        if np is None:
            return (0, 0) if Ptz._ratio(a, b) < 0.03 else (99, 99)
        A = np.frombuffer(a, np.uint8).reshape(HOME_H, HOME_W).astype(np.float32)
        B = np.frombuffer(b, np.uint8).reshape(HOME_H, HOME_W).astype(np.float32)
        win = np.outer(np.hanning(HOME_H), np.hanning(HOME_W))
        fa = np.fft.fft2((A - A.mean()) * win)
        fb = np.fft.fft2((B - B.mean()) * win)
        r = fb * np.conj(fa)
        r /= np.abs(r) + 1e-9
        c = np.real(np.fft.ifft2(r))
        y, x = np.unravel_index(int(np.argmax(c)), c.shape)
        dy = y - HOME_H if y > HOME_H // 2 else y
        dx = x - HOME_W if x > HOME_W // 2 else x
        return int(dx), int(dy)

    def _grab_before(self, box):
        # The "before" picture is only trustworthy if the previous move has
        # had time to show in the ring photo; otherwise do not judge at all
        # (keeping a real move is safer than dropping it).
        if time.time() - self.last_move_end < 6.0:
            box["img"] = None
            return
        box["img"] = self._grab_gray(timeout_s=2.0)

    def center(self):
        """Deprecated shim. GotoHomePosition is a no-op on this camera."""
        r = self.home()
        r["note"] = ("GotoHomePosition tidak menggerakkan kamera ini "
                     "(HomeSupported=false); 'center' sekarang memakai home/")
        return r

    # ------------------------------------------------------------- home lock
    # Two measured facts shape everything below.
    #
    # 1. The pixel-difference ratio is a CLIFF, not a ramp:
    #        identical view     0.000
    #        125 ms of pan      0.28
    #        250 ms of pan      0.57
    #        750 ms or more     0.80   <- SATURATES
    #    So it answers "is this the same view?" and locally "closer or further",
    #    but it cannot tell you anything about distance once you are more than
    #    about fifteen degrees away. Every greedy climb I wrote stalled at 0.80
    #    because from there every direction measures identically.
    #
    # 2. The motor is very precise RELATIVELY. Equal and opposite moves cancel:
    #    right 2000 then left 2000 returned to 0.0015-0.30 depending on direction,
    #    and a 20-step walk reversed 20 steps came back to the same place. What
    #    is missing on this camera is an absolute origin, not accuracy.
    #
    # Therefore: remember every move (the daemon already sees them all), replay
    # the mirror image in reverse when asked to go home, then polish greedily --
    # the replay lands within roughly one 125 ms nudge, which is inside the band
    # where the ratio still has a gradient.
    #
    # Do NOT use GotoPreset as the coarse step: measured on this camera it drags
    # a far view only halfway (0.82 -> 0.41) and never lands, and the preset
    # often does not survive an ONVIF session drop (GetPresets came back empty).
    def _grab_gray(self, timeout_s=6.0):
        """Latest ring frame as a small grayscale thumbnail, or None.

        One ffmpeg invocation per call is not free on this box (load is already
        ~5 with the live transcoder), but decoding the JPEG any other way needs
        a library that is not installed.
        """
        import subprocess
        t_end = time.time() + timeout_s
        while time.time() < t_end:
            try:
                shutil.copyfile(HOME_CURRENT, HOME_TMP)
                out = subprocess.run(
                    ["ffmpeg", "-v", "error", "-i", HOME_TMP,
                     "-vf", f"scale={HOME_W}:{HOME_H},format=gray",
                     "-f", "rawvideo", "-"],
                    capture_output=True, timeout=15).stdout
                if len(out) >= HOME_W * HOME_H:
                    return out[:HOME_W * HOME_H]
            except (OSError, subprocess.SubprocessError):
                pass
            time.sleep(0.1)
        return None

    @staticmethod
    def _ratio(a, b):
        """Fraction of pixels that differ by more than HOME_DELTA."""
        if not a or not b:
            return 1.0
        if np is not None and len(a) == len(b):
            d = np.abs(np.frombuffer(a, np.uint8).astype(np.int16)
                       - np.frombuffer(b, np.uint8).astype(np.int16))
            return float((d > HOME_DELTA).sum()) / float(len(a))
        n = 0
        for x, y in zip(a, b):
            if abs(x - y) > HOME_DELTA:
                n += 1
        return n / float(len(a))

    def _settled_gray(self, min_s=HOME_SETTLE, max_s=None):
        """Grab a frame once the picture has stopped changing.

        The ring image lags the motor by about 2.4 s (measured: after a 1500 ms
        pan the frame kept changing until t=4.2 s). Capturing on a fixed timer
        is what corrupted most of the numbers in this investigation, so wait for
        two consecutive frames to agree instead.
        """
        if max_s is None:
            max_s = min_s + 6.0
        t_wait = time.time() + min_s
        while time.time() < t_wait:
            if self.abort:
                raise Aborted()
            time.sleep(0.1)
        prev = self._grab_gray()
        t0 = time.time()
        while time.time() - t0 < max_s:
            if self.abort:
                raise Aborted()
            time.sleep(0.35)
            cur = self._grab_gray()
            if prev is not None and cur is not None \
                    and self._ratio(prev, cur) < 0.004:
                return cur
            prev = cur
        return prev

    def _wait_motor(self, max_s=25.0, quiet=0.6):
        """Wait for the motor to finish travelling."""
        t0 = time.time()
        idle = 0.0
        while time.time() - t0 < max_s:
            try:
                st = self.call(lambda c: c.status())
            except Exception:
                return
            if st == "MOVING":
                idle = 0.0
            else:
                idle += 0.1
                if idle >= quiet:
                    return
            time.sleep(0.1)

    # ---- day / night references ---------------------------------------
    # The picture-difference ratio only means something between pictures of
    # the same kind. At night the camera switches to IR (black and white), and
    # a daytime colour reference compared with it is noise: on 29 Nov 22:31
    # the polish "improved" a meaningless ratio and walked the camera off to
    # 0.62. So a reference is kept per mode, and a mode without one never
    # polishes -- it relies on the ledger replay, then learns the reference.
    @staticmethod
    def picture_mode():
        """'night' for the camera's IR picture, 'day' otherwise."""
        import subprocess
        try:
            shutil.copyfile(HOME_CURRENT, HOME_TMP)
            raw = subprocess.run(["ffmpeg", "-v", "error", "-i", HOME_TMP, "-vf", "scale=32:18",
                                  "-pix_fmt", "rgb24", "-f", "rawvideo", "-"],
                                 capture_output=True, timeout=10).stdout[:32 * 18 * 3]
            if len(raw) < 32 * 18 * 3:
                return "day"
            if np is not None:
                a = np.frombuffer(raw, np.uint8).reshape(-1, 3).astype(np.int16)
                c = float((np.abs(a[:, 0] - a[:, 1]) + np.abs(a[:, 1] - a[:, 2])).mean())
            else:
                c = sum(abs(raw[i] - raw[i + 1]) + abs(raw[i + 1] - raw[i + 2])
                        for i in range(0, len(raw), 3)) / (len(raw) / 3)
            return "night" if c < 6.0 else "day"
        except Exception:
            return "day"

    @staticmethod
    def _home_data():
        try:
            with open(HOME_FILE, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            return {}

    def _home_write(self, d):
        tmp = HOME_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        os.replace(tmp, HOME_FILE)

    def home_save(self):
        """Store the current view as the 'depan' reference (for this mode)."""
        img = self._grab_gray()
        if img is None:
            return {"ok": False, "error": "tidak bisa membaca gambar kamera"}
        mode = self.picture_mode()
        keep = self._home_data()
        b64 = base64.b64encode(img).decode("ascii")
        # a new 'front' invalidates the other mode's reference: it may have
        # been taken at a different position
        keep["refs"] = {mode: b64}
        keep["image"] = b64                      # older readers
        keep["saved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        keep["w"], keep["h"] = HOME_W, HOME_H
        keep["ledger"] = []
        keep.pop("tilt_floor", None)   # relative to the old front
        self.tilt_floor = None
        self._home_write(keep)
        # 'front' is wherever the camera is right now, so the move history
        # before this moment is irrelevant to getting back here.
        self.ledger = []
        other = "malam" if mode == "day" else "siang"
        return {"ok": True, "saved_at": keep["saved_at"], "mode": mode,
                "note": f"posisi sekarang disimpan sebagai 'depan' ({'siang' if mode == 'day' else 'malam'}); "
                        f"acuan {other} dipelajari otomatis saat Depan dipakai"}

    def _home_ref(self, mode=None):
        """(ref bytes or None, saved_at, mode, any_ref_saved)."""
        d = self._home_data()
        if mode is None:
            mode = self.picture_mode()
        refs = d.get("refs")
        if refs is None and d.get("image"):
            refs = {"day": d["image"]}           # saved before day/night refs
        refs = refs or {}
        b = refs.get(mode)
        img = None
        if b:
            try:
                raw = base64.b64decode(b)
                if len(raw) >= HOME_W * HOME_H:
                    img = raw[:HOME_W * HOME_H]
            except Exception:
                img = None
        return img, d.get("saved_at"), mode, bool(refs)

    def _learn_ref(self, mode):
        """After a replay landed on 'front', keep this picture for `mode`."""
        img = self._settled_gray(min_s=HOME_SETTLE)
        if img is None:
            return False
        d = self._home_data()
        refs = d.get("refs") or ({"day": d["image"]} if d.get("image") else {})
        refs[mode] = base64.b64encode(img).decode("ascii")
        d["refs"] = refs
        self._home_write(d)
        log(f"home: acuan {mode} dipelajari dari posisi depan")
        return True

    def home_status(self):
        img, saved, mode, any_ref = self._home_ref()
        if not any_ref:
            return {"ok": True, "saved": False,
                    "hint": "belum ada posisi 'depan'; tekan Simpan depan"}
        if img is None:
            return {"ok": True, "saved": True, "saved_at": saved, "mode": mode,
                    "ratio": None, "at_home": None,
                    "note": f"acuan {'malam' if mode == 'night' else 'siang'} belum ada"}
        cur = self._grab_gray()
        r = self._ratio(img, cur)
        return {"ok": True, "saved": True, "saved_at": saved, "mode": mode,
                "ratio": round(r, 4), "at_home": r < HOME_TOL}

    @staticmethod
    def _ledger_load():
        try:
            with open(HOME_FILE, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            return [(str(a), int(ms)) for a, ms in d.get("ledger", [])]
        except Exception:
            return []

    def _ledger_save(self):
        """Write the ledger into HOME_FILE (atomically), keeping the image."""
        try:
            d = {}
            if os.path.exists(HOME_FILE):
                with open(HOME_FILE, "r", encoding="utf-8") as fh:
                    d = json.load(fh)
            d["ledger"] = self.ledger
            tmp = HOME_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(d, fh)
            os.replace(tmp, HOME_FILE)
        except Exception as e:
            log(f"ledger tidak tersimpan: {str(e)[:100]}")

    def _ledger_reset(self):
        self.ledger = []
        self._ledger_save()

    def _tilt_pos(self):
        """Tilt relative to 'front' in ms of motor time (sum of the ledger)."""
        return sum(ms for axis, ms in self.ledger if axis == "tilt")

    def _ledger_add(self, direction, ms):
        """Record one move so it can be undone exactly later.

        A press's DURATION is not its travel near a limit: measured, a 1.6 s
        "down" that hit the bottom after ~3 px was logged as 1.6 s, and the
        replay then tilted the camera UP by that much. Once the bottom has
        been seen (tilt_floor, see _check_effect), a down move is recorded
        only as far as the floor.
        """
        sign = {"left": -1, "right": 1, "up": 1, "down": -1}.get(direction)
        if sign is None or ms <= 0:
            return
        axis = "pan" if direction in ("left", "right") else "tilt"
        ms = int(ms)
        if direction == "down" and self.tilt_floor is not None:
            room = self._tilt_pos() - self.tilt_floor
            if ms > room:
                log(f"ledger: turun {ms} ms dipotong ke {max(0, room)} ms (lantai tilt)")
            ms = max(0, min(ms, room))
            if ms == 0:
                return
        self.ledger.append((axis, sign * ms))
        self._ledger_save()

    def _set_floor(self):
        """We are at the bottom tilt limit right now."""
        self.tilt_floor = self._tilt_pos()
        d = self._home_data()
        d["tilt_floor"] = self.tilt_floor
        self._home_write(d)
        log(f"ledger: lantai tilt = {self.tilt_floor} ms dari depan")

    def _replay_inverse(self, speed=HOME_SPEED):
        """Undo the recorded moves by mirroring them in reverse order.

        Mirroring rather than summing matters: a single computed reverse move
        drifts, because each ONVIF move has ~130 ms of dead time before the
        motor starts and a different travel time through the gear slack. Two
        moves of the SAME duration share the same dead time, so they cancel --
        which is exactly what "right N then left N returns to 0.005 of the
        starting view" measured.
        """
        entries = list(self.ledger)
        self._ledger_reset()
        return self._mirror(entries, speed)

    def _undo_since(self, mark, speed=HOME_SPEED):
        """Mirror only the ledger entries added at or after `mark`."""
        entries = self.ledger[mark:]
        del self.ledger[mark:]
        self._ledger_save()
        return self._mirror(entries, speed)

    def _mirror(self, entries, speed=HOME_SPEED):
        """Mirror `entries` newest first; on failure put back what is left.

        The ledger used to be cleared BEFORE the replay, so an ONVIF timeout
        halfway (seen: "home: replay gagal (URLError ... timed out)") threw
        away the rest of the history and the next "Depan" could not get back.
        Entries not yet mirrored are now returned to the ledger.
        """
        todo = [e for e in entries if e[1]]
        done = 0
        try:
            done = self._mirror_run(todo, speed)
        finally:
            left = todo[:len(todo) - done]
            if left:
                self.ledger[:0] = left
                self._ledger_save()
                log(f"home: {len(left)} langkah belum diputar balik, disimpan lagi")
        return done

    def _mirror_run(self, entries, speed):
        """Returns how many entries (from the end) were fully mirrored."""
        opposite = {"left": "right", "right": "left", "up": "down", "down": "up"}
        done = 0
        for axis, signed_ms in reversed(entries):
            if signed_ms == 0:
                continue
            if axis == "pan":
                direction = "right" if signed_ms > 0 else "left"
            else:
                direction = "up" if signed_ms > 0 else "down"
            ms = abs(signed_ms)
            # cap a single move; the daemon would clamp it anyway
            while ms > 0:
                if self.abort:
                    raise Aborted()
                chunk = min(ms, MAX_MOVE_MS)
                mark_busy(chunk / 1000.0)
                try:
                    self._run_for(opposite[direction], speed, chunk / 1000.0)
                except Exception as e:
                    log(f"home: replay gagal ({str(e)[:80]})")
                    return done
                self._wait_motor(max_s=15)
                ms -= chunk
            done += 1
        return done

    def home(self, max_iter=HOME_MAX_ITER):
        """Run _home_inner() with the arrows locked out and stop = cancel.

        home() takes tens of seconds. Arrow presses used to be accepted in the
        middle of it: they moved the camera under the measurement and were
        logged into the very ledger being replayed, so the result was wrong
        and the next "Depan" started from a corrupted history. A stop did halt
        the motor, but the loop then simply carried on.
        """
        if self.homing:
            return {"ok": False, "error": "sudah sedang menuju depan"}
        self.homing, self.abort = True, False
        try:
            return self._home_inner(max_iter)
        except Aborted:
            try:
                self.call(lambda c: c.stop())
            except Exception:
                pass
            return {"ok": False, "aborted": True, "error": "dibatalkan"}
        finally:
            self.homing = self.abort = self.measuring = False
            self.direction = None
            mark_busy(0)

    def _home_inner(self, max_iter=HOME_MAX_ITER):
        """Drive back to the saved 'front' view.

        This camera has no absolute position of any kind: net::ONVIF advertises
        velocity spaces only, AbsoluteMove is rejected, GetStatus reports no
        Position, GotoHomePosition is accepted and moves nothing
        (HomeSupported=false), and GotoPreset drags a far view only halfway
        (0.82 -> 0.41) and oscillates without ever landing (six calls:
        0.41, 0.43, 0.49, 0.50, 0.38, 0.44).

        What the camera does have is a precise motor. Two mechanisms are used,
        in this order:

          1. replay the move ledger in reverse -- undoes everything done since
             'front' was saved, landing within about one 125 ms nudge
          2. greedy polish on the frame-difference ratio -- only valid inside
             the ~15 degrees where that ratio still has a gradient, which is
             exactly where step 1 leaves you

        If the ledger is empty (the daemon restarted, or 'front' was saved a
        while ago) step 1 cannot help, and the polish alone will stall on the
        saturated plateau. The reply says so instead of pretending.
        """
        ref, saved_at, mode, any_ref = self._home_ref()
        if not any_ref:
            self.measuring = False
            return {"ok": False, "error": "belum ada posisi 'depan' tersimpan",
                    "hint": "POST /api/ptz/home/save saat kamera menghadap depan"}
        if ref is None:
            # No reference for this kind of picture (day vs IR night): the
            # ratio would be meaningless, so replay the ledger only and learn
            # the reference where it lands.
            self.measuring = False
            if not self.ledger:
                return {"ok": False, "mode": mode,
                        "error": f"acuan {'malam' if mode == 'night' else 'siang'} belum ada dan catatan gerakan kosong",
                        "hint": "arahkan kamera ke depan lalu tekan Simpan"}
            self._keepalive_stop()
            self.direction = "home"
            n = self._replay_inverse()
            self.direction = None
            learned = self._learn_ref(mode) if not self.ledger else False
            return {"ok": True, "saved_at": saved_at, "mode": mode, "used": [f"undo {n} langkah"],
                    "reached": None, "tolerance": HOME_TOL,
                    "note": "hanya memutar balik catatan (acuan mode ini belum ada)"
                            + ("; acuan dipelajari" if learned else "")}

        self._keepalive_stop()
        self.measuring = True
        start = self._settled_gray(min_s=HOME_SETTLE)
        start_ratio = self._ratio(ref, start)
        self.direction = "home"
        used = []
        trace = []

        if start_ratio < HOME_TOL:
            self.direction = None
            self.measuring = False
            return {"ok": True, "saved_at": saved_at, "already": True,
                    "reached": round(start_ratio, 4),
                    "tolerance": HOME_TOL, "used": []}

        # ---- stage 1: exact inverse of everything since 'front' was saved
        pending = len(self.ledger)
        if pending:
            n = self._replay_inverse()
            if n:
                used.append(f"undo {n} langkah")
            cur = self._settled_gray(min_s=HOME_SETTLE + 0.6)
            trace.append({"i": 0, "ratio": round(self._ratio(ref, cur), 4),
                          "stage": "replay"})

        # ---- stage 2: greedy polish, shrinking the step on failure
        #
        # The step starts LARGE on purpose. A small step produces a change
        # smaller than the measurement noise (a 125 ms move is under the motor's
        # ~130 ms dead time and may not move at all), so the loop cannot tell
        # which way is better. A 700 ms step always produces an unmistakable
        # "worse" if it is the wrong way, which is all the direction search
        # needs; the step then halves until it is refining rather than searching.
        #
        # A rejected probe MUST be undone through the ledger, not by a
        # hand-written opposite move. Measured: "+step, -2step, +step" leaves
        # the camera about 0.2 away instead of back where it started, so a
        # sequence of failed probes walked the view from 0.26 to 0.47 while
        # accepting zero moves. Mirroring the recorded moves is the only
        # cancellation that measured clean.
        step = HOME_STEP_START
        ratio = self._ratio(ref, self._settled_gray(min_s=HOME_SETTLE))
        best_ratio = ratio
        trace.append({"i": 1, "ratio": round(ratio, 4), "stage": "polish"})
        for i in range(max_iter):
            if ratio < HOME_TOL:
                break
            improved = False
            for plus, minus in (("left", "right"), ("up", "down")):
                before = ratio
                mark = len(self.ledger)
                if not self._nudge(plus, step):
                    continue
                r_plus = self._ratio(ref, self._settled_gray(min_s=HOME_SETTLE))
                if r_plus < before - HOME_GAIN:
                    ratio, improved = r_plus, True
                    break
                # wrong way: undo exactly, then try the other way
                self._undo_since(mark)
                mark = len(self.ledger)
                if not self._nudge(minus, step):
                    self._undo_since(mark)
                    break
                r_minus = self._ratio(ref, self._settled_gray(min_s=HOME_SETTLE))
                if r_minus < before - HOME_GAIN:
                    ratio, improved = r_minus, True
                    break
                self._undo_since(mark)
                ratio = before
            best_ratio = min(best_ratio, ratio)
            trace.append({"i": i + 2, "ratio": round(ratio, 4), "step": step,
                          "stage": "polish"})
            if not improved:
                if step <= HOME_MIN_STEP:
                    break
                step = max(HOME_MIN_STEP, step // 2)

        self.direction = None
        self.measuring = False
        final = self._ratio(ref, self._settled_gray(min_s=HOME_SETTLE))
        # Report the best state actually seen, and be honest when the polish
        # wandered: this camera can be brought to within roughly one minimum
        # move of front, but not to zero, so a small residual is the expected
        # outcome and not a failure of the command.
        best = min(final, best_ratio)
        ok = best < HOME_TOL
        res = {"ok": ok, "saved_at": saved_at,
               "reached": round(best, 4), "start": round(start_ratio, 4),
               "tolerance": HOME_TOL, "used": used,
               "trace": trace if not ok else trace[-3:]}
        if not ok:
            res["hint"] = ("kamera ini tidak punya posisi absolut yang bisa "
                           "dibaca, jadi sisa selisih sekitar satu langkah "
                           "motor itu wajar. Tekan Simpan ulang bila sudah pas.")
        return res

    def _nudge(self, direction, ms):
        """One short, confirmed move used by the polish stage.

        Logged to the ledger so a rejected probe can be undone by mirroring it,
        which is the only cancellation that measured clean.
        """
        if self.abort:
            raise Aborted()
        mark_busy(ms / 1000.0)
        try:
            self._run_for(direction, HOME_SPEED, max(0.12, ms / 1000.0))
        except Exception:
            return False
        self._wait_motor(max_s=12)
        self._ledger_add(direction, ms)
        return True

    def _run_for(self, direction, speed, seconds):
        """Turn for `seconds`, then Stop (blocking). Raises on a failed start.

        With TIMED_KEEPALIVE the move is re-sent every HOLD_KEEPALIVE_S
        meanwhile: on the V380 a single command and a Stop moves ~2 px.
        """
        self.call(lambda c: c.move_dir(direction, speed))
        end = time.time() + seconds
        while True:
            left = end - time.time()
            if left <= 0:
                break
            time.sleep(min(left, HOLD_KEEPALIVE_S) if TIMED_KEEPALIVE else left)
            if TIMED_KEEPALIVE and end - time.time() > 0.02:
                try:
                    self.call(lambda c: c.move_dir(direction, speed))
                except Exception:
                    pass
        try:
            self.call(lambda c: c.stop())
        except Exception:
            pass

    def move(self, direction, speed=5.0, ms=None, hold=False, auto=False):
        if not auto:
            self.manual_at = time.time()
        if self.homing:
            return {"ok": False, "busy": True,
                    "error": "kamera sedang menuju depan — tekan ■ untuk membatalkan"}
        speed = max(0.5, min(float(speed), SPEED_MAX))
        if hold and self.held and self.held[0] == direction and self.keepalive is not None:
            # The panel renews a hold while the button is down: extend the
            # lease, change nothing else (no restart, no jitter).
            self._arm(HOLD_LEASE_MS)
            mark_busy(HOLD_KEEPALIVE_S * 2)
            return {"ok": True, "dir": direction, "hold": True, "renewed": True}
        if self.held:
            self.stop()                    # another direction: end the old hold first
        mark_busy(HOLD_KEEPALIVE_S * 2 if hold else min(int(ms or 400), MAX_MOVE_MS) / 1000.0)
        before = {}
        if hold:
            # picture before the press, to tell later whether it moved at all
            threading.Thread(target=self._grab_before, args=(before,), daemon=True).start()
        t0 = time.time()
        try:
            self.call(lambda c: c.move_dir(direction, speed))
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}
        took = (time.time() - t0) * 1000
        self.direction = direction
        self.started_at = time.time()

        if hold:
            # A LEASE, not a long cap: the panel renews it every ~0.8 s while
            # the button is down, so a lost release (seen: no stop at all after
            # holds that answered slowly) ends the move within HOLD_LEASE_MS
            # instead of after a minute -- or, before the keep-alive fix, never.
            # The keep-alive re-sends the move meanwhile: the camera ends a
            # ContinuousMove on its own (IDLE at 0.6 s, 6.4 s, 8.2 s in one press).
            self._arm(HOLD_LEASE_MS)
            self.held = (direction, time.time(), None)
            self._keepalive_start(direction, speed)

            def attach():
                deadline = time.time() + 2.5
                while "img" not in before and time.time() < deadline:
                    time.sleep(0.05)
                if self.held and self.held[0] == direction:
                    self.held = (direction, self.held[1], before.get("img"))
            threading.Thread(target=attach, daemon=True).start()
            return {"ok": True, "dir": direction, "hold": True,
                    "backend": "onvif", "took_ms": round(took)}
        if ms is None:
            ms = 400
        self._keepalive_stop()
        ms = max(50, min(int(ms), MAX_MOVE_MS))
        if TIMED_KEEPALIVE:
            # this camera needs the move re-sent to keep turning (see
            # HOLD_KEEPALIVE_S); the auto-stop below ends the re-sends
            self._keepalive_start(direction, speed)
        self._arm(ms)
        self.last_move_end = time.time() + ms / 1000.0
        # Remember it, so "home" can mirror it. A hold's real duration is not
        # known here (the stop arrives later), so holds are not logged; the
        # polish stage still copes, it just has less help.
        self._ledger_add(direction, ms)
        return {"ok": True, "dir": direction, "ms": ms,
                "backend": "onvif", "took_ms": round(took)}


class FrameReader:
    """Newest decoded frame of the relay, read with low-latency flags.

    Open only while following someone (plus READER_LINGER), so an idle box
    does not pay for a second decoder. Same flags that measured 0.6 s behind
    the motor: -probesize 32 -analyzeduration 0 -threads 1.
    """

    def __init__(self):
        self.proc = None
        self.frame = None
        self.at = 0.0
        self.lock = threading.Lock()
        self.used = 0.0

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self):
        self.used = time.time()
        if self.running():
            return
        import subprocess
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp",
               "-fflags", "nobuffer", "-flags", "low_delay", "-probesize", "32",
               "-analyzeduration", "0", "-threads", "1", "-i", TRACK_SRC, "-an",
               "-vf", f"fps={TRACK_FPS},scale={TRACK_W}:{TRACK_H}",
               "-pix_fmt", "bgr24", "-f", "rawvideo", "-"]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.frame, self.at = None, 0.0
        proc = self.proc

        def pump():
            n = TRACK_W * TRACK_H * 3
            while True:
                b = proc.stdout.read(n)
                if len(b) < n:
                    return
                with self.lock:
                    self.frame, self.at = b, time.time()
        threading.Thread(target=pump, daemon=True).start()
        log("ikuti: pembaca frame dibuka")

    def latest(self, max_age=1.0):
        with self.lock:
            if self.frame is None or time.time() - self.at > max_age:
                return None
            import numpy
            return numpy.frombuffer(self.frame, numpy.uint8).reshape(TRACK_H, TRACK_W, 3)

    def stop_if_idle(self):
        if self.running() and time.time() - self.used > READER_LINGER:
            try:
                self.proc.kill()
            except Exception:
                pass
            self.proc = None
            log("ikuti: pembaca frame ditutup")


reader = FrameReader()


def _box_area(q):
    b = q["box"]
    return (b[2] - b[0]) * (b[3] - b[1])


def _track_target(p, boxes=None, wait_s=6.0):
    """The person to follow right now: (score, cx, cy), or None.

    `boxes` lets the first step of a session act at once on what motion.py
    already found, instead of waiting for the reader's first frame.
    """
    if boxes:
        # [box] (older motion.py) or [{"box", "score"}]
        persons = [b if isinstance(b, dict) else {"box": b, "score": 0.0} for b in boxes]
    else:
        reader.start()
        frame = None
        t_end = time.time() + wait_s       # the first frame needs a keyframe
        while frame is None and time.time() < t_end:
            frame = reader.latest()
            if frame is None:
                time.sleep(0.1)
        try:
            if frame is not None:
                persons = person_det.detect_bgr(frame)
            elif wait_s >= 1.0:             # reader not delivering: old path
                shutil.copyfile(HOME_CURRENT, TRACK_TMP)
                persons = person_det.detect(TRACK_TMP)
            else:
                return None
        except Exception as e:
            log(f"ikuti: deteksi gagal ({str(e)[:80]})")
            return None
    # Only confident, plausible people move the camera. Measured failure on
    # 29 Nov 22:28: an IR-night false positive (score 0.195) whose box covered
    # the WHOLE frame (y centre 0.87) made the tracker tilt "down" 30 times.
    # Labels in the feed keep the low 0.18 threshold; turning the camera
    # needs TRACK_CONF.
    persons = [q for q in persons if q.get("score", 0) >= TRACK_CONF
               and _box_area(q) <= TRACK_MAX_AREA and (q["box"][2] - q["box"][0]) <= 0.9]
    if not persons:
        return None
    # the largest box is the nearest person; on ties the most certain one
    tgt = max(persons, key=lambda q: (round(_box_area(q), 2), q["score"]))
    b = tgt["box"]
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    p.track_last_person = time.time()
    p.track_target = {"box": b, "score": tgt["score"], "at": time.strftime("%H:%M:%S")}
    return tgt["score"], cx, cy


def _reader_gray():
    """The reader's newest frame as HOME_W x HOME_H grey, for _shift()."""
    f = reader.latest(max_age=1.0)
    if f is None or np is None:
        return None
    g = f.mean(axis=2)
    ys = (np.arange(HOME_H) * f.shape[0] / HOME_H).astype(int)
    xs = (np.arange(HOME_W) * f.shape[1] / HOME_W).astype(int)
    return g[ys][:, xs].astype(np.uint8).tobytes()


def _track_follow(p, boxes=None):
    """Continuous follow, for a slow motor. Returns True if a person was seen.

    The step mode (_track_step) turns a computed amount, stops, waits for the
    picture and looks again. On the V380 -- ~18 s of pan for one frame width
    -- a step is 2-5 s of motor plus the wait, so a correction came every
    4-10 s (measured 30 Nov, 14:03) and the camera lagged behind anyone who
    kept walking. Here the motor keeps running (a renewed hold, like a held
    button) while the person is re-detected every TRACK_CHECK_S, and stops as
    soon as they are back inside TRACK_STOP_X/Y of the centre. The reader
    sees a move ~0.6 s after the command (measured), which at this motor
    speed is ~3 % of the frame: the hysteresis between the start threshold
    (TRACK_DEAD_*) and the stop threshold absorbs that without overshoot.
    """
    found = _track_target(p, boxes)
    if found is None:
        return False
    score, cx, cy = found
    ex, ey = cx - 0.5, cy - 0.5
    pan = "right" if ex > 0 else "left"
    tilt = "down" if ey > 0 else "up"
    # damping: turning straight back after a stop needs a clearer reason
    opposite = {"left": "right", "right": "left", "up": "down", "down": "up"}
    last_dir, last_at = getattr(p, "track_last_stop", (None, 0.0))
    recent = time.time() - last_at < TRACK_REVERSE_S
    dead_x = TRACK_REVERSE_X if recent and opposite.get(last_dir) == pan else TRACK_DEAD_X
    dead_y = TRACK_REVERSE_Y if recent and opposite.get(last_dir) == tilt else TRACK_DEAD_Y
    if abs(ex) > dead_x and pan not in p.track_blocked:
        direction, axis, stop_at = pan, 0, TRACK_STOP_X
    elif abs(ey) > dead_y and tilt not in p.track_blocked:
        direction, axis, stop_at = tilt, 1, TRACK_STOP_Y
    else:
        return True                     # centred, or every useful way is blocked
    sign = 1 if direction in ("right", "down") else -1
    e0 = e_last = ((cx, cy)[axis] - 0.5) * sign      # how far off-centre, this way
    samples = [(time.time(), e0)]       # (when seen, offset) during this run
    # fraction of the frame per second the motor turns on this axis
    prior = 1000.0 / (TRACK_FULL_PAN_MS if axis == 0 else TRACK_FULL_TILT_MS)
    before = _reader_gray()
    r = p.move(direction, TRACK_SPEED, hold=True, auto=True)
    if not r.get("ok"):
        return True
    p.track_moved = True
    t0 = last_seen = time.time()
    log(f"ikuti: orang di x={cx:.2f} y={cy:.2f} (skor {score:.2f}) -> {direction} (terus)")
    why = "batas waktu"
    try:
        while time.time() - t0 < TRACK_RUN_MAX_S:
            time.sleep(TRACK_CHECK_S)
            if (p.homing or not p.held or p.held[0] != direction
                    or not track_cfg().get("enabled")
                    or time.time() - p.manual_at < MANUAL_PAUSE):
                why = "dihentikan"
                break
            found = _track_target(p, wait_s=0.5)
            if found is None:
                if time.time() - last_seen > TRACK_RUN_LOST_S:
                    why = "orang hilang"
                    break
                p.move(direction, TRACK_SPEED, hold=True, auto=True)   # renew the lease
                continue
            last_seen = now = time.time()
            _, cx, cy = found
            e = e_last = ((cx, cy)[axis] - 0.5) * sign
            samples.append((now, e))
            # how fast the person closes in on the centre (fraction of the
            # frame per second): from samples taken once the picture shows
            # the turn, over the last ~1.5 s; before that, the motor's known
            # speed for this axis
            vis = [s for s in samples if s[0] - t0 >= TRACK_VIS_S and now - s[0] <= 1.5]
            if len(vis) >= 2 and vis[-1][0] - vis[0][0] >= 0.4:
                rate = max(0.0, (vis[0][1] - vis[-1][1]) / (vis[-1][0] - vis[0][0]))
            else:
                rate = prior
            if e - rate * TRACK_LEAD_S < stop_at:
                why = f"di tengah (x={cx:.2f} y={cy:.2f}, laju {rate:.2f}/s)"
                break
            p.move(direction, TRACK_SPEED, hold=True, auto=True)
    finally:
        ran = time.time() - t0
        if p.held and p.held[0] == direction:
            p.stop()                    # logs the run in the "Depan" ledger
        p.track_last_stop = (direction, time.time())
    log(f"ikuti: {direction} berhenti setelah {ran:.1f} s ({why})")
    # At a motor limit the hold is accepted but nothing turns. The ledger
    # entry is dropped by _check_effect (ring photo); the tracker must also
    # stop pushing that way for this session. Both signs must agree: the
    # scene did not shift AND the person got no closer to the centre. The
    # shift alone misreads a plain wall (a real 2 s pan measured 2 px there).
    time.sleep(TRACK_SETTLE_S)
    after = _reader_gray()
    if before is not None and after is not None and ran >= 1.5:
        dx, dy = p._shift(before, after)
        if max(abs(dx), abs(dy)) <= NO_EFFECT_PX and e0 - e_last < TRACK_NO_EFFECT:
            p.track_blocked.add(direction)
            log(f"ikuti: {direction} tidak mengubah gambar (batas motor?), arah ini dihentikan")
    return True


def _track_step(p, boxes=None):
    """One check-and-turn. Returns True if a person was seen."""
    found = _track_target(p, boxes)
    if found is None:
        return False
    score, cx, cy = found
    tgt = {"score": score}

    # Did the previous move do anything? At a motor limit the command is
    # accepted but nothing turns, so the person stays put in the picture:
    # that direction is blocked for this session, and the move is taken OUT
    # of the "Depan" ledger -- replaying 30 tilts that never happened is what
    # pointed the camera at the ceiling on 22:31.
    lm = p.track_last_move
    p.track_last_move = None
    if lm:
        i = 0 if lm["dir"] in ("left", "right") else 1
        delta = (cx, cy)[i] - lm["before"][i]
        if abs(delta) < TRACK_NO_EFFECT:
            p.track_blocked.add(lm["dir"])
            if len(p.ledger) == lm["ledger_len"] and p.ledger:
                p.ledger.pop()
                p._ledger_save()
            log(f"ikuti: {lm['dir']} tidak mengubah gambar (batas motor?), arah ini dihentikan")
            if lm["dir"] == "down":
                p._set_floor()

    ex, ey = cx - 0.5, cy - 0.5
    direction = None
    pan = "right" if ex > 0 else "left"
    tilt = "down" if ey > 0 else "up"
    if abs(ex) > TRACK_DEAD_X and pan not in p.track_blocked:
        ms = int(min(TRACK_MAX_MS, max(TRACK_MIN_MS, abs(ex) * TRACK_FULL_PAN_MS * TRACK_GAIN)))
        direction = pan
    elif abs(ey) > TRACK_DEAD_Y and tilt not in p.track_blocked:
        ms = int(min(TRACK_MAX_MS, max(TRACK_MIN_MS, abs(ey) * TRACK_FULL_TILT_MS * TRACK_GAIN)))
        direction = tilt
    if direction is None:
        return True                     # centred, or every useful way is blocked
    r = p.move(direction, 5, ms, auto=True)
    if r.get("ok"):
        p.track_moved = True
        p.track_last_move = {"dir": direction, "before": (cx, cy), "ledger_len": len(p.ledger)}
        log(f"ikuti: orang di x={cx:.2f} y={cy:.2f} (skor {tgt['score']:.2f}) -> {direction} {ms} ms")
        time.sleep(ms / 1000.0 + TRACK_LAG)           # until the picture shows it
    return True


def track_loop(p):
    """Wake on a person event from motion.py and follow until they are gone."""
    if person_det is None:
        log("ikuti orang: nonaktif (onnxruntime/model tidak ada)")
        return
    last_hint = 0.0
    try:
        last_hint = os.path.getmtime(SEEN_FILE)       # ignore anything older
    except OSError:
        pass
    while True:
        time.sleep(0.5)
        reader.stop_if_idle()
        cfg = track_cfg()
        idle = (not cfg.get("enabled") or p.homing
                or time.time() - p.manual_at < MANUAL_PAUSE)
        try:
            hint = os.path.getmtime(SEEN_FILE)
        except OSError:
            hint = 0.0
        if idle or hint <= last_hint:
            # gone for a while after following: look forward again
            ra = float(cfg.get("return_after") or 0)
            if (not idle and ra and p.track_moved and p.ledger
                    and time.time() - max(p.track_last_person, last_hint) > ra):
                p.track_moved = False
                log("ikuti: tidak ada orang, kembali ke depan")
                try:
                    p.home()
                except Exception as e:
                    log(f"ikuti: kembali ke depan gagal ({str(e)[:80]})")
            if hint > last_hint and idle:
                last_hint = hint
            continue
        last_hint = hint
        p.tracking = True
        log("ikuti: sesi mulai (ada orang)")
        p.track_blocked = set()
        p.track_last_move = None
        # act on motion.py's boxes right away; the reader opens meanwhile
        boxes = None
        try:
            with open(SEEN_FILE, "r", encoding="utf-8") as fh:
                boxes = json.load(fh).get("boxes") or None
        except (OSError, ValueError, AttributeError):
            boxes = None
        reader.start()
        seen_at = time.time()
        try:
            # checks are cheap now (~0.3 s), so "gone" is a time, not a count:
            # a person briefly hidden behind the chair is not lost
            while time.time() - seen_at < TRACK_LOST_S:
                cfg = track_cfg()
                if (not cfg.get("enabled") or p.homing
                        or time.time() - p.manual_at < MANUAL_PAUSE):
                    break
                step = _track_follow if TRACK_MODE == "continuous" else _track_step
                if step(p, boxes):
                    seen_at = time.time()
                else:
                    time.sleep(0.4)
                boxes = None
        finally:
            p.tracking = False
            log("ikuti: sesi selesai (orang tidak terlihat lagi)")
            try:
                last_hint = max(last_hint, os.path.getmtime(SEEN_FILE))
            except OSError:
                pass


# ---------------------------------------------------------------- live boxes
# Person boxes for the panel's LIVE picture. Detection runs only while a
# panel asks for them (it polls "live/persons" while the live view is on
# screen), on the same low-latency FrameReader the tracker uses -- so an
# unwatched box pays nothing, and the boxes are as fresh as the reader
# (~0.6 s behind the camera, about what the browser shows).
# 0.7 s cost ~130 % of one core on the box (measured); 1 s is ~2/3 of that
# and the panel animates the boxes between updates
LIVE_INTERVAL = float(os.environ.get("PTZ_LIVE_INTERVAL", "1.0"))   # s between checks
LIVE_WANT_S = 6.0          # keep detecting this long after the last request
_live = {"wanted": 0.0, "at": 0.0, "frame_at": 0.0, "boxes": [], "ir": False}
_live_lock = threading.Lock()


def live_loop():
    if person_det is None:
        return
    while True:
        if time.time() - _live["wanted"] > LIVE_WANT_S:
            time.sleep(0.5)
            continue
        t0 = time.time()
        reader.start()                         # also keeps it from closing
        frame = reader.latest(max_age=1.0)
        if frame is None:
            time.sleep(0.2)
            continue
        try:
            found = person_det.detect_bgr(frame)
            ir = person_det.is_ir(frame)
        except Exception as e:
            log(f"live: deteksi gagal ({str(e)[:80]})")
            time.sleep(1.0)
            continue
        with _live_lock:
            _live.update(at=time.time(), frame_at=reader.at, ir=ir,
                         boxes=[{"box": f["box"], "score": f["score"]} for f in found[:8]])
        time.sleep(max(0.05, LIVE_INTERVAL - (time.time() - t0)))


def live_persons():
    with _live_lock:
        _live["wanted"] = time.time()
        age = time.time() - _live["frame_at"] if _live["frame_at"] else None
        return {"ok": True, "available": person_det is not None,
                "age": round(age, 2) if age is not None else None,
                "ir": _live["ir"], "boxes": list(_live["boxes"])}


ptz = Ptz()


def handle(req):
    cmd = (req.get("cmd") or "").lower()

    if cmd == "ping":
        return {"ok": True, "ready": ptz.client is not None,
                "error": ptz.error, "backend": "onvif"}

    if cmd == "discover":
        try:
            ptz.ensure()
            return {"ok": True, "ready": True}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    if cmd == "status":
        try:
            return {"ok": True, "pan_tilt": ptz.call(lambda c: c.status()),
                    "direction": ptz.direction}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    if cmd == "stop":
        ptz.manual_at = time.time()
        return ptz.stop()

    if cmd in ("track/on", "track/off"):
        cfg = track_cfg_save(enabled=cmd.endswith("on"))
        if cmd.endswith("on"):
            ptz.manual_at = 0.0           # do not wait out a pause just set
        return {"ok": True, "enabled": cfg["enabled"],
                "available": person_det is not None}

    if cmd == "live/persons":
        return live_persons()

    if cmd == "track/status":
        cfg = track_cfg()
        paused = time.time() - ptz.manual_at < MANUAL_PAUSE
        return {"ok": True, "enabled": bool(cfg.get("enabled")),
                "available": person_det is not None,
                "active": ptz.tracking, "paused_manual": paused and bool(cfg.get("enabled")),
                "return_after": cfg.get("return_after"),
                "last_person": (time.strftime("%H:%M:%S", time.localtime(ptz.track_last_person))
                                if ptz.track_last_person else None),
                "target": ptz.track_target}

    if cmd == "center":
        return ptz.center()

    if cmd == "home":
        ptz.manual_at = time.time()      # a person asked for it
        r = ptz.home()
        ptz.manual_at = time.time()      # and gets to look at the result
        return r

    if cmd == "home/save":
        return ptz.home_save()

    if cmd == "home/status":
        return ptz.home_status()

    if cmd == "home/clear":
        try:
            os.remove(HOME_FILE)
            return {"ok": True, "cleared": True}
        except FileNotFoundError:
            return {"ok": True, "cleared": False}
        except OSError as e:
            return {"ok": False, "error": str(e)[:160]}

    if cmd == "move":
        key = (req.get("dir") or "").lower()
        if key not in ptz_onvif.VEC:
            return {"ok": False, "error": f"arah tidak dikenal: {key}",
                    "valid": sorted(ptz_onvif.VEC)}
        return ptz.move(key, req.get("speed", 5), req.get("ms"),
                        bool(req.get("hold")))

    return {"ok": False, "error": f"cmd tidak dikenal: {cmd}"}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            line = self.rfile.readline(4096)
            if not line:
                return
            req = json.loads(line.decode("utf-8", "replace"))
        except Exception as e:
            self.wfile.write((json.dumps({"ok": False,
                                          "error": f"bad request: {e}"}) + "\n").encode())
            return
        try:
            out = handle(req)
        except Exception as e:
            out = {"ok": False, "error": str(e)[:200]}
        try:
            self.wfile.write((json.dumps(out) + "\n").encode())
        except BrokenPipeError:
            pass


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    for d in (os.path.dirname(SOCK), os.path.dirname(HOME_FILE), os.path.dirname(TRACK_FILE)):
        if d:
            os.makedirs(d, exist_ok=True)
    log(f"kamera {CAM['id']} ({CAM['name']}), ONVIF {ptz_onvif.CAM_IP}:{ptz_onvif.CAM_ONVIF_PORT}")
    try:
        os.unlink(SOCK)
    except FileNotFoundError:
        pass

    # Warm up so the first button press does not pay for discovery.
    def warm():
        while True:
            try:
                ptz.ensure()
                return
            except Exception as e:
                log(f"discovery gagal ({str(e)[:110]}), coba lagi dalam "
                    f"{RECONNECT_SECS:.0f}s")
                time.sleep(RECONNECT_SECS)

    threading.Thread(target=warm, daemon=True).start()
    threading.Thread(target=track_loop, args=(ptz,), daemon=True).start()
    threading.Thread(target=live_loop, daemon=True).start()

    srv = Server(SOCK, Handler)
    os.chmod(SOCK, 0o660)
    try:   # the panel runs as user cctv and must reach this socket
        import grp
        os.chown(SOCK, 0, grp.getgrnam("cctv").gr_gid)
    except (KeyError, OSError):
        pass
    log(f"PTZ daemon listening on {SOCK}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        try:
            os.unlink(SOCK)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
