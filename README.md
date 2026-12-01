# Linux Media & Utility Toolkit

A native Linux desktop application for batch media conversion, inspection, and everyday file utilities. The Qt interface stays responsive while the processing engine runs work in cancellable background jobs. Tools and their settings are registered independently, and shipped defaults plus the configuration reference are generated from each tool's schema.

## Features

- **Images:** batch format conversion; resize, crop, rotate, flip, compress and preview; Base64 encode/decode; metadata and format inspection; image hashing and duplicate detection; comparison, palette extraction, color picking, watermarking, QR generation/reading, SVG-to-PNG, image-to-PDF, PDF-page rendering, and EXIF/privacy cleanup.
- **Video:** convert MP4, MKV, AVI, MOV, WebM and GIF; trim, resize, rotate, set FPS/bitrate/codec, choose or remove audio streams, and generate smaller GIFs using frame rate, resolution, palette-color and dithering controls. Merge multiple videos after normalizing their stream layouts. Extract frames or create one or more contact sheets by time interval, frame interval, count, timestamps, keyframes, or automatic spacing.
- **Audio:** convert MP3, WAV, FLAC, AAC, OGG, Opus and M4A; extract audio from video; trim, normalize, select a stream, change bitrate/sample rate/channels, merge tracks, inspect metadata, and generate waveform/spectrogram images.
- **Files:** streaming hashes and checksum verification; file/folder size reports; MIME inspection; byte comparison and duplicate detection; collision-checked batch renaming; ZIP/TAR creation and safe extraction. 7-Zip and RAR support uses an optional system `7z` executable.
- **Other utilities:** JSON/XML formatter, URL and Base64 text codec, Unix timestamp converter, UUID and secure password generators, color/unit converter, plus text/URL-to-QR generation.
- **Workflow:** drag-and-drop files/folders, previews, configurable presets, a background job queue with progress/cancel/retry, processing history, dependency status, and a settings GUI for common and advanced options.

The application never runs `sudo` or installs system dependencies. Optional tools report missing Python packages or executables with installation guidance. Media encoding support depends on the system FFmpeg build.

## Requirements

- Linux with a graphical desktop session (Ubuntu, Linux Mint, Debian, Fedora, Arch Linux, CachyOS, and derivatives).
- Python 3.12 or newer.
- FFmpeg for media conversion, audio visualization, and frame extraction. FFprobe is recommended for richer metadata and stream selection.
- Optional: `7z` for 7-Zip/RAR archives; Python extras for OpenCV, SVG, HEIF, QR, and PDF tools.

Install system packages with your distribution's package manager. Examples:

```bash
# Ubuntu / Debian / Linux Mint (use a release with Python 3.12+)
sudo apt install python3 python3-venv ffmpeg

# Fedora
sudo dnf install python3.12 ffmpeg-free

# Arch Linux / CachyOS
sudo pacman -S python ffmpeg
```

Fedora's `ffmpeg-free` has a reduced codec set; install a compatible FFmpeg build if a required encoder is unavailable. The commands above are examples for the user to run; the application does not execute them.

## Run from a checkout

```bash
git clone https://github.com/Rio-Rick/utils.git
cd utils
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/gen_config.py
.venv/bin/python -m app.main
```

Alternatively, `./scripts/run-dev.sh` creates `.venv` if needed, installs runtime requirements, and starts the GUI. Set `PYTHON=python3.12` if `python3` is not version 3.12 or newer.

Install an editable package (including the `linux-media-toolkit` command) with:

```bash
.venv/bin/python -m pip install -e .
./scripts/install-desktop.sh
```

The desktop launcher and icon are installed for the current user, without `sudo`.

### Optional Python backends

Install all optional backends, or only the features you need:

```bash
.venv/bin/python -m pip install -e ".[all]"
# Individual extras: opencv, svg, heif, qr, pdf
```

- **OpenCV:** fallback frame reader and QR decoding.
- **CairoSVG:** SVG rendering when no system `rsvg-convert`/ImageMagick backend is selected.
- **pillow-heif:** HEIF/HEIC image input.
- **qrcode:** QR code generation.
- **pypdfium2:** PDF pages to images.

Custom FFmpeg/FFprobe and other executable locations can be configured in **Settings → Dependencies**. Missing optional backends do not prevent the application from starting.

## AppImage

The AppImage build uses PyInstaller and AppImageKit. It bundles the Python application and Qt runtime; FFmpeg remains a system dependency.

```bash
.venv/bin/python -m pip install -e ".[packaging]"
# Install appimagetool from AppImageKit and make it available on PATH.
./scripts/build-appimage.sh
```

Set `PYTHON`, `APPIMAGETOOL`, or `OUTPUT` to override the corresponding build command or output path. The default artifact is written under `build/`.

## Usage and configuration

Choose a tool from the sidebar, drop files or folders, adjust its basic settings, then expand **Advanced** when needed. The **Video Converter** is under **Video Tools**; GIF palette colors, dithering, resolution, and FPS are visible when GIF is selected. Use **Video Merger** for multiple inputs. Contact-sheet jobs can save individual frames as well as sheets.

The **Jobs** panel shows progress, logs, cancellation, pause/resume where supported, and retry. Completed jobs are searchable in **History**. Presets can be created, duplicated, edited, deleted, selected as defaults, and imported/exported as JSON.

