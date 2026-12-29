import json
import sqlite3
from pathlib import Path

import pytest

from app.library.database import Database
from scripts.reassess_stored_measurements import (
    ASSESSMENT_REVISION,
    reassess_database,
)


def result(**overrides):
    value = {
        "status": "inconclusive",
        "codec": "mp3",
        "lossless": False,
        "claimed_kbps": 320,
        "estimated_kbps": None,
        "vbr": False,
        "sample_rate": 44100,
        "duration": 120.0,
        "cutoff_hz": 16700,
        "segment_cutoffs_hz": [16680, 16700, 16720, 16710, 16690, 16700],
        "valid_segment_count": 6,
        "total_segment_count": 6,
        "valid_segment_ratio": 1.0,
        "cutoff_spread_hz": 20,
        "cutoff_stable": True,
        "sampled_windows": [
            {"start_seconds": 0.0, "end_seconds": 20.0},
            {"start_seconds": 20.0, "end_seconds": 40.0},
            {"start_seconds": 40.0, "end_seconds": 60.0},
            {"start_seconds": 60.0, "end_seconds": 80.0},
            {"start_seconds": 80.0, "end_seconds": 100.0},
            {"start_seconds": 100.0, "end_seconds": 120.0},
        ],
        "skipped_windows": [],
        "decoded_duration_seconds": 120.0,
        "decode_stopped_at_seconds": None,
        "decode_interrupted": False,
        "findings": [],
        "explanation": "Old explanation",
        "message": "Old explanation",
    }
    value.update(overrides)
    return value


def create_db(path):
    db = Database(path)
    db.save_result("/music/unreviewed.mp3", 1000, 10, "old-version", result(), 15)
    db.save_result("/music/reviewed.mp3", 1000, 11, "old-version", result(), 15)
    reviewed_id = db._all(
        "SELECT id FROM files WHERE path='/music/reviewed.mp3'"
    )[0]["id"]
    assert db.accept_file(reviewed_id, "not_a_transcode")

    db.save_result("/music/compatibility.mp3", 1000, 12, "old-version", result(), 15)
    db._run(
        "UPDATE files SET compatibility_override=1 WHERE path='/music/compatibility.mp3'"
    )
    db.save_result(
        "/music/incomplete.mp3", 1000, 13, "old-version",
        {"codec": "mp3", "status": "inconclusive", "claimed_kbps": 320}, 15,
    )
    db.save_result("/music/invalid.mp3", 1000, 14, "old-version", result(), 15)
    db._run("UPDATE files SET result_json='not-json' WHERE path='/music/invalid.mp3'")
    db._conn.close()


def test_dry_run_uses_saved_measurements_and_does_not_write(tmp_path):
    path = tmp_path / "mp3check.db"
    create_db(path)
    before = sqlite3.connect(path).execute(
        "SELECT result_json,status,analyzer_revision FROM files WHERE path='/music/unreviewed.mp3'"
    ).fetchone()

    report = reassess_database(path)

    after = sqlite3.connect(path).execute(
        "SELECT result_json,status,analyzer_revision FROM files WHERE path='/music/unreviewed.mp3'"
    ).fetchone()
    assert report["mode"] == "dry-run"
    assert report["audio_files_read"] is False
    assert report["analyzer_revision_changed"] is False
    assert report["examined"] == 3
    assert report["would_update"] == 1
    assert report["missing_measurements"] == 1
    assert report["invalid_json"] == 1
    assert report["backup"] is None
    assert after == before


def test_unknown_mode_partial_320_is_reassessed_from_saved_measurements(tmp_path):
    path = tmp_path / "mp3check.db"
    stored = result(
        vbr=None,
        cutoff_hz=18_750,
        segment_cutoffs_hz=[18_740, 18_750, 18_760, 18_755, None, None],
        valid_segment_count=4,
        total_segment_count=6,
        valid_segment_ratio=4 / 6,
        cutoff_spread_hz=250,
        cutoff_stable=True,
        coverage_unknown=False,
    )
    # Model the sparse live payload: clean short decodes omit empty skipped-window
    # and decoder metadata fields, but persist explicit known-clean coverage.
    stored.pop("skipped_windows")
    stored.pop("decoded_duration_seconds")
    stored.pop("decode_stopped_at_seconds")
    stored.pop("decode_interrupted")
    db = Database(path)
    db.save_result("/music/unknown-mode-320.mp3", 1000, 10, "old-version", stored, 15)
    db._conn.close()

    report = reassess_database(path)

    assert report["assessment_revision"] == ASSESSMENT_REVISION == 5
    assert report["status_counts"] == {"likely_transcoded": 1}
    assert report["audio_files_read"] is False
    assert report["analyzer_revision_changed"] is False


