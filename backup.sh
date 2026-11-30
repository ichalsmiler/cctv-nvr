#!/usr/bin/env bash
# Back up this NVR's settings for a move to another server (see setup.sh).
#
#   sudo /opt/cctv-src/backup.sh [output.tar.gz]
#
# Contains: the install .env (camera + panel passwords), the camera list and
# per-camera credentials, extra go2rtc streams, Telegram settings, motion
# zones, PTZ "front" positions and the camera encoder backups. NOT the code,
# the models or any recording. The file holds passwords: keep it private.
set -euo pipefail

SRC="${CCTV_SRC:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
DEST=/opt/cctv
OUT="${1:-/root/cctv-backup-$(date +%Y%m%d-%H%M%S).tar.gz}"

[[ $EUID -eq 0 ]] || { echo "jalankan sebagai root (sudo)" >&2; exit 1; }
[[ -f "$SRC/.env" ]] || { echo "tidak ada $SRC/.env" >&2; exit 1; }

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
install -m 600 "$SRC/.env" "$tmp/env"
mkdir -p "$tmp/state"
# Everything under /opt/cctv except what install.sh recreates (code, binary,
# models, page assets, files rendered from .env).
( cd "$DEST" && find . -mindepth 1 \
    \( -name '*.py' -o -name '*.sh' -o -name go2rtc -o -name models -o -name static \
       -o -name __pycache__ -o -name 'panel.html' -o -name '*.png' -o -name '*.webmanifest' \
       -o -name 'sw.js' -o -name 'go2rtc.yaml' -o -name 'camera.env' -o -name 'web.env' \
       -o -name 'ezviz.env' -o -name 'cctv.env' -o -name '*.tmp' -o -name '*.sock' \) -prune \
    -o -type f -print0 ) | tar -C "$DEST" --null -T - -cf - | tar -C "$tmp/state" -xf -

umask 077
tar -C "$tmp" -czf "$OUT" env state
chmod 600 "$OUT"
echo "backup: $OUT ($(du -h "$OUT" | cut -f1))"
echo "isi:"; tar -tzf "$OUT" | sed 's/^/  /'
echo
echo "Salin ke /root/ di server baru, lalu jalankan perintah instalasi (setup.sh)."
