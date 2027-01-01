import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

def test_analyze_core_persists_explicit_coverage_state(monkeypatch):
    from app import main

    monkeypatch.setattr(main, "probe", lambda path: {"codec": "mp3", "sample_rate": 44_100, "duration": 10.0})
    monkeypatch.setattr(main, "stft_db", lambda samples: object())
    monkeypatch.setattr(main, "analyze_segments", lambda *args: {
        "cutoff_hz": 18_750, "segment_cutoffs_hz": [18_750],
        "valid_segment_count": 1, "total_segment_count": 1,
        "valid_segment_ratio": 1.0, "cutoff_spread_hz": 0, "cutoff_stable": True,
    })
    monkeypatch.setattr(main, "assess_file", lambda info, measurements: {})

    monkeypatch.setattr(main, "_decode_for_analysis", lambda path, info: main.Decoded([1.0], []))
    _, _, clean, _ = main._analyze_core("clean.mp3")
    assert clean["coverage_unknown"] is False

    monkeypatch.setattr(main, "_decode_for_analysis", lambda path, info: main.Decoded(
        [1.0], [], skipped_windows=((2.0, 4.0),)
    ))
    _, _, partial, _ = main._analyze_core("partial.mp3")
    assert partial["coverage_unknown"] is True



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
    header = bytes((0xFF, 0xFA | protection, 0x90, channel_mode))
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



def _mpeg1_layer3_frame(bitrate_index=9, marker=None):
    """Build a correctly sized MPEG-1 Layer III frame at 44.1 kHz."""
    bitrate_kbps = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)[bitrate_index]
    frame_length = int(144 * bitrate_kbps * 1000 / 44_100)
    header = bytes((0xFF, 0xFB, (bitrate_index << 4), 0x00))
    payload = bytearray(frame_length - 4)
    if marker:
        payload[32:36] = marker
    return header + bytes(payload)


def test_mp3_mode_falls_back_to_constant_frame_bitrates_without_info_marker(tmp_path):
    from app.main import mp3_is_vbr

    path = tmp_path / "cbr-no-marker.mp3"
    path.write_bytes(b"".join(_mpeg1_layer3_frame(9) for _ in range(300)))
    assert mp3_is_vbr(str(path)) is False


def test_mp3_mode_detects_variable_frame_bitrates_without_xing_marker(tmp_path):
    from app.main import mp3_is_vbr

    path = tmp_path / "vbr-no-marker.mp3"
    indexes = [9, 10, 8, 9, 7, 10] * 50
    path.write_bytes(b"".join(_mpeg1_layer3_frame(index) for index in indexes))
    assert mp3_is_vbr(str(path)) is True


def test_mp3_mode_fallback_skips_id3v2_and_keeps_short_stream_unknown(tmp_path):
    from app.main import mp3_is_vbr

    tag = b"ID3" + bytes((4, 0, 0, 0, 0, 0, 32)) + bytes(32)
    path = tmp_path / "tagged-cbr.mp3"
    path.write_bytes(tag + b"".join(_mpeg1_layer3_frame(9) for _ in range(300)))
    assert mp3_is_vbr(str(path)) is False

    short = tmp_path / "short.mp3"
    short.write_bytes(b"".join(_mpeg1_layer3_frame(9) for _ in range(8)))
    assert mp3_is_vbr(str(short)) is None


def test_mp3_mode_fallback_does_not_count_a_truncated_final_frame(tmp_path):
    from app.main import mp3_is_vbr

    path = tmp_path / "truncated.mp3"
    complete_frames = b"".join(_mpeg1_layer3_frame(9) for _ in range(31))
    truncated_frame = _mpeg1_layer3_frame(9)[:4]
    path.write_bytes(complete_frames + truncated_frame)
    assert mp3_is_vbr(str(path)) is None


def test_mp3_mode_fallback_rejects_malformed_or_unmatched_frame_sync(tmp_path):
    from app.main import mp3_is_vbr

    path = tmp_path / "broken.mp3"
    path.write_bytes(bytes.fromhex("fffbf000") + b"not an mp3 stream" * 20)
    assert mp3_is_vbr(str(path)) is None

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



def _syncsafe(n):
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])


def _probe_with_file(monkeypatch, tmp_path, data, container_bitrate, duration="10"):
    from app import main

    path = tmp_path / "song.mp3"
    path.write_bytes(data)
    payload = {
        "streams": [{"codec_type": "audio", "codec_name": "mp3", "sample_rate": "44100", "channels": 2}],
        "format": {"duration": duration, "bit_rate": str(container_bitrate)},
    }
    monkeypatch.setattr(
        main.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(payload)),
    )
    return main.probe(str(path))