def test_legacy_measurements_without_decoder_metadata_are_reassessed(tmp_path):
    path = tmp_path / "mp3check.db"
    legacy = result()
    legacy.pop("decoded_duration_seconds")
    legacy.pop("decode_stopped_at_seconds")
    legacy.pop("decode_interrupted")

    db = Database(path)
    db.save_result("/music/legacy.mp3", 1000, 10, "old-version", legacy, 15)
    db._conn.close()

    report = reassess_database(path)

    assert report["examined"] == 1
    assert report["missing_measurements"] == 0
    assert report["invalid_measurements"] == 0
    assert report["would_update"] == 1
    assert report["status_counts"] == {"likely_transcoded": 1}


def test_legacy_measurements_without_window_metadata_are_reassessed_conservatively(tmp_path):
    path = tmp_path / "mp3check.db"
    legacy = result()
    legacy.pop("skipped_windows")
    legacy.pop("sampled_windows")

    db = Database(path)
    db.save_result("/music/legacy-no-windows.mp3", 1000, 10, "old-version", legacy, 15)
    db._conn.close()

    report = reassess_database(path)

    assert report["examined"] == 1
    assert report["missing_measurements"] == 0
    assert report["invalid_measurements"] == 0
    assert report["would_update"] == 1


def test_legacy_missing_skipped_windows_does_not_assume_complete_320_sampling(tmp_path):
    path = tmp_path / "mp3check.db"
    legacy = result(
        cutoff_hz=None,
        segment_cutoffs_hz=[None, None, None, None, None, None],
        valid_segment_count=0,
        valid_segment_ratio=0.0,
        cutoff_spread_hz=None,
        cutoff_stable=False,
    )
    legacy.pop("skipped_windows")
    legacy.pop("decoded_duration_seconds")
    legacy.pop("decode_stopped_at_seconds")
    legacy.pop("decode_interrupted")

    db = Database(path)
    db.save_result("/music/legacy-320.mp3", 1000, 10, "old-version", legacy, 15)
    db._conn.close()

    report = reassess_database(path)

    assert report["examined"] == 1
    assert report["missing_measurements"] == 0
    assert report["invalid_measurements"] == 0
    assert report["would_update"] == 1
    assert report["status_counts"] == {"inconclusive": 1}


def test_modern_empty_skipped_windows_can_be_omitted_without_losing_coverage(tmp_path):
    path = tmp_path / "mp3check.db"
    modern = result(
        cutoff_hz=None,
        segment_cutoffs_hz=[None, None, None, None, None, None],
        valid_segment_count=0,
        valid_segment_ratio=0.0,
        cutoff_spread_hz=None,
        cutoff_stable=False,
    )
    modern.pop("skipped_windows")

    db = Database(path)
    db.save_result("/music/modern-320.mp3", 1000, 10, "new-version", modern, 15)
    db._conn.close()

    report = reassess_database(path)

    assert report["status_counts"] == {"consistent": 1}


def test_missing_empty_skipped_windows_is_unknown_coverage_not_decode_error(tmp_path):
    path = tmp_path / "mp3check.db"
    legacy = result(
        cutoff_hz=None,
        segment_cutoffs_hz=[None, None, None, None, None, None],
        valid_segment_count=0,
        valid_segment_ratio=0.0,
        cutoff_spread_hz=None,
        cutoff_stable=False,
    )
    legacy.pop("skipped_windows")
    legacy.pop("decoded_duration_seconds")
    legacy.pop("decode_stopped_at_seconds")
    legacy.pop("decode_interrupted")

    db = Database(path)
    db.save_result("/music/legacy-unknown-coverage.mp3", 1000, 10, "old-version", legacy, 15)
    db._conn.close()

    report = reassess_database(path, apply=True)

    assert report["status_counts"] == {"inconclusive": 1}
    conn = sqlite3.connect(path)
    stored = json.loads(conn.execute(
        "SELECT result_json FROM files WHERE path='/music/legacy-unknown-coverage.mp3'"
    ).fetchone()[0])
    conn.close()
    assert not any(item.get("key") == "decode_interrupted" for item in stored["findings"])


