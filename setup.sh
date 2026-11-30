#!/usr/bin/env bash
# One-command install of the CCTV NVR on a fresh Debian / Ubuntu server.
#
#   New server, start fresh (asks for camera IP, passwords, ...):
#     curl -fsSL https://raw.githubusercontent.com/ichalsmiler/cctv-nvr/main/setup.sh | sudo bash
#
#   Move from an old server (settings, cameras, Telegram, zones, PTZ home):
#     on the old one:  sudo /opt/cctv-src/backup.sh          -> /root/cctv-backup-*.tar.gz
#     copy that file to the new server's /root/, then run the same curl line;
#     the newest /root/cctv-backup-*.tar.gz is restored automatically.
#     Or name it:  ... | sudo bash -s -- /path/to/cctv-backup.tar.gz
#
# Recordings are not moved (they stay on the old disk). Re-running is safe:
# it updates the code and keeps every setting.
#
# Non-interactive: set the answers in the environment, e.g.
#   curl ... | sudo CAM_IP=192.168.1.10 CAM_PASS=ABCDEF CCTV_PASS=secret bash
set -euo pipefail

REPO="${CCTV_REPO:-https://github.com/ichalsmiler/cctv-nvr.git}"
BRANCH="${CCTV_BRANCH:-main}"
SRC="${CCTV_SRC:-/opt/cctv-src}"
DEST=/opt/cctv

