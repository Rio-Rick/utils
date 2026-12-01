"""Small real media files for the FFmpeg integration tests.

The clips show one solid colour per second (so the frame at ``t`` can be identified exactly)
and use a fixed GOP size (so keyframes sit at predictable positions).

FFmpeg is looked up in this order: ``LMT_TEST_FFMPEG`` / ``LMT_TEST_FFPROBE``, ``PATH``, a
``static-ffmpeg`` package and finally ``imageio-ffmpeg`` (both optional pip packages that
ship static builds; handy on machines without a system FFmpeg).
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

PALETTE: tuple[tuple[str, tuple[int, int, int]], ...] = (
    ("red", (255, 0, 0)),
    ("green", (0, 200, 0)),
    ("blue", (0, 0, 255)),
    ("yellow", (255, 255, 0)),
    ("cyan", (0, 255, 255)),
    ("magenta", (255, 0, 255)),
    ("white", (255, 255, 255)),
    ("gray", (128, 128, 128)),
    ("orange", (255, 128, 0)),
    ("purple", (128, 0, 128)),
)


@dataclass(frozen=True, slots=True)
class MediaTools:
    """FFmpeg executables used by the tests (``ffprobe`` may be missing)."""

    ffmpeg: str
    ffprobe: str | None


def _static_ffmpeg_dir() -> Path | None:
    spec = importlib.util.find_spec("static_ffmpeg")
    if spec is None or not spec.submodule_search_locations:
        return None
    for location in spec.submodule_search_locations:
        candidate = Path(location) / "bin" / "linux"
        if (candidate / "ffmpeg").is_file():
            return candidate
    return None


def find_media_tools() -> MediaTools | None:
    """Locate FFmpeg for the integration tests, or ``None`` (tests are then skipped)."""
    ffmpeg = os.environ.get("LMT_TEST_FFMPEG") or shutil.which("ffmpeg")
    ffprobe = os.environ.get("LMT_TEST_FFPROBE") or shutil.which("ffprobe")
    if not ffmpeg:
        static_dir = _static_ffmpeg_dir()
        if static_dir is not None:
            ffmpeg = str(static_dir / "ffmpeg")
            ffprobe = ffprobe or (str(static_dir / "ffprobe") if (static_dir / "ffprobe").is_file() else None)
    if not ffmpeg and importlib.util.find_spec("imageio_ffmpeg") is not None:
        import imageio_ffmpeg

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    if not ffmpeg or not os.access(ffmpeg, os.X_OK):
        return None
    return MediaTools(ffmpeg, ffprobe if ffprobe and os.access(ffprobe, os.X_OK) else None)


def run_cli(tools: MediaTools, args: list[str]) -> None:
    """Run ffmpeg with ``args`` (test helper; raises ``RuntimeError`` with FFmpeg's output on failure)."""
    proc = subprocess.run(
        [tools.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *args],
        capture_output=True, text=True, check=False, timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {proc.stderr.strip()[-500:]}")


def make_clip(
    tools: MediaTools,
    path: Path,
    *,
    seconds: int = 10,
    size: tuple[int, int] = (320, 180),
    fps: int = 25,
    gop: int = 50,
    audio_seconds: float | None = 10,
    video_filter: str = "",
) -> Path:
    """Create an H.264 clip: second ``n`` is filled with ``PALETTE[n % 10]``.

    ``audio_seconds=None`` makes a silent clip; a value different from ``seconds`` makes the
    audio shorter/longer than the picture.
    """
    width, height = size
    args: list[str] = []
    for number in range(seconds):
        rgb = PALETTE[number % len(PALETTE)][1]
        args += ["-f", "lavfi", "-i", f"color=c=0x{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}:s={width}x{height}:r={fps}:d=1"]
    concat = "".join(f"[{n}:v]" for n in range(seconds)) + f"concat=n={seconds}:v=1:a=0"
    graph = concat + (f",{video_filter}" if video_filter else "") + "[v]"
    maps = ["-map", "[v]"]
    codec = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p",
             "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0"]
    if audio_seconds is not None:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={audio_seconds}"]
        maps += ["-map", f"{seconds}:a"]
        codec += ["-c:a", "aac", "-b:a", "64k"]
    run_cli(tools, [*args, "-filter_complex", graph, *maps, *codec, str(path)])
    return path


def nearest_color(rgb: tuple[int, int, int]) -> str:
    """Name of the palette colour closest to ``rgb`` (video compression shifts values slightly)."""
    return min(PALETTE, key=lambda entry: sum((a - b) ** 2 for a, b in zip(entry[1], rgb, strict=True)))[0]


def color_at_second(second: float) -> str:
    """Palette colour the clips show at ``second``."""
    return PALETTE[int(second) % len(PALETTE)][0]