def test_missing_skipped_windows_blocks_high_320_cutoff_compatibility(tmp_path):
    path = tmp_path / "mp3check.db"
    legacy = result(
        cutoff_hz=19900,
        segment_cutoffs_hz=[19900, 19910, 19890, 19905, 19900, 19895],
        cutoff_spread_hz=20,
    )
    legacy.pop("skipped_windows")
    legacy.pop("decoded_duration_seconds")
    legacy.pop("decode_stopped_at_seconds")
    legacy.pop("decode_interrupted")

    db = Database(path)
    db.save_result("/music/legacy-320-cutoff.mp3", 1000, 10, "old-version", legacy, 15)
    db._conn.close()

    report = reassess_database(path)

    assert report["status_counts"] == {"inconclusive": 1}


def test_apply_creates_consistent_backup_preserves_reviews_and_is_idempotent(tmp_path):
    path = tmp_path / "mp3check.db"
    create_db(path)

    report = reassess_database(path, apply=True)

    assert report["mode"] == "apply"
    assert report["would_update"] == 1
    assert report["backup"]
    backup = Path(report["backup"])
    assert backup.is_file()
    snapshot = sqlite3.connect(backup)
    snapshot_row = snapshot.execute(
        "SELECT status,result_json,analyzer_revision FROM files WHERE path='/music/unreviewed.mp3'"
    ).fetchone()
    snapshot.close()
    assert snapshot_row[0] == "inconclusive"
    assert "assessment_revision" not in json.loads(snapshot_row[1])
    assert snapshot_row[2] == 15

    db = Database(path)
    row = db._all(
        "SELECT * FROM files WHERE path='/music/unreviewed.mp3'"
    )[0]
    stored = json.loads(row["result_json"])
    assert stored["assessment_revision"] == ASSESSMENT_REVISION
    assert stored["cutoff_hz"] == 16700
    assert stored["segment_cutoffs_hz"] == [16680, 16700, 16720, 16710, 16690, 16700]
    assert row["analyzer_revision"] == 15
    assert row["analyzer_version"] == "old-version"
    assert row["status"] == "likely_transcoded"
    assert row["estimated_kbps"] == 128

    reviewed = db._all(
        "SELECT status,result_json FROM files WHERE path='/music/reviewed.mp3'"
    )[0]
    assert "assessment_revision" not in json.loads(reviewed["result_json"])
    review = db._all(
        "SELECT decision FROM reviews WHERE path='/music/reviewed.mp3'"
    )[0]
    assert review["decision"] == "not_a_transcode"

    compatibility = db._all(
        "SELECT compatibility_override FROM files WHERE path='/music/compatibility.mp3'"
    )[0]
    assert compatibility["compatibility_override"] == 1
    db._conn.close()

    again = reassess_database(path, apply=True)
    assert again["would_update"] == 0
    assert again["already_current"] == 1
    assert again["backup"] is None


@pytest.mark.parametrize("state", ["running", "paused", "interrupted"])
def test_apply_refuses_for_every_active_scan_state(tmp_path, state):
    path = tmp_path / "mp3check.db"
    create_db(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO scans(target,state,started_at,total,analyzed,skipped,errors,removed,done,mode) "
        "VALUES('/music',?,'now',1,0,0,0,0,0,'standard')", (state,)
    )
    conn.commit()
    conn.close()

    with pytest.raises(RuntimeError, match=f"scans is {state}"):
        reassess_database(path, apply=True)

    assert not list(tmp_path.glob("*.bak"))


@pytest.mark.parametrize("state", ["running", "paused", "interrupted"])
def test_apply_refuses_for_every_active_reanalysis_state(tmp_path, state):
    path = tmp_path / "mp3check.db"
    create_db(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO reanalysis_runs(state,version,target,total,done,analyzed,skipped,errors) "
        "VALUES(?,'v1','/music',1,0,0,0,0)", (state,)
    )
    conn.commit()
    conn.close()

    with pytest.raises(RuntimeError, match=f"reanalysis_runs is {state}"):
        reassess_database(path, apply=True)



