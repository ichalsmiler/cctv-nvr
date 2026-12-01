#!/usr/bin/env python3
"""The few things the panel needs root for, behind one narrow door.

cctv-web runs as the unprivileged user `cctv`. Whatever must touch root-owned
files or systemd goes through here, and only through here:

    sudo -n /usr/bin/python3 /opt/cctv/cctv-priv.py <action> [arg] < request.json

/etc/sudoers.d/cctv allows exactly that command line for `cctv`. Every action
validates its own input; nothing here runs a command or path that came from
the request. Reply: one JSON object on stdout, exit 0 (also for {"ok": false}).

Actions
  hls-start <cam> | hls-stop <cam>   on-demand HLS muxer of a camera
  record on|off                       manual recording toggle (recmanual.sh)
  zones <cam>       {"ignore": [...]} motion ignore zones
  notify-save       {...}            Telegram settings (notify.env)
  rec-save          {...}            recording mode (record.json)
  pass-save         {"new": ...}     panel password (web.env + .env)
  cam-list | cam-save | cam-delete | cam-test   camera management (camadmin)
  events <limit>                      Ezviz cloud events (reads ezviz.env)
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("CCTV_PRIV", "1")   # web.py: do the work, do not re-enter sudo


def out(obj, code=0):
    sys.stdout.write(json.dumps(obj))
    sys.stdout.flush()
    sys.exit(code)


def body():
    raw = sys.stdin.read(65536) if not sys.stdin.isatty() else ""
    if not raw.strip():
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("format salah")
    return data


def main(argv):
    if len(argv) < 2:
        out({"ok": False, "error": "usage"}, 2)
    action, arg = argv[1], (argv[2] if len(argv) > 2 else "")

    import cams
    by_id = {c["id"]: c for c in cams.load()}

    def cam():
        c = by_id.get(arg)
        if c is None:
            raise ValueError("kamera tidak dikenal")
        return c

    if action in ("hls-start", "hls-stop"):
        verb = "start" if action == "hls-start" else "stop"
        subprocess.run(["systemctl", verb, cam()["hls_unit"]], capture_output=True, timeout=25)
        out({"ok": True})

    if action == "record":
        if arg not in ("on", "off"):
            raise ValueError("mode harus on atau off")
        r = subprocess.run([os.path.join(HERE, "recmanual.sh"), arg],
                           capture_output=True, text=True, timeout=25)
        out({"ok": r.returncode == 0, "out": (r.stdout or "")[:300]})

    if action == "events":
        limit = max(1, min(int(arg or 50), 500))
        r = subprocess.run(["python3", os.path.join(HERE, "events.py"), str(limit)],
                           capture_output=True, text=True, timeout=40)
        try:
            out({"ok": True, "items": json.loads(r.stdout or "[]")})
        except ValueError:
            out({"ok": True, "items": []})

    import web    # the validated implementations live there (CCTV_PRIV=1)
    if action == "zones":
        out({"ok": True, "ignore": web.write_zones_local(cam(), body().get("ignore", []))})
    if action == "pass-save":
        out({"ok": True, **web.write_password_local(body())})
    if action == "rec-save":
        out({"ok": True, **web.write_rec_settings_local(body())})
    if action == "notify-save":
        out({"ok": True, **web.write_notify_local(body())})

    import camadmin
    if action == "cam-list":
        out(camadmin.listing())
    if action == "cam-test":
        out(camadmin.probe(body()))
    if action == "cam-save":
        out({"ok": True, "id": camadmin.save(body())})
    if action == "cam-delete":
        camadmin.remove(str(body().get("id") or ""))
        out({"ok": True})

    out({"ok": False, "error": "aksi tidak dikenal"}, 2)


if __name__ == "__main__":
    try:
        main(sys.argv)
    except SystemExit:
        raise
    except (ValueError, KeyError, TypeError) as e:
        out({"ok": False, "error": str(e)[:200], "bad_request": True})
    except Exception as e:     # never leak a traceback to the panel
        out({"ok": False, "error": f"gagal: {type(e).__name__}: {str(e)[:160]}"})
