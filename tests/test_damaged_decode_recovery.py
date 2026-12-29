import subprocess

import numpy as np
import pytest
from fastapi import HTTPException

from app import main
from app.analysis import assess_file


SR = 44_100


def _info(duration):
    return {"sample_rate": SR, "duration": duration}


def _full(windows):
    return np.zeros(int(sum(end - start for start, end in windows) * SR), dtype=np.float32)


def _ffmpeg_error():
    return HTTPException(400, "FFmpeg decode failed (exit code 69): Decode error rate exceeds maximum")


def test_error_rate_timestamp_is_not_treated_as_end_of_file(monkeypatch):
    monkeypatch.setattr(main, "subprocess", type("Subprocess", (), {
        "run": staticmethod(lambda *a, **k: type("Result", (), {
            "returncode": 69,
            "stderr": b"time=00:05:00.00\rDecode error rate exceeds maximum",
        })())
    })())
    measured = main.decoded_duration("damaged.mp3")
    assert measured.seconds == pytest.approx(300)
    assert measured.complete is False


def test_incomplete_decode_keeps_original_sample_positions(monkeypatch):
    monkeypatch.setattr(main, "decode", lambda *a: (_ for _ in ()).throw(_ffmpeg_error()))
    monkeypatch.setattr(main, "decoded_duration", lambda p: main.DurationMeasurement(300, False))
    calls = []

    def decode_window(path, sr, start, seconds):
        calls.append(start)
        return np.zeros(int(seconds * sr), dtype=np.float32)

    monkeypatch.setattr(main, "_decode_window", decode_window)
    result = main._decode_for_analysis("damaged.mp3", _info(700))
    planned = main.sample_windows(700)
    assert result.windows == planned
    assert calls == [start for start, _ in planned]
    assert result.stopped_at_seconds == 300
    assert result.decoded_seconds is None


def test_clean_shorter_eof_repositions_sample_windows(monkeypatch):
    monkeypatch.setattr(main, "decode", lambda path, sr, duration: (
        (_ for _ in ()).throw(_ffmpeg_error()) if duration > 700 else _full(main.sample_windows(duration))
    ))
    monkeypatch.setattr(main, "decoded_duration", lambda p: main.DurationMeasurement(522.4, True))
    result = main._decode_for_analysis("truncated.mp3", _info(758.5))
    assert result.decoded_seconds == pytest.approx(522.4)
    assert result.windows == main.sample_windows(522.4)
    assert result.windows[-1][1] <= 522.4


def test_clean_truncation_below_eighty_seconds_decodes_all_available_audio(monkeypatch):
    expected = np.zeros(int(55 * SR), dtype=np.float32)
    calls = []

    def decode(path, sr, duration):
        calls.append(duration)
        if duration > 100:
            raise _ffmpeg_error()
        return expected

    monkeypatch.setattr(main, "decode", decode)
    monkeypatch.setattr(main, "decoded_duration", lambda p: main.DurationMeasurement(55.0, True))
    result = main._decode_for_analysis("short-truncated.mp3", _info(180.0))
    assert calls == [180.0, 55.0]
    assert result.samples is expected
    assert result.windows == []
    assert result.decoded_seconds == pytest.approx(55.0)


def test_decode_timeout_is_not_retried_as_corruption(monkeypatch):
    timeout = HTTPException(504, "FFmpeg decode timed out")
    monkeypatch.setattr(main, "decode", lambda *a: (_ for _ in ()).throw(timeout))
    monkeypatch.setattr(main, "decoded_duration", lambda p: pytest.fail("must not probe after timeout"))
    monkeypatch.setattr(main, "_decode_windows_individually", lambda *a, **k: pytest.fail("must not retry windows"))
    with pytest.raises(HTTPException) as exc:
        main._decode_for_analysis("stalled.mp3", _info(700))
    assert exc.value.status_code == 504


def test_timeout_during_shorter_duration_retry_is_not_swallowed(monkeypatch):
    calls = []

    def decode(path, sr, duration):
        calls.append(duration)
        if duration > 100:
            raise _ffmpeg_error()
        raise HTTPException(504, "retry timed out")

    monkeypatch.setattr(main, "decode", decode)
    monkeypatch.setattr(main, "decoded_duration", lambda p: main.DurationMeasurement(55.0, True))
    monkeypatch.setattr(main, "_decode_prefix_tolerantly", lambda *a: pytest.fail("must not fall back after timeout"))
    with pytest.raises(HTTPException) as exc:
        main._decode_for_analysis("stalled-retry.mp3", _info(180.0))
    assert exc.value.status_code == 504
    assert calls == [180.0, 55.0]


def test_recovered_damaged_short_prefix_keeps_interruption_finding(monkeypatch):
    recovered = main.Decoded(np.zeros(int(100 * SR), dtype=np.float32), [], None)
    monkeypatch.setattr(main, "decode", lambda *a: (_ for _ in ()).throw(_ffmpeg_error()))
    monkeypatch.setattr(main, "_decode_prefix_tolerantly", lambda *a: recovered)
    result = main._decode_for_analysis("damaged-short.mp3", _info(100.0))
    assert result.decode_interrupted is True

    info = {"codec": "mp3", "sample_rate": SR, "duration": 100, "claimed_kbps": 320, "vbr": False}
    measurements = {"cutoff_hz": None, "cutoff_stable": False, "decode_interrupted": True}
    findings = {item["key"]: item for item in assess_file(info, measurements)["findings"]}
    assert "decode_interrupted" in findings
    assert "recovered usable audio" in findings["decode_interrupted"]["detail"]


def test_incomplete_decode_finding_does_not_claim_header_duration_mismatch():
    info = {"codec": "mp3", "sample_rate": SR, "duration": 700, "claimed_kbps": 320, "vbr": False}
    measurements = {
        "cutoff_hz": None,
        "cutoff_stable": False,
        "decode_stopped_at_seconds": 300,
        "sampled_windows": [{"start_seconds": 0, "end_seconds": 20}],
    }
    findings = {item["key"]: item for item in assess_file(info, measurements)["findings"]}
    assert "decode_interrupted" in findings
    assert "header_duration_mismatch" not in findings
    assert "not necessarily the end" in findings["decode_interrupted"]["detail"]


def test_short_decode_with_success_exit_but_truncated_samples_marks_coverage_unknown(monkeypatch):
    partial = np.zeros(int(70 * SR), dtype=np.float32)
    monkeypatch.setattr(main, "decode", lambda *a: partial)
    monkeypatch.setattr(main, "decoded_duration", lambda p: pytest.fail("clean short decode must not be reprobed"))

    result = main._decode_for_analysis("truncated-short.mp3", _info(100.0))

    assert result.samples is partial
    assert result.windows == []
    assert result.decode_interrupted is True

    info = {
        "codec": "mp3", "sample_rate": SR, "duration": 100.0,
        "claimed_kbps": 320, "vbr": None,
    }
    measurements = {
        "cutoff_hz": 18_750, "cutoff_stable": True,
        "valid_segment_count": 4, "total_segment_count": 6,
        "valid_segment_ratio": 4 / 6, "cutoff_spread_hz": 250,
        "coverage_unknown": True, "decode_interrupted": True,
    }
    assert assess_file(info, measurements)["status"] == "inconclusive"

