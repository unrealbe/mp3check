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
    monkeypatch.setattr(main, "mp3_is_vbr", lambda path: False)
    result = main.probe("sample.audio")
    assert result["codec"] == codec
    assert result["lossless"] is expected_lossless
    assert result["vbr"] is (False if codec == "mp3" else None)


def _frame(marker=None, version=3, mono=False, crc=False):
    # MPEG-1 Layer III, 44.1 kHz, 128 kbps. Xing/Info follows side information.
    channel_mode = 0xC0 if mono else 0x00
    protection = 0 if crc else 1
    header = bytes((0xFF, 0xFB | protection, 0x90, channel_mode))
    side_info = 17 if mono else 32
    payload = b"\x00" * ((0 if protection else 2) + side_info)
    return header + payload + (marker or b"") + b"\x00" * 100


def test_mp3_vbr_detection_from_xing_and_info_tags(tmp_path):
    from app.main import mp3_is_vbr

    vbr = tmp_path / "v.mp3"
    cbr = tmp_path / "c.mp3"
    bare = tmp_path / "b.mp3"
    vbr.write_bytes(_frame(b"Xing"))
    cbr.write_bytes(_frame(b"Info"))
    bare.write_bytes(_frame())
    assert mp3_is_vbr(str(vbr)) is True
    assert mp3_is_vbr(str(cbr)) is False
    assert mp3_is_vbr(str(bare)) is None
    assert mp3_is_vbr(str(tmp_path / "missing.mp3")) is None


def test_mp3_vbr_detection_skips_id3v2_tag(tmp_path):
    from app.main import mp3_is_vbr

    id3 = b"ID3\x04\x00\x00\x00\x00\x00\x20" + b"\xff\xfb" * 16
    path = tmp_path / "tagged.mp3"
    path.write_bytes(id3 + _frame(b"Xing"))
    assert mp3_is_vbr(str(path)) is True


def test_mp3_vbr_detection_accounts_for_crc_and_mono_side_info(tmp_path):
    from app.main import mp3_is_vbr

    path = tmp_path / "crc-mono.mp3"
    path.write_bytes(_frame(b"Info", mono=True, crc=True))
    assert mp3_is_vbr(str(path)) is False


def test_unknown_mp3_frame_marker_is_not_assumed_cbr(tmp_path):
    from app.main import mp3_is_vbr

    path = tmp_path / "unknown.mp3"
    path.write_bytes(_frame(b"VBRI"))
    assert mp3_is_vbr(str(path)) is None