def test_mp3_claimed_bitrate_ignores_cover_art_and_id3v1(monkeypatch, tmp_path):
    art = 100_000
    audio = b"\xff\xfb\x90\x00" + b"\x00" * 199_996
    data = b"ID3\x03\x00\x00" + _syncsafe(art) + b"\x00" * art + audio + b"TAG" + b"\x00" * 125
    container = (len(data) * 8) // 10

    info = _probe_with_file(monkeypatch, tmp_path, data, container)

    assert round(container / 1000) == 240
    assert info["claimed_kbps"] == 160


def test_mp3_claimed_bitrate_ignores_apev2_footer(monkeypatch, tmp_path):
    audio = b"\xff\xfb\x90\x00" + b"\x00" * 99_996
    ape_footer = (b"APETAGEX" + (1032).to_bytes(4, "little")
                  + (1032).to_bytes(4, "little") + b"\x00" * 16)
    data = audio + b"\x00" * 1000 + ape_footer

    assert _probe_with_file(monkeypatch, tmp_path, data, 90_000)["claimed_kbps"] == 80



def _cbr_frame_320(marker=None):
    # MPEG-1 Layer III, 44.1 kHz, 320 kbps, no padding: 1044 bytes per frame.
    frame = bytearray(b"\xff\xfb\xe0\x00" + b"\x00" * 1040)
    if marker:
        frame[36:40] = marker
    return bytes(frame)


def test_mp3_audio_bytes_excludes_xing_info_frame(tmp_path):
    from app import main

    audio = _cbr_frame_320() * 50
    plain = tmp_path / "plain.mp3"
    tagged = tmp_path / "tagged.mp3"
    plain.write_bytes(audio)
    tagged.write_bytes(_cbr_frame_320(b"Info") + audio)

    assert main.mp3_audio_bytes(str(plain)) == len(audio)
    assert main.mp3_audio_bytes(str(tagged)) == len(audio)


def test_mp3_audio_bytes_excludes_info_frame_after_id3_and_before_footer(tmp_path):
    from app import main

    audio = _cbr_frame_320() * 20
    art = 5_000
    data = (b"ID3\x03\x00\x00" + _syncsafe(art) + b"\x00" * art
            + _cbr_frame_320(b"Xing") + audio + b"TAG" + b"\x00" * 125)
    path = tmp_path / "song.mp3"
    path.write_bytes(data)

    assert main.mp3_audio_bytes(str(path)) == len(audio)


def test_short_320_cbr_file_claims_exactly_320(monkeypatch, tmp_path):
    # Mirrors a measured 15 s LAME file: ffprobe reports 15.0465 s and the audio
    # is exactly 320 kbps (601,860 bytes). The Info frame used to add 0.55 kbps,
    # so the claimed bitrate read 321.
    duration = 15.0465
    audio = _cbr_frame_320() * 576 + b"\x00" * (601_860 - 576 * 1044)
    data = _cbr_frame_320(b"Info") + audio

    info = _probe_with_file(monkeypatch, tmp_path, data, 321_000, duration=str(duration))

    assert info["claimed_kbps"] == 320


def test_mp3_audio_bytes_returns_none_for_missing_file(tmp_path):
    from app import main
    assert main.mp3_audio_bytes(str(tmp_path / "nope.mp3")) is None



def test_startup_lifespan_resumes_interrupted_scan(tmp_path, monkeypatch):
    from pathlib import Path
    from fastapi.testclient import TestClient
    from app import main
    from app.library import build_library

    root = tmp_path / "music"
    root.mkdir()
    (root / "one.mp3").write_bytes(b"one")
    (root / "two.mp3").write_bytes(b"two")
    db_path = tmp_path / "state" / "library.db"
    calls = []
    manager_box = {}

    def analyze(path):
        calls.append(Path(path).name)
        if Path(path).name == "one.mp3" and calls.count("one.mp3") == 1:
            manager_box["manager"].pause()
        return {"status": "consistent", "claimed_kbps": 320, "estimated_kbps": 320,
                "cutoff_hz": 20100, "codec": "mp3", "vbr": False,
                "sample_rate": 44100, "duration": 30.0, "explanation": "ok", "findings": []}

    first = build_library(root, db_path, analyze, lambda p: b"", version="v1")
    manager_box["manager"] = first.manager
    first.manager.start()
    first.manager.join(10)
    assert first.manager.status()["state"] == "paused"
    assert first.manager.status()["done"] == 1
    first.db._run("UPDATE scans SET state='running' WHERE id=?", (first.manager._scan_id,))

    restarted = build_library(root, db_path, analyze, lambda p: b"", version="v1")
    assert restarted.manager.status()["state"] == "interrupted"
    monkeypatch.setattr(main, "get_library", lambda: restarted)

    with TestClient(main.app):
        restarted.manager.join(10)
        assert restarted.manager.status()["state"] == "done"
        assert restarted.manager.status()["done"] == 2

    assert calls == ["one.mp3", "two.mp3"]


