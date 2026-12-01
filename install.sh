#!/usr/bin/env bash
# Install the CCTV stack onto an Armbian/Ubuntu box (the STB).
#
# Run from the repo root, as root:
#   cp .env.example .env && $EDITOR .env && sudo ./install.sh
#
# It is idempotent: re-running redeploys the code and restarts the services.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="${DEST:-/opt/cctv}"

log() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "must run as root"

# ---------------------------------------------------------------- .env ------
[[ -f "$REPO_DIR/.env" ]] || die "missing $REPO_DIR/.env (copy .env.example)"
# shellcheck disable=SC1091
set -a; . "$REPO_DIR/.env"; set +a

for v in CAM_IP CAM_USER CAM_PASS CCTV_USER CCTV_PASS HDD_MOUNT PUBLIC_HOST; do
  [[ -n "${!v:-}" ]] || die "$v is empty in .env"
done

# ------------------------------------------------------- dependencies ------
log "installing dependencies"
if command -v apt-get >/dev/null; then
  apt-get update -qq
  apt-get install -y --no-install-recommends \
    ffmpeg python3 nginx curl openssl sudo
fi
command -v ffmpeg  >/dev/null || die "ffmpeg not installed"
command -v python3 >/dev/null || die "python3 not installed"

# ------------------------------------------- person detection (optional) ----
# YOLOX on each motion photo (app/person.py): people and vehicles. numpy
# speeds the motion detector up too. Skip with PERSON=0; motion detection
# works without it. PERSON_MODEL_NAME picks the model (person.py uses the most
# accurate one present):
#   yolox_s    640 px, most accurate, ~0.25 s/photo on 2 x86 cores (default)
#   yolox_tiny 416 px, ~0.12 s/photo     yolox_nano 416 px, ~0.09 s (ARM STB)
if [[ "${PERSON:-1}" == "1" ]]; then
  pm="${PERSON_MODEL_NAME:-yolox_s}"
  case "$pm" in
    yolox_s)    sum=c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063 ;;
    yolox_tiny) sum=427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7 ;;
    yolox_nano) sum=c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d ;;
    *) die "PERSON_MODEL_NAME must be yolox_s, yolox_tiny or yolox_nano" ;;
  esac
  log "person/vehicle detection: numpy + onnxruntime + $pm.onnx"
  command -v pip3 >/dev/null || apt-get install -y --no-install-recommends python3-pip >/dev/null
  pip3 install --break-system-packages --no-cache-dir -q numpy >/dev/null 2>&1 || true
  # --no-deps: onnxruntime's optional extras (sympy, coloredlogs, ...) are not
  # needed for inference and would cost space on a small root fs
  for i in 1 2 3; do
    python3 -c "import onnxruntime" 2>/dev/null && break
    pip3 install --break-system-packages --no-cache-dir -q --no-deps onnxruntime >/dev/null 2>&1 || sleep 3
  done
  python3 -c "import onnxruntime" 2>/dev/null || log "  onnxruntime not installed; person detection stays off"
  mkdir -p "$DEST/models"
  model="$DEST/models/$pm.onnx"
  if ! echo "$sum  $model" | sha256sum -c --quiet 2>/dev/null; then
    curl -fsSL --retry 3 -o "$model.part"       "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/$pm.onnx"       && echo "$sum  $model.part" | sha256sum -c --quiet       && mv "$model.part" "$model"       || { rm -f "$model.part"; log "  model download/checksum failed; person detection stays off"; }
  fi
  # a smaller model left over from an earlier install would be ignored anyway
  # (person.py prefers s > tiny > nano); remove the ones above the choice
  case "$pm" in
    yolox_tiny) rm -f "$DEST/models/yolox_s.onnx" ;;
    yolox_nano) rm -f "$DEST/models/yolox_s.onnx" "$DEST/models/yolox_tiny.onnx" ;;
  esac
fi

