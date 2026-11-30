#!/usr/bin/env python3
"""Add, edit and remove cameras from the panel (Sistem -> Kelola kamera).

It automates the manual steps in README "Kamera tambahan":

* /opt/cctv/cameras.json        the list (no secrets), read by cams.py
* /opt/cctv/cams/<id>.env       CAM_IP / CAM_USER / CAM_PASS / CAM_ONVIF_PORT
                                (chmod 600; other keys such as PTZ_* are kept)
* /opt/cctv/go2rtc-cams.yaml    the go2rtc streams of every non-legacy camera,
                                loaded as a second -config next to go2rtc.yaml

The legacy camera (the original one, set up by install.sh) keeps its streams
in go2rtc.yaml and its credentials in camera.env; editing it rewrites those
two files and the CAM_* lines in the install .env, so a later install.sh run
keeps the change.

Passwords are never returned to the browser. An empty password field on edit
keeps the stored one.
"""
import json
import os
import re
import subprocess
import time
import urllib.parse

import cams

ROOT = os.environ.get("CCTV_STATE", "/opt/cctv")
CAMS_FILE = cams.CAMS_FILE
EXTRA_YAML = os.path.join(ROOT, "go2rtc-cams.yaml")
MAIN_YAML = os.path.join(ROOT, "go2rtc.yaml")
LEGACY_ENV = os.path.join(ROOT, "camera.env")
INSTALL_ENV = os.environ.get("CCTV_INSTALL_ENV", "/opt/cctv-src/.env")
MAX_CAMS = 8

# Stream paths per camera kind. "relay" = the SDP lacks the SPS, so the
# browser streams go through `ffmpeg:...#video=copy` (as for the H6C).
KINDS = {
    "ezviz": {"label": "Ezviz / Hikvision", "main": "/Streaming/Channels/101",
              "sub": "/Streaming/Channels/102", "rtsp_port": 554, "onvif_port": 80,
              "relay": True, "user": "admin"},
    "v380": {"label": "V380", "main": "/live/ch00_0", "sub": "/live/ch00_1",
             "rtsp_port": 554, "onvif_port": 8899, "relay": False, "user": "admin"},
    "custom": {"label": "RTSP lain", "main": "/", "sub": "", "rtsp_port": 554,
               "onvif_port": 80, "relay": True, "user": "admin"},
}

_IP_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
_PATH_RE = re.compile(r"^/[\x21-\x7e]{0,200}$")
_NAME_MAX = 40


# ---------------------------------------------------------------- files ----
def _read_env(path):
    out = {}
    try:
        with open(path) as fh:
            for line in fh:
                k, sep, v = line.strip().partition("=")
                if sep and k and not k.startswith("#"):
                    out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def _write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _write_env(path, env):
    _write(path, "".join(f"{k}={v}\n" for k, v in env.items()), 0o600)


def _raw_list():
    """cameras.json as stored (not filled in); the legacy entry if absent."""
    try:
        with open(CAMS_FILE, encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            raw = raw.get("cameras", [])
        if isinstance(raw, list) and raw:
            return [dict(c) for c in raw if isinstance(c, dict)]
    except (OSError, ValueError):
        pass
    return [dict(cams._LEGACY)]


def _cam_env_path(c):
    return LEGACY_ENV if c.get("legacy") else os.path.join(ROOT, "cams", f"{c['id']}.env")


def _legacy_rtsp():
    """(main_path, sub_path, port) parsed from go2rtc.yaml for the legacy cam."""
    main, sub, port = KINDS["ezviz"]["main"], KINDS["ezviz"]["sub"], 554
    try:
        txt = open(MAIN_YAML).read()
        for key in ("main", "sub"):
            m = re.search(rf"^\s*h6c_{key}:\s*rtsp://[^\s]*@[^:/\s]+(?::(\d+))?(/\S*)", txt, re.M)
            if m:
                port = int(m.group(1) or 554)
                if key == "main":
                    main = m.group(2)
                else:
                    sub = m.group(2)
    except OSError:
        pass
    return main, sub, port


# --------------------------------------------------------------- public ----
def listing():
    """Every camera for the manage dialog, without passwords."""
    out = []
    for c in _raw_list():
        env = _read_env(_cam_env_path(c))
        if c.get("legacy"):
            main, sub, port = _legacy_rtsp()
            kind = c.get("kind", "ezviz")
        else:
            kind = c.get("kind", "custom")
            main, sub, port = c.get("rtsp_main", ""), c.get("rtsp_sub", ""), c.get("rtsp_port", 554)
        out.append({
            "id": c["id"], "name": c.get("name", c["id"]), "legacy": bool(c.get("legacy")),
            "kind": kind, "ip": env.get("CAM_IP", ""), "user": env.get("CAM_USER", ""),
            "pass_set": bool(env.get("CAM_PASS")), "rtsp_port": port,
            "onvif_port": int(env.get("CAM_ONVIF_PORT") or KINDS.get(kind, KINDS["custom"])["onvif_port"]),
            "rtsp_main": main, "rtsp_sub": sub,
            "ptz": c.get("ptz", True), "hide_logo": c.get("hide_logo", bool(c.get("legacy"))),
        })
    return {"items": out, "kinds": {k: {kk: v[kk] for kk in ("label", "main", "sub", "rtsp_port",
                                                             "onvif_port", "user")}
                                    for k, v in KINDS.items()}}


def _slug(name, taken):
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:24] or "kamera"
    if not re.match(r"[a-z0-9]", base):
        base = "cam-" + base
    cid, n = base, 2
    while cid in taken:
        cid, n = f"{base}-{n}", n + 1
    return cid


