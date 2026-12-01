# CLAUDE.md: konteks proyek cctv-nvr (serah terima antar akun/sesi)

File ini dimuat otomatis oleh Claude Code di folder ini, dari akun mana pun.
Isinya ringkasan kondisi terakhir supaya pekerjaan bisa dilanjutkan tanpa
membaca ulang seluruh kode. **Tidak berisi password**: password ada di server
(`/opt/cctv-src/.env`, root-only).

Terakhir diperbarui: 2026-12-01.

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
- IP kedua: eth0 172.16.32.155/24 (DHCP, gateway 172.16.32.1). Route default
  tetap di eth1, jadi balasan dari IP ini dipaksa keluar eth0 oleh
  `/etc/network/if-up.d/cctv-eth0-route` (tabel 132, rule prio 1000). Tanpa
  itu panel di 172.16.32.155 tidak bisa dibuka dari luar subnetnya.
- Panel: https://192.168.110.5/ dan https://172.16.32.155/ (sertifikat
  self-signed, login user `admin`; ganti password di Sistem -> Ganti password).
- Akses publik: https://cctv.ichalsmiler.my.id/ lewat Cloudflare Tunnel yang
  connector-nya di mesin LAIN (bukan nvr). Per 2026-12-01 hasilnya 502 dan
  tidak ada koneksi yang sampai ke nvr; lihat tugas ditunda no. 4.
- Kamera utama: Ezviz di 192.168.110.3 (3840x2160 + 1280x720, sudah H.264,
  GOP 1 dtk). Maksimal 2 sesi RTSP ke kamera ini.
- Kamera `home`: Ezviz dual-lensa di 192.168.120.11, HEVC. Channel 101/102 =
  lensa lebar diam (id `home`, PTZ mati), 201/202 = lensa PT (id `home-pt`,
  PTZ nyala). Kamera ini menerima 4 sesi RTSP sekaligus.
- Rekaman: `/mnt/hdd` masih di disk container (~0,5 GB/jam, cukup ~2 hari).
  Mode rekam (always/motion/person) dan retensi ada di `/opt/cctv/record.json`
  (panel: Sistem -> Pengaturan rekaman); default retensi = sampai disk penuh,
  lalu `ensure_space()` menghapus yang terlama. Telegram per kamera:
  `NOTIFY_CAMS` di notify.env.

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
4. Cloudflare Tunnel (502). Saran: pasang cloudflared di nvr, Service di
   dashboard `http://localhost:80` (nginx tidak me-redirect 127.0.0.1), mode
   `--protocol http2` (README). Token dijalankan user sendiri:
   `sudo cloudflared service install <TOKEN>`; matikan connector lama.
