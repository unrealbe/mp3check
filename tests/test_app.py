import json
from types import SimpleNamespace

import pytest


def test_fastapi_application_imports():
    from app.main import app

    assert app.title == "MP3Check"


@pytest.mark.parametrize(
    ("codec", "expected_lossless"),
    [("mp3", False), ("flac", True), ("pcm_s16le", True)],
)
def test_probe_classifies_codec_without_server_error(monkeypatch, codec, expected_lossless):
    from app import main

    payload = {
        "streams": [{
            "codec_type": "audio",
            "codec_name": codec,
            "sample_rate": "44100",
            "channels": 2,
        }],
        "format": {"duration": "180", "bit_rate": "320000"},
    }
    monkeypatch.setattr(
        main.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=json.dumps(payload)),
    )

    result = main.probe("sample.audio")

    assert result["codec"] == codec
    assert result["lossless"] is expected_lossless