def test_startup_lifespan_survives_library_initialization_failure(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main

    def unavailable():
        raise OSError("library database unavailable")

    monkeypatch.setattr(main, "get_library", unavailable)
    with TestClient(main.app):
        assert main.app.title == "MP3Check"



def test_startup_automatically_resumes_interrupted_scan(monkeypatch, caplog):
    import logging
    from app import main

    class Manager:
        def auto_resume_interrupted(self):
            return True

    monkeypatch.setattr(main, "get_library", lambda: SimpleNamespace(manager=Manager()))
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        with TestClient(main.app):
            pass

    assert "Automatically resumed interrupted library scan" in caplog.text


def test_startup_survives_unavailable_library(monkeypatch, caplog):
    import logging
    from app import main

    def unavailable_library():
        raise FileNotFoundError("music mount is not available")

    monkeypatch.setattr(main, "get_library", unavailable_library)
    with caplog.at_level(logging.ERROR, logger="uvicorn.error"):
        with TestClient(main.app):
            pass

    assert "Could not automatically recover interrupted library work" in caplog.text


def test_mp3_mode_fallback_samples_frames_beyond_first_256(tmp_path):
    from app.main import mp3_is_vbr

    path = tmp_path / "late-vbr.mp3"
    # The opening frames are CBR; bitrate variation begins after the old
    # 256-frame prefix sample. Distributed sampling must still identify VBR.
    frames = [_mpeg1_layer3_frame(9) for _ in range(260)]
    frames.extend(_mpeg1_layer3_frame(index) for index in [8, 10, 9, 7, 9, 10] * 8)
    path.write_bytes(b"".join(frames))
    assert mp3_is_vbr(str(path)) is True


def test_mp3_mode_fallback_does_not_inflate_short_stream_with_overlapping_samples(tmp_path):
    from app.main import _mp3_frame_bitrates, mp3_is_vbr

    path = tmp_path / "short-cbr.mp3"
    path.write_bytes(b"".join(_mpeg1_layer3_frame(9) for _ in range(8)))
    assert len(_mp3_frame_bitrates(str(path))) == 8
    assert mp3_is_vbr(str(path)) is None


def test_mp3_mode_fallback_does_not_skip_vbr_between_overlapping_windows(tmp_path):
    from app.main import mp3_is_vbr

    path = tmp_path / "short-late-vbr.mp3"
    indexes = [9] * 33 + [8, 10, 7, 10] + [9] * 63
    path.write_bytes(b"".join(_mpeg1_layer3_frame(index) for index in indexes))
    assert mp3_is_vbr(str(path)) is True


def test_probe_timeout_is_reported_as_gateway_timeout(monkeypatch):
    from app import main
    from fastapi import HTTPException

    def timeout(*args, **kwargs):
        assert kwargs["timeout"] == main.FFPROBE_TIMEOUT_SECONDS
        raise main.subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(main.subprocess, "run", timeout)
    with pytest.raises(HTTPException) as error:
        main.probe("stalled.mp3")
    assert error.value.status_code == 504
    assert "FFprobe timed out" in error.value.detail


def test_decode_timeout_is_reported_as_gateway_timeout(monkeypatch):
    from app import main
    from fastapi import HTTPException

    def timeout(*args, **kwargs):
        assert kwargs["timeout"] == main.FFMPEG_TIMEOUT_SECONDS
        raise main.subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(main.subprocess, "run", timeout)
    with pytest.raises(HTTPException) as error:
        main.decode("stalled.mp3", 44_100, 60)
    assert error.value.status_code == 504
    assert "FFmpeg decode timed out" in error.value.detail


def test_media_tool_timeout_environment_values_are_validated(monkeypatch):
    from app import main

    monkeypatch.setenv("MP3CHECK_TEST_TIMEOUT", "12.5")
    assert main._positive_timeout("MP3CHECK_TEST_TIMEOUT", 30) == 12.5
    monkeypatch.setenv("MP3CHECK_TEST_TIMEOUT", "invalid")
    assert main._positive_timeout("MP3CHECK_TEST_TIMEOUT", 30) == 30
    monkeypatch.setenv("MP3CHECK_TEST_TIMEOUT", "0")
    assert main._positive_timeout("MP3CHECK_TEST_TIMEOUT", 30) == 30
    monkeypatch.setenv("MP3CHECK_TEST_TIMEOUT", "-5")
    assert main._positive_timeout("MP3CHECK_TEST_TIMEOUT", 30) == 30


def test_positive_timeout_rejects_non_finite_values(monkeypatch):
    from app.main import _positive_timeout

    monkeypatch.setenv("MP3CHECK_TEST_TIMEOUT", "inf")
    assert _positive_timeout("MP3CHECK_TEST_TIMEOUT", 30) == 30
    monkeypatch.setenv("MP3CHECK_TEST_TIMEOUT", "nan")
    assert _positive_timeout("MP3CHECK_TEST_TIMEOUT", 30) == 30


def test_markerless_long_uniform_sample_is_unknown_not_cbr(tmp_path):
    from app.main import mp3_is_vbr

    path = tmp_path / "long-markerless.mp3"
    path.write_bytes(b"".join(_mpeg1_layer3_frame(9) for _ in range(2_000)))
    assert mp3_is_vbr(str(path)) is None


def test_timeout_environment_variables_are_wired_to_production_constants(monkeypatch):
    import importlib
    from app import main

    try:
        with monkeypatch.context() as scoped:
            scoped.setenv("MP3CHECK_FFPROBE_TIMEOUT_SECONDS", "12.5")
            scoped.setenv("MP3CHECK_FFMPEG_TIMEOUT_SECONDS", "45")
            reloaded = importlib.reload(main)
            assert reloaded.FFPROBE_TIMEOUT_SECONDS == 12.5
            assert reloaded.FFMPEG_TIMEOUT_SECONDS == 45
    finally:
        # Restore module-level constants as well as the environment. Other tests
        # may call probe()/decode() and must see the real process configuration.
        importlib.reload(main)



def test_long_track_sampling_windows_cover_full_duration_evenly():
    from app.main import sample_windows

    assert sample_windows(90) == []
    windows = sample_windows(402.332)
    assert len(windows) == 6
    assert windows[0][0] == 0
    assert windows[-1][1] == pytest.approx(402.332)
    assert all(end - start == pytest.approx(20.0) for start, end in windows)
    gaps = [windows[i + 1][0] - windows[i][1] for i in range(len(windows) - 1)]
    assert max(gaps) - min(gaps) < 0.01


def test_long_track_decode_uses_six_seeked_windows(monkeypatch):
    import numpy as np
    from app import main

    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(
            returncode=0,
            stdout=np.zeros(main.N_FFT * 4, dtype=np.float32).tobytes(),
        )

    monkeypatch.setattr(main.subprocess, "run", fake_run)
    main.decode("long-track.mp3", 44_100, duration=402.332)

    command = calls[0]
    assert command.count("-i") == 6
    assert command.count("-ss") == 6
    seek_values = [
        float(command[index + 1])
        for index, token in enumerate(command)
        if token == "-ss"
    ]
    assert seek_values == pytest.approx(
        [0.0, 76.466, 152.933, 229.399, 305.866, 382.332]
    )
    assert "-filter_complex" in command
    graph = command[command.index("-filter_complex") + 1]
    assert graph.count("atrim=duration=20.000") == 6
    assert "concat=n=6" in graph
    assert "-t" not in command



def test_decode_rejects_missing_or_invalid_duration():
    from app import main
    from fastapi import HTTPException

    for duration in (None, 0, float("nan"), float("inf")):
        with pytest.raises(HTTPException) as error:
            main.decode("unknown-duration.mp3", 44_100, duration)
        assert error.value.status_code == 422
        assert "valid track duration" in error.value.detail



def test_mp3_frame_sync_validation_stays_inside_64k_search_area(tmp_path):
    from app.main import _mp3_frame_bitrates

    path = tmp_path / "late-sync.mp3"
    data = bytearray(70_000)
    first_offset = 65_530
    first = _mpeg1_layer3_frame(9)
    second_offset = first_offset + len(first)
    data[first_offset:first_offset + len(first)] = first
    data[second_offset:second_offset + len(first)] = first
    path.write_bytes(data)

    # The second valid frame is present in the enlarged read buffer, but it
    # lies beyond the original 64 KiB sync-validation boundary.
    assert _mp3_frame_bitrates(str(path), max_frames=32) == []


def test_mp3_frame_sampling_reads_each_window_in_one_batch(tmp_path, monkeypatch):
    import builtins
    from app.main import _mp3_frame_bitrates

    path = tmp_path / "batched-cbr.mp3"
    path.write_bytes(b"".join(_mpeg1_layer3_frame(9) for _ in range(2_000)))
    real_open = builtins.open
    counts = {"seek": 0, "read": 0}

    class CountingFile:
        def __init__(self, wrapped):
            self.wrapped = wrapped

        def __enter__(self):
            self.wrapped.__enter__()
            return self

        def __exit__(self, *args):
            return self.wrapped.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.wrapped, name)

        def seek(self, *args):
            counts["seek"] += 1
            return self.wrapped.seek(*args)

        def read(self, *args):
            counts["read"] += 1
            return self.wrapped.read(*args)

    def counting_open(name, *args, **kwargs):
        opened = real_open(name, *args, **kwargs)
        return CountingFile(opened) if str(name) == str(path) else opened

    monkeypatch.setattr(builtins, "open", counting_open)
    bitrates = _mp3_frame_bitrates(str(path))

    assert len(bitrates) >= 32
    assert set(bitrates) == {9}
    assert counts == {"seek": 8, "read": 8}



