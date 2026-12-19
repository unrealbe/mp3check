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
