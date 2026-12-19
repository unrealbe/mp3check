import importlib.util
from pathlib import Path

from fastapi import HTTPException

from app import main


def _load_evaluator():
    script = Path(__file__).resolve().parents[1] / "scripts" / "evaluate_testset.py"
    spec = importlib.util.spec_from_file_location("evaluate_testset", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_evaluator_continues_after_file_with_missing_duration(tmp_path, monkeypatch, capsys):
    (tmp_path / "a_missing_duration.mp3").write_bytes(b"")
    (tmp_path / "t_128.mp3").write_bytes(b"")
    evaluator = _load_evaluator()

    def probe(path):
        if path.endswith("a_missing_duration.mp3"):
            raise HTTPException(status_code=422, detail="audio duration is unavailable")
        return {
            "duration": 60.0,
            "sample_rate": 44100,
            "claimed_kbps": 128,
            "codec": "mp3",
            "lossless": False,
            "vbr": False,
        }

    monkeypatch.setattr(main, "probe", probe)
    monkeypatch.setattr(main, "decode", lambda path, sr, duration: object())
    monkeypatch.setattr(main, "stft_db", lambda audio: object())
    monkeypatch.setattr(
        evaluator,
        "analyze_segments",
        lambda *args: {
            "cutoff_hz": 16700,
            "cutoff_spread_hz": 20,
            "valid_segment_count": 6,
            "total_segment_count": 6,
            "valid_segment_ratio": 1.0,
            "cutoff_stable": True,
        },
    )
    monkeypatch.setattr(
        evaluator,
        "assess_file",
        lambda *args: {"status": "consistent", "estimated_kbps": 128},
    )

    result = evaluator.main_cli([str(tmp_path)])

    output = capsys.readouterr().out
    assert result == 1
    assert "a_missing_duration.mp3" in output
    assert "ERROR" in output
    assert "t_128.mp3" in output
    assert "PASS" in output
    assert "1 file(s) errored" in output