def test_library_root_verification_skips_missing_or_changed_files(tmp_path):
    path = tmp_path / "mp3check.db"
    root = tmp_path / "music"
    audio = root / "changed.mp3"
    audio.parent.mkdir()
    audio.write_bytes(b"first")
    stat = audio.stat()

    db = Database(path)
    db.save_result(str(audio), stat.st_size, stat.st_mtime_ns, "old-version", result(), 15)
    missing = root / "missing.mp3"
    db.save_result(str(missing), 10, 123, "old-version", result(), 15)
    db._conn.close()

    audio.write_bytes(b"changed content")
    report = reassess_database(path, library_root=root)

    assert report["library_root_verified"] is True
    assert report["examined"] == 2
    assert report["would_update"] == 0
    assert report["missing_or_changed_file"] == 2



def test_malformed_measurement_types_are_skipped(tmp_path):
    path = tmp_path / "mp3check.db"
    db = Database(path)
    malformed = result(cutoff_stable="false")
    db.save_result("/music/malformed.mp3", 1000, 10, "old-version", malformed, 15)
    db._conn.close()

    report = reassess_database(path)

    assert report["would_update"] == 0
    assert report["invalid_measurements"] == 1


def test_library_root_verification_rejects_symlink(tmp_path):
    path = tmp_path / "mp3check.db"
    root = tmp_path / "music"
    outside = tmp_path / "outside.mp3"
    root.mkdir()
    outside.write_bytes(b"audio")
    link = root / "linked.mp3"
    link.symlink_to(outside)
    stat_result = outside.stat()

    db = Database(path)
    db.save_result(str(link), stat_result.st_size, stat_result.st_mtime_ns, "old-version", result(), 15)
    db._conn.close()

    report = reassess_database(path, library_root=root)

    assert report["would_update"] == 0
    assert report["missing_or_changed_file"] == 1



def test_file_replaced_after_initial_check_is_skipped_before_update(tmp_path, monkeypatch):
    from scripts import reassess_stored_measurements as reassess_module

    path = tmp_path / "mp3check.db"
    root = tmp_path / "music"
    audio = root / "track.mp3"
    audio.parent.mkdir()
    audio.write_bytes(b"audio")
    stat_result = audio.stat()

    db = Database(path)
    db.save_result(str(audio), stat_result.st_size, stat_result.st_mtime_ns, "old-version", result(), 15)
    db._conn.close()

    checks = {"count": 0}
    original = reassess_module._matches_library_file

    def change_between_checks(row, library_root):
        checks["count"] += 1
        if checks["count"] == 2:
            audio.write_bytes(b"replaced audio")
        return original(row, library_root)

    monkeypatch.setattr(reassess_module, "_matches_library_file", change_between_checks)
    report = reassess_database(path, apply=True, library_root=root)

    assert checks["count"] == 2
    assert report["would_update"] == 1
    assert report["missing_or_changed_file"] == 1
    conn = sqlite3.connect(path)
    stored = json.loads(conn.execute(
        "SELECT result_json FROM files WHERE path=?", (str(audio),)
    ).fetchone()[0])
    conn.close()
    assert "assessment_revision" not in stored


def test_live_analyzer_result_round_trips_through_stored_reassessment(tmp_path, monkeypatch):
    """The exact live payload must retain its verdict when reassessed from SQLite."""
    from app import main

    monkeypatch.setattr(main, "probe", lambda path: {
        "codec": "mp3",
        "lossless": False,
        "claimed_kbps": 320,
        "vbr": None,
        "sample_rate": 44_100,
        "duration": 120.0,
    })
    monkeypatch.setattr(main, "_decode_for_analysis", lambda path, info: main.Decoded(
        samples=[0.0] * (main.N_FFT * 4),
        windows=[],
    ))
    monkeypatch.setattr(main, "stft_db", lambda samples: object())
    monkeypatch.setattr(main, "analyze_segments", lambda *args: {
        "cutoff_hz": 18_750,
        "segment_cutoffs_hz": [18_740, 18_750, 18_760, 18_755, None, None],
        "valid_segment_count": 4,
        "total_segment_count": 6,
        "valid_segment_ratio": 4 / 6,
        "cutoff_spread_hz": 250,
        "cutoff_stable": True,
    })

    info, _, measurements, live_assessment = main._analyze_core("live.mp3")
    assert live_assessment["status"] == "likely_transcoded"
    assert measurements["coverage_unknown"] is False

    # This is the same payload shape persisted by the library scanner.
    live_payload = {**info, **measurements, **live_assessment}
    path = tmp_path / "mp3check.db"
    db = Database(path)
    db.save_result("/music/live.mp3", 1000, 10, "old-version", live_payload, 15)
    db._conn.close()

    report = reassess_database(path)

    assert report["status_counts"] == {"likely_transcoded": 1}
    assert report["audio_files_read"] is False


