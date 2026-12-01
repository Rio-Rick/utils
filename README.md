# Linux Media & Utility Toolkit

**Current scope:** a working Phase 1 Linux desktop application. The delivered tools are an image converter and a video-to-contact-sheet processor; later-phase utilities are not yet implemented.

## English

### Features available now

- **Image Converter:** batch conversion, resize, crop, rotate/flip, compression, metadata controls, naming/output options, and before/after preview. Formats depend on the Pillow build; common PNG, JPEG, WebP, GIF, BMP, TIFF and ICO formats are available, while AVIF/SVG support depends on optional backends.
- **Video to Contact Sheet:** choose frames by count, time interval, frame interval, timestamps, keyframes or automatic spacing; configure the grid, labels, output format and individual-frame export.
- **Video Converter:** MP4, MKV, AVI, MOV, WebM and GIF output; quality presets, codec selection, resize, FPS, bitrate, trim, rotation, audio-track selection/removal and FFmpeg automatic hardware decoding. Encoder availability depends on the installed FFmpeg build.
- **Audio Converter:** MP3, WAV, FLAC, AAC, OGG, OPUS and M4A output; extract audio from video, trim, normalize loudness, select a track, and change sample rate, channels and bitrate.
- **Presets:** built-in image, video, audio and contact-sheet presets; create, edit, duplicate, delete, choose defaults, and import/export JSON bundles.
- **Text utilities:** JSON/XML formatting, URL/Base64 conversion, Unix timestamps, UUID generation, colour/unit conversion and private password-file generation.
- **Responsive processing:** file/folder drop, background scans and previews, a bounded job queue, progress, pause/cancel, retry and processing history.
- **Settings:** dark/light/system appearance, configurable sidebar and dashboard, keyboard shortcuts, tool defaults, configuration validation and import/export.
- **Optional dependencies:** missing tools are reported with install guidance; the app does not install packages or run `sudo`.

Audio merge/visualization, the wider image/file utility catalog, and distribution packaging remain future work; they are not advertised as finished features.

### Requirements

- Linux (Ubuntu, Linux Mint, Debian, Fedora, Arch Linux and derivatives).
- Python 3.12 or newer.
- FFmpeg for media conversion and frame extraction; FFprobe is recommended for richer metadata and keyframe listings. OpenCV is an optional frame-reading fallback for contact sheets.
- A graphical desktop session. PySide6 supplies the Qt GUI runtime; a distro may still require Qt platform libraries.

Install the system packages using your distribution's package manager. Examples:

```bash
# Ubuntu / Debian / Linux Mint (ensure the available Python is 3.12+)
sudo apt install python3 python3-venv ffmpeg

# Fedora (ffmpeg-free has a reduced codec set)
sudo dnf install python3.12 ffmpeg-free

# Arch Linux / CachyOS
sudo pacman -S python ffmpeg
```

On older releases, use a supported Python 3.12+ package source. Fedora users who need codecs omitted from `ffmpeg-free` can install FFmpeg from RPM Fusion. No install command is run by the application.

### Run from a source checkout

```bash
git clone https://github.com/Rio-Rick/utils.git
cd utils
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/gen_config.py
.venv/bin/python -m app.main
```

Or run `./scripts/run-dev.sh`; set `PYTHON=python3.12` if `python3` is not the required version. The launcher creates `.venv` if needed and installs the runtime requirements before starting the GUI.

Optional Python backends can be installed from the project root:

```bash
.venv/bin/python -m pip install -e ".[opencv,svg,heif]"
```

The matching system packages (for example `ffmpeg`, `librsvg` or ImageMagick) can also be installed separately. Configure custom executable paths in **Settings → Advanced**. The app detects dependencies in the background and never invokes an installer.

### Usage and configuration

Choose **Image Tools → Image Converter** or **Video Tools → Video to Contact Sheet**, drop files or folders, adjust the visible options, then start processing. Advanced controls are disclosed separately. Use the Jobs panel for progress, logs, cancellation and retry; completed jobs are available in **History**.

Routine configuration is available in the **Settings** page. Defaults are documented in [`docs/configuration.md`](docs/configuration.md). In a source checkout, only changed values are saved under `config/user/`; installed runs use `$XDG_CONFIG_HOME/linux-media-toolkit/` (normally `~/.config/linux-media-toolkit/`). Regenerate shipped defaults and the configuration reference after changing setting definitions with:

```bash
.venv/bin/python scripts/gen_config.py
.venv/bin/python scripts/gen_config.py --check
```

### Tests

```bash
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m pytest
```

The GUI tests use Qt's offscreen platform. FFmpeg integration tests are skipped when the executable is unavailable.

## Bahasa Indonesia

### Fitur yang sudah tersedia

