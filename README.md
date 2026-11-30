# CCTV NVR di STB Android (Amlogic S905X)

Mengubah STB HG680P bekas jadi NVR + web server untuk kamera Ezviz CS-H6C:
**live view latency rendah, rekam ke HDD, PTZ, deteksi gerak, dan akses publik** —
tanpa cloud Ezviz, tanpa langganan, tanpa NVR fisik.

Dijalankan di Armbian (Debian) pada STB 4-core RAM 1–2 GB. Semua komponen
open source, semua rekaman tetap di HDD lokal.

![Panel CCTV NVR: live view dengan kontrol PTZ, timeline rekaman 24 jam, dan daftar kejadian gerak](screenshots/01-panel-utama.png)

<table>
  <tr>
    <td width="40%"><img src="screenshots/04-mobile.png" alt="Panel di layar HP"></td>
    <td>
      <img src="screenshots/02-zona-gerak.png" alt="Menggambar zona yang diabaikan deteksi gerak"><br><br>
      <img src="screenshots/03-sistem.png" alt="Status sistem dan sisa ruang HDD">
    </td>
  </tr>
  <tr>
    <td align="center"><sub>Tampilan HP</sub></td>
    <td align="center"><sub>Zona abaikan deteksi gerak · Status sistem dan HDD</sub></td>
  </tr>
</table>

<sub>Screenshot diambil dari panel versi dev dengan data contoh (pola warna uji), bukan rekaman kamera asli.</sub>

```
┌──────────┐  RTSP   ┌─────────┐  H.264 MSE   ┌────────┐
│ Ezviz    │────────▶│ go2rtc  │─────────────▶│ Browser│  latency ~0.1 s
│ CS-H6C   │  2 sesi │         │  WebSocket   └────────┘
└──────────┘         └────┬────┘
                          │ RTSP copy
                          ▼
                     ┌─────────┐      ┌──────────┐
                     │recorder │─────▶│ HDD /mnt │
                     └─────────┘      └──────────┘
                     ┌─────────┐
                     │ motion  │  selisih piksel + gerbang fill
                     └────┬────┘
                          │ ring 2 fps
                          ▼
                  motion/.latest.jpg  (foto bukti instan)

 PTZ: panel ──unix socket──▶ ptzd.py ──ONVIF/HTTP LAN──▶ kamera
      (cloud Ezviz membalas "sukses" tanpa menggerakkan apa pun)
```

## Fitur

| Fitur | Cara kerja |
|---|---|
| **Live view** | go2rtc **MSE over WebSocket**, H.264 kamera di-relay tanpa transcode. **HD** 2304×1296 / **SD** 768×432. Latensi ~0.1 s. |
| **Banyak kamera + split cam** | Pemilih kamera di bilah atas (lihat "Kamera tambahan"). Tombol **Semua kamera** menampilkan semua kamera live sekaligus dalam grid (SD, hemat kuota; satu kolom di HP); klik satu petak untuk membukanya dengan PTZ, HD dan rekaman. Timeline dan daftar gerakan di bawah grid mengikuti kamera yang dipilih. Pilihan grid diingat per perangkat. |
| **Rekam ke HDD** | Segmentasi 2 menit, `-c:v copy` (nol transcode, H.264 asli kamera). Retensi 14 hari, hapus darurat kalau sisa disk < 15 GB. |
| **Putar ulang** | Rekaman diputar **langsung** di browser (tanpa konversi, bisa di-seek), dan klip berikutnya dimuat di elemen video kedua sehingga satu hari berjalan **tanpa jeda** seperti NVR. Klip HEVC lama masih dikonversi sekali (cache 8 GB). |
| **PTZ** | **ONVIF langsung di LAN** lewat daemon socket (`/api/ptz/{dir}`), ~60 ms per perintah. Tekan-tahan untuk bergerak. "Depan" bisa dibatalkan, catatan gerakannya tersimpan di disk. |
| **Deteksi gerak** | Selisih piksel lokal (160×90 grey, 10 fps, numpy) dengan gerbang *fill* + konfirmasi jendela. Satu decoder untuk deteksi + foto bukti. Diabaikan selama kamera diputar. **Zona abaikan** digambar di panel (ikon zona di rail). Notifikasi Telegram opsional, default hanya untuk orang. |
| **Deteksi orang** | YOLOX-nano (onnxruntime) pada foto setiap kejadian gerak — sampai 3 foto berjarak 1 detik, yang terbaik disimpan dengan kotaknya. Tab **Ada orang** di panel, warna oranye di timeline. ±1,3 detik CPU per foto; bukan deteksi atau pengenalan wajah. |
| **Aplikasi di HP (PWA)** | Panel bisa dipasang ke layar utama: Chrome/Edge → tombol "Pasang sebagai aplikasi" di Sistem (atau ikon pasang di bilah alamat), iPhone → Bagikan → Tambahkan ke Layar Utama. Hanya manifest, ikon, dan `sw.js` yang tersaji tanpa login; service worker tidak menyimpan apa pun (tampilan CCTV tidak boleh basi), hanya menampilkan "Tidak terhubung ke CCTV" saat box tidak terjangkau. Ikon dibuat ulang dengan `tools/make_icons.py`. |
| **Kotak orang di live** | Selama live ditonton, ptzd mendeteksi orang pada pembaca frame low-latency 1× per detik dan panel menggambar kotaknya di atas video (Sistem → "Tampilkan kotak orang di live"). ±80% satu core hanya selama ditonton; berhenti 6 detik setelah panel ditutup. |
| **Ikuti orang** | Tombol di pad PTZ. Saat ada kejadian berisi orang, ptzd memutar kamera ke arah orang itu, reaksi pertama ±2 detik, lalu satu koreksi tiap ±2–3 detik, sampai orangnya tidak terlihat 6 detik; 120 detik tanpa orang → kembali ke "Depan". Tombol apa pun yang ditekan orang menjeda pelacakan 45 detik. |
| **Akses publik** | nginx + Cloudflare Tunnel (**HTTP/2**, bukan QUIC). Panel di balik HTTP Basic auth. |
| **Kesehatan** | Panel memperingatkan kalau rekaman berhenti ditulis > 5 menit, HDD tidak ter-mount / hampir penuh, kamera offline, atau deteksi mati. |

## Codec kamera: H.264, bukan H.265