def test_reassessment_preserves_existing_likely_verdict_with_skipped_window(tmp_path):
    path = tmp_path / "mp3check.db"
    previous = result(
        status="likely_transcoded",
        cutoff_hz=18_750,
        segment_cutoffs_hz=[18_740, 18_750, 18_760, 18_755, None, None],
        valid_segment_count=5,
        total_segment_count=6,
        valid_segment_ratio=5 / 6,
        cutoff_spread_hz=250,
        skipped_windows=[{"start_seconds": 80.0, "end_seconds": 100.0}],
    )
    db = Database(path)
    db.save_result("/music/previously-suspect.mp3", 1000, 10, "old-version", previous, 15)
    db._conn.close()

    report = reassess_database(path, apply=True)

    assert report["status_counts"] == {"likely_transcoded": 1}
    conn = sqlite3.connect(path)
    stored = json.loads(conn.execute(
        "SELECT result_json FROM files WHERE path='/music/previously-suspect.mp3'"
    ).fetchone()[0])
    conn.close()
    assert stored["status"] == "likely_transcoded"
    assert stored["assessment_revision"] == ASSESSMENT_REVISION


def test_reassessment_preserves_existing_consistent_verdict_when_legacy_coverage_is_unknown(tmp_path):
    path = tmp_path / "mp3check.db"
    previous = result(
        status="consistent", vbr=None, cutoff_hz=20_100,
    )
    for key in ("coverage_unknown", "skipped_windows", "decoded_duration_seconds",
                "decode_stopped_at_seconds", "decode_interrupted"):
        previous.pop(key, None)
    db = Database(path)
    db.save_result("/music/previously-consistent.mp3", 1000, 10, "old-version", previous, 15)
    db._conn.close()

    report = reassess_database(path, apply=True)

    assert report["status_counts"] == {"consistent": 1}
    conn = sqlite3.connect(path)
    status = conn.execute(
        "SELECT status FROM files WHERE path='/music/previously-consistent.mp3'"
    ).fetchone()[0]
    conn.close()
    assert status == "consistent"


def test_legacy_low_confidence_unknown_mode_profile_is_not_promoted_without_explicit_clean_coverage(tmp_path):
    path = tmp_path / "mp3check.db"
    legacy = result(
        vbr=None,
        cutoff_hz=18_750,
        segment_cutoffs_hz=[18_740, 18_750, 18_760, 18_755, None, None],
        valid_segment_count=4,
        total_segment_count=6,
        valid_segment_ratio=4 / 6,
        cutoff_spread_hz=250,
    )
    legacy.pop("coverage_unknown", None)
    db = Database(path)
    db.save_result("/music/legacy-partial-320.mp3", 1000, 10, "old-version", legacy, 15)
    db._conn.close()

    report = reassess_database(path)

    assert report["status_counts"] == {"inconclusive": 1}


def test_reassessment_clears_stale_bulk_confirmation_marker_when_not_emitted(tmp_path):
    path = tmp_path / "mp3check.db"
    stored = result(
        vbr=None, cutoff_hz=19_700, coverage_unknown=False,
        bulk_confirmation_eligible=False,
    )
    db = Database(path)
    db.save_result("/music/stale-marker.mp3", 1000, 10, "old-version", stored, 15)
    db._conn.close()

    reassess_database(path, apply=True)

    conn = sqlite3.connect(path)
    updated = json.loads(conn.execute(
        "SELECT result_json FROM files WHERE path='/music/stale-marker.mp3'"
    ).fetchone()[0])
    conn.close()
    assert updated["status"] == "inconclusive"
    assert "bulk_confirmation_eligible" not in updated
