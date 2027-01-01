import sqlite3
from pathlib import Path

from scripts import confirm_likely_transcodes as script


def _database(path: Path):
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE files(
            id INTEGER PRIMARY KEY, path TEXT UNIQUE, size INTEGER, mtime_ns INTEGER,
            status TEXT, analyzer_version TEXT, analyzer_revision INTEGER,
            codec TEXT, vbr INTEGER, compatibility_override INTEGER,
            result_json TEXT
        );
        CREATE TABLE reviews(
            path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
            accepted_at TEXT NOT NULL, decision TEXT NOT NULL
        );
        CREATE TABLE reanalysis_runs(id INTEGER PRIMARY KEY, state TEXT NOT NULL);
        CREATE TABLE reanalysis_items(
            run_id INTEGER NOT NULL, file_id INTEGER NOT NULL,
            processed INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    connection.executemany(
        "INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        [
            (1, "/music/clear.mp3", 100, 1, "likely_transcoded", "v-current", 15, "mp3", 0, 0, None),
            (2, "/music/uncertain.mp3", 100, 1, "inconclusive", "v-current", 15, "mp3", 0, 0, None),
            (3, "/music/old.mp3", 100, 1, "likely_transcoded", "v-old", 14, "mp3", 0, 0, None),
            (4, "/music/reviewed.mp3", 100, 1, "likely_transcoded", "v-current", 15, "mp3", 0, 0, None),
            (5, "/music/reanalysing.mp3", 100, 1, "likely_transcoded", "v-current", 15, "mp3", 0, 0, None),
            (6, "/music/vbr.mp3", 100, 1, "likely_transcoded", "v-current", 15, "mp3", 1, 0, None),
            (7, "/music/lossless.flac", 100, 1, "likely_transcoded", "v-current", 15, "flac", 0, 0, None),
            (8, "/music/override.mp3", 100, 1, "likely_transcoded", "v-current", 15, "mp3", 0, 1, None),
            (9, "/music/review-only.mp3", 100, 1, "likely_transcoded", "v-current", 15, "mp3", 0, 0, '{"bulk_confirmation_eligible": false}'),
        ],
    )
    connection.execute(
        "INSERT INTO reviews VALUES(?,?,?,?,?)",
        ("/music/reviewed.mp3", 100, 1, "2026-01-01T00:00:00Z", "not_a_transcode"),
    )
    connection.execute("INSERT INTO reanalysis_runs VALUES(1, 'running')")
    connection.execute("INSERT INTO reanalysis_items VALUES(1, 5, 0)")
    connection.commit()
    connection.close()


def test_dry_run_is_read_only_and_only_counts_current_unreviewed_likely(tmp_path, monkeypatch):
    db_path = tmp_path / "mp3check.db"
    _database(db_path)
    monkeypatch.setattr(script, "analyzer_version", lambda: "v-current")
    monkeypatch.setattr(script, "ANALYZER_REVISION", 15)

    report = script.migrate_database(db_path)

    assert report["mode"] == "dry-run"
    assert report["likely_transcodes_to_confirm"] == 1
    assert report["sample_paths"] == ["/music/clear.mp3"]
    assert report["inconclusive_results_changed"] == 0
    assert report["backup"] is None
    connection = sqlite3.connect(db_path)
    assert connection.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 1
    connection.close()


def test_bulk_confirmation_excludes_review_only_assessments(tmp_path, monkeypatch):
    db_path = tmp_path / "mp3check.db"
    _database(db_path)
    monkeypatch.setattr(script, "analyzer_version", lambda: "v-current")
    monkeypatch.setattr(script, "ANALYZER_REVISION", 15)

    report = script.migrate_database(db_path)

    assert report["likely_transcodes_to_confirm"] == 1
    assert "/music/review-only.mp3" not in report["sample_paths"]


def test_apply_confirms_only_current_likely_results_and_creates_backup(tmp_path, monkeypatch):
    db_path = tmp_path / "mp3check.db"
    _database(db_path)
    monkeypatch.setattr(script, "analyzer_version", lambda: "v-current")
    monkeypatch.setattr(script, "ANALYZER_REVISION", 15)

    report = script.migrate_database(db_path, apply=True)

    assert report["likely_transcodes_to_confirm"] == 1
    assert report["confirmed"] == 1
    assert Path(report["backup"]).is_file()
    connection = sqlite3.connect(db_path)
    reviews = dict(connection.execute("SELECT path, decision FROM reviews"))
    connection.close()
    assert reviews == {
        "/music/reviewed.mp3": "not_a_transcode",
        "/music/clear.mp3": "indeed_transcode",
    }
    # The apply path must enforce the same review-only exclusion as dry-run.
    assert "/music/review-only.mp3" not in reviews


def test_apply_is_idempotent(tmp_path, monkeypatch):
    db_path = tmp_path / "mp3check.db"
    _database(db_path)
    monkeypatch.setattr(script, "analyzer_version", lambda: "v-current")
    monkeypatch.setattr(script, "ANALYZER_REVISION", 15)

    first = script.migrate_database(db_path, apply=True)
    second = script.migrate_database(db_path, apply=True)

    assert first["confirmed"] == 1
    assert second["confirmed"] == 0
    assert second["backup"] is None


def test_apply_handles_malformed_result_json_consistently(tmp_path, monkeypatch):
    db_path = tmp_path / "mp3check.db"
    _database(db_path)
    connection = sqlite3.connect(db_path)
    connection.execute(
        "UPDATE files SET result_json=? WHERE path='/music/clear.mp3'",
        ("{malformed",),
    )
    connection.commit()
    connection.close()
    monkeypatch.setattr(script, "analyzer_version", lambda: "v-current")
    monkeypatch.setattr(script, "ANALYZER_REVISION", 15)

    report = script.migrate_database(db_path, apply=True)

    assert report["likely_transcodes_to_confirm"] == 1
    assert report["confirmed"] == 1
    connection = sqlite3.connect(db_path)
    decision = connection.execute(
        "SELECT decision FROM reviews WHERE path='/music/clear.mp3'"
    ).fetchone()[0]
    connection.close()
    assert decision == "indeed_transcode"
