import json
import sqlite3
from pathlib import Path

from app.library.database import Database
from app.library.scanner import ANALYZER_REVISION
from scripts.backfill_strong_unknown_320 import migrate_database


def _result(**changes):
    result = {
        "status": "inconclusive", "codec": "mp3", "lossless": False,
        "vbr": None, "sample_rate": 44100, "claimed_kbps": 320,
        "duration": 90.0, "cutoff_hz": 16700, "cutoff_stable": True,
        "valid_segment_count": 6, "total_segment_count": 6,
        "valid_segment_ratio": 1.0, "cutoff_spread_hz": 24,
        "segment_cutoffs_hz": [16700] * 6, "sampled_windows": [],
        "skipped_windows": [], "spectral_profile_kbps": 128,
        "spectral_profile_confidence": "high", "estimated_kbps": None,
        "findings": [], "explanation": "Old inconclusive result",
    }
    result.update(changes)
    return result


def _save(db, path, result):
    db.save_result(path, 1234, 5678, "old-version", result,
                   analyzer_revision=ANALYZER_REVISION - 1)
    return db._all("SELECT id FROM files WHERE path=?", (path,))[0]["id"]


def test_strong_unknown_mode_backfill_dry_run_then_apply_preserves_measurements(tmp_path):
    db_path = tmp_path / "mp3check.db"
    db = Database(db_path)
    candidate_id = _save(db, "/music/strong.mp3", _result())
    _save(db, "/music/boundary-256.mp3", _result(cutoff_hz=19700, spectral_profile_kbps=256))
    _save(db, "/music/medium.mp3", _result(
        spectral_profile_confidence="medium", valid_segment_count=5, valid_segment_ratio=0.833
    ))
    _save(db, "/music/cbr.mp3", _result(vbr=False))
    _save(db, "/music/vbr.mp3", _result(vbr=True))
    _save(db, "/music/unknown-coverage.mp3", _result(coverage_unknown=True))
    db._conn.close()

    dry = migrate_database(db_path, apply=False)
    assert dry["candidate_count"] == 1
    assert dry["backup"] is None
    assert dry["audio_files_read"] is False

    applied = migrate_database(db_path, apply=True)
    assert applied["marked_likely_transcoded"] == 1
    assert Path(applied["backup"]).is_file()
    assert applied["analyzer_revision_changed"] is False
    backup = sqlite3.connect(applied["backup"])
    backup.row_factory = sqlite3.Row
    backup_row = backup.execute(
        "SELECT status,result_json FROM files WHERE id=?", (candidate_id,)
    ).fetchone()
    assert backup_row["status"] == "inconclusive"
    backup_result = json.loads(backup_row["result_json"])
    assert backup_result["cutoff_hz"] == 16700
    assert backup_result["spectral_profile_kbps"] == 128
    backup.close()

    db = Database(db_path)
    row = db.get(candidate_id)
    assert row["status"] == "likely_transcoded"
    assert row["estimated_kbps"] is None
    assert row["analyzer_revision"] == ANALYZER_REVISION - 1
    stored = json.loads(row["result_json"])
    assert stored["spectral_profile_kbps"] == 128
    assert stored["spectral_profile_confidence"] == "high"
    assert stored["status"] == "likely_transcoded"
    assert any(x["key"] == "strong_spectral_profile_mismatch" for x in stored["findings"])
    for path in (
        "/music/boundary-256.mp3", "/music/medium.mp3", "/music/cbr.mp3",
        "/music/vbr.mp3", "/music/unknown-coverage.mp3",
    ):
        file_id = db._all("SELECT id FROM files WHERE path=?", (path,))[0]["id"]
        assert db.get(file_id)["status"] == "inconclusive"
    db._conn.close()


def test_strong_unknown_mode_backfill_protects_manual_review(tmp_path):
    db_path = tmp_path / "mp3check.db"
    db = Database(db_path)
    file_id = _save(db, "/music/reviewed.mp3", _result())
    assert db.accept_file(file_id, "not_a_transcode")
    db._conn.close()

    report = migrate_database(db_path, apply=True)
    assert report["candidate_count"] == 0
    assert report["marked_likely_transcoded"] == 0
    assert report["backup"] is None


def test_strong_unknown_mode_backfill_refuses_running_scan(tmp_path):
    db_path = tmp_path / "mp3check.db"
    db = Database(db_path)
    _save(db, "/music/strong.mp3", _result())
    db.start_scan("/music", 1)
    db._conn.close()

    try:
        migrate_database(db_path, apply=True)
    except RuntimeError as exc:
        assert "library scan" in str(exc)
    else:
        raise AssertionError("Expected active-scan protection")
    db = Database(db_path)
    file_id = db._all("SELECT id FROM files WHERE path='/music/strong.mp3'")[0]["id"]
    assert db.get(file_id)["status"] == "inconclusive"
    db._conn.close()


def test_strong_unknown_mode_backfill_skips_incomplete_measurements(tmp_path):
    db_path = tmp_path / "mp3check.db"
    db = Database(db_path)
    file_id = _save(db, "/music/partial.mp3", _result(
        skipped_windows=[{"start_seconds": 20.0, "end_seconds": 40.0}]
    ))
    db._conn.close()

    report = migrate_database(db_path, apply=True)
    assert report["candidate_count"] == 0
    assert report["marked_likely_transcoded"] == 0
    db = Database(db_path)
    assert db.get(file_id)["status"] == "inconclusive"
    db._conn.close()


def test_strong_unknown_mode_backfill_refuses_paused_reanalysis(tmp_path):
    db_path = tmp_path / "mp3check.db"
    db = Database(db_path)
    file_id = _save(db, "/music/queued.mp3", _result())
    db.start_reanalysis("new-version", "all", [db.get(file_id)])
    db._conn.execute("UPDATE reanalysis_runs SET state='paused'")
    db._conn.commit()
    db._conn.close()

    try:
        migrate_database(db_path, apply=True)
    except RuntimeError as exc:
        assert "reanalysis" in str(exc)
    else:
        raise AssertionError("Expected paused-reanalysis protection")
    db = Database(db_path)
    assert db.get(file_id)["status"] == "inconclusive"
    db._conn.close()


def test_strong_unknown_mode_backfill_script_help():
    import subprocess
    import sys
    script = Path(__file__).resolve().parents[1] / "scripts" / "backfill_strong_unknown_320.py"
    result = subprocess.run([sys.executable, str(script), "--help"], capture_output=True, text=True)
    assert result.returncode == 0
    assert "--apply" in result.stdout