Kamera ini default mengirim H.265 (HEVC). Browser tidak bisa memutarnya, jadi
dulu setiap live view dan setiap putar ulang harus dikonversi di STB — live
memakan ±1 core, dan satu klip 2 menit butuh ±2,5 menit untuk siap. ONVIF
Media2 kamera ternyata menawarkan H.264 juga (Baseline/Main/High, bitrate
256–1536 kbit/s sama dengan H.265), jadi kedua encoder dipindah ke H.264
dengan bitrate, resolusi, fps dan GOP yang sama persis:

    set -a; . /opt/cctv/camera.env; set +a
    python3 tools/onvif_codec.py show
    python3 tools/onvif_codec.py set H264     # backup ke /opt/cctv/backup/encoder-config.xml
    python3 tools/onvif_codec.py restore      # kembali ke H.265

Terukur setelahnya: load box 0,67 (sebelumnya 4,5–9), `/play/` menjawab dalam
10 ms, live HD/SD tanpa ffmpeg sama sekali. Harganya: pada bitrate yang sama
H.264 sedikit lebih kasar saat banyak gerakan. Kalau kamera dikembalikan ke
H.265, `h6c_mse` di `go2rtc.yaml` harus kembali ke `ffmpeg:...#video=h264`.

## Kenapa arsitekturnya begini

Beberapa keputusan ini bukan pilihan gaya, tapi hasil dari bug yang sudah
dibuktikan dengan pengukuran. Semuanya penting kalau kamu memodifikasi sistem:

**Kamera hanya menerima 2 sesi RTSP.** Sesi #1 untuk rekaman full-res,
sesi #2 untuk substream. Semua konsumen lain (live view, deteksi gerak) **wajib**
mengambil dari server RTSP go2rtc sendiri (`rtsp://127.0.0.1:8554/...`), bukan
dari kamera. Menambah sesi ketiga ke kamera akan ditolak, atau lebih buruk:
diam-diam merusak dua sesi lain (video rusak + detektor gerak berhenti).

**Live view memakai MSE, bukan HLS.** HLS punya latensi 3–10 detik karena
segmentasi. MSE mengirim fragmen fMP4 tiap ~0.1 detik lewat WebSocket.

**HLS dibuat on-demand.** Muxer HLS memakan ~50% satu core 24/7 walau tidak ada
penonton. Di box 4-core yang juga menjalankan rekaman + encoder MSE, itu
membuat live view tersendat. `web.py` menyalakannya saat ada request `/hls/`
dan mematikannya setelah 120 detik idle.

Konsekuensinya, permintaan HLS pertama setelah idle membalas `503` selama
beberapa detik sampai segmen pertama tertulis (±10 detik total), lalu `200`.
Itu normal. Jangan menyalakan muxer permanen untuk "menghilangkan" 503 — itu
mengembalikan oversubscription yang membuat live view tersendat.

**PTZ lewat ONVIF, bukan cloud.** Cloud Ezviz menjawab `meta.code=200` untuk
setiap perintah sementara gambar tidak berubah sama sekali — diukur terhadap
kontrol tanpa perintah, pan 12 detik mengubah piksel sebanyak diam. ONVIF di LAN
benar-benar menggerakkan motor. Satu perangkap penting: `ContinuousMove` **tidak
boleh** menyertakan elemen `<Zoom>`, karena kamera ini tidak punya zoom space dan
menolak seluruh perintah dengan `ter:SpaceNotSupported` (HTTP 500).

**Deteksi gerak memakai selisih piksel, bukan filter `scene`.** `scene` bernilai
~1.0 pada frame pertama setiap koneksi (keyframe HEVC), sehingga setiap reconnect
menghasilkan gerakan palsu, dan untuk orang yang berjalan pelan nilainya
mendekati nol. Selisih piksel memberi dua angka yang bisa dikalibrasi: *ratio*
(berapa persen frame berubah) dan *fill* (seberapa padat perubahan itu). Subjek
nyata punya fill ≈ 0.5, bintik noise ≈ 0.01 — terpisah 35×.

**Foto bukti diambil dari ring muxer.** `/api/frame.jpeg` butuh 1–5 detik karena
harus menyalakan consumer dan menunggu keyframe. Satu muxer kecil yang terus
menulis `.latest.jpg` pada 2 fps membuat foto bukti hanya perlu disalin: 5–47 ms,
umur ≤ 0.5 s.

## Instalasi

### Satu perintah (server Debian / Ubuntu baru)

```bash
curl -fsSL https://raw.githubusercontent.com/ichalsmiler/cctv-nvr/main/setup.sh | sudo bash
```

`setup.sh` memasang git/curl/pip, mengunduh kode ke `/opt/cctv-src`, menanyakan
IP + password kamera, login panel, folder rekaman dan zona waktu, lalu
menjalankan `install.sh` (go2rtc, nginx, layanan, model YOLOX-S untuk orang dan
kendaraan). Menjalankannya lagi = update ke versi terbaru, pengaturan tetap.

**Pindah server** (kamera, password, Telegram, zona, posisi PTZ ikut; rekaman tidak):

```bash
sudo /opt/cctv-src/backup.sh                 # di server lama -> /root/cctv-backup-*.tar.gz
scp /root/cctv-backup-*.tar.gz root@SERVER-BARU:/root/
# di server baru: perintah curl di atas; backup terbaru di /root dipulihkan otomatis
```

Model deteksi bisa dipilih dengan `PERSON_MODEL_NAME=yolox_s|yolox_tiny|yolox_nano`
(default `yolox_s`, paling akurat; `yolox_nano` untuk STB ARM yang lemah).

### Manual

Kebutuhan: Armbian/Debian di STB, HDD ter-mount, kamera Ezviz dengan RTSP aktif.

```bash
git clone https://github.com/ichalsmiler/cctv-nvr.git cctv
cd cctv
cp .env.example .env
$EDITOR .env          # isi IP kamera, password RTSP, password panel
sudo ./install.sh
```

`install.sh` akan: memasang dependensi, mengunduh binary go2rtc sesuai arsitektur,
merender `go2rtc.yaml` dari template, membuat htpasswd nginx, memasang unit
systemd, dan menyalakan semua layanan.

Aktifkan **LAN Live View** di aplikasi Ezviz dulu, lalu set *verification code* —
itu yang jadi password RTSP (`CAM_PASS`).

### Cloudflare Tunnel (akses publik)

```bash
cloudflared tunnel login
cloudflared tunnel create cctv
cloudflared tunnel route dns cctv cctv.example.com
```

Tambahkan ke `/etc/cloudflared/config.yml`:

```yaml
ingress:
  - hostname: cctv.example.com
    service: http://127.0.0.1:80
  - service: http_status:404
```

Lalu `systemctl enable --now cloudflared`.

**Wajib: `--protocol http2`.** Dengan QUIC (default) tunnel putus-terputus di
banyak jalur ISP, dengan log `failed to accept QUIC stream: timeout`. Ubah
`ExecStart` di unit cloudflared menjadi:

```ini
ExecStart=/usr/bin/cloudflared --no-autoupdate --protocol http2 --config /etc/cloudflared/config.yml tunnel run
```

### Jeda di awal itu normal

WebSocket MSE yang baru dibuka selalu punya satu jeda 4–5 detik saat keyframe
pertama terbentuk. Yang perlu dicurigai hanya jeda **di tengah** streaming.
Diukur pada box ini: 700 detik, 6 956 fragmen lokal / 6 959 publik, tidak putus,
satu-satunya jeda di detik ke-4,7 pada kedua jalur sekaligus.

### Kalau live view tersendat, tentukan dulu siapa yang salah

Membuka layar dan menebak tidak berguna. Jalankan `tools/gap_attrib.py`: skrip
itu membuka **dua** WebSocket sekaligus — satu ke nginx di LAN, satu lewat
hostname publik — dari satu proses, jadi waktunya sebanding. Kalau keduanya
berhenti pada detik yang sama, yang tersendat adalah kamera (keyframe HEVC,
koneksi putus sendiri). Kalau hanya jalur publik yang berhenti, barulah
tunnel/nginx disalahkan.

```bash
python3 tools/gap_attrib.py 300
```

## Deploy perubahan

```bash
# .env: DEPLOY_HOST=root@192.168.1.50
./scripts/deploy.sh
```

Skrip ini cek sintaks Python, mem-backup `web.py` di box, menyalin kode, dan
merestart layanan (termasuk instance `cctv-motion@*` / `cctv-ptzd@*` kamera
tambahan). Secret di box tidak disentuh.

## Kamera tambahan

Box ini bisa melayani lebih dari satu kamera; panel menampilkan pemilih
kamera begitu `/opt/cctv/cameras.json` berisi lebih dari satu entri. Tanpa
file itu semuanya berjalan seperti satu kamera dulu. Contoh yang terpasang
(Ezviz H6C + V380):

```json
[
  {"id": "h6c", "name": "Ezviz H6C", "legacy": true},
  {"id": "v380", "name": "V380", "streams": {"sd": "v380_sub", "hd": "v380_main"},
   "hd_label": "1280×720", "sd_label": "640×360"}
]
```

* Kamera `legacy` tetap memakai path lama (`cctv/rec`, `cctv/motion`,
  `/opt/cctv/ptz_home.json`, layanan `cctv-motion` / `cctv-ptzd`), jadi riwayat
  14 harinya tidak berpindah.
* Kamera lain mendapat `$HDD_MOUNT/cctv/cams/<id>/{rec,motion}`,
  `/opt/cctv/cams/<id>/` (zona, posisi depan, ikuti orang) dan instance
  `cctv-motion@<id>`, `cctv-ptzd@<id>`, `cctv-hls@<id>` (HLS hanya on-demand).
* Satu `cctv-recorder` merekam semua kamera, jadi retensi dan pembersihan
  disk darurat menghapus file tertua dari kamera mana pun.
* Semua endpoint di bawah menerima `?cam=<id>`; tanpa itu = kamera pertama.

Langkah menambah kamera `<id>`:

1. Stream di `/opt/cctv/go2rtc.yaml`: `<id>_main` dan `<id>_sub` (masing-masing
   satu sesi ke kamera). Kalau SDP kamera sudah membawa `sprop-parameter-sets`
   (V380: ya), browser bisa memutar keduanya langsung, cukup isi
   `"streams": {"sd": "<id>_sub", "hd": "<id>_main"}`. Kalau tidak (H6C), buat
   juga `<id>_mse` / `<id>_hd` lewat `ffmpeg:...#video=copy` seperti H6C.
2. `/opt/cctv/cams/<id>.env` (chmod 600): `CAM_IP`, `CAM_ONVIF_PORT` (V380:
   8899), `CAM_USER`, `CAM_PASS`, dan kalibrasi "Ikuti orang"
   `PTZ_TRACK_FULL_PAN_MS` / `PTZ_TRACK_FULL_TILT_MS` / `PTZ_TRACK_MAX_MS`
   (ms motor untuk satu lebar/tinggi gambar; V380 ±5 s per lebar dan ±1,3 s
   per tinggi dengan gerak yang dikirim ulang, H6C 3,4 s per lebar).
   Opsional: `PTZ_HOLD_KEEPALIVE_S` / `PTZ_TIMED_KEEPALIVE` (lihat V380 di
   bawah) dan `PTZ_TRACK_MODE=continuous` untuk motor yang benar-benar lambat.
3. Entri di `/opt/cctv/cameras.json`, lalu
   `systemctl restart go2rtc cctv-recorder cctv-web` dan
   `systemctl enable --now cctv-motion@<id> cctv-ptzd@<id>`.

Catatan V380 (firmware "macro-video", 192.168.1.12): RTSP `/live/ch00_0`
(1280×720) dan `/live/ch00_1` (640×360), H.264 20 fps, **tanpa login**; ONVIF
di port 8899 menerima password kosong. `GetStatus` selalu melaporkan posisi
0,0, jadi "Depan" memakai cara yang sama dengan H6C (catatan gerakan +
pencocokan gambar). Kalau password perangkat diisi di aplikasi V380, isi juga
di `cams/v380.env` dan URL RTSP di `go2rtc.yaml`.

Motor V380 bukan ONVIF yang "normal" (diukur 30 Nov): satu `ContinuousMove`
hampir tidak menggerakkannya (2 px dari 160); dikirim ulang tiap 0,5 s ia
tersendat lalu **terus bergerak ±2 s setelah Stop** (penyebab kamera
berayun kiri-kanan saat "Ikuti orang"); baru dikirim ulang tiap 0,25 s ia
berputar mulus dan berhenti saat disuruh. Nilai speed diabaikan (speed 2, 3
dan 5 sama cepat). Karena itu `cams/v380.env` memakai
`PTZ_HOLD_KEEPALIVE_S=0.25` dan `PTZ_TIMED_KEEPALIVE=1` (gerak berwaktu,
langkah pelacak dan putar-balik "Depan" ikut mengirim ulang).

## Endpoint