def _clean(body, existing=None):
    """Validate the form. Returns a dict; raises ValueError (Indonesian)."""
    name = str(body.get("name") or "").strip()
    if not name:
        raise ValueError("nama kamera wajib diisi")
    if len(name) > _NAME_MAX:
        raise ValueError(f"nama maksimal {_NAME_MAX} karakter")
    kind = body.get("kind") or (existing or {}).get("kind") or "custom"
    if kind not in KINDS:
        raise ValueError("jenis kamera tidak dikenal")
    ip = str(body.get("ip") or "").strip()
    if not ip or not _IP_RE.match(ip):
        raise ValueError("IP / host kamera tidak valid")
    user = str(body.get("user") or "").strip()
    if len(user) > 64 or any(ch in user for ch in "\r\n"):
        raise ValueError("username tidak valid")
    pw = body.get("password")
    pw = None if pw in (None, "") else str(pw)
    if pw is not None and (len(pw) > 128 or any(ch in pw for ch in "\r\n")):
        raise ValueError("password tidak valid")

    def port(key, default):
        try:
            p = int(body.get(key) or default)
        except (TypeError, ValueError):
            raise ValueError(f"{key} harus angka")
        if not 1 <= p <= 65535:
            raise ValueError(f"{key} di luar 1-65535")
        return p

    k = KINDS[kind]
    main = str(body.get("rtsp_main") or k["main"]).strip()
    sub = str(body.get("rtsp_sub") or k["sub"] or main).strip()
    for p in (main, sub):
        if not _PATH_RE.match(p):
            raise ValueError("path RTSP harus diawali / tanpa spasi")
    return {"name": name, "kind": kind, "ip": ip, "user": user, "password": pw,
            "rtsp_port": port("rtsp_port", k["rtsp_port"]),
            "onvif_port": port("onvif_port", k["onvif_port"]),
            "rtsp_main": main, "rtsp_sub": sub,
            "ptz": bool(body.get("ptz", True)), "hide_logo": bool(body.get("hide_logo", False))}


def _url(ip, port, user, pw, path):
    q = lambda s: urllib.parse.quote(s or "", safe="")
    auth = f"{q(user)}:{q(pw)}@" if (user or pw) else ""
    return f"rtsp://{auth}{ip}:{port}{path}"


def _render_extra(raw):
    lines = ["# Managed by the panel (Sistem -> Kelola kamera). Edits here are overwritten.",
             "streams:"]
    n = 0
    for c in raw:
        if c.get("legacy"):
            continue
        env = _read_env(_cam_env_path(c))
        cid, port = c["id"], c.get("rtsp_port", 554)
        ip, user, pw = env.get("CAM_IP", ""), env.get("CAM_USER", ""), env.get("CAM_PASS", "")
        lines.append(f"  {cid}_main: {_url(ip, port, user, pw, c.get('rtsp_main', '/'))}")
        lines.append(f"  {cid}_sub: {_url(ip, port, user, pw, c.get('rtsp_sub') or c.get('rtsp_main', '/'))}")
        if KINDS.get(c.get("kind"), KINDS["custom"])["relay"]:
            lines.append(f"  {cid}_mse:\n    - ffmpeg:rtsp://127.0.0.1:8554/{cid}_sub#video=copy")
            lines.append(f"  {cid}_hd:\n    - ffmpeg:rtsp://127.0.0.1:8554/{cid}_main#video=copy")
        n += 1
    if not n:
        lines[-1] = "streams: {}"
    return "\n".join(lines) + "\n"