Routine configuration is available in **Settings**. See [`docs/configuration.md`](docs/configuration.md) for every schema-backed setting. In a source checkout, only user overrides are written under `config/user/`; installed runs use `$XDG_CONFIG_HOME/linux-media-toolkit/` (normally `~/.config/linux-media-toolkit/`). Editing schema definitions requires regenerating the shipped defaults and reference:

```bash
.venv/bin/python scripts/gen_config.py
.venv/bin/python scripts/gen_config.py --check
```

## Development and tests

```bash
.venv/bin/python -m pip install -e ".[dev,all]"
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest
.venv/bin/ruff check
```

Qt tests use the offscreen platform. Tests that require FFmpeg, 7-Zip, PDF rendering, or other optional backends are skipped or exercise the missing-dependency message when the backend is unavailable.

## Bahasa Indonesia

Linux Media & Utility Toolkit adalah aplikasi desktop Linux untuk konversi batch, inspeksi, dan pemrosesan media/file. GUI Qt tetap responsif karena pekerjaan berjalan di background dan mendukung progress, pembatalan, retry, serta riwayat job.

### Fitur

- **Image:** konversi format batch; resize, crop, rotasi, flip, kompresi, dan preview; Base64; viewer metadata/format; hash dan pencari duplikat; perbandingan, ekstraksi palet, color picker, watermark, QR generator/reader, SVG ke PNG, image ke PDF, render halaman PDF, serta penghapusan metadata EXIF.
- **Video:** konversi MP4, MKV, AVI, MOV, WebM, GIF; trim, resize, rotasi, FPS/bitrate/codec, pilih atau hapus audio stream, dan kontrol ukuran GIF melalui FPS, resolusi, jumlah warna palet, serta dithering. Gabungkan beberapa video dengan normalisasi stream. Ekstrak frame atau buat contact sheet berdasarkan interval waktu/frame, jumlah, timestamp, keyframe, atau jarak otomatis.
- **Audio:** konversi MP3, WAV, FLAC, AAC, OGG, Opus, M4A; ekstrak audio dari video; trim, normalisasi, pilih stream, ubah bitrate/sample rate/channel, gabungkan track, lihat metadata, dan buat gambar waveform/spectrogram.
- **File:** hash streaming dan verifikasi checksum; laporan ukuran file/folder; inspeksi MIME; perbandingan byte dan duplikat; batch rename yang memeriksa bentrok nama; buat/ekstrak ZIP/TAR dengan ekstraksi aman. Dukungan 7-Zip/RAR memakai executable `7z` opsional.
- **Utilitas lain:** formatter JSON/XML, codec URL/Base64, konverter Unix timestamp, generator UUID/password aman, konverter warna/unit, dan QR dari teks/URL.
- **Workflow:** drag-and-drop, preview, preset, job queue background, progress/cancel/retry, history, status dependency, serta halaman Settings untuk konfigurasi dasar dan lanjutan.

Dependency opsional yang tidak tersedia menampilkan petunjuk instalasi dan tidak menggagalkan startup. Aplikasi tidak menjalankan `sudo` atau menginstal paket otomatis. Dukungan encoder media bergantung pada build FFmpeg sistem.

### Persyaratan dan instalasi

Gunakan Linux dengan desktop grafis, Python 3.12+, dan FFmpeg. FFprobe disarankan; executable `7z` dibutuhkan untuk arsip 7-Zip/RAR.

```bash
# Ubuntu / Debian / Linux Mint (gunakan rilis dengan Python 3.12+)
sudo apt install python3 python3-venv ffmpeg

# Fedora
sudo dnf install python3.12 ffmpeg-free

# Arch Linux / CachyOS
sudo pacman -S python ffmpeg
```

Perintah tersebut dijalankan manual oleh pengguna; aplikasi tidak menjalankan installer.

### Menjalankan dari source

```bash
git clone https://github.com/Rio-Rick/utils.git
cd utils
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/gen_config.py
.venv/bin/python -m app.main
```

Atau gunakan `./scripts/run-dev.sh`. Set `PYTHON=python3.12` jika `python3` bukan versi yang sesuai. Pasang package editable dan launcher desktop user-level dengan:

```bash
.venv/bin/python -m pip install -e .
./scripts/install-desktop.sh
```

Backend Python opsional dapat dipasang sekaligus dengan `.venv/bin/python -m pip install -e ".[all]"`. Extra yang tersedia: `opencv`, `svg`, `heif`, `qr`, dan `pdf`. Atur lokasi executable khusus melalui **Settings → Dependencies**.

### AppImage, konfigurasi, dan tes

Install extra build dan `appimagetool`, lalu jalankan `./scripts/build-appimage.sh`. AppImage membundel aplikasi dan Qt, tetapi FFmpeg tetap merupakan dependency sistem.

Pengaturan umum tersedia di **Settings**; daftar lengkap ada di [`docs/configuration.md`](docs/configuration.md). Source checkout menyimpan override di `config/user/`, sedangkan instalasi memakai `$XDG_CONFIG_HOME/linux-media-toolkit/`. Regenerasi schema:

```bash
.venv/bin/python scripts/gen_config.py
.venv/bin/python scripts/gen_config.py --check
```

Tes lengkap: `.venv/bin/python -m pip install -e ".[dev,all]"` lalu `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest`.