| Path | Keterangan |
|---|---|
| `/` | Panel web (Basic auth) |
| `/api/cameras` | Daftar kamera (id, nama, stream live) |
| `/api/status` | Status sistem, kamera, motion |
| `/api/ptz/<arah>` | `up` `down` `left` `right` `center` `stop`, `?ms=2000&speed=6` |
| `/api/ptz/<arah>?hold=1` | mulai bergerak, tetap bergerak sampai `/api/ptz/stop` |
| `/api/recordings` | Daftar rekaman terbaru (`?limit=`) |
| `/api/recordings?day=YYYY-MM-DD` | Semua segmen satu hari, dengan jam mulai (dari nama file) |
| `/api/days` | Hari yang punya rekaman/gerakan, dengan jumlahnya |
| `/api/events?day=YYYY-MM-DD&limit=` | Event gerak satu hari |
| `/api/motion/zones` | GET/POST zona yang diabaikan detektor: `{"ignore": [[x0,y0,x1,y1], ...]}` (0–1) |
| `/rec/<file>` | File rekaman langsung (Range) |
| `/play/<file>` | Playback hasil transcode |
| `/hls/stream.m3u8` | Fallback HLS (on-demand) |
| `/go2rtc/api/ws?src=h6c_mse` | WebSocket MSE (Basic auth, hanya dari origin panel) |

Hanya WebSocket go2rtc yang dibuka lewat nginx; path `/go2rtc/` lainnya 404.
API go2rtc lengkap memberi password RTSP kamera (`/api/config`) dan menerima
sumber `exec:` (menjalankan perintah sebagai root), jadi jangan pernah membukanya.
POST ke panel juga ditolak kalau `Origin` bukan host panel sendiri (CSRF), dan
panel menolak semua request kalau `CCTV_PASS` kosong. Untuk uji lokal tanpa
password, set `CCTV_NO_AUTH=1` secara eksplisit.

## Konfigurasi detektor gerak

Nilai default sudah dikalibrasi pada kamera ini (160×90 grey, `DELTA=18`, 10 fps):

| Variabel | Nilai | Keterangan |
|---|---|---|
| `FPS` | 10 | `fps=5` hanya memberi 3,83 fps nyata; 10 memberi 8,56 fps dengan CPU sama |
| `TRIG` | 0.0025 | ~9× noise floor (p99 0.00028) |
| `MIN_FILL` | 0.10 | subjek 0.5, bintik noise 0.01 |
| `CONFIRM_FRAMES` / `CONFIRM_WINDOW` | 4 / 15 | 4 frame kandidat dalam 1,5 detik |
| `RISE_MULT` / `RISE_FRAMES` | 6.0 / 2 | jalur kedua untuk lonjakan kuat |
| `SCENE_RATIO` / `SCENE_FILL` | 0.25 / 0.85 | scene-change dibuang |
| `WARMUP_FRAMES` | 6 | buang frame awal tiap koneksi |
| `COOLDOWN` | 20 s | jarak antar event tersimpan |

Kalau `FPS` diubah, `TRIG` dan `MIN_FILL` **harus dikalibrasi ulang**: pada 10 fps
pergeseran antar-frame separuh, sehingga rasio orang ikut turun.

`MOTION_DEBUG=1` mencetak rasio dan fill tertinggi tiap detik — pakai itu untuk
kalibrasi, jangan menebak.

## Diagnosa

`tools/` berisi alat ukur yang dipakai untuk membuktikan di mana masalahnya
berada. Semua membaca kredensial dari environment:

```bash
export CCTV_USER=admin CCTV_PASS=... CCTV_HOST=cctv.example.com
python3 tools/pub_ws.py 200      # WebSocket publik tahan berapa lama
python3 tools/gap_attrib.py 300  # siapa yang jeda: kamera atau tunnel
python3 tools/tfdt_cont.py       # timeline media kontinu atau melompat
python3 tools/ping_test.py       # apakah go2rtc menjawab ping
node tools/plain_longrun.js      # panel asli, ukur freeze sungguhan
node tools/raw_ws.js             # WebSocket polos, tanpa video
node tools/test_freeze.js        # deteksi frame beku via hash screenshot
```

Aturannya: **jangan menyimpulkan dari instrumentasi**. Mengganti konstruktor
`MediaSource` pernah menghasilkan error palsu `isTypeSupported is not a function`
yang membuat seluruh pengukuran menyesatkan. Patch prototipe saja, atau jangan
instrumentasi sama sekali.

## Jebakan yang sudah menelan waktu

Dikumpulkan di sini supaya tidak terulang.

1. **Codec string harus cocok.** go2rtc meng-encode H.264 High profile level 4.1
   = `avc1.640029`. Mengumumkan `avc1.42E01E` (Baseline 3.0) membuat decoder
   menolak slice tepat saat bitrate naik — gambar membeku ketika ada gerakan.

2. **Jangan pernah membuang fragmen WebSocket.** Setiap fragmen adalah potongan
   satu timeline fMP4 kontinu. `if(queue.length > 12) queue.shift()` terlihat
   seperti cara membatasi latensi, tapi sebenarnya meninggalkan lubang. Decoder
   berhenti di lubang itu dengan buffer penuh dan **tidak pernah pulih** — inilah
   "freeze sepersekian detik" yang paling sulit dicari.

3. **`play()` harus diulang.** Autoplay ditolak saat elemen belum punya data,
   dan itulah kondisi tepat di `sourceopen`. Satu `play()` saja membuat
   `currentTime` tertahan di 0 selamanya sementara buffer tumbuh normal.

4. **`currentTime` mundur ke 0 ≠ timeline rusak.** Setiap reconnect memulai
   timeline baru, jadi angka itu wajar. Selalu verifikasi dugaan "timeline
   melompat" dengan tfdt di sisi server sebelum menyalahkan server.

5. **Chromium headless menutup WebSocket tanpa sebab.** Teramati `code=1005`
   dan `1006` di Chromium headless sementara klien Python melalui URL publik yang
   sama bertahan 200 detik. Jangan pakai headless untuk uji kestabilan socket
   jangka panjang — atau setidaknya jangan ambil kesimpulan darinya.

6. **Trim buffer jangan menyentuh posisi putar.** Memangkas dekat playhead
   membuat browser melompat. Pangkas hanya data yang sudah jauh dilewati.

7. **Latensi dikoreksi dengan `playbackRate`, bukan `seek`.** Seek selalu
   terlihat sebagai lompatan. Dua konstanta yang saling bertentangan
   (`KEEP_BUFFER=2.0` vs `DRIFT_MAX=1.0`) pernah membuat player memangkas lalu
   langsung melompat, setiap 5 detik.

8. **Cloudflare Tunnel dengan QUIC putus di jalur ISP tertentu.** Gejalanya
   `failed to accept QUIC stream: timeout` dan WebSocket putus-terputus.
   Perbaikannya `--protocol http2`, bukan menambah retry.

9. **Pipa stderr ffmpeg yang tidak dibaca mematikan detektor tanpa error.**
   Kamera terus mengirim `PPS id out of range`; pipa 64 kB penuh, ffmpeg
   memblokir, berhenti mengeluarkan frame, detektor menunggu `read()` selamanya.
   Proses tetap "hidup", nol frame, nol error. → `stderr=subprocess.DEVNULL`.

