from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from PIL import Image

from app.core.errors import ToolError
from app.engines.ffmpeg_engine import FFmpegConfig, probe
from app.tools.base import RunContext, WorkItem


@pytest.fixture
def ff_services(services, media_tools):
    paths = {"paths.ffmpeg": media_tools.ffmpeg}
    if media_tools.ffprobe:
        paths["paths.ffprobe"] = media_tools.ffprobe
    services.config.set_many("advanced", paths, save=False)
    services.deps.invalidate()
    return services


def _output_options(directory: Path) -> dict[str, str]:
    return {"output.location": "custom", "output.directory": str(directory)}


@pytest.mark.ffmpeg
def test_audio_metadata_merge_waveform_and_spectrogram(
    ff_services,
    audio_only_file: Path,
    media_tools,
    tmp_path: Path,
) -> None:
    second = tmp_path / "tone-copy.wav"
    shutil.copyfile(audio_only_file, second)
    merger = ff_services.plugins.get("audio.merger")
    metadata = ff_services.plugins.get("audio.metadata")
    waveform = ff_services.plugins.get("audio.waveform")
    spectrogram = ff_services.plugins.get("audio.spectrogram")
    assert merger is not None and metadata is not None and waveform is not None and spectrogram is not None

    merged_options = merger.resolve_options(
        ff_services,
        overrides={**_output_options(tmp_path / "merged"), "format": "wav", "channels": "stereo"},
    )
    merged = merger.run_item(
        WorkItem(audio_only_file, extra={"index": 1, "sources": [str(audio_only_file), str(second)]}),
        merged_options,
        RunContext(ff_services),
    ).primary_output
    assert merged is not None and merged.is_file()
    info = probe(merged, FFmpegConfig.from_services(ff_services))
    assert info.duration == pytest.approx(4.0, abs=0.15)
    assert info.audio_streams[0].channels == 2

    metadata_options = metadata.resolve_options(
        ff_services,
        overrides=_output_options(tmp_path / "metadata"),
    )
    metadata_output = metadata.run_item(WorkItem(merged), metadata_options, RunContext(ff_services)).primary_output
    assert metadata_output is not None
    report = json.loads(metadata_output.read_text())
    assert report["streams"][0]["codec"] == "pcm_s16le"
    assert report["duration_seconds"] == pytest.approx(4.0, abs=0.15)

    for tool, tool_id in ((waveform, "waveform"), (spectrogram, "spectrogram")):
        options = tool.resolve_options(
            ff_services,
            overrides={
                **_output_options(tmp_path / tool_id),
                "width": 640,
                "height": 200,
            },
        )
        output = tool.run_item(WorkItem(audio_only_file), options, RunContext(ff_services)).primary_output
        assert output is not None and output.is_file()
        with Image.open(output) as image:
            image.verify()
        with Image.open(output) as image:
            assert image.size == (640, 200)


@pytest.mark.ffmpeg
def test_audio_merger_refuses_to_replace_a_secondary_input(
    ff_services,
    audio_only_file: Path,
    tmp_path: Path,
) -> None:
    second = tmp_path / f"{audio_only_file.stem}_merged.wav"
    shutil.copyfile(audio_only_file, second)
    original = second.read_bytes()
    merger = ff_services.plugins.get("audio.merger")
    assert merger is not None
    options = merger.resolve_options(
        ff_services,
        overrides={
            **_output_options(tmp_path),
            "output.naming_template": "{name}",
            "output.overwrite": "overwrite",
            "format": "wav",
        },
    )
    with pytest.raises(ToolError, match="overwrite an input file"):
        merger.run_item(
            WorkItem(audio_only_file, extra={"index": 1, "sources": [str(audio_only_file), str(second)]}),
            options,
            RunContext(ff_services),
        )
    assert second.read_bytes() == original