def test_decode_recovery_without_duration_keeps_coverage_unknown(monkeypatch):
    from app import main

    windows = [(0.0, 20.0), (76.0, 96.0), (152.0, 172.0),
               (228.0, 248.0), (304.0, 324.0), (380.0, 400.0)]

    def failed_initial_decode(*args, **kwargs):
        raise main.HTTPException(400, "initial decode failed")

    monkeypatch.setattr(main, "sample_windows", lambda duration: windows)
    monkeypatch.setattr(main, "decode", failed_initial_decode)
    monkeypatch.setattr(main, "decoded_duration", lambda path: None)
    monkeypatch.setattr(
        main, "_decode_windows_individually",
        lambda *args, **kwargs: main.Decoded([0.0], windows),
    )

    recovered = main._decode_for_analysis(
        "damaged.mp3", {"sample_rate": 44_100, "duration": 400.0}
    )

    assert recovered.windows == windows
    assert recovered.decode_interrupted is True


def test_decode_recovery_after_confirmed_clean_eof_remains_coverage_known(monkeypatch):
    from app import main

    windows = [(0.0, 20.0), (56.0, 76.0), (112.0, 132.0),
               (168.0, 188.0), (224.0, 244.0), (280.0, 300.0)]

    def failed_initial_decode(*args, **kwargs):
        raise main.HTTPException(400, "initial decode failed")

    monkeypatch.setattr(main, "sample_windows", lambda duration: windows)
    monkeypatch.setattr(main, "decode", failed_initial_decode)
    monkeypatch.setattr(
        main, "decoded_duration",
        lambda path: main.DurationMeasurement(300.0, True),
    )
    monkeypatch.setattr(
        main, "_decode_windows_individually",
        lambda *args, **kwargs: main.Decoded([0.0], windows),
    )

    recovered = main._decode_for_analysis(
        "clean-eof.mp3", {"sample_rate": 44_100, "duration": 400.0}
    )

    assert recovered.decoded_seconds == 300.0
    assert recovered.decode_interrupted is False
    assert recovered.stopped_at_seconds is None