10. **`ContinuousMove` dengan `<Zoom>` ditolak seluruhnya.** Kamera H6C tidak
    punya zoom space (`DefaultContinuousZoomVelocitySpace` kosong) sehingga
    membalas `ter:SpaceNotSupported` dengan HTTP 500. Fault-nya hanya ada di body
    SOAP. Kirim `PanTilt` saja.

11. **Snapshot on-demand tertinggal 2–5 detik.** Setiap koneksi RTSP baru butuh
    ~3 detik sebelum keyframe pertama. Jangan memakainya untuk foto bukti;
    pertahankan ring muxer.

12. **Background subtraction 100× lebih buruk di kamera ini.** Noise idle
    median 0.028 vs 0.0000 untuk selisih antar-frame, karena auto-exposure
    terus memperbarui model latar. Sudah diuji, jangan diganti tanpa mengukur.

13. **Mengukur latensi deteksi dengan polling log membulatkan ke detik.**
    `ts` integer membuat setiap percobaan tampak ~2,1 detik. Ukur dengan stempel
    waktu di dalam proses: hasil sebenarnya 93–1418 ms.

14. **Event "tanpa gerakan" sering berarti ada yang menekan PTZ.** Pan lalu
    kembali memberi dua event dengan foto hampir identik. Cek
    `grep "api/ptz" /var/log/nginx/*.log` sebelum menyalahkan detektor.

15. **`SIGTERM` dari systemd melewati `finally`.** Ring foto bukti dulu berupa
    ffmpeg anak; mengandalkan `try/finally` membuatnya tetap hidup setelah
    setiap `systemctl restart`, sehingga dua muxer menulis `.latest.jpg` yang
    sama, masing-masing ±20% satu core. Tidak ada error — file tetap valid,
    hanya load average naik (4,40 di box 4-core). → handler `SIGTERM` di
    `main()` plus sapuan di `ring_start()` yang membunuh muxer sisa untuk file
    itu, jadi `SIGKILL` atau crash pun tidak bisa menggandakan biayanya.
    (Kini ring adalah output kedua dari decoder detektor itu sendiri.)

16. **Proses anak tidak ikut mati bersama induknya — hitung proses yang
    nyata.** Setelah restart apa pun yang melibatkan ffmpeg, cek
    `ps -eo pid,args | grep ffmpeg`, jangan percaya `systemctl is-active`: unit
    bisa `active` sementara worker lama masih bekerja.

17. **Kamera ini tidak punya posisi absolut, dan setiap "home" yang ia
    iklankan tidak melakukan apa-apa atau meleset.** Diukur, bukan diasumsikan:

    | percobaan | hasil |
    |---|---|
    | spaces `GetNodes` | hanya `VelocityGenericSpace`, `VelocitySpaceFOV` |
    | `AbsoluteMove` | HTTP 500 `env:Sender` "the xml format error"; dengan position space, `ter:SpaceNotSupported` |
    | `GetStatus` | hanya `PanTilt=IDLE\|MOVING`, **tanpa** `<tt:Position>` |
    | `HomeSupported` | `false` |
    | `GotoHomePosition` | HTTP 200, `GetStatus` tidak pernah `MOVING`, gambar tidak berubah |
    | `GotoPreset` | bergerak, tapi tidak pernah sampai: 0,41, 0,43, 0,49, 0,50, 0,38, 0,44 dalam enam panggilan |
    | `SetPreset` dengan token | 500 "the requested preset token does not exist"; tanpa token ia memberi token sendiri, tapi preset sering hilang saat sesi putus (`GetPresets` kembali kosong) |
    | ISAPI (Hikvision, karena Ezviz merek mereka) | semua path `/ISAPI/...` 404 |

    Jadi tombol "hadap depan" tidak bisa satu perintah. `ptzd.py` mencatat
    setiap gerakan sejak posisi disimpan lalu memutarnya terbalik; hasilnya
    jatuh dalam ±satu gerakan minimum (terukur 0,09–0,27 pada skala 0–1, di mana
    identik = 0,00 dan pan penuh = 0,84). Catatan itu kini disimpan di disk.

18. **Rasio selisih frame itu tebing, bukan landaian — ia jenuh.** Dikalibrasi
    di kamera ini: identik 0,00, satu gerakan 125 ms 0,28, 250 ms 0,57, lewat
    ±750 ms **0,80**. Lebih dari ±15 derajat setiap arah terukur sama, jadi
    hill-climb rakus tidak punya gradien dan macet (teramati: 0,7995 → 0,7986
    tanpa satu gerakan pun diterima). Metrik ini hanya berguna dekat posisi
    depan — persis tempat replay catatan meninggalkan kamera.

19. **Probe yang ditolak harus dibatalkan dengan cermin, bukan gerakan
    berlawanan.** Setiap gerakan ONVIF punya *dead time* ±130 ms sebelum motor
    mulai, jadi `+step, -2step, +step` tidak kembali ke titik awal. Loop
    polish yang "mengembalikan" secara manual menggeser tampilan dari 0,26 ke
    0,47 sambil tidak menerima satu perbaikan pun. Mencatat probe di catatan
    lalu mencerminkannya adalah satu-satunya pembatalan yang terukur bersih.

20. **Gerakan pendek yang sama-dan-berlawanan TIDAK saling meniadakan; yang
    panjang ya.** Karena dead time tetap ±130 ms per perintah, itu ±6% dari
    gerakan 2000 ms (yang karenanya kembali ke 0,005) tapi jauh di atas 100%
    dari gerakan 125 ms (yang terus bergeser, 0,40 → 0,55 dalam lima putaran).
    Akibatnya langkah polish harus mulai *besar* (±700 ms) lalu dibagi dua, dan
    langkah terhalus dibatasi dead time itu — sisa sekitar satu langkah adalah
    batas bawah, bukan bug.

