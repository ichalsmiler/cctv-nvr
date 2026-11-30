# CLAUDE.md: konteks proyek cctv-nvr (serah terima antar akun/sesi)

File ini dimuat otomatis oleh Claude Code di folder ini, dari akun mana pun.
Isinya ringkasan kondisi terakhir supaya pekerjaan bisa dilanjutkan tanpa
membaca ulang seluruh kode. **Tidak berisi password**: password ada di server
(`/opt/cctv-src/.env`, root-only).

Terakhir diperbarui: 2026-11-30.

## Di mana semuanya

- Kode: fork publik https://github.com/ichalsmiler/cctv-nvr (branch `main`),
  upstream ahwanulm/cctv-nvr. Salinan lokal: `F:\apps\nvr` (remote `mine` = fork,
  `origin` = upstream). Rilis = commit lalu `git push mine main`.
- Server: container LXC 113 di Proxmox, hostname `nvr`, IP 192.168.110.5,
  Debian 13 x86_64, 2 core, RAM 2 GB, disk 49 GB. Zona waktu Asia/Makassar (WITA).
- SSH: `ssh nvr` = user `smiler`, key `~/.ssh/id_ed25519_server` (ada di
  `~/.ssh/config` PC ini). `smiler` punya sudo tanpa password.
  Akun/PC lain perlu key ini atau menambahkan public key-nya sendiri ke
  `/home/smiler/.ssh/authorized_keys`.
- Di server: sumber `/opt/cctv-src` (git, `-c safe.directory=/opt/cctv-src`),
  aplikasi terpasang `/opt/cctv`, pengaturan `/opt/cctv-src/.env`.
- Panel: https://192.168.110.5/ (sertifikat self-signed, login user `admin`).
- Kamera utama: Ezviz di 192.168.110.3 (3840x2160 + 1280x720, sudah H.264,
  GOP 1 dtk). Maksimal 2 sesi RTSP ke kamera ini.
- Rekaman: `/mnt/hdd` masih di disk container (~0,5 GB/jam, cukup ~2 hari).

## Instal / update / pindah server

    curl -fsSL https://raw.githubusercontent.com/ichalsmiler/cctv-nvr/main/setup.sh | sudo bash
    sudo /opt/cctv-src/backup.sh      # di server lama -> /root/cctv-backup-*.tar.gz, salin ke /root server baru

## Peta kode (baca hanya bagian yang diubah)

- `app/web.py`: server HTTP. do_GET / do_POST; POST lewat `_gate()` +
  `_same_origin()`. Login = cookie `cctv_session` (PBKDF2 `CCTV_PASS_HASH`
  di web.env, kunci 5 gagal/IP atau 30 total per 15 menit). `/api/auth` untuk
  nginx auth_request. Kerja root lewat `priv()` -> `app/cctv-priv.py` (sudo),
  fungsi `*_local` melakukan kerjanya.
- `app/cctv-priv.py`: satu-satunya perintah sudo untuk user `cctv`
  (hls-start/stop, record, zones, notify-save, cam-list/save/delete/test, events).
- `app/camadmin.py`: kelola kamera (cameras.json, cams/<id>.env,
  go2rtc-cams.yaml = config go2rtc kedua). Kamera legacy `h6c` = kamera utama.
- `app/panel.html`: UI satu file. Dialog Sistem `#sys`, Telegram `#tgDlg`,
  kamera `#camDlg`. Helper JS `$`, `esc`, `api`, `camUrl`, `tgPost`.
- `app/motion.py`: deteksi gerak + notifikasi Telegram (NOTIFY_ON person|vehicle|both|all).
- `app/person.py`: YOLOX `detect_all` = orang + kendaraan sekali jalan;
  model dipilih s > tiny > nano dari `/opt/cctv/models` (sekarang yolox_s).
- `tools/onvif_codec.py`: codec/GOP kamera lewat ONVIF.
- `install.sh` (idempoten, dipanggil setup.sh), `setup.sh`, `backup.sh`.
- nginx: `conf/nginx-cctv*.conf` -> snippets cctv-locations / cctv-headers,
  conf.d/cctv-limits, HTTPS di `/etc/nginx/cctv-ssl`.

## Cara kerja yang disepakati

- Jangan baca ulang seluruh file besar; baca bagian yang diubah saja.
- Hotfix cepat: scp file -> `sed -i "s/\r$//"` -> salin ke `/opt/cctv-src/app/`
  dan `sudo install` ke `/opt/cctv/` -> restart unit terkait. Lalu commit + push.
- DNS router (192.168.110.1) sering gagal: ulangi curl/pip/git.
  Koneksi laptop <-> nvr kadang putus beberapa menit: tunggu dan ulangi.
- Jangan login ke panel lewat browser (memasukkan password). Tes dari server:
  curl ke https://127.0.0.1 memakai kredensial di `/opt/cctv-src/.env`.
- Akses `ssh pve` (host Proxmox) ditolak; langkah di Proxmox dikerjakan user.

## Tugas yang ditunda (lanjutkan saat diminta "lanjutkan")

1. Jalankan `cctv-recorder`, `cctv-motion`, `cctv-ptzd` sebagai user `cctv`
   (masih root). Perhatikan tulis ke `$HDD_MOUNT/cctv`, file state di
   `/opt/cctv`, socket ptzd di `/run`, keterbacaan camera.env / cams/*.env,
   dan `recmanual.sh` yang me-restart recorder.
2. Mount HDD 465 GB (`sda` di host Proxmox) ke `/mnt/hdd` di CT 113. Bagian
   Proxmox (`pct set 113 -mp0 ...`) dijalankan user; lalu pindahkan rekaman
   dan cek retensi 14 hari.
3. Tes `setup.sh` di CT Debian yang benar-benar baru (baru dites mode update).