def _update_legacy(f, env):
    """Rewrite the legacy camera's URLs in go2rtc.yaml and the install .env."""
    pw = env.get("CAM_PASS", "")
    try:
        txt = open(MAIN_YAML).read()
        for key, path in (("main", f["rtsp_main"]), ("sub", f["rtsp_sub"])):
            url = _url(f["ip"], f["rtsp_port"], f["user"], pw, path)
            txt = re.sub(rf"^(\s*h6c_{key}:\s*)rtsp://\S+", lambda m: m.group(1) + url, txt, flags=re.M)
        _write(MAIN_YAML, txt, 0o600)
    except OSError:
        pass
    if os.path.exists(INSTALL_ENV):
        lines = open(INSTALL_ENV).read().splitlines()
        want = {"CAM_IP": f["ip"], "CAM_USER": f["user"], "CAM_PASS": pw}
        lines = [f"{k}={want[k]}" if (k := l.partition("=")[0]) in want else l for l in lines]
        _write(INSTALL_ENV, "\n".join(lines) + "\n", 0o600)


# ---------------------------------------------------------------- apply ----
def _systemctl(*args):
    subprocess.run(["systemctl", *args], capture_output=True, timeout=60)


def _restart_web_later():
    # The panel itself caches the camera list; restart it after the reply.
    subprocess.Popen(["systemd-run", f"--unit=cctv-web-reload-{int(time.time())}",
                      "--on-active=2", "systemctl", "restart", "cctv-web"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _apply(raw, before, streams_changed=True, legacy_changed=False):
    """Write cameras.json + go2rtc-cams.yaml, then (re)start what changed."""
    _write(CAMS_FILE, json.dumps(raw, indent=2, ensure_ascii=False) + "\n")
    _write(EXTRA_YAML, _render_extra(raw), 0o600)   # carries RTSP passwords
    now = {c["id"]: c for c in raw if not c.get("legacy")}
    for cid in set(before) - set(now):
        _systemctl("disable", "--now", f"cctv-motion@{cid}", f"cctv-ptzd@{cid}", f"cctv-hls@{cid}")
    if streams_changed:
        _systemctl("restart", "go2rtc")
    _systemctl("restart", "cctv-recorder")
    for cid, c in now.items():
        _systemctl("enable", f"cctv-motion@{cid}")
        _systemctl("restart", f"cctv-motion@{cid}")
        if c.get("ptz", True):
            _systemctl("enable", f"cctv-ptzd@{cid}")
            _systemctl("restart", f"cctv-ptzd@{cid}")
        else:
            _systemctl("disable", "--now", f"cctv-ptzd@{cid}")
    if legacy_changed or streams_changed:
        _systemctl("restart", "cctv-motion", "cctv-ptzd")
    _restart_web_later()


def save(body):
    """Create (no id) or update (id) one camera. Returns the new listing."""
    raw = _raw_list()
    before = {c["id"] for c in raw if not c.get("legacy")}
    cid = str(body.get("id") or "").strip()
    cur = next((c for c in raw if c["id"] == cid), None) if cid else None
    if cid and cur is None:
        raise ValueError("kamera tidak ditemukan")
    if cur is None and len(raw) >= MAX_CAMS:
        raise ValueError(f"maksimal {MAX_CAMS} kamera")
    f = _clean(body, cur)

    if cur is None:
        # A camera without a password is allowed (the V380 has none).
        cur = {"id": _slug(f["name"], {c["id"] for c in raw})}
        raw.append(cur)
    cur["name"] = f["name"]
    cur["ptz"] = f["ptz"]
    cur["hide_logo"] = f["hide_logo"]
    if not cur.get("legacy"):
        cur["kind"] = f["kind"]
        cur["rtsp_port"], cur["rtsp_main"], cur["rtsp_sub"] = f["rtsp_port"], f["rtsp_main"], f["rtsp_sub"]
        if KINDS[f["kind"]]["relay"]:
            cur.pop("streams", None)          # cams.py default: <id>_mse / <id>_hd
        else:
            cur["streams"] = {"sd": f"{cur['id']}_sub", "hd": f"{cur['id']}_main"}
    else:
        cur["kind"] = f["kind"]

    path = _cam_env_path(cur)
    env = _read_env(path)
    old = (env.get("CAM_IP"), env.get("CAM_USER"), env.get("CAM_PASS"), env.get("CAM_ONVIF_PORT"))
    env["CAM_IP"], env["CAM_USER"] = f["ip"], f["user"]
    if f["password"] is not None:
        env["CAM_PASS"] = f["password"]
    env.setdefault("CAM_PASS", "")
    env["CAM_ONVIF_PORT"] = str(f["onvif_port"])
    _write_env(path, env)
    conn_changed = old != (env["CAM_IP"], env["CAM_USER"], env["CAM_PASS"], env["CAM_ONVIF_PORT"])

    legacy_changed = False
    if cur.get("legacy"):
        lm, ls, lp = _legacy_rtsp()
        if conn_changed or (lm, ls, lp) != (f["rtsp_main"], f["rtsp_sub"], f["rtsp_port"]):
            _update_legacy(f, env)
            legacy_changed = True
    streams_changed = legacy_changed or not cur.get("legacy")
    _apply(raw, before, streams_changed=streams_changed, legacy_changed=legacy_changed)
    return cur["id"]


def remove(cid):
    raw = _raw_list()
    cur = next((c for c in raw if c["id"] == cid), None)
    if cur is None:
        raise ValueError("kamera tidak ditemukan")
    if cur.get("legacy"):
        raise ValueError("kamera utama tidak bisa dihapus dari panel (diatur lewat install .env)")
    before = {c["id"] for c in raw if not c.get("legacy")}
    raw = [c for c in raw if c["id"] != cid]
    try:
        os.remove(_cam_env_path(cur))
    except FileNotFoundError:
        pass
    _apply(raw, before)


def probe(body):
    """Try the main RTSP stream with ffprobe. Returns {ok, info|error}.

    For a saved camera this reads go2rtc's relay instead of the camera, so the
    test never opens a third session (the H6C accepts only two).
    """
    cid = str(body.get("id") or "").strip()
    cur = next((c for c in listing()["items"] if c["id"] == cid), None) if cid else None
    f = _clean(body, cur)
    same = cur is not None and f["password"] is None and (
        f["ip"], f["user"], f["rtsp_port"], f["rtsp_main"]) == (
        cur["ip"], cur["user"], cur["rtsp_port"], cur["rtsp_main"])
    if same:
        name = "h6c_main" if cur["legacy"] else f"{cid}_main"
        url = f"rtsp://127.0.0.1:8554/{name}"
    else:
        pw = f["password"]
        if pw is None and cur is not None:
            raw_cur = next(c for c in _raw_list() if c["id"] == cid)
            pw = _read_env(_cam_env_path(raw_cur)).get("CAM_PASS", "")
        url = _url(f["ip"], f["rtsp_port"], f["user"], pw or "", f["rtsp_main"])
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-timeout", "6000000",
             "-select_streams", "v:0", "-show_entries", "stream=codec_name,width,height",
             "-of", "json", url], capture_output=True, text=True, timeout=12)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "tidak ada jawaban dari kamera (timeout)"}
    if r.returncode != 0:
        err = (r.stderr or "").strip().splitlines()
        msg = err[-1] if err else "gagal"
        msg = re.sub(r"rtsp://\S+:?\s*", "", msg).strip()
        low = msg.lower()
        if "no route" in low or "timed out" in low or "unreachable" in low:
            msg = "kamera tidak ditemukan di jaringan, cek IP"
        elif "401" in msg:
            msg = "username/password ditolak kamera (401)"
        elif "404" in msg:
            msg = "path RTSP tidak ditemukan (404)"
        elif "refused" in msg.lower():
            msg = "port RTSP ditolak, cek IP dan port"
        return {"ok": False, "error": msg[:160]}
    try:
        s = json.loads(r.stdout)["streams"][0]
        return {"ok": True, "info": f"{s.get('codec_name', '?').upper()} {s.get('width')}×{s.get('height')}"}
    except (ValueError, KeyError, IndexError):
        return {"ok": False, "error": "stream tanpa video"}