- **Image Converter:** konversi batch, resize, crop, rotasi/flip, kompresi, pengaturan metadata, nama/lokasi output, dan pratinjau sebelum/sesudah. Format bergantung pada build Pillow; PNG, JPEG, WebP, GIF, BMP, TIFF, dan ICO umum tersedia, sedangkan AVIF/SVG bergantung pada backend opsional.
- **Video ke Contact Sheet:** pilih frame berdasarkan jumlah, interval waktu/frame, timestamp, keyframe, atau jarak otomatis; atur grid, label, format output, dan ekspor frame satu per satu.
- **Video Converter:** output MP4, MKV, AVI, MOV, WebM, dan GIF; preset kualitas, pilihan codec, resize, FPS, bitrate, trim, rotasi, pemilihan/penghapusan audio track, serta decoding hardware otomatis dari FFmpeg. Ketersediaan encoder bergantung pada build FFmpeg.
- **Audio Converter:** output MP3, WAV, FLAC, AAC, OGG, OPUS, dan M4A; ekstrak audio dari video, trim, normalisasi loudness, pilih track, dan ubah sample rate, channel, serta bitrate.
- **Preset:** preset bawaan untuk image, video, audio, dan contact sheet; buat, edit, duplikat, hapus, pilih default, serta import/export bundel JSON.
- **Utilitas teks:** format JSON/XML, konversi URL/Base64, timestamp Unix, generator UUID, konversi warna/unit, dan pembuatan file password privat.
- **Pemrosesan responsif:** drag-and-drop file/folder, pemindaian dan pratinjau di background, antrean job terbatas, progress, pause/cancel, retry, dan riwayat.
- **Settings:** tema dark/light/system, sidebar dan dashboard yang dapat diatur, shortcut, default tool, validasi konfigurasi, serta import/export.
- **Dependency opsional:** dependency yang tidak tersedia dilaporkan dengan petunjuk instalasi; aplikasi tidak menginstal paket dan tidak menjalankan `sudo`.

Merge/visualisasi audio, katalog image/file utility yang lebih luas, dan packaging distribusi masih termasuk phase berikutnya—belum diklaim selesai.

### Persyaratan

- Linux (Ubuntu, Linux Mint, Debian, Fedora, Arch Linux, dan turunannya).
- Python 3.12 atau lebih baru.
- FFmpeg untuk konversi media dan ekstraksi frame; FFprobe disarankan untuk metadata lebih lengkap dan daftar keyframe. OpenCV dapat menjadi backend pembacaan frame contact sheet opsional.
- Sesi desktop grafis. PySide6 menyediakan runtime GUI Qt; beberapa distro mungkin memerlukan library platform Qt.

Pasang paket sistem menggunakan package manager distro. Contoh:

```bash
# Ubuntu / Debian / Linux Mint (pastikan Python tersedia versi 3.12+)
sudo apt install python3 python3-venv ffmpeg

# Fedora (ffmpeg-free memiliki codec yang lebih terbatas)
sudo dnf install python3.12 ffmpeg-free

# Arch Linux / CachyOS
sudo pacman -S python ffmpeg
```

Pada rilis lama, gunakan sumber paket Python 3.12+ yang didukung distro. Pengguna Fedora yang memerlukan codec di luar `ffmpeg-free` dapat memasang FFmpeg dari RPM Fusion. Aplikasi tidak menjalankan perintah instalasi.

### Menjalankan dari source

```bash
git clone https://github.com/Rio-Rick/utils.git
cd utils
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/gen_config.py
.venv/bin/python -m app.main
```

Alternatifnya, jalankan `./scripts/run-dev.sh`; isi `PYTHON=python3.12` jika `python3` bukan versi yang sesuai. Launcher membuat `.venv` bila belum ada, memasang runtime requirements, lalu menjalankan GUI.

Backend Python opsional dapat dipasang dari root project:

```bash
.venv/bin/python -m pip install -e ".[opencv,svg,heif]"
```

Paket sistem terkait (misalnya `ffmpeg`, `librsvg`, atau ImageMagick) dapat dipasang terpisah. Atur lokasi executable khusus melalui **Settings → Advanced**. Aplikasi mendeteksi dependency di background dan tidak menjalankan installer.

### Penggunaan dan konfigurasi

Pilih **Image Tools → Image Converter** atau **Video Tools → Video to Contact Sheet**, masukkan file/folder, atur opsi yang diperlukan, lalu mulai proses. Opsi lanjutan ditampilkan secara bertahap. Panel Jobs menampilkan progress, log, cancel, dan retry; job selesai dapat dilihat di **History**.

Pengaturan umum tersedia di halaman **Settings**. Default dijelaskan di [`docs/configuration.md`](docs/configuration.md). Dalam source checkout, hanya nilai yang diubah disimpan di `config/user/`; instalasi memakai `$XDG_CONFIG_HOME/linux-media-toolkit/` (biasanya `~/.config/linux-media-toolkit/`). Setelah mengubah definisi setting, buat ulang default dan referensi konfigurasi:

```bash
.venv/bin/python scripts/gen_config.py
.venv/bin/python scripts/gen_config.py --check
```

### Pengujian

```bash
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m pytest
```

Tes GUI menggunakan Qt offscreen. Tes integrasi FFmpeg akan dilewati jika executable tidak tersedia.
