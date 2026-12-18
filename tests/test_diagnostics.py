from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import main


def test_ffprobe_error_includes_bounded_stderr(monkeypatch, tmp_path):
    diagnostic = "Invalid data found when processing input"
    monkeypatch.setattr(
        main.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stderr=diagnostic, stdout=""),
    )
    with pytest.raises(HTTPException) as exc:
        main.probe(str(tmp_path / "broken.mp3"))
    assert diagnostic in str(exc.value.detail)
    assert "FFprobe failed (exit code 1)" in str(exc.value.detail)


def test_ffmpeg_decode_error_includes_stderr(monkeypatch, tmp_path):
    diagnostic = b"invalid frame header"
    monkeypatch.setattr(
        main.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stderr=diagnostic, stdout=b""),
    )
    with pytest.raises(HTTPException) as exc:
        main.decode(str(tmp_path / "broken.flac"), 44100, 60)
    assert "invalid frame header" in str(exc.value.detail)
    assert "FFmpeg decode failed (exit code 1)" in str(exc.value.detail)


def test_decoder_diagnostic_is_limited_to_last_1500_characters():
    result = SimpleNamespace(returncode=1, stderr="x" * 2000)
    message = main._tool_failure("FFmpeg decode", result)
    assert message.split(": ", 1)[1] == "…" + "x" * 1499