c() { printf '\033[%sm%s\033[0m' "$1" "$2"; }
log() { printf '%s %s\n' "$(c '1;36' '==>')" "$*"; }
warn() { printf '%s %s\n' "$(c '1;33' 'PERHATIAN:')" "$*"; }
die() { printf '%s %s\n' "$(c '1;31' 'GAGAL:')" "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "jalankan sebagai root (pakai sudo)"
command -v apt-get >/dev/null || die "butuh Debian / Ubuntu (apt-get)"

# Questions go to the terminal even when this script arrives through a pipe.
TTY=/dev/tty
[[ -r $TTY ]] || TTY=""
ask() {   # ask VAR "question" "default" [secret]
  local var=$1 q=$2 def=${3:-} secret=${4:-} ans=""
  if [[ -n "${!var:-}" ]]; then return; fi
  if [[ -z $TTY ]]; then
    [[ -n $def ]] || die "$var belum diisi (tidak ada terminal untuk bertanya; set $var=...)"
    printf -v "$var" '%s' "$def"; return
  fi
  while :; do
    if [[ -n $secret ]]; then
      read -r -s -p "$q${def:+ [$def]}: " ans <"$TTY"; echo >"$TTY"
    else
      read -r -p "$q${def:+ [$def]}: " ans <"$TTY"
    fi
    ans=${ans:-$def}
    [[ -n $ans ]] && break
    echo "  wajib diisi" >"$TTY"
  done
  printf -v "$var" '%s' "$ans"
}

retry() { local n; for n in 1 2 3 4 5; do "$@" && return 0; sleep 4; done; return 1; }

# ----------------------------------------------------------- packages ------
log "memasang paket dasar"
export DEBIAN_FRONTEND=noninteractive
retry apt-get update -qq
retry apt-get install -y -qq --no-install-recommends git curl ca-certificates sudo tzdata \
  python3 python3-pip >/dev/null

# --------------------------------------------------------------- code ------
if [[ -d "$SRC/.git" ]]; then
  log "memperbarui kode di $SRC"
  git -c safe.directory="$SRC" -C "$SRC" remote set-url origin "$REPO"
  git -c safe.directory="$SRC" -C "$SRC" fetch -q origin "$BRANCH" || warn "git fetch gagal, pakai kode yang ada"
  git -c safe.directory="$SRC" -C "$SRC" checkout -q "$BRANCH" 2>/dev/null || true
  git -c safe.directory="$SRC" -C "$SRC" reset -q --hard "origin/$BRANCH" 2>/dev/null || true
else
  log "mengunduh kode dari $REPO"
  rm -rf "$SRC"
  retry git clone -q --branch "$BRANCH" "$REPO" "$SRC" || die "git clone gagal"
fi
git config --system --add safe.directory "$SRC" 2>/dev/null || true
cd "$SRC"

# ------------------------------------------------------------ restore ------
BACKUP="${1:-${CCTV_BACKUP:-}}"
if [[ -z $BACKUP ]]; then
  BACKUP=$(ls -t /root/cctv-backup-*.tar.gz 2>/dev/null | head -1 || true)
fi
if [[ -n $BACKUP ]]; then
  [[ -f $BACKUP ]] || die "file backup tidak ada: $BACKUP"
  log "memulihkan pengaturan dari $BACKUP"
  tmp=$(mktemp -d)
  tar -xzf "$BACKUP" -C "$tmp"
  [[ -f "$tmp/env" ]] || die "backup rusak: tidak ada env"
  if [[ -f "$SRC/.env" ]] && ! cmp -s "$tmp/env" "$SRC/.env"; then
    cp "$SRC/.env" "$SRC/.env.before-restore"
  fi
  install -m 600 "$tmp/env" "$SRC/.env"
  mkdir -p "$DEST"
  [[ -d "$tmp/state" ]] && cp -a "$tmp/state/." "$DEST/"
  rm -rf "$tmp"
fi

# ---------------------------------------------------------- questions ------
if [[ ! -f "$SRC/.env" ]]; then
  echo
  log "pengaturan awal (Enter = pakai nilai dalam kurung)"
  ip_def=$(hostname -I 2>/dev/null | awk '{print $1}')
  ask CAM_IP     "IP kamera utama (Ezviz)" ""
  ask CAM_USER   "Username kamera" "admin"
  ask CAM_PASS   "Password kamera (Ezviz: verification code di stiker)" "" secret
  ask CCTV_USER  "Username login panel" "admin"
  ask CCTV_PASS  "Password login panel" "" secret
  ask HDD_MOUNT  "Folder penyimpanan rekaman" "/mnt/hdd"
  ask PUBLIC_HOST "Alamat panel (IP server atau domain)" "$ip_def"
  for v in CAM_IP CAM_USER CAM_PASS CCTV_USER CCTV_PASS HDD_MOUNT PUBLIC_HOST; do
    [[ "${!v}" != *$'\n'* ]] || die "$v tidak boleh berisi baris baru"
  done
  umask 077
  cat > "$SRC/.env" <<ENV
CAM_IP=$CAM_IP
CAM_USER=$CAM_USER
CAM_PASS=$CAM_PASS
CCTV_USER=$CCTV_USER
CCTV_PASS=$CCTV_PASS
EZVIZ_USER=
EZVIZ_PASS=
EZVIZ_SN=
HDD_MOUNT=$HDD_MOUNT
PUBLIC_HOST=$PUBLIC_HOST
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
NOTIFY_GAP=120
ENV
  umask 022
fi

# ----------------------------------------------------------- timezone ------
# Recording file names, the panel's "today" and the timeline use the server's
# clock, so it must be the cameras' local time, not UTC.
cur_tz=$(timedatectl show -p Timezone --value 2>/dev/null || cat /etc/timezone 2>/dev/null || echo UTC)
if [[ "${TZ_NAME:-}" == "keep" ]]; then
  log "zona waktu dibiarkan: $cur_tz"
elif [[ -n "${TZ_NAME:-}" || "$cur_tz" == "UTC" || "$cur_tz" == "Etc/UTC" ]]; then
  ask TZ_NAME "Zona waktu (WIB Asia/Jakarta, WITA Asia/Makassar, WIT Asia/Jayapura)" "Asia/Jakarta"
  if [[ -f "/usr/share/zoneinfo/$TZ_NAME" ]]; then
    timedatectl set-timezone "$TZ_NAME" 2>/dev/null || ln -sf "/usr/share/zoneinfo/$TZ_NAME" /etc/localtime
    echo "$TZ_NAME" > /etc/timezone
    log "zona waktu: $TZ_NAME"
  else
    warn "zona waktu $TZ_NAME tidak dikenal, dibiarkan $cur_tz"
  fi
fi

# --------------------------------------------------------------- disk ------
hdd=$(grep -E '^HDD_MOUNT=' "$SRC/.env" | cut -d= -f2-)
mkdir -p "${hdd:-/mnt/hdd}"
if ! mountpoint -q "${hdd:-/mnt/hdd}"; then
  warn "${hdd:-/mnt/hdd} bukan disk terpisah; rekaman memakai disk sistem ($(df -h "${hdd:-/mnt/hdd}" | awk 'NR==2{print $4}') bebas)"
fi

# ------------------------------------------------------------ install ------
log "menjalankan install.sh"
chmod +x "$SRC/install.sh"
"$SRC/install.sh"

# ---------------------------------------------------------- the helper -----
chmod +x "$SRC/backup.sh" 2>/dev/null || true
host=$(grep -E '^PUBLIC_HOST=' "$SRC/.env" | cut -d= -f2-)
user=$(grep -E '^CCTV_USER=' "$SRC/.env" | cut -d= -f2-)
echo
log "$(c '1;32' 'selesai.') Buka https://$host/  (login: $user)"
echo "    Sertifikat HTTPS buatan sendiri: browser memberi peringatan sekali per perangkat, pilih lanjutkan."
echo "    Kamera tambahan dan notifikasi Telegram: menu Sistem di panel."
echo "    Backup pengaturan untuk pindah server: sudo $SRC/backup.sh"
echo "    Update ke versi terbaru: jalankan perintah instalasi yang sama lagi."