21. **Gambar ring tertinggal ±2,4 detik dari motor.** Setelah pan 1500 ms frame
    masih berubah sampai t = 4,2 detik padahal `GetStatus` sudah `IDLE`. Setiap
    pengambilan yang lebih cepat terjadi di tengah perjalanan, dan itu diam-diam
    merusak sebagian besar pengukuran investigasi ini. Karena itu
    `_settled_gray()` menunggu dua frame berturut-turut sama, bukan timer tetap.
    (Lag yang sama dipakai untuk penanda PTZ ke detektor, jebakan #32.)

22. **"Tampilan terlalu tinggi" itu pemasangan, bukan PTZ — buktikan dulu
    sebelum menggerakkan apa pun.** Kecerahan vertikal dalam delapan pita, atas
    ke bawah: 142 166 167 154 142 131 121 112. Dua pita paling terang dan rata
    adalah langit-langit, dan mengisi separuh atas frame. Tilt ke bawah per
    400 ms hanya menggeser bias itu (rata-rata atas dikurangi bawah) dari 37,4
    ke 25,1 lalu berhenti berubah sejak +1600 ms, jadi motor sudah di batas
    bawah. Tidak ada kerja PTZ yang bisa memperbaikinya; perbaikan jujurnya
    memotong atas gambar live (tombol "Potong atas", 0/15/25/35/50%) sementara
    rekaman tetap utuh karena pipeline ffmpeg-nya terpisah.

23. **Klik pada panah harus lebih lama dari dead time motor.** Panel mengirim
    `hold=1` saat `pointerdown` dan `stop` saat `pointerup`, sehingga klik biasa
    mengirim keduanya berturut-turut. Setiap perintah ONVIF punya dead time
    ±130 ms, jadi gerakan dibatalkan sebelum sempat mulai. Dengan urutan itu
    gambar berubah 0,038 (noise); dengan tekanan minimal 450 ms berubah 0,81.
    Inilah "tidak mengikuti gerakan" yang sebenarnya — dan layak mengukur stream
    dulu: sumbernya sehat, 1,2 detik di belakang live dengan satu fragmen tiap
    100 ms, jadi videonya sama sekali tidak bermasalah.

24. **Menulis ulang `innerHTML` menghapus wrapper yang sedang di-style kode
    lain.** `startMse()` mengganti isi `#vwrap` dengan `<video>` polos dan ikut
    menghapus div `#vclip` tempat tombol "Potong atas" memasang transform-nya,
    sehingga tombol tampak tidak berfungsi. Kode yang membangun ulang sebuah
    container harus membangun ulang wrapper di dalamnya dan menerapkan state
    saat itu setelahnya. Untuk ini pakai `scale()` yang berjangkar di bawah,
    bukan `clip-path`: memotong atas meninggalkan pita hitam, scale menjaga
    sisa adegan tetap utuh tanpa distorsi.

25. **Memangkas 2 detik di belakang playhead mengosongkan seluruh
    SourceBuffer, dan itulah gambar hitam-lalu-abu.** Ini yang paling mahal,
    karena setiap tersangka yang jelas terukur bersih: sumber 1,2 detik di
    belakang live, go2rtc mengirim satu init segment tanpa lompatan timebase
    dan kehilangan 0,00 detik media dalam 90 detik, dan byte `avcC` yang nyata
    persis `profile_idc=100`, `level_idc=41` — cocok dengan `avc1.640029` yang
    diumumkan. Kesalahannya di player. Instrumentasi
    `SourceBuffer.prototype.remove` di Chrome menunjukkan:

        remove:CALL  s=0 e=6.61  before [[0, 8.8]]  currentTime 8.61
        remove:DONE             after  []            <- seluruh buffer hilang

    Setelah itu jam diam di 8,77 dengan `readyState 2` sementara fragmen terus
    datang dari 9,9 — terdampar di lubang yang tak bisa dijembatani — sampai
    watchdog menyambung ulang, membangun ulang timeline dan menampilkan hitam
    lalu abu. Aturannya: pangkas hanya untuk backlog yang benar-benar besar (tab
    di latar), potong jauh di belakang playhead, lalu pastikan jam masih di
    dalam rentang ter-buffer, dan lompatkan ke rentang yang tersisa bila tidak.
    Jam yang macet di depan data ter-buffer adalah playhead terdampar, bukan
    socket mati: selamatkan di tempat, jangan menyambung ulang.

26. **Listrik mati meninggalkan segmen yang tidak akan pernah bisa diputar.**
    MP4 baru bisa dibaca setelah ffmpeg menulis trailer (`moov`); sampai saat
    itu header `mdat` berukuran 0. Box ini tidak punya RTC berbaterai, jadi
    setelah listrik kembali jam mulai dari 1970 lalu dimajukan ke waktu
    tersimpan terakhir — tertinggal beberapa menit — sehingga nama segmen baru
    bertabrakan dengan yang lama (dua klip "14:00"). Perekam sekarang menunggu
    NTP (maks 90 detik), dan panel menandai segmen yang tidak tertutup dan sudah
    berhenti ditulis > 3 menit sebagai **tidak lengkap**, bukan "sedang direkam".

27. **Restart layanan juga bisa merusak segmen yang sedang ditulis.** Dengan
    `KillMode=control-group` systemd mengirim SIGTERM ke python dan ffmpeg
    sekaligus, dan tidak ada yang membaca pipa log ffmpeg; terukur satu dari dua
    restart meninggalkan `mdat` = 0. Sekarang `KillMode=mixed`: hanya
    `recorder.py` yang menerima sinyal, lalu ia menghentikan ffmpeg dengan SIGINT
    sambil menguras pipanya. Tiga restart uji berturut-turut: ketiganya tertutup.

28. **Folder harian dipilih sekali, padahal ffmpeg berjalan berhari-hari.**
    Semua segmen setelah tengah malam masuk folder kemarin (pagi 29 Nov ada di
    `2026-11-28`). Folder kini bagian dari pola strftime, dan perekam membuat
    folder hari ini dan besok terlebih dulu karena ffmpeg tidak bisa membuat
    direktori. Panel memilih segmen berdasarkan tanggal di NAMA file, jadi
    rekaman lama yang salah folder tetap muncul di hari yang benar.

29. **Mengecek "file sudah ditutup" dari ujung file membaca HDD habis-habisan.**
    Membaca 2 MB terakhir tiap segmen berarti >1 GB untuk satu hari dan
    request > 60 detik; berjalan ke `moov` di ujung tetap 18 detik karena seek
    acak. Ukuran `mdat` di awal file sudah cukup (ditulis hanya saat ditutup):
    satu hari kini ~1 detik.

30. **Putar ulang dari main stream terlalu lambat untuk box ini.** Transcode
    2304×1296 HEVC berjalan ~0,85× waktu nyata saat live view aktif (klip 2
    menit ≈ 2,5 menit), dan setiap klik memulai job baru yang tak pernah
    dibatalkan: terukur 4 job bersamaan, load 7,9, tak satu pun selesai.
    Dekoder HEVC hardware (`hevc_v4l2m2m`, meson) membuat ffmpeg macet di kernel
    sampai harus `kill -9` — jangan dipakai. Solusinya: perekam juga merekam
    substream ke `rec-sub/` (~90 kbit/s, ±1 GB/hari, tanpa sesi kamera
    tambahan karena dari go2rtc), dan putar ulang memakai itu: 20 detik video
    dikonversi dalam 2,7 detik, satu klip siap ±16 detik. Konversi dibatasi 1
    sekaligus, dan job yang tidak lagi ditanyakan klien selama 12 detik
    dibunuh. Nama segmen kedua stream bisa beda beberapa detik (keyframe
    masing-masing), jadi pasangannya dicari yang terdekat dalam ±10 detik.
    Klip lama tanpa pasangan substream tetap dari main stream (lambat).
    **Sejak kamera diganti ke H.264 (lihat "Codec kamera") semua ini tidak
    diperlukan untuk rekaman baru**; rekaman substream kini mati secara
    default (`REC_SUB=1` untuk menyalakan).

31. **Watchdog detektor gerak tidak pernah bisa terpicu.** `read()` memblokir
    selama ffmpeg hidup tapi diam, dan pemeriksaan di dalam loop membandingkan
    `last_frame` dengan waktu yang baru saja diset ke nilai itu. Sekarang
    thread terpisah membunuh decoder setelah 10 detik tanpa frame, sehingga
    `read()` mendapat EOF dan detektor menyambung ulang.

32. **Setiap tekanan PTZ tersimpan sebagai "gerakan".** ptzd kini menulis
    `/run/cctv-ptz/busy_until` (waktu motor + ±3 detik lag gambar) dan
    detektor mengabaikan frame sampai saat itu.

33. **Pengecekan Origin WebSocket harus memakai `$http_host`, bukan `$host`.**
    `$host` tanpa port, jadi panel yang dibuka di port selain 80/443 ditolak
    403 dan live view hitam tanpa pesan.

34. **Retensi dan "pembersihan darurat" tidak pernah benar-benar jalan.**
    Keduanya hanya dipanggil saat ffmpeg (re)start atau layanan berhenti — dan
    ffmpeg berjalan berhari-hari. Selain itu pembersihan darurat hanya
    menghapus file > 14 hari, jadi disk yang penuh lebih cepat (HDD ini juga
    menyimpan ±228 GB data lain) membuat perekaman berhenti diam-diam, dan
    `rmdir` folder kosong ikut menghapus folder besok yang sudah disiapkan.
    Sekarang janitor tiap 10 menit: di bawah 15 GB ia menghapus cache putar
    ulang lalu rekaman terlama satu per satu sampai 25 GB bebas (segmen < 10
    menit tidak disentuh), lalu menerapkan retensi 14 hari; folder hari ini dan
    besok tidak pernah dihapus. Laju H.264 terukur 11,9 GB/hari, jadi 14 hari
    ≈ 167 GB.

35. **Deteksi gerak bukan deteksi orang — dan ambang 0,40 melewatkan sepertiga
    orang.** Selisih piksel tidak bisa membedakan orang dari lampu, bayangan,
    kipas, kursi berputar atau PTZ: 29 Nov tercatat 529 kejadian, dan setelah
    YOLOX-nano dijalankan pada fotonya hanya 133 yang berisi orang (jam 14:00:
    122 kejadian, 4 orang). Dikalibrasi pada 32 foto kejadian asli: semua foto
    berskor 0,18–0,30 ternyata orang sebagian (lengan di kursi, kaki di tepi,
    orang berlatar terang di pintu), sedangkan kursi berputar dan motor di luar
    bernilai 0; 16 sampel acak berlabel "tanpa orang" semuanya memang kosong.
    Ambangnya 0,18. Jangan pasang OpenCV dari apt untuk ini: 117 paket di root
    fs 795 MB, dan cv2 apt dibangun untuk numpy 1.26 sementara box memakai
    numpy 2.x. onnxruntime (±20 MB) + ffmpeg untuk decode cukup. Riwayat lama
    diberi label lewat `person.py --backfill` ke `persons.jsonl` (file
    terpisah, supaya tidak bertabrakan dengan motion.py yang sedang menulis
    `events.jsonl`).

36. **"Ikuti orang" hanya bisa pelan di kamera ini — ukur sebelum menyetel.**
    `tools/ptz_calib.py` (pan kanan lalu kiri dengan durasi sama, jadi kamera
    kembali): foto bukti baru berubah **3,2–3,7 detik** setelah perintah, dan
    satu lebar gambar ≈ **3400 ms** pan pada speed 5 (0,093 px/ms di frame
    320 px). Ditambah ±1,5 detik deteksi orang, satu langkah koreksi butuh
    ±4–5 detik. Karena itu setiap langkah hanya memusatkan 70% dari jarak
    (supaya orang yang terus berjalan tidak terlewati), area tengah ±15% lebar
    tidak memicu gerakan, langkah dibatasi 200–1500 ms (di bawah ±130 ms motor
    tidak bergerak, #20/#23), dan langkah berikutnya menunggu sampai foto
    menunjukkan gerakan itu selesai. Hati-hati saat mengukur: dua foto yang
    "sama" segera setelah perintah belum berarti diam — gambarnya memang belum
    berubah. Setiap gerakan pelacakan masuk catatan "Depan", jadi tombol
    Depan tetap mengembalikan kamera.

37. **Jeda 3,5 detik itu dari ffmpeg, bukan dari kamera.** Diukur terhadap
    gerakan PTZ yang sama: foto bukti JPEG berubah setelah 3,0–3,6 detik,
    pembaca frame mentah dengan `-probesize 32 -analyzeduration 0 -threads 1`
    pada relay yang sama setelah **0,6 detik**. Decode ber-thread (satu frame
    per thread) dan probing input adalah selisihnya; output JPEG 2 fps
    menambah jeda sendiri (masih 1,2–3,0 detik setelah flag diperbaiki).
    Selain itu `person.detect()` menghabiskan 1,07 detik untuk ffprobe +
    decode dan hanya 0,32 detik untuk model. Jadi pelacak membuka pembaca
    frame sendiri selama sesi (dan 90 detik sesudahnya), memberi frame
    mentah langsung ke model (**0,33 detik per pemeriksaan**), menunggu hanya
    1,3 detik setelah bergerak, dan langkah pertamanya langsung memakai kotak
    dari foto kejadian — motion.py memberi tanda begitu foto pertama berisi
    orang. Hasilnya satu koreksi tiap ±2–3 detik (sebelumnya ±5–6), dan
    reaksi pertama ±2 detik setelah orang muncul. Pembaca baru butuh ±4 detik
    untuk frame pertamanya (menunggu keyframe, GOP 4 detik).

38. **Kamera tanpa `sprop-parameter-sets` di SDP memberi browser gambar
    gepeng.** go2rtc lalu memakai SPS cadangan (128×96 Baseline,
    `avc1.420029`) di init segment; Chrome tetap mendekode SPS asli di dalam
    stream tetapi mempertahankan rasio 4:3 dari init → 2304×1728, gambar
    tergencet dengan bar hitam. Relay `ffmpeg:...#video=copy` (tanpa decode)
    memperbaikinya: init 2304×1296 / 768×432, `avc1.4D0029`. Biaya ±1–3% CPU
    selama ada penonton, tambahan jeda ±0,05 detik.

39. **PTZ terasa lambat karena pemutar boleh tertinggal 3 detik.** Diukur di
    box: perintah panel → kamera 70 ms, gambar di relay berubah 0,52–0,69
    detik setelah klik (termasuk dead time motor). Tetapi pemutar MSE baru
    mempercepat diri bila tertinggal > 3 detik, jadi tampilan bisa diam 2–3
    detik di belakang siaran. Sekarang target buffer 0,5 detik dengan
    kecepatan bertingkat 1,05/1,12/1,25× (diperiksa tiap 0,5 detik) — tetap
    lewat `playbackRate`, bukan seek (#7). Terukur stabil 0,64 detik di
    belakang ujung buffer.

40. **"Kamera sering memaksa ke atas": dua bug yang saling menguatkan.**
    (a) Tombol tahan yang tidak pernah berhenti: batas pengaman 60 detik
    menghentikan motor sekali tapi thread pengulang tetap mengirim gerak tiap
    0,5 detik selamanya, dan panel tidak mengirim stop bila jawaban "tahan"
    lambat (log nginx: tahan tanpa stop). Terbukti: dengan ptzd dimatikan
    kamera diam 40 detik; dengan ptzd jalan motor bergerak tiap ±4 detik
    tanpa perintah. Kini tahan berupa **sewa 2,5 detik** yang diperbarui panel
    tiap 0,8 detik, dan panel selalu mengirim stop. (b) Kamera ini selalu di
    batas bawah tilt, jadi "turun" biasanya tidak bergerak — tapi lamanya
    tekan tetap dicatat, dan Depan memutarnya balik sebagai **naik**. Kini
    setelah tombol dilepas gambar sebelum/sesudah dibandingkan dengan
    **pergeseran seluruh gambar** (korelasi fase), bukan persentase piksel:
    orang yang bergerak di ruangan mengubah 7,6% piksel saat motor diam. Di
    kamera ini tilt juga menggeser gambar ke samping (naik → dx=−9 dy=6),
    jadi kedua sumbu dihitung, dan gambar "sesudah" diambil setelah 6 detik +
    stabil (4 detik terlalu cepat: gerakan turun yang nyata terbaca dy=1).
    Tekanan turun yang tidak menggeser gambar menandai **lantai tilt**;
    gerakan turun berikutnya hanya dicatat sampai lantai itu (terukur: turun
    1,6 detik setelah sudah kembali → dipotong ke 0 ms; tilt bersih 0).

## Tombol "Depan" (reset PTZ)

Panel punya dua tombol di kartu PTZ:

| tombol | arti |
|---|---|
| **⟲ Depan** | kembalikan kamera ke posisi yang disimpan |
| **Simpan** | simpan posisi sekarang sebagai "depan" |

Pakai: arahkan kamera sampai menghadap depan, tekan **Simpan**, lalu kapan pun
tekan **⟲ Depan**. Status kecil di bawah tombol menampilkan selisih dari posisi
depan (0 = sama).

Kenapa bukan satu perintah kamera: lihat jebakan #17 — kamera ini tidak punya
posisi absolut sama sekali. `ptzd.py` menyimpan catatan setiap gerakan sejak
**Simpan** ditekan, lalu membalik urutannya. Karena itu:

* reset paling akurat kalau **Simpan** ditekan saat kamera memang sudah di depan
* catatan gerakan disimpan di `/opt/cctv/ptz_home.json`, jadi restart
  `cctv-ptzd` tidak lagi menghapusnya
* selama menuju depan, tombol panah ditolak dan tombol tengah berubah jadi
  **■** untuk membatalkan
* sisa selisih sekitar satu langkah motor (≈0,1–0,15) itu normal; itu batas
  mekanis, bukan kegagalan

Perintah CLI yang setara:

    ptz.py home            # kembali ke depan
    ptz.py home save       # simpan posisi sekarang
    ptz.py home status     # berapa selisihnya
    ptz.py home clear      # lupakan posisi depan

## Tombol arah PTZ: tap dan tahan

Tombol panah di panel bekerja dengan cara **tekan = bergerak, lepas = berhenti**.

* **tap singkat** — tetap menggerakkan kamera. Tekanan diperpanjang otomatis ke
  450 ms, karena perintah ONVIF punya *dead time* ~130 ms sebelum motor mulai;
  lebih pendek dari itu gerakannya dibatalkan sebelum terjadi (terukur: 0,038 =
  tidak bergerak, versus 0,81 setelah diperbaiki).
* **tahan** — kamera bergerak terus sampai tombol dilepas. Daemon mengirim ulang
  perintah tiap 0,5 detik karena kamera menghentikan `ContinuousMove` sendiri
  setelah beberapa detik; tanpa itu pan terasa putus-putus.
* **berhenti sendiri di ujung** — wajar. Pan hanya punya sekitar 14–18 detik
  jarak tempuh; kalau sudah mentok, menekan lagi tidak menggerakkan apa pun.

## Potong atas (kamera terpasang terlalu tinggi)

Kalau kamera membidik terlalu ke atas, tekan **⬓ Potong atas**: 15% → 25% → 35%
→ 50% → penuh. Ini hanya memotong **tampilan**; rekaman tetap frame utuh.

Alasannya terukur: kecerahan delapan baris dari atas ke bawah 142 166 167 154 142
131 121 112 — langit-langit yang terang memenuhi separuh atas. Menekan tilt ke
bawah 3,2 detik hanya menggeser selisih itu dari 37 ke 25 lalu berhenti berubah,
jadi motor sudah di batas bawah dan penyebabnya posisi pemasangan, bukan PTZ.

## Spesifikasi yang dipakai

| | |
|---|---|
| STB | Amlogic S905X, 4 core, Armbian |
| Kamera | Ezviz CS-H6C, `2304x1296@15` (main) / `768x432@10` (sub) |
| Kodek | HEVC main, H.264 high 4.1 untuk browser |
| Rekaman | 2 menit/segmen, ~8–13 MB, retensi 14 hari |
| MSE | `-g 50 -preset superfast -tune zerolatency`, ~0.1 s/fragmen |

## Lisensi

MIT.