# ------------------------------------------------------------ go2rtc -------
if [[ ! -x "$DEST/go2rtc" ]]; then
  log "go2rtc binary not found at $DEST/go2rtc"
  arch="$(uname -m)"
  case "$arch" in
    aarch64|arm64) gz="go2rtc_linux_arm64" ;;
    armv7l|armv6l) gz="go2rtc_linux_arm"   ;;
    x86_64)        gz="go2rtc_linux_amd64" ;;
    *) die "unsupported arch $arch" ;;
  esac
  mkdir -p "$DEST"
  log "downloading $gz"
  curl -fsSL "https://github.com/AlexxIT/go2rtc/releases/latest/download/$gz" \
    -o "$DEST/go2rtc" || die "go2rtc download failed; place the binary manually"
  chmod +x "$DEST/go2rtc"
fi

# --------------------------------------------------------------- code ------
log "installing application files into $DEST"
mkdir -p "$DEST/backup"
for f in "$REPO_DIR"/app/*; do
  [[ -f "$f" ]] || continue
  case "$f" in
    *.py|*.sh) install -m 0755 "$f" "$DEST/$(basename "$f")" ;;
    *)         install -m 0644 "$f" "$DEST/$(basename "$f")" ;;   # panel.html
  esac
done
mkdir -p "$DEST/static"

# hls.js (HLS fallback for iOS) served from this box, not a CDN: a CDN script
# would run inside the logged-in panel. Pinned version + checksum.
hls="$DEST/static/hls.min.js"
hls_sum=484054e8cd03d3f6d1781fb7f402bdc318d8a4c527f933a95c624e27cc9a9470
if ! echo "$hls_sum  $hls" | sha256sum -c --quiet 2>/dev/null; then
  curl -fsSL --retry 3 -o "$hls.part" https://cdn.jsdelivr.net/npm/hls.js@1.5.17/dist/hls.min.js     && echo "$hls_sum  $hls.part" | sha256sum -c --quiet && mv "$hls.part" "$hls"     || { rm -f "$hls.part"; log "  hls.js download failed; iPhone/Safari live view falls back to nothing"; }
fi
chmod 644 "$hls" 2>/dev/null || true

# ------------------------------------------------- the panel's own user ----
# cctv-web runs as `cctv`, not root. Root jobs go through cctv-priv.py, the
# only command its sudoers rule allows.
if ! id cctv >/dev/null 2>&1; then
  log "creating system user cctv"
  useradd --system --home-dir /var/lib/cctv --shell /usr/sbin/nologin cctv
fi
install -d -o cctv -g cctv -m 0700 /var/lib/cctv
cat > /etc/sudoers.d/cctv <<'SUDO'
# CCTV panel (user cctv): only the root helper, nothing else.
Defaults:cctv !requiretty
cctv ALL=(root) NOPASSWD: /usr/bin/python3 /opt/cctv/cctv-priv.py *
SUDO
chmod 440 /etc/sudoers.d/cctv
visudo -cf /etc/sudoers.d/cctv >/dev/null || { rm -f /etc/sudoers.d/cctv; die "sudoers rule invalid"; }
# Files the panel writes itself (snapshots, playback cache).
install -d -o cctv -g cctv -m 0755 "$HDD_MOUNT/cctv/snap" "$HDD_MOUNT/cctv/playcache"
chown -R cctv:cctv "$HDD_MOUNT/cctv/snap" "$HDD_MOUNT/cctv/playcache"

# ----------------------------------------------------------- secrets -------
# The panel password is stored only as a PBKDF2 hash (web.py checks it).
umask 077
pw_hash=$(CCTV_PASS="$CCTV_PASS" python3 -c '
import base64, hashlib, os
salt = os.urandom(16)
dk = hashlib.pbkdf2_hmac("sha256", os.environ["CCTV_PASS"].encode(), salt, 240000)
print("pbkdf2_sha256$240000$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode())')
cat > "$DEST/web.env" <<ENV
CCTV_USER=$CCTV_USER
CCTV_PASS_HASH=$pw_hash
ENV

cat > "$DEST/ezviz.env" <<ENV
EZVIZ_USER=${EZVIZ_USER:-}
EZVIZ_PASS=${EZVIZ_PASS:-}
EZVIZ_SN=${EZVIZ_SN:-}
ENV

# PTZ runs over ONVIF on the LAN and needs the camera credentials too.
# Kept in its own file so the service unit never carries a password.
cat > "$DEST/camera.env" <<ENV
CAM_IP=$CAM_IP
CAM_USER=$CAM_USER
CAM_PASS=$CAM_PASS
ENV

# Optional motion notifications (motion.py does nothing without both values).
# The panel (Sistem -> Notifikasi Telegram) edits this file too, so a re-run
# keeps it unless .env itself carries a token.
if [[ -n "${TELEGRAM_BOT_TOKEN:-}" || ! -f "$DEST/notify.env" ]]; then
# the cameras chosen in the panel survive a token from .env
keep_cams=$(grep '^NOTIFY_CAMS=' "$DEST/notify.env" 2>/dev/null || true)
cat > "$DEST/notify.env" <<ENV
TELEGRAM_BOT_TOKEN=${TELEGRAM_BOT_TOKEN:-}
TELEGRAM_CHAT_ID=${TELEGRAM_CHAT_ID:-}
NOTIFY_GAP=${NOTIFY_GAP:-120}
NOTIFY_ON=${NOTIFY_ON:-person}
ENV
[[ -n "$keep_cams" ]] && echo "$keep_cams" >> "$DEST/notify.env"
fi

# The panel (user cctv) reads these; nobody else may.
for f in web.env notify.env; do
  chown root:cctv "$DEST/$f" && chmod 640 "$DEST/$f"
done

# Non-secret settings every service needs. Without this, HDD_MOUNT from .env
# never reached recorder/motion/web/ptzd and they all silently used /mnt/hdd.
umask 022
cat > "$DEST/cctv.env" <<ENV
HDD_MOUNT=$HDD_MOUNT
ENV
umask 077

# ------------------------------------------------------- go2rtc config ------
log "rendering go2rtc.yaml"
# The password goes into an RTSP URL, so it is percent-encoded (an @ or : in
# it would otherwise end the userinfo), then escaped for sed's replacement
# side (| and & are special there).
urlenc() { python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"; }
sedrep() { printf '%s' "$1" | sed -e 's/[|&\\]/\\&/g'; }
sed -e "s|CAM_USER|$(sedrep "$(urlenc "$CAM_USER")")|g" \
    -e "s|CAM_PASS|$(sedrep "$(urlenc "$CAM_PASS")")|g" \
    -e "s|CAM_IP|$(sedrep "$CAM_IP")|g" \
    "$REPO_DIR/conf/go2rtc.yaml" > "$DEST/go2rtc.yaml"
chmod 600 "$DEST/go2rtc.yaml"
# Extra cameras added from the panel live in their own file (camadmin.py);
# go2rtc.service loads it as a second -config. Never overwritten here.
if [[ ! -f "$DEST/go2rtc-cams.yaml" ]]; then
  printf 'streams: {}\n' > "$DEST/go2rtc-cams.yaml"
fi
chmod 600 "$DEST/go2rtc-cams.yaml"

# ---------------------------------------------------------- nginx ----------
log "configuring nginx for $PUBLIC_HOST"
install -d /etc/nginx/sites-available /etc/nginx/sites-enabled /etc/nginx/snippets /etc/nginx/conf.d
rm -f /etc/nginx/cctv.htpasswd                  # Basic auth is gone (login page)
rm -f /etc/nginx/sites-enabled/default          # stock welcome page
install -m 0644 "$REPO_DIR/conf/nginx-cctv-locations.conf" /etc/nginx/snippets/cctv-locations.conf
install -m 0644 "$REPO_DIR/conf/nginx-cctv-headers.conf"   /etc/nginx/snippets/cctv-headers.conf
install -m 0644 "$REPO_DIR/conf/nginx-cctv-limits.conf"    /etc/nginx/conf.d/cctv-limits.conf

# HTTPS with a self-signed certificate (10 years) for the LAN. Browsers warn
# once per device; put a real certificate in the same two files if the box
# gets a domain. Kept across re-runs.
ssl=/etc/nginx/cctv-ssl
if [[ ! -s "$ssl/cert.pem" || ! -s "$ssl/key.pem" ]]; then
  log "creating self-signed HTTPS certificate"
  install -d -m 0700 "$ssl"
  san="DNS:localhost,IP:127.0.0.1"
  if [[ "$PUBLIC_HOST" =~ ^[0-9.]+$ ]]; then san="IP:$PUBLIC_HOST,$san"; else san="DNS:$PUBLIC_HOST,$san"; fi
  for ip in $(hostname -I 2>/dev/null); do
    [[ "$ip" =~ ^[0-9.]+$ && "$ip" != "$PUBLIC_HOST" ]] && san="$san,IP:$ip"
  done
  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=$PUBLIC_HOST" \
    -addext "subjectAltName=$san" -keyout "$ssl/key.pem" -out "$ssl/cert.pem" >/dev/null 2>&1
  chmod 600 "$ssl/key.pem"
fi

sed "s|cctv.example.com|$PUBLIC_HOST|" \
  "$REPO_DIR/conf/nginx-cctv.conf" > "/etc/nginx/sites-available/$PUBLIC_HOST.conf"
ln -sf "/etc/nginx/sites-available/$PUBLIC_HOST.conf" \
       "/etc/nginx/sites-enabled/$PUBLIC_HOST.conf"
nginx -t
systemctl reload nginx

# --------------------------------------------------------- systemd ---------
log "installing systemd units"
for u in "$REPO_DIR"/systemd/*.service; do
  install -m 0644 "$u" "/etc/systemd/system/$(basename "$u")"
done
systemctl daemon-reload

log "enabling services"
# cctv-hls stays disabled: web.py starts it on demand. See systemd/cctv-hls.service
for s in go2rtc cctv-web cctv-recorder cctv-motion cctv-ptzd; do
  systemctl enable "$s" >/dev/null 2>&1 || true
  systemctl restart "$s"
done
systemctl disable --now cctv-hls >/dev/null 2>&1 || true

# Extra cameras (added in the panel, or restored by setup.sh from a backup):
# start their motion / PTZ instances too.
if [[ -f "$DEST/cameras.json" ]]; then
  while read -r cid ptz; do
    [[ -n "$cid" ]] || continue
    log "camera $cid"
    systemctl enable "cctv-motion@$cid" >/dev/null 2>&1 || true
    systemctl restart "cctv-motion@$cid" || true
    if [[ "$ptz" == "1" ]]; then
      systemctl enable "cctv-ptzd@$cid" >/dev/null 2>&1 || true
      systemctl restart "cctv-ptzd@$cid" || true
    fi
  done < <(python3 -c '
import json, sys
try:
    raw = json.load(open(sys.argv[1]))
except Exception:
    raw = []
raw = raw.get("cameras", []) if isinstance(raw, dict) else raw
for c in raw:
    if isinstance(c, dict) and not c.get("legacy") and c.get("id"):
        print(c["id"], 1 if c.get("ptz", True) else 0)
' "$DEST/cameras.json")
fi

# ------------------------------------------------------------- check -------
sleep 3
log "service status"
for s in go2rtc cctv-web cctv-recorder cctv-motion cctv-ptzd nginx; do
  printf '  %-14s %s\n' "$s" "$(systemctl is-active "$s")"
done

log "camera RTSP sessions (must be exactly 2)"
ss -tn 2>/dev/null | grep -c "$CAM_IP:554" || true

log "local panel"
curl -s -o /dev/null -w '  http://127.0.0.1:8090/ -> %{http_code}\n' \
  -u "$CCTV_USER:$CCTV_PASS" http://127.0.0.1:8090/ || true

log "done. Panel: https://$PUBLIC_HOST/  (login $CCTV_USER; self-signed certificate: accept the browser warning once)"