@pytest.mark.parametrize(
    "recovered_samples,expected_interrupted",
    [(80_500, True), (82_000, False)],
)
@pytest.mark.parametrize("retry_raises", [False, True])
def test_short_tolerant_fallback_checks_recovered_duration_coverage(
    monkeypatch, recovered_samples, expected_interrupted, retry_raises
):
    from app import main

    windows = [(0.0, 20.0), (76.0, 96.0), (152.0, 172.0),
               (228.0, 248.0), (304.0, 324.0), (380.0, 400.0)]
    monkeypatch.setattr(main, "N_FFT", 10)
    monkeypatch.setattr(
        main, "sample_windows",
        lambda duration: windows if duration > 120 else [],
    )
    decode_calls = 0

    def decode_with_optional_retry_error(*args, **kwargs):
        nonlocal decode_calls
        decode_calls += 1
        if retry_raises and decode_calls == 2:
            raise main.HTTPException(400, "corrected decode failed")
        return [0.0]

    monkeypatch.setattr(main, "decode", decode_with_optional_retry_error)
    monkeypatch.setattr(
        main, "decoded_duration",
        lambda path: main.DurationMeasurement(90.0, True),
    )
    monkeypatch.setattr(
        main, "_decode_prefix_tolerantly",
        lambda *args, **kwargs: main.Decoded([0.0] * recovered_samples, []),
    )

    recovered = main._decode_for_analysis(
        "short-recovery.mp3", {"sample_rate": 1_000, "duration": 400.0}
    )

    assert recovered.decoded_seconds == 90.0
    assert recovered.decode_interrupted is expected_interrupted
