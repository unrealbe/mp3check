import os
import json
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.library import build_library
from app.library.api import make_router, parse_eac_log
from app.library.database import Database
from app.library.scanner import iter_audio_files


def fake_result(path):
    n = os.path.basename(path)
    status = "inconclusive" if "uncertain" in n else ("likely_transcoded" if "fake" in n else "consistent")
    return {"status": status, "claimed_kbps": 320, "estimated_kbps": 128 if "fake" in n else 320,
            "cutoff_hz": 16700, "codec": "mp3", "vbr": False, "sample_rate": 44100, "duration": 30.0,
            "explanation": f"explained {n}", "findings": []}


def touch(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "music"
    touch(root / "A" / "real.mp3")
    touch(root / "A" / "fake.mp3")
    touch(root / "B" / "song.flac")
    calls = []

    def analyze(path):
        calls.append(path)
        return fake_result(path)

    lib = build_library(root, ":memory:", analyze, lambda p: b"\x89PNG-fake", version="v1")
    lib.calls = calls
    return lib


def scan(lib, sub=None):
    lib.manager.start(sub)
    lib.manager.join(10)
    return lib.manager.status()



def test_legacy_320_backfill_is_dry_run_then_marks_only_eligible_rows(tmp_path):
    from scripts.backfill_legacy_320 import migrate_database
    from app.library.scanner import ANALYZER_REVISION, analyzer_version

    current_version = analyzer_version()
    db_path = tmp_path / "mp3check.db"
    db = Database(db_path)
    eligible = {
        "codec": "mp3", "lossless": False, "vbr": False, "sample_rate": 44100,
        "claimed_kbps": 320, "cutoff_hz": 20_123, "cutoff_stable": True,
        "valid_segment_ratio": 1.0, "cutoff_spread_hz": 46,
        "valid_segment_count": 6, "total_segment_count": 6, "duration": 90.0,
        "findings": [], "explanation": "Old inconclusive result",
    }
    db.save_result("/music/legacy.mp3", 1000, 123, "old-version", {
        **eligible, "status": "inconclusive", "estimated_kbps": None,
    }, analyzer_revision=ANALYZER_REVISION - 1)
    db.save_result("/music/unstable.mp3", 1000, 123, "old-version", {
        **eligible, "cutoff_spread_hz": 101, "status": "inconclusive",
    }, analyzer_revision=ANALYZER_REVISION - 1)
    db.save_result("/music/current.mp3", 1000, 123, current_version, {
        **eligible, "status": "inconclusive",
    }, analyzer_revision=ANALYZER_REVISION)
    db.save_result("/music/vbr.mp3", 1000, 123, "old-version", {
        **eligible, "vbr": True, "status": "inconclusive",
    }, analyzer_revision=ANALYZER_REVISION - 1)
    incomplete = {key: value for key, value in eligible.items()
                  if key not in ("valid_segment_count", "total_segment_count")}
    db.save_result("/music/incomplete.mp3", 1000, 123, "old-version", {
        **incomplete, "status": "inconclusive",
    }, analyzer_revision=ANALYZER_REVISION - 1)
    long_without_distributed_samples = {**eligible, "duration": 600.0}
    db.save_result("/music/old-long.mp3", 1000, 123, "old-version", {
        **long_without_distributed_samples, "status": "inconclusive",
    }, analyzer_revision=ANALYZER_REVISION - 1)
    db.save_result("/music/too-few-valid.mp3", 1000, 123, "old-version", {
        **eligible, "valid_segment_count": 3, "valid_segment_ratio": 0.5,
        "status": "inconclusive",
    }, analyzer_revision=ANALYZER_REVISION - 1)
    db.save_result("/music/low-ratio.mp3", 1000, 123, "old-version", {
        **eligible, "valid_segment_ratio": 0.899, "status": "inconclusive",
    }, analyzer_revision=ANALYZER_REVISION - 1)
    db.save_result("/music/mismatched-ratio.mp3", 1000, 123, "old-version", {
        **eligible, "valid_segment_ratio": 0.95, "status": "inconclusive",
    }, analyzer_revision=ANALYZER_REVISION - 1)
    db.accept_file(db.get(1)["id"], "not_a_transcode")
    db._conn.close()

    dry = migrate_database(db_path, apply=False)
    assert dry["profile_compatible_not_verified"] == 0  # manual decision is protected
    assert dry["backup"] is None

    db = Database(db_path)
    db._run("DELETE FROM reviews WHERE path='/music/legacy.mp3'")
    db._conn.close()
    dry = migrate_database(db_path, apply=False)
    assert dry["profile_compatible_not_verified"] == 1
    assert dry["backup"] is None

    applied = migrate_database(db_path, apply=True)
    assert applied["marked_profile_compatible_not_verified"] == 1
    assert Path(applied["backup"]).is_file()
    backup = sqlite3.connect(applied["backup"])
    backup.row_factory = sqlite3.Row
    backup_row = backup.execute(
        "SELECT status, compatibility_override FROM files WHERE path='/music/legacy.mp3'"
    ).fetchone()
    backup.close()
    assert (backup_row["status"], backup_row["compatibility_override"]) == ("inconclusive", 0)

    db = Database(db_path)
    row = db._all("SELECT * FROM files WHERE path='/music/legacy.mp3'")[0]
    assert row["status"] == "inconclusive"
    assert row["estimated_kbps"] is None
    assert row["compatibility_override"] == 1
    stored_after = json.loads(row["result_json"])
    assert stored_after["cutoff_hz"] == 20_123
    assert stored_after["status"] == "inconclusive"
    assert "256 kbps source" in applied["interpretation"]
    assert row["analyzer_revision"] == ANALYZER_REVISION - 1
    assert row["analyzer_version"] == "old-version"
    for untouched_path in ("/music/unstable.mp3", "/music/vbr.mp3",
                           "/music/current.mp3", "/music/incomplete.mp3",
                           "/music/old-long.mp3", "/music/too-few-valid.mp3",
                           "/music/low-ratio.mp3", "/music/mismatched-ratio.mp3"):
        untouched = db._all("SELECT status, compatibility_override FROM files WHERE path=?",
                            (untouched_path,))[0]
        assert untouched["status"] == "inconclusive"
        assert untouched["compatibility_override"] == 0
    assert db.outdated_count(current_version, revision=ANALYZER_REVISION) == 8
    empty_apply = migrate_database(db_path, apply=True)
    assert empty_apply["profile_compatible_not_verified"] == 0
    assert empty_apply["backup"] is None


def test_compatibility_marker_leaves_row_outdated_and_allows_individual_reanalysis(client, library):
    from app.library.scanner import ANALYZER_REVISION
    path = str(library.root / "A" / "real.mp3")
    result = {
        **fake_result(path), "status": "inconclusive", "estimated_kbps": None,
        "codec": "mp3", "vbr": False, "sample_rate": 44100,
    }
    stat = Path(path).stat()
    library.db.save_result(path, stat.st_size, stat.st_mtime_ns, "old", result,
                           analyzer_revision=ANALYZER_REVISION - 1)
    library.db._run("UPDATE files SET compatibility_override=1 WHERE path=?", (path,))

    assert library.db.outdated_count("v1", revision=ANALYZER_REVISION) == 1
    outdated = library.db.outdated_files("v1", revision=ANALYZER_REVISION)
    assert any(row["path"] == path for row in outdated)
    file_id = library.db._all("SELECT id FROM files WHERE path=?", (path,))[0]["id"]
    assert library.db.accept_file(file_id, "not_a_transcode") is False

    folders = library.db.folder_children(str(library.root) + "/", "v1", ANALYZER_REVISION)
    folder_a = next(item for item in folders if item["name"] == "A")
    assert folder_a["suspect"] == 0
    assert folder_a["outdated_suspect"] == 1
    assert library.db.albums_needing_review(str(library.root)) == []

    file_id = library.db._all("SELECT id FROM files WHERE path=?", (path,))[0]["id"]
    items = client.get("/api/library/files").json()["items"]
    item = next(x for x in items if x["id"] == file_id)
    assert item["compatibility_override"] is True
    assert item["outdated"] is True

    queued = client.post(f"/api/library/reanalysis/files/{file_id}")
    assert queued.status_code == 202, queued.text
    library.reanalysis._thread.join(10)
    refreshed = library.db.get(file_id)
    assert refreshed["compatibility_override"] == 0
    assert refreshed["analyzer_revision"] == ANALYZER_REVISION
    detail = client.get(f"/api/library/files/{file_id}").json()
    assert detail["outdated"] is False


def test_legacy_backfill_requires_distributed_sampling_for_long_tracks():
    from scripts.backfill_legacy_320 import _has_current_sampling_coverage

    assert not _has_current_sampling_coverage({"duration": 600.0})
    windows = [
        {"start_seconds": start, "end_seconds": min(600.0, start + 20.0)}
        for start in (0.0, 116.0, 232.0, 348.0, 464.0, 580.0)
    ]
    assert _has_current_sampling_coverage({"duration": 600.0, "sampled_windows": windows})
    assert not _has_current_sampling_coverage({
        "duration": 600.0,
        "sampled_windows": [dict(windows[0]), *windows[1:-1],
                            {"start_seconds": 500.0, "end_seconds": 520.0}],
    })


def test_backfill_script_supports_direct_docker_invocation():
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / "scripts" / "backfill_legacy_320.py"), "--help"],
        check=False, capture_output=True, text=True,
    )
    assert result.returncode == 0
    assert "--apply" in result.stdout


def test_iter_audio_files_skips_synology_hidden_and_non_audio(tmp_path):
    for rel in ["#tag.mp3", "@live.mp3", "a.mp3", "sub/b.FLAC", "@eaDir/thumb.mp3", "#recycle/old.mp3", ".hidden/c.mp3",
                "sub/.d.mp3", "cover.jpg", "notes.txt"]:
        touch(tmp_path / rel)
    found = sorted(str(p.relative_to(tmp_path)) for p in iter_audio_files(tmp_path))
    assert found == ["#tag.mp3", "@live.mp3", "a.mp3", "sub/b.FLAC"]


def test_iter_audio_files_skips_file_symlinks_outside_root(tmp_path):
    root = tmp_path / "music"
    outside = touch(tmp_path / "outside.mp3")
    root.mkdir()
    (root / "linked.mp3").symlink_to(outside)
    assert list(iter_audio_files(root)) == []


def test_second_scan_skips_unchanged_files_and_reanalyzes_changed_ones(library):
    first = scan(library)
    assert (first["state"], first["total"], first["analyzed"], first["skipped"]) == ("done", 3, 2, 1)
    second = scan(library)
    assert (second["analyzed"], second["skipped"]) == (0, 3)
    changed = library.root / "A" / "real.mp3"
    changed.write_bytes(b"xx-changed")
    third = scan(library)
    assert (third["analyzed"], third["skipped"]) == (1, 2)


def test_new_analyzer_version_triggers_full_rescan(library):
    scan(library)
    library.manager.version = "v2"
    assert scan(library)["analyzed"] == 2


def test_deleted_files_are_removed_but_subfolder_scan_leaves_others_alone(library):
    scan(library)
    (library.root / "B" / "song.flac").unlink()
    (library.root / "A" / "real.mp3").unlink()
    sub = scan(library, "B")
    assert sub["removed"] == 1
    assert library.db.list_files()[1] == 2
    full = scan(library)
    assert full["removed"] == 1
    assert library.db.list_files()[1] == 1


def test_analysis_errors_are_stored_and_retried_without_stopping_the_scan(tmp_path):
    root = tmp_path / "m"
    touch(root / "bad.mp3")
    touch(root / "good.mp3")
    broken = {"on": True}

    def analyze(path):
        if broken["on"] and "bad" in path:
            raise RuntimeError("ffprobe failed")
        return fake_result(path)

    lib = build_library(root, ":memory:", analyze, lambda p: b"", version="v1")
    first = scan(lib)
    assert (first["analyzed"], first["errors"]) == (1, 1)
    assert lib.db.counts() == {"consistent": 1, "error": 1}
    broken["on"] = False
    second = scan(lib)
    assert (second["analyzed"], second["skipped"], second["errors"]) == (1, 1, 0)


def test_scan_request_outside_library_or_missing_root_is_rejected(library, tmp_path):
    from app.library.scanner import ScanError
    with pytest.raises(ScanError):
        library.manager.start("../..")
    with pytest.raises(ScanError):
        library.manager.start("does-not-exist")
    missing = build_library(tmp_path / "nope", ":memory:", fake_result, lambda p: b"")
    with pytest.raises(ScanError):
        missing.manager.start()


def test_database_search_escapes_like_wildcards():
    db = Database(":memory:")
    for name in ["100%_real.mp3", "1000x.mp3"]:
        db.save_result(f"/m/{name}", 1, 1, "v", fake_result(name))
    rows, total = db.list_files(q="100%_")
    assert total == 1 and rows[0]["path"].endswith("100%_real.mp3")


@pytest.fixture
def client(library):
    app = FastAPI()
    app.include_router(make_router(lambda: library))
    return TestClient(app)


def test_api_scan_list_filter_sort_detail_and_exports(client, library):
    touch(library.root / "A" / "uncertain.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    overview = client.get("/api/library").json()
    assert overview["counts"] == {"consistent": 1, "inconclusive": 1, "likely_transcoded": 1, "not_analyzed": 1}
    assert overview["last_scan"]["state"] == "done"
    items = client.get("/api/library/files", params={"sort": "suspicion"}).json()
    assert items["total"] == 4 and items["items"][0]["path"] == "A/fake.mp3"
    # The root folder is represented by an omitted or empty path query parameter.
    assert client.get("/api/library/files", params={"path": "", "limit": 50}).json()["total"] == 4
    assert client.get("/api/library/files", params={"path": "   ", "limit": 50}).json()["total"] == 4
    # Dot resolves to the same library root and must not apply a child prefix.
    assert client.get("/api/library/files", params={"path": ".", "limit": 50}).json()["total"] == 4
    # Main results omit files awaiting manual review; the review queue owns those.
    hidden = client.get("/api/library/files", params={"exclude_review_queue": "true"}).json()
    assert hidden["total"] == 2
    assert all(item["status"] not in ("likely_transcoded", "inconclusive") for item in hidden["items"])
    suspect = next(item for item in items["items"] if item["status"] == "likely_transcoded")
    assert client.post(f"/api/library/files/{suspect['id']}/accept", json={"decision": "indeed_transcode"}).status_code == 200
    visible_after_review = client.get("/api/library/files", params={"exclude_review_queue": "true"}).json()
    assert visible_after_review["total"] == 3
    assert any(item["path"] == "A/fake.mp3" for item in visible_after_review["items"])
    assert items["items"][0]["reported_bitrate_kbps"] == 320
    assert items["items"][0]["estimated_source_bitrate_kbps"] == 128
    only = client.get("/api/library/files", params={"status": "not_analyzed", "q": "song"}).json()
    assert [i["path"] for i in only["items"]] == ["B/song.flac"]
    detail = client.get(f"/api/library/files/{items['items'][0]['id']}").json()
    assert detail["result"]["explanation"] == "explained fake.mp3"
    assert client.get("/api/library/files/9999").status_code == 404
    png = client.get(f"/api/library/files/{items['items'][0]['id']}/spectrogram.png")
    assert png.status_code == 200 and png.headers["content-type"] == "image/png"
    csv_text = client.get("/api/library/export.csv", params={"status": "likely_transcoded"}).text
    lines = csv_text.strip().splitlines()
    assert lines[0].startswith("path,status,reported_bitrate_kbps,estimated_source_bitrate_kbps")
    assert len(lines) == 2 and "A/fake.mp3" in lines[1]
    assert len(client.get("/api/library/export.json").json()) == 4



def test_transcodes_only_filter_respects_current_reviews_and_compatibility(library, client):
    for name in (
        "confirmed_fake.mp3",
        "false_fake.mp3",
        "uncertain.mp3",
        "stale_confirmed_fake.mp3",
        "stale_false_positive_fake.mp3",
        "compatibility_fake.mp3",
        "legacy_reviewed_fake.mp3",
    ):
        touch(library.root / "A" / name)
    assert scan(library)["state"] == "done"

    items = client.get("/api/library/files").json()["items"]
    by_name = {Path(item["path"]).name: item for item in items}
    assert by_name["fake.mp3"]["status"] == "likely_transcoded"
    for name in (
        "confirmed_fake.mp3",
        "false_fake.mp3",
        "stale_confirmed_fake.mp3",
        "stale_false_positive_fake.mp3",
        "compatibility_fake.mp3",
        "legacy_reviewed_fake.mp3",
    ):
        assert by_name[name]["status"] == "likely_transcoded"
    assert by_name["uncertain.mp3"]["status"] == "inconclusive"

    def accept(name, decision):
        response = client.post(
            f"/api/library/files/{by_name[name]['id']}/accept",
            json={"decision": decision},
        )
        assert response.status_code == 200

    def db_path(name):
        return library.db.get(by_name[name]["id"])["path"]

    # An explicit confirmation must remain visible even if its assessment
    # status is no longer likely_transcoded.
    accept("confirmed_fake.mp3", "indeed_transcode")
    library.db._run(
        "UPDATE files SET status='consistent' WHERE path=?",
        (db_path("confirmed_fake.mp3"),),
    )

    # A current false-positive decision suppresses an automatic suspicion.
    accept("false_fake.mp3", "not_a_transcode")

    # Changed file metadata invalidates old decisions: a stale confirmation
    # cannot qualify on its own, while a stale false-positive cannot suppress
    # a still-likely row.
    accept("stale_confirmed_fake.mp3", "indeed_transcode")
    library.db._run(
        "UPDATE files SET size=size+1, status='consistent' WHERE path=?",
        (db_path("stale_confirmed_fake.mp3"),),
    )
    accept("stale_false_positive_fake.mp3", "not_a_transcode")
    library.db._run(
        "UPDATE files SET size=size+1 WHERE path=?",
        (db_path("stale_false_positive_fake.mp3"),),
    )

    # Compatibility overrides and legacy generic review decisions are not
    # unresolved automatic suspects.
    library.db._run(
        "UPDATE files SET compatibility_override=1 WHERE path=?",
        (db_path("compatibility_fake.mp3"),),
    )
    library.db._run(
        "INSERT INTO reviews(path,size,mtime_ns,accepted_at) "
        "SELECT path,size,mtime_ns,'2026-12-23T00:00:00Z' FROM files WHERE path=?",
        (db_path("legacy_reviewed_fake.mp3"),),
    )

    response = client.get(
        "/api/library/files",
        params={
            "transcodes_only": "true",
            "exclude_review_queue": "true",
            "sort": "suspicion",
        },
    )
    assert response.status_code == 200
    assert response.json()["total"] == 3
    assert {Path(item["path"]).name for item in response.json()["items"]} == {
        "fake.mp3",
        "confirmed_fake.mp3",
        "stale_false_positive_fake.mp3",
    }


def test_unsupported_vbr_is_not_sent_to_manual_review_queue(tmp_path):
    root = tmp_path / "music"
    touch(root / "Album" / "vbr.mp3")
    touch(root / "Album" / "cbr.mp3")

    def analyze(path):
        is_vbr = Path(path).name == "vbr.mp3"
        return {
            "status": "inconclusive",
            "claimed_kbps": 220,
            "estimated_kbps": None,
            "cutoff_hz": 18_700,
            "codec": "mp3",
            "vbr": is_vbr,
            "sample_rate": 44_100,
            "duration": 30.0,
            "explanation": "No calibrated VBR profile.",
            "findings": [],
        }

    lib = build_library(root, ":memory:", analyze, lambda p: b"", version="v1")
    app = FastAPI()
    app.include_router(make_router(lambda: lib))
    client = TestClient(app)
    assert scan(lib)["state"] == "done"

    albums = client.get("/api/library/albums").json()
    assert albums["total"] == 1
    assert albums["items"][0]["tracks"] == 1
    assert albums["items"][0]["inconclusive"] == 1

    # Unsupported VBR is visible in the ordinary results, not the review queue.
    ordinary = client.get("/api/library/files", params={"exclude_review_queue": "true"}).json()
    assert [(item["path"], item["reported_bitrate_kbps"], item["vbr"]) for item in ordinary["items"]] == [
        ("Album/vbr.mp3", 220, True)
    ]

    vbr = next(item for item in client.get("/api/library/files").json()["items"] if item["path"] == "Album/vbr.mp3")
    # Simulate a legacy/manual decision created before this VBR exclusion existed.
    current = lib.db.get(vbr["id"])
    lib.db._run(
        "INSERT INTO reviews(path,size,mtime_ns,accepted_at,decision) VALUES(?,?,?,?,?)",
        (current["path"], current["size"], current["mtime_ns"], "2026-12-18T00:00:00+00:00", "indeed_transcode"),
    )
    assert client.post(
        f"/api/library/files/{vbr['id']}/accept",
        json={"decision": "not_a_transcode"},
    ).status_code == 409

    # Bulk review must also leave the unsupported VBR file untouched.
    reviewed = client.post(
        "/api/library/folders/review",
        json={"path": "Album", "decision": "not_a_transcode", "direct_only": True},
    )
    assert reviewed.status_code == 200
    assert reviewed.json()["accepted"] == 1
    detail = client.get(f"/api/library/files/{vbr['id']}").json()
    assert detail["review_accepted"] is True
    assert detail["review_decision"] == "indeed_transcode"
    assert client.get("/api/library/albums").json()["total"] == 0


def test_files_path_preserves_leading_and_trailing_folder_whitespace(client, library, monkeypatch):
    folder = library.root / "Artist "
    folder.mkdir()
    original_resolve = library.manager._resolve
    resolved_paths = []

    def recording_resolve(path):
        resolved_paths.append(path)
        return original_resolve(path)

    monkeypatch.setattr(library.manager, "_resolve", recording_resolve)
    response = client.get("/api/library/files", params={"path": "Artist "})

    assert response.status_code == 200
    assert resolved_paths == ["Artist "]


def test_api_rejects_bad_paths_and_concurrent_scans(tmp_path):
    root = tmp_path / "m"
    touch(root / "a.mp3")
    release = threading.Event()

    def slow(path):
        release.wait(5)
        return fake_result(path)

    lib = build_library(root, ":memory:", slow, lambda p: b"", version="v")
    app = FastAPI()
    app.include_router(make_router(lambda: lib))
    client = TestClient(app)
    assert client.post("/api/library/scan", json={"path": "../.."}).status_code == 400
    assert client.post("/api/library/scan").status_code == 202
    assert client.post("/api/library/scan").status_code == 409
    client.post("/api/library/scan/cancel")
    release.set()
    lib.manager.join(10)
    assert lib.manager.status()["state"] == "cancelled"


def test_cancel_stops_between_files_without_pruning_unseen_rows(tmp_path):
    root = tmp_path / "m"
    for i in range(5):
        touch(root / f"{i}.mp3")
    cancel = {"enabled": False}

    def analyze(path):
        if cancel["enabled"]:
            lib.manager.cancel()
        return fake_result(path)

    lib = build_library(root, ":memory:", analyze, lambda p: b"", version="v")
    assert scan(lib)["state"] == "done"
    missing = root / "4.mp3"
    missing.unlink()
    touch(root / "0.mp3", b"changed")  # Force an analysis while cancellation is enabled.
    cancel["enabled"] = True
    state = scan(lib)
    assert state["state"] == "cancelled"
    assert state["removed"] == 0
    assert lib.db.list_files()[1] == 5


def test_paused_scan_resumes_after_database_restart_without_reanalysing_checkpointed_files(tmp_path):
    root = tmp_path / "music"
    touch(root / "a.mp3")
    touch(root / "b.mp3")
    db_path = tmp_path / "state" / "library.db"
    calls = []
    manager_box = {}
    def analyze(path):
        calls.append(Path(path).name)
        if Path(path).name == "a.mp3" and len(calls) == 1:
            manager_box["manager"].pause()
        return fake_result(path)

    first = build_library(root, db_path, analyze, lambda p: b"", version="v1")
    manager_box["manager"] = first.manager
    first.manager.start()
    first.manager.join(10)
    assert first.manager.status()["state"] == "paused"
    assert first.manager.status()["done"] == 1
    assert first.db.progress_count(first.manager._scan_id) == 1

    # A deliberate user pause must never be auto-resumed at startup.
    assert first.manager.auto_resume_interrupted() is False
    assert first.manager.status()["state"] == "paused"

    # Simulate a process dying after its last durable checkpoint.
    first.db._run("UPDATE scans SET state='running' WHERE id=?", (first.manager._scan_id,))
    restarted = build_library(root, db_path, analyze, lambda p: b"", version="v1")
    assert restarted.manager.status()["state"] == "interrupted"
    assert restarted.manager.auto_resume_interrupted() is True
    restarted.manager.join(10)

    assert restarted.manager.status()["state"] == "done"
    assert restarted.manager.status()["done"] == 2
    assert restarted.manager.status()["analyzed"] == 2
    assert calls == ["a.mp3", "b.mp3"]
    assert restarted.db.progress_count(restarted.manager._scan_id) == 0


def test_api_exposes_pause_and_resume_endpoints(tmp_path):
    root = tmp_path / "music"
    touch(root / "a.mp3")
    release = threading.Event()

    def slow(path):
        release.wait(5)
        return fake_result(path)

    lib = build_library(root, ":memory:", slow, lambda p: b"", version="v1")
    app = FastAPI()
    app.include_router(make_router(lambda: lib))
    client = TestClient(app)
    assert client.post("/api/library/scan").status_code == 202
    assert client.post("/api/library/scan/pause").status_code == 200
    release.set()
    lib.manager.join(10)
    assert lib.manager.status()["state"] == "paused"
    assert client.post("/api/library/scan/resume").status_code == 202
    lib.manager.join(10)
    assert lib.manager.status()["state"] == "done"


def test_auto_resume_waits_for_nonempty_library_root(tmp_path):
    root = tmp_path / "music"
    root.mkdir()
    db_path = tmp_path / "state" / "library.db"

    first = build_library(root, db_path, fake_result, lambda p: b"", version="v1")
    scan_id = first.db.start_scan(str(root), 1, "standard")
    first.db._run("UPDATE scans SET state='interrupted' WHERE id=?", (scan_id,))

    restarted = build_library(root, db_path, fake_result, lambda p: b"", version="v1")
    assert restarted.manager.status()["state"] == "interrupted"
    assert restarted.manager.auto_resume_interrupted() is False
    assert restarted.manager.status()["state"] == "interrupted"
    assert restarted.db.resumable_scan()["state"] == "interrupted"


def test_empty_root_does_not_prune_existing_library_records(library):
    assert scan(library)["state"] == "done"
    for path in library.root.rglob("*"):
        if path.is_file():
            path.unlink()
    state = scan(library)
    assert state["state"] == "done"
    assert state["removed"] == 0
    assert library.db.list_files()[1] == 3


def test_audio_walk_errors_abort_scan_instead_of_pruning(tmp_path, monkeypatch):
    root = tmp_path / "music"
    touch(root / "existing.mp3")
    lib = build_library(root, ":memory:", fake_result, lambda p: b"", version="v1")
    assert scan(lib)["state"] == "done"

    def broken_walk(*args, **kwargs):
        error = PermissionError("permission denied")
        kwargs["onerror"](error)
        return iter(())

    monkeypatch.setattr("app.library.scanner.os.walk", broken_walk)
    state = scan(lib)
    assert state["state"] == "error"
    assert lib.db.list_files()[1] == 1



def test_folder_browser_aggregates_status_and_lists_direct_files(client, library):
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)

    folders = client.get("/api/library/folders").json()["items"]
    by_name = {item["name"]: item for item in folders}
    assert by_name["A"]["total"] == 2
    assert by_name["A"]["likely_transcoded"] == 1
    assert by_name["A"]["assessment"] == "red"
    assert by_name["A"]["outdated_suspect"] == 0
    assert by_name["B"]["total"] == 1
    assert by_name["B"]["unknown"] == 1
    assert by_name["B"]["assessment"] == "orange"

    nested = client.get("/api/library/folders", params={"path": "A"}).json()
    assert nested["items"] == []
    files = client.get("/api/library/files", params={"path": "A"}).json()
    assert files["total"] == 2
    assert {item["path"] for item in files["items"]} == {"A/fake.mp3", "A/real.mp3"}
    assert client.get("/api/library/folders", params={"path": "../.."}).status_code == 400
    assert client.get("/api/library/files", params={"path": "../.."}).status_code == 400


def test_folder_rollup_separates_automatic_statuses_from_review_buckets(library, client):
    rows = [
        ("compat-likely.mp3", "likely_transcoded", 1),
        ("compat-inconclusive.mp3", "inconclusive", 1),
        ("legacy-reviewed.mp3", "likely_transcoded", 0),
    ]
    for name, status, compatibility_override in rows:
        path = str(library.root / "A" / name)
        library.db._upsert(
            path, 100, 1, "v1", status=status, codec="mp3",
            compatibility_override=compatibility_override,
        )
    legacy_path = str(library.root / "A" / "legacy-reviewed.mp3")
    library.db._run(
        "INSERT INTO reviews(path,size,mtime_ns,accepted_at,decision) VALUES(?,?,?,?,?)",
        (legacy_path, 100, 1, "2026-12-22T00:00:00Z", "reviewed"),
    )

    folder = next(
        item for item in client.get("/api/library/folders").json()["items"]
        if item["name"] == "A"
    )
    assert folder["automatic_likely_transcoded"] == 2
    assert folder["likely_transcoded"] == 0
    assert folder["automatic_inconclusive"] == 1
    assert folder["inconclusive"] == 0
    assert folder["reviewed_other"] == 1


def test_folder_assessment_never_marks_partial_scan_green(library):
    # Existing rows from a previous complete scan remain amber while a new scan is active.
    assert scan(library)["state"] == "done"
    library.manager._set(state="running")
    app = FastAPI()
    app.include_router(make_router(lambda: library))
    response = TestClient(app).get("/api/library/folders").json()
    assert all(item["assessment"] in ("red", "orange") for item in response["items"])



def test_partial_subfolder_scan_does_not_make_other_folders_green(client, library):
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    assert client.post("/api/library/scan", json={"path": "A"}).status_code == 202
    library.manager.join(10)

    folders = client.get("/api/library/folders").json()["items"]
    by_name = {item["name"]: item for item in folders}
    assert by_name["A"]["assessment"] == "red"
    # B was not covered by the latest scan, so old consistent results cannot make it green.
    assert by_name["B"]["assessment"] == "orange"


def test_audio_walk_ignores_disappeared_folders_but_not_permission_errors(tmp_path, monkeypatch):
    import shutil
    from app.library.scanner import _raise_walk_error

    root = tmp_path / "music"
    touch(root / "A" / "old.mp3")
    touch(root / "B" / "keep.mp3")
    lib = build_library(root, ":memory:", fake_result, lambda p: b"", version="v1")
    assert scan(lib)["state"] == "done"

    # Simulate os.walk reporting that A vanished between enumeration passes.
    original_walk = os.walk
    calls = {"count": 0}

    def racing_walk(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            kwargs["onerror"](FileNotFoundError(2, "No such file or directory", str(root / "A")))
            shutil.rmtree(root / "A")
        return original_walk(*args, **kwargs)

    monkeypatch.setattr("app.library.scanner.os.walk", racing_walk)
    state = scan(lib)
    assert state["state"] == "done"
    assert state["errors"] == 0
    assert lib.db.list_files()[1] == 1

    with pytest.raises(PermissionError):
        _raise_walk_error(PermissionError("permission denied"))


def test_manual_review_is_separate_and_invalidates_when_file_changes(library, client):
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    rows = client.get("/api/library/files").json()["items"]
    suspect = next(row for row in rows if row["status"] == "likely_transcoded")
    consistent = next(row for row in rows if row["status"] == "consistent")
    assert client.post(f"/api/library/files/{consistent['id']}/accept", json={"decision":"indeed_transcode"}).status_code == 409
    assert client.post(f"/api/library/files/{suspect['id']}/accept", json={"decision":"indeed_transcode"}).json() == {"accepted": True, "decision":"indeed_transcode"}
    accepted = client.get(f"/api/library/files/{suspect['id']}").json()
    assert accepted["status"] == "likely_transcoded" and accepted["review_accepted"] is True
    assert accepted["review_decision"] == "indeed_transcode"
    assert scan(library)["state"] == "done"
    unchanged = client.get(f"/api/library/files/{suspect['id']}").json()
    assert unchanged["review_accepted"] is True
    assert unchanged["review_decision"] == "indeed_transcode"
    assert client.delete(f"/api/library/files/{suspect['id']}/review").json() == {"accepted": False}
    assert client.get(f"/api/library/files/{suspect['id']}").json()["review_accepted"] is False
    assert client.post(f"/api/library/files/{suspect['id']}/accept", json={"decision":"indeed_transcode"}).status_code == 200
    (library.root / "A" / "fake.mp3").write_bytes(b"changed content")
    assert scan(library)["state"] == "done"
    changed = next(row for row in client.get("/api/library/files").json()["items"] if row["path"] == "A/fake.mp3")
    assert changed["review_accepted"] is False
    assert changed["review_decision"] is None


def test_album_review_groups_problem_tracks_and_accepts_folder(library, client):
    touch(library.root / "A" / "uncertain.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    albums = client.get("/api/library/albums").json()
    assert albums["total"] == 1
    album = albums["items"][0]
    assert album["path"] == "A"
    assert album["tracks"] == 2
    assert album["likely_transcoded"] == 1
    assert [track["path"] for track in album["replacement_tracks"]] == ["A/fake.mp3"]
    assert {track["path"] for track in album["suspicious_tracks"]} == {"A/fake.mp3", "A/uncertain.mp3"}
    uncertain = next(row for row in client.get("/api/library/files", params={"path": "A"}).json()["items"]
                     if row["path"] == "A/uncertain.mp3")
    assert client.post(
        f"/api/library/files/{uncertain['id']}/accept",
        json={"decision": "not_a_transcode"},
    ).status_code == 200
    album = client.get("/api/library/albums").json()["items"][0]
    assert album["validated_not_transcode"] == 1
    assert [track["path"] for track in album["validated_tracks"]] == ["A/uncertain.mp3"]
    assert [track["path"] for track in album["suspicious_tracks"]] == ["A/fake.mp3"]
    album_preview = client.get(
        "/api/library/folders/review-preview",
        params={"path": "A", "direct_only": "true"},
    )
    assert album_preview.json()["count"] == 1
    stale_album = client.post(
        "/api/library/folders/review",
        json={"path": "A", "decision": "indeed_transcode",
              "direct_only": True, "expected_count": 2},
    )
    assert stale_album.status_code == 409
    accepted = client.post(
        "/api/library/folders/review",
        json={"path": "A", "decision": "indeed_transcode",
              "direct_only": True, "expected_count": album_preview.json()["count"]},
    )
    assert accepted.json()["accepted"] == 1
    assert client.get("/api/library/albums").json()["total"] == 0
    rows = client.get("/api/library/files", params={"path": "A"}).json()["items"]
    assert next(row for row in rows if row["path"] == "A/fake.mp3")["review_accepted"] is True
    assert next(row for row in rows if row["path"] == "A/fake.mp3")["review_decision"] == "indeed_transcode"
    assert client.post("/api/library/albums/accept", json={"path": "../..", "decision":"indeed_transcode"}).status_code == 400

def test_folder_review_preview_counts_only_current_unreviewed_candidates(library, client):
    touch(library.root / "A" / "Nested" / "nested_fake.mp3")
    touch(library.root / "A" / "uncertain.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    recursive = client.get(
        "/api/library/folders/review-preview", params={"path": "A"}
    )
    direct = client.get(
        "/api/library/folders/review-preview",
        params={"path": "A", "direct_only": "true"},
    )
    assert recursive.status_code == 200
    assert recursive.json()["count"] == 3
    assert direct.status_code == 200
    assert direct.json()["count"] == 2

    files = client.get("/api/library/files", params={"path": "A"}).json()["items"]
    reviewed = next(row for row in files if row["path"] == "A/uncertain.mp3")
    assert client.post(
        f"/api/library/files/{reviewed['id']}/accept",
        json={"decision": "not_a_transcode"},
    ).status_code == 200
    recursive = client.get(
        "/api/library/folders/review-preview", params={"path": "A"}
    )
    direct = client.get(
        "/api/library/folders/review-preview",
        params={"path": "A", "direct_only": "true"},
    )
    assert recursive.json()["count"] == 2
    assert direct.json()["count"] == 1

    stale = client.post(
        "/api/library/folders/review",
        json={"path": "A", "decision": "indeed_transcode", "expected_count": 3},
    )
    assert stale.status_code == 409
    assert client.post(
        "/api/library/folders/review",
        json={"path": "A", "decision": "indeed_transcode", "expected_count": 2},
    ).json()["accepted"] == 2
    assert client.get(
        "/api/library/folders/review-preview", params={"path": "A"}
    ).json()["count"] == 0
    assert client.get(
        "/api/library/folders/review-preview", params={"path": "."}
    ).status_code == 400


def test_bulk_folder_transcode_review_accepts_unreviewed_possible_transcodes(library, client):
    touch(library.root / "A" / "Nested" / "nested_fake.mp3")
    touch(library.root / "A" / "🎵" / "emoji_fake.mp3")
    touch(library.root / "A" / "uncertain.mp3")
    touch(library.root / "Outside" / "outside_fake.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    suspect = next(row for row in client.get("/api/library/files", params={"path":"A"}).json()["items"] if row["status"] == "likely_transcoded")
    url = f"/api/library/files/{suspect['id']}/accept"
    assert client.post(url, json={"decision":"not_a_transcode"}).status_code == 200
    # Bulk action must not overwrite an existing manual false-positive decision.
    result = client.post("/api/library/folders/accept-transcodes", json={"path":"A"})
    assert result.json() == {"accepted": 3}
    assert client.get(f"/api/library/files/{suspect['id']}").json()["review_decision"] == "not_a_transcode"

    assert client.delete(f"/api/library/files/{suspect['id']}/review").status_code == 200
    result = client.post("/api/library/folders/accept-transcodes", json={"path":"A"})
    assert result.json() == {"accepted": 1}
    assert client.post("/api/library/folders/accept-transcodes", json={"path":"A"}).json() == {"accepted": 0}
    rows = {row["path"]: row for row in client.get("/api/library/files").json()["items"]}
    assert rows["A/Nested/nested_fake.mp3"]["review_decision"] == "indeed_transcode"
    assert rows["A/🎵/emoji_fake.mp3"]["review_decision"] == "indeed_transcode"
    assert rows["A/uncertain.mp3"]["review_accepted"] is True
    assert rows["A/uncertain.mp3"]["review_decision"] == "indeed_transcode"
    outside = next(row for row in client.get("/api/library/files", params={"path":"Outside"}).json()["items"] if row["path"] == "Outside/outside_fake.mp3")
    assert outside["review_accepted"] is False
    reviewed = client.get(f"/api/library/files/{suspect['id']}").json()
    assert reviewed["review_accepted"] is True
    assert reviewed["review_decision"] == "indeed_transcode"

    assert client.post("/api/library/folders/accept-transcodes", json={"path":"../.."}).status_code == 400


def test_folder_bulk_review_path_range_excludes_sibling_prefix_folders(library, client):
    # Both files must be classified as review candidates for the bulk action
    # to exercise the path-range selection rather than fixture filtering.
    touch(library.root / "Album" / "track_fake.mp3")
    touch(library.root / "Album Deluxe" / "bonus_fake.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)

    result = client.post(
        "/api/library/folders/review",
        json={"path": "Album", "decision": "indeed_transcode"},
    )
    assert result.status_code == 200
    assert result.json()["accepted"] == 1

    rows = {row["path"]: row for row in client.get("/api/library/files").json()["items"]}
    assert rows["Album/track_fake.mp3"]["review_decision"] == "indeed_transcode"
    assert rows["Album Deluxe/bonus_fake.mp3"]["review_decision"] is None


def test_album_bulk_review_only_affects_direct_child_tracks(library, client):
    touch(library.root / "A" / "Nested" / "nested_fake.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    result = client.post(
        "/api/library/folders/review",
        json={"path": "A", "decision": "indeed_transcode", "direct_only": True},
    )
    assert result.status_code == 200
    assert result.json()["accepted"] == 1
    rows = {row["path"]: row for row in client.get("/api/library/files").json()["items"]}
    assert rows["A/fake.mp3"]["review_decision"] == "indeed_transcode"
    assert rows["A/Nested/nested_fake.mp3"]["review_accepted"] is False
    assert rows["A/Nested/nested_fake.mp3"]["review_decision"] is None


def test_overview_separates_suspected_confirmed_and_false_positive_reviews(library, client):
    touch(library.root / "A" / "uncertain.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    rows = client.get("/api/library/files", params={"path":"A"}).json()["items"]
    suspect = next(row for row in rows if row["status"] == "likely_transcoded")
    inconclusive = next(row for row in rows if row["status"] == "inconclusive")
    assert client.post(f"/api/library/files/{suspect['id']}/accept", json={"decision":"indeed_transcode"}).status_code == 200
    assert client.post(f"/api/library/files/{inconclusive['id']}/accept", json={"decision":"not_a_transcode"}).status_code == 200
    counts = client.get("/api/library").json()["counts"]
    assert counts["confirmed_transcode"] == 1
    assert counts.get("likely_transcoded", 0) == 0
    assert counts["reviewed_false_positive"] == 1


def test_verified_transcodes_endpoint_lists_only_current_indeed_transcode_reviews(library, client):
    touch(library.root / "A" / "uncertain.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    rows = client.get("/api/library/files", params={"path":"A"}).json()["items"]
    suspect = next(row for row in rows if row["status"] == "likely_transcoded")
    inconclusive = next(row for row in rows if row["status"] == "inconclusive")
    assert client.post(f"/api/library/files/{suspect['id']}/accept", json={"decision":"indeed_transcode"}).status_code == 200
    assert client.post(f"/api/library/files/{inconclusive['id']}/accept", json={"decision":"not_a_transcode"}).status_code == 200
    result = client.get("/api/library/reviews/transcodes").json()
    assert result["limit"] == 50
    assert result["total"] == 1
    assert result["items"][0]["id"] == suspect["id"]
    assert result["items"][0]["review_decision"] == "indeed_transcode"
    assert client.get("/api/library/reviews/transcodes", params={"limit":1,"offset":1}).json()["items"] == []




def test_library_file_list_filters_current_manual_review_decisions(library, client):
    touch(library.root / "A" / "uncertain.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    rows = client.get("/api/library/files", params={"path": "A"}).json()["items"]
    suspect = next(row for row in rows if row["status"] == "likely_transcoded")
    inconclusive = next(row for row in rows if row["status"] == "inconclusive")

    assert client.post(
        f"/api/library/files/{suspect['id']}/accept",
        json={"decision": "indeed_transcode"},
    ).status_code == 200
    assert client.post(
        f"/api/library/files/{inconclusive['id']}/accept",
        json={"decision": "not_a_transcode"},
    ).status_code == 200

    confirmed = client.get(
        "/api/library/files", params={"path": "A", "review_decision": "indeed_transcode"}
    ).json()
    false_positives = client.get(
        "/api/library/files", params={"path": "A", "review_decision": "not_a_transcode"}
    ).json()
    unreviewed = client.get(
        "/api/library/files", params={"path": "A", "review_decision": "unreviewed"}
    ).json()

    assert confirmed["total"] == 1
    assert confirmed["items"][0]["id"] == suspect["id"]
    assert false_positives["total"] == 1
    assert false_positives["items"][0]["id"] == inconclusive["id"]
    assert suspect["id"] not in {row["id"] for row in unreviewed["items"]}
    assert inconclusive["id"] not in {row["id"] for row in unreviewed["items"]}
    assert client.get(
        "/api/library/files", params={"review_decision": "invalid"}
    ).status_code == 422


def test_folder_browser_reports_confirmed_transcodes_in_parent_folder(library, client):
    touch(library.root / "A" / "Nested" / "nested-fake.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    before = client.get("/api/library/folders").json()["items"]
    folder = next(item for item in before if item["name"] == "A")
    assert folder["confirmed_transcodes"] == 0

    suspect = next(
        row for row in client.get("/api/library/files", params={"path": "A"}).json()["items"]
        if row["status"] == "likely_transcoded"
    )
    assert client.post(
        f"/api/library/files/{suspect['id']}/accept",
        json={"decision": "indeed_transcode"},
    ).status_code == 200

    after = client.get("/api/library/folders").json()["items"]
    folder = next(item for item in after if item["name"] == "A")
    assert folder["confirmed_transcodes"] == 1
    assert folder["suspect"] == 1

    nested = next(
        row for row in client.get("/api/library/files").json()["items"]
        if row["path"] == "A/Nested/nested-fake.mp3"
    )
    assert client.post(
        f"/api/library/files/{nested['id']}/accept",
        json={"decision": "indeed_transcode"},
    ).status_code == 200
    recursive = client.get("/api/library/folders").json()["items"]
    folder = next(item for item in recursive if item["name"] == "A")
    assert folder["confirmed_transcodes"] == 2
    assert folder["suspect"] == 0


def test_review_decision_can_be_changed(library, client):
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    suspect = next(row for row in client.get("/api/library/files").json()["items"] if row["status"] == "likely_transcoded")
    url = f"/api/library/files/{suspect['id']}/accept"
    assert client.post(url, json={"decision": "not_a_transcode"}).status_code == 200
    assert client.get(f"/api/library/files/{suspect['id']}").json()["review_decision"] == "not_a_transcode"
    assert client.post(url, json={"decision": "indeed_transcode"}).status_code == 200
    assert client.get(f"/api/library/files/{suspect['id']}").json()["review_decision"] == "indeed_transcode"


def test_scan_error_endpoint_exposes_path_and_message(library, client):
    path = str(library.root / "A" / "broken.mp3")
    library.db.save_error(path, 123, 456, "test-version", "Decoder failed: invalid frame")
    long_path = str(library.root / "A" / "long-broken.mp3")
    long_message = "FFmpeg decode failed (exit code 1): " + "x" * 1500
    library.db.save_error(long_path, 123, 456, "test-version", long_message)
    response = client.get("/api/library/scan/errors")
    assert response.status_code == 200
    assert response.json()["total"] == 2
    items = {item["path"]: item for item in response.json()["items"]}
    assert items["A/broken.mp3"]["error"] == "Decoder failed: invalid frame"
    assert items["A/long-broken.mp3"]["error"] == long_message


def test_scan_status_includes_percentage_and_eta_fields(library, client):
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    status = client.get("/api/library/scan").json()
    assert status["percent"] == 100.0
    assert status["eta_seconds"] == 0
    assert "files_per_second" in status

def test_standard_scan_defers_lossless_files_until_dedicated_scan(library):
    first = scan(library)
    assert first["analyzed"] == 2
    flac = next(row for row in library.db.list_files()[0] if row["path"].endswith("song.flac"))
    assert flac["status"] == "not_analyzed"

    library.manager.start(mode="lossless")
    library.manager.join(10)
    lossless = library.manager.status()
    assert lossless["state"] == "done"
    assert lossless["mode"] == "lossless"
    assert lossless["total"] == 1
    assert lossless["analyzed"] == 1
    assert library.calls[-1].endswith("song.flac")

    # A subsequent standard scan must preserve a completed lossless assessment.
    scan(library)
    flac = next(row for row in library.db.list_files()[0] if row["path"].endswith("song.flac"))
    assert flac["status"] == "consistent"


def test_lossless_scan_does_not_prune_lossy_library_records(library):
    scan(library)
    before = library.db.list_files()[1]
    library.manager.start(mode="lossless")
    library.manager.join(10)
    assert library.db.list_files()[1] == before


def test_bulk_folder_false_positive_marks_unreviewed_suspect_and_inconclusive_only(library, client):
    touch(library.root / "A" / "uncertain.mp3")
    touch(library.root / "Outside" / "outside_fake.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    rows = client.get("/api/library/files", params={"path": "A"}).json()["items"]
    suspect = next(row for row in rows if row["status"] == "likely_transcoded")
    inconclusive = next(row for row in rows if row["status"] == "inconclusive")
    assert client.post(
        f"/api/library/files/{suspect['id']}/accept",
        json={"decision": "indeed_transcode"},
    ).status_code == 200
    # Bulk review must never be allowed against the library root.
    assert client.post(
        "/api/library/folders/review",
        json={"path": "", "decision": "not_a_transcode"},
    ).status_code == 400
    assert client.post(
        "/api/library/folders/review",
        json={"path": ".", "decision": "not_a_transcode"},
    ).status_code == 400
    result = client.post(
        "/api/library/folders/review",
        json={"path": "A", "decision": "not_a_transcode"},
    )
    assert result.status_code == 200
    body = result.json()
    assert body["accepted"] == 1 and body["decision"] == "not_a_transcode" and body["batch"]
    assert client.get(f"/api/library/files/{suspect['id']}").json()["review_decision"] == "indeed_transcode"
    assert client.get(f"/api/library/files/{inconclusive['id']}").json()["review_decision"] == "not_a_transcode"
    assert client.post(
        "/api/library/folders/review",
        json={"path": "A", "decision": "not_a_transcode"},
    ).json()["accepted"] == 0
    outside = next(row for row in client.get("/api/library/files", params={"path": "Outside"}).json()["items"] if row["path"] == "Outside/outside_fake.mp3")
    assert outside["review_accepted"] is False
    assert client.post(
        "/api/library/folders/review",
        json={"path": "../..", "decision": "not_a_transcode"},
    ).status_code == 400


def test_scan_eta_excludes_paused_time_before_first_resumed_file(library):
    from datetime import datetime, timedelta, timezone

    library.manager._state.update(
        state="running",
        started_at=(datetime.now(timezone.utc) - timedelta(seconds=100)).isoformat(),
        total=200,
        done=50,
    )
    library.manager._eta_started = float('inf')
    library.manager._eta_start_done = 50
    status = library.manager.status()
    assert status["files_per_second"] is None
    assert status["eta_seconds"] is None


def test_lossless_files_are_excluded_from_manual_transcode_review(library, client):
    library.db._run(
        "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,reported_kbps) "
        "VALUES(?,?,?,?,?,?,?)",
        (str(library.root / "Lossless" / "Album" / "track.flac"), 100, 1, "v1", "inconclusive", "flac", 900),
    )
    library.db._run(
        "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,reported_kbps) "
        "VALUES(?,?,?,?,?,?,?)",
        (str(library.root / "Lossless" / "Album" / "track.mp3"), 100, 1, "v1", "inconclusive", "mp3", 320),
    )
    rows = library.db._all("SELECT id,path FROM files WHERE path LIKE '%Lossless/Album/%' ORDER BY path")
    flac_id = next(x["id"] for x in rows if x["path"].endswith(".flac"))
    mp3_id = next(x["id"] for x in rows if x["path"].endswith(".mp3"))
    assert library.db.accept_file(flac_id, "not_a_transcode") is False
    assert library.db.accept_file(mp3_id, "not_a_transcode") is True
    library.db._run(
        "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,reported_kbps) "
        "VALUES(?,?,?,?,?,?,?)",
        (str(library.root / "Lossless" / "Album" / "pcm.wav"), 100, 1, "v1", "inconclusive", "pcm_s16le", 1411),
    )
    pcm_id = next(x["id"] for x in library.db._all("SELECT id,path FROM files") if x["path"].endswith("pcm.wav"))
    assert library.db.accept_file(pcm_id, "indeed_transcode") is False
    library.db._run(
        "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,reported_kbps) "
        "VALUES(?,?,?,?,?,?,?)",
        (str(library.root / "Lossless" / "Album" / "track2.mp3"), 100, 1, "v1", "inconclusive", "mp3", 320),
    )
    albums = library.db.albums_needing_review(str(library.root.resolve()))
    album = next(x for x in albums if x["path"].endswith("Lossless/Album"))
    assert album["tracks"] == 1
    assert album["inconclusive"] == 1
    assert library.db.review_folder_unreviewed(str(library.root / "Lossless" / "Album"), "indeed_transcode") == 1
    assert library.db.accept_folder_transcodes(str(library.root / "Lossless" / "Album")) == 0
    assert library.db.review_folder_unreviewed(str(library.root / "Lossless" / "Album"), "not_a_transcode") == 0
    for name, codec in (("lossless.flac", "flac"), ("pcm.wav", "pcm_s16le"), ("eligible.mp3", "mp3")):
        library.db._run(
            "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,reported_kbps) "
            "VALUES(?,?,?,?,?,?,?)",
            (str(library.root / "Lossless" / "Bulk" / name), 100, 1, "v1", "inconclusive", codec, 320),
        )
    assert library.db.accept_folder_transcodes(str(library.root / "Lossless" / "Bulk")) == 1


def test_folder_review_prefix_includes_unicode_max_codepoint_paths(library):
    folder = library.root / "Unicode"
    track = folder / ("track" + chr(0x10ffff) + ".mp3")
    library.db._run(
        "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,reported_kbps) "
        "VALUES(?,?,?,?,?,?,?)",
        (str(track), 100, 1, "v1", "inconclusive", "mp3", 192),
    )
    assert library.db.accept_folder(str(folder), "not_a_transcode") == 1
    row = library.db._all("SELECT decision FROM reviews WHERE path=?", (str(track),))
    assert row[0]["decision"] == "not_a_transcode"


def test_parse_eac_log_ignores_malformed_track_quality():
    report = parse_eac_log("Track 1\n Track quality ... %\n Copy OK")
    assert report["track_count"] == 1
    assert report["tracks"][0]["track_quality"] is None
    assert report["copy_ok"] == 1


def test_scan_eta_preserves_low_throughput_precision(library, monkeypatch):
    monkeypatch.setattr("app.library.scanner.time.monotonic", lambda: 1100.0)
    library.manager._state.update(state="running", total=100, done=2)
    library.manager._eta_started = 100.0
    library.manager._eta_start_done = 0
    status = library.manager.status()
    assert status["files_per_second"] == 0.002
    assert status["eta_seconds"] == 49000


def test_parse_eac_log_distinguishes_accuraterip_match_from_unverified_tracks():
    report = parse_eac_log("""EAC extraction logfile
Track  1
     Track quality 100.0 %
     Test CRC 4F37ED5C
     Copy CRC 4F37ED5C
     Track not fully ripped for AccurateRip lookup
     Copy OK

Track  2
     Track quality 100.0 %
     Test CRC 9FF89C5C
     Copy CRC 9FF89C5C
     Accurately ripped (confidence 1)  [F9D9CBF6]  (AR v1)
     Copy OK
""")
    assert report["track_count"] == 2
    assert report["accurately_ripped"] == 1
    assert report["not_fully_looked_up"] == 1
    assert report["copy_ok"] == 2
    assert report["track_quality_100"] == 2
    assert report["matching_test_copy_crc"] == 2
    assert report["tracks"][0]["accurate_rip"] is None
    assert report["tracks"][1]["accuraterip_confidence"] == 1
    assert report["tracks"][0]["crc_match"] is True



def test_parse_eac_log_preserves_negative_accuraterip_confidence():
    report = parse_eac_log("""EAC extraction logfile
Track 1
    Cannot be verified as accurate (confidence 3)
    Copy OK
Track 2
    Not found in AccurateRip database
    Copy OK
""")
    first, second = report["tracks"]
    assert first["accurate_rip"] is False
    assert first["accuraterip_confidence"] == 3
    assert first["accuraterip_lookup"] == "not_verified"
    assert report["not_verified"] == 1
    assert second["accurate_rip"] is False
    assert second["accuraterip_lookup"] == "not_found"
    assert report["not_found"] == 1


def test_eac_log_endpoint_skips_files_over_two_mib(library, client):
    touch(library.root / "A" / "oversized.log", b"x" * (2 * 1024 * 1024 + 1))
    response = client.get("/api/library/folders/eac-logs", params={"path": "A"})
    assert response.status_code == 200
    assert response.json()["total"] == 0


def test_eac_log_endpoint_reads_only_logs_in_selected_folder(library, client):
    log = touch(library.root / "A" / "rip.log", b"""EAC extraction logfile
Track  1
 Track quality 100.0 %
 Copy CRC 4F37ED5C
 Accurately ripped (confidence 2) [F9D9CBF6] (AR v1)
 Copy OK
""")
    touch(library.root / "A" / "nested" / "nested.log", b"Track 1\nTrack quality 100.0 %")
    touch(library.root / "B" / "sibling.log", b"Track 1\nTrack quality 100.0 %")
    response = client.get("/api/library/folders/eac-logs", params={"path": "A"})
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["logs"][0]["filename"] == "rip.log"
    assert data["logs"][0]["accurately_ripped"] == 1
    assert data["logs"][0]["copy_ok"] == 1
    nested = client.get("/api/library/folders/eac-logs", params={"path": "A/nested"}).json()
    assert nested["total"] == 1 and nested["logs"][0]["filename"] == "nested.log"
    sibling = client.get("/api/library/folders/eac-logs", params={"path": "B"}).json()
    assert sibling["total"] == 1 and sibling["logs"][0]["filename"] == "sibling.log"
    assert client.get("/api/library/folders/eac-logs", params={"path": "../.."}).status_code == 400


def test_retry_scan_error_endpoint_updates_result_and_preserves_new_error_details(library, client):
    target = library.root / "A" / "fake.mp3"
    stat = target.stat()
    library.db.save_error(str(target), stat.st_size, stat.st_mtime_ns, "v1",
                          "FFmpeg decode failed (exit code 1): old diagnostic")
    file_id = library.db.list_files(status="error")[0][0]["id"]
    response = client.post(f"/api/library/files/{file_id}/retry")
    assert response.status_code == 200
    assert response.json()["success"] is True
    row = client.get(f"/api/library/files/{file_id}").json()
    assert row["status"] == "likely_transcoded"
    assert row["error"] is None

    stat = target.stat()
    library.db.save_error(str(target), stat.st_size, stat.st_mtime_ns, "v1",
                          "FFmpeg decode failed (exit code 1): retry diagnostic")
    def fail(_path):
        raise RuntimeError("FFmpeg decode failed (exit code 1): detailed retry failure")
    library.manager.analyze_fn = fail
    response = client.post("/api/library/scan/retry-errors")
    assert response.status_code == 200
    data = response.json()
    assert data["attempted"] == 1
    assert data["succeeded"] == 0
    assert data["failed"] == 1
    assert data["results"][0]["error"] == "Retry failed; see Scan errors for diagnostic details."
    errors = client.get("/api/library/scan/errors").json()
    assert errors["total"] == 1
    assert "detailed retry failure" in errors["items"][0]["error"]

    second = touch(library.root / "A" / "second.mp3")
    second_stat = second.stat()
    library.db.save_error(str(second), second_stat.st_size, second_stat.st_mtime_ns, "v1", "old error")
    library.manager.analyze_fn = fake_result
    response = client.post("/api/library/scan/retry-errors")
    assert response.status_code == 200
    assert response.json()["attempted"] == 2
    assert response.json()["succeeded"] == 2
    assert response.json()["failed"] == 0


def test_retry_does_not_save_success_if_file_changes_during_analysis(library, client):
    target = library.root / "A" / "fake.mp3"
    stat = target.stat()
    library.db.save_error(str(target), stat.st_size, stat.st_mtime_ns, "v1", "old error")
    file_id = library.db.list_files(status="error")[0][0]["id"]

    def mutate(path):
        Path(path).write_bytes(b"changed while retrying")
        return fake_result(path)

    library.manager.analyze_fn = mutate
    response = client.post(f"/api/library/files/{file_id}/retry")
    assert response.status_code == 200
    assert response.json()["success"] is False
    assert response.json()["error"] == "Retry failed; see Scan errors for diagnostic details."
    row = client.get(f"/api/library/files/{file_id}").json()
    assert row["status"] == "error"
    assert "File changed during retry" in row["error"]


def test_retry_scan_errors_rejects_running_scan(client, library):
    target = library.root / "A" / "fake.mp3"
    stat = target.stat()
    library.db.save_error(str(target), stat.st_size, stat.st_mtime_ns, "v1", "old error")
    file_id = library.db.list_files(status="error")[0][0]["id"]
    library.manager._set(state="running")
    response = client.post("/api/library/scan/retry-errors")
    assert response.status_code == 409
    single = client.post(f"/api/library/files/{file_id}/retry")
    assert single.status_code == 409



def test_auto_resume_waits_when_music_mount_loses_audio_and_preserves_checkpoints(tmp_path):
    root = tmp_path / "music"
    first_track = touch(root / "artist" / "first.mp3")
    second_track = touch(root / "artist" / "second.mp3")
    db_path = tmp_path / "state" / "library.db"
    manager_box = {}

    def pause_after_first(path):
        manager_box["manager"].pause()
        return fake_result(path)

    first = build_library(root, db_path, pause_after_first, lambda p: b"", version="v1")
    manager_box["manager"] = first.manager
    assert first.manager.start() is None
    first.manager.join(10)
    assert first.manager.status()["state"] == "paused"
    scan_id = first.manager._scan_id
    assert first.db.progress_count(scan_id) == 1

    # Simulate an unclean shutdown after one durable file checkpoint, followed
    # by the NAS mount becoming empty before the container starts again.
    first.db._run("UPDATE scans SET state='running' WHERE id=?", (scan_id,))
    first_track.unlink()
    second_track.unlink()

    restarted = build_library(root, db_path, fake_result, lambda p: b"", version="v1")
    assert restarted.manager.status()["state"] == "interrupted"
    assert restarted.manager.auto_resume_interrupted() is False
    assert restarted.manager.status()["state"] == "interrupted"
    assert restarted.db.resumable_scan()["state"] == "interrupted"
    assert restarted.db.progress_count(scan_id) == 1

def test_overview_review_counts_ignore_stale_file_metadata(library):
    scan(library)
    fake = next(row for row in library.db.list_files()[0] if row["path"].endswith("fake.mp3"))
    assert library.db.accept_file(fake["id"], "not_a_transcode") is True
    assert library.db.counts()["reviewed_false_positive"] == 1

    # Simulate the same path being replaced or modified after manual review.
    library.db._run(
        "UPDATE files SET size=size+1, mtime_ns=mtime_ns+1 WHERE id=?",
        (fake["id"],),
    )
    counts = library.db.counts()
    assert counts.get("reviewed_false_positive", 0) == 0
    assert counts["likely_transcoded"] == 1
    refreshed = library.db.get(fake["id"])
    assert refreshed["review_decision"] is None


def test_scanner_keeps_existing_result_and_review_when_analyzer_tool_is_missing(tmp_path):
    root = tmp_path / "music"
    track = touch(root / "fake.mp3", b"audio")
    broken = {"enabled": False}

    def analyze(path):
        if broken["enabled"]:
            raise FileNotFoundError("ffprobe executable not found")
        return fake_result(path)

    lib = build_library(root, ":memory:", analyze, lambda path: b"", version="v1")
    assert scan(lib)["state"] == "done"
    row = lib.db.list_files()[0][0]
    assert lib.db.accept_file(row["id"], "not_a_transcode") is True
    before = lib.db.get(row["id"])
    assert before["review_decision"] == "not_a_transcode"

    # Force reanalysis without changing the source file's identity or metadata.
    lib.manager.version = "v2"
    broken["enabled"] = True
    state = scan(lib)

    assert state["state"] == "done"
    assert state["errors"] == 1
    after = lib.db.get(row["id"])
    assert after is not None
    assert after["status"] == "error"
    assert "ffprobe executable not found" in after["error"]
    assert after["review_decision"] == "not_a_transcode"
    assert track.exists()


def test_scanner_rejects_fifo_without_calling_analyzer(tmp_path):
    import os

    root = tmp_path / "music"
    root.mkdir()
    fifo = root / "pipe.mp3"
    os.mkfifo(fifo)
    calls = []

    lib = build_library(
        root, ":memory:",
        lambda path: calls.append(path) or fake_result(path),
        lambda path: b"", version="v1",
    )
    state = scan(lib)

    assert state["state"] == "done"
    assert state["errors"] == 1
    assert calls == []
    row = lib.db.list_files()[0][0]
    assert row["status"] == "error"
    assert "non-regular file" in row["error"]


def test_scanner_records_unopenable_socket_and_continues(tmp_path):
    import socket

    root = tmp_path / "music"
    root.mkdir()
    socket_path = root / "not-a-track.mp3"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(socket_path))
    listener.close()
    touch(root / "valid.mp3", b"audio")
    calls = []

    lib = build_library(
        root, ":memory:",
        lambda path: calls.append(path) or fake_result(path),
        lambda path: b"", version="v1",
    )
    state = scan(lib)

    assert state["state"] == "done"
    assert state["analyzed"] == 1
    assert state["errors"] == 1
    assert len(calls) == 1
    rows, _ = lib.db.list_files()
    socket_row = next(row for row in rows if row["path"].endswith("not-a-track.mp3"))
    assert socket_row["status"] == "error"
    assert "non-regular file" in socket_row["error"]


def test_scanner_uses_stable_open_descriptor_for_production_analyzer(tmp_path):
    root = tmp_path / "music"
    track = touch(root / "track.mp3", b"original audio")
    seen = []

    def analyze(descriptor_path):
        assert descriptor_path.startswith(f"/proc/{os.getpid()}/fd/")
        seen.append(Path(descriptor_path).read_bytes())
        return fake_result("track.mp3")

    analyze.supports_open_fd = True
    lib = build_library(root, ":memory:", analyze, lambda path: b"", version="v1")
    state = scan(lib)

    assert state["state"] == "done"
    assert seen == [b"original audio"]
    assert track.read_bytes() == b"original audio"


def test_scanner_does_not_save_result_when_path_is_replaced_by_symlink(tmp_path):
    root = tmp_path / "music"
    track = touch(root / "track.mp3", b"original audio")
    outside = touch(tmp_path / "outside.mp3", b"outside audio")

    def analyze(descriptor_path):
        assert descriptor_path.startswith(f"/proc/{os.getpid()}/fd/")
        assert Path(descriptor_path).read_bytes() == b"original audio"
        track.unlink()
        track.symlink_to(outside)
        return fake_result("track.mp3")

    analyze.supports_open_fd = True
    lib = build_library(root, ":memory:", analyze, lambda path: b"", version="v1")
    state = scan(lib)

    assert state["state"] == "done"
    row = lib.db.list_files()[0][0]
    assert row["status"] == "error"
    assert "File changed during analysis" in row["error"]
    assert outside.read_bytes() == b"outside audio"


@pytest.mark.parametrize("vanish_stage", ["before_open_stat", "during_analysis"])
def test_resuming_scan_does_not_recount_checkpointed_file_that_disappears(tmp_path, monkeypatch, vanish_stage):
    root = tmp_path / "music"
    track = touch(root / "track.mp3", b"initial")
    manager_box = {}
    calls = {"count": 0}

    def analyze(path):
        calls["count"] += 1
        if calls["count"] == 1:
            manager_box["manager"].pause()
            return fake_result(path)
        if vanish_stage == "during_analysis":
            track.unlink()
            raise FileNotFoundError("file disappeared during analysis")
        return fake_result(path)

    lib = build_library(root, ":memory:", analyze, lambda path: b"", version="v1")
    manager_box["manager"] = lib.manager
    lib.manager.start()
    lib.manager.join(10)

    before = lib.manager.status()
    assert before["state"] == "paused"
    assert before["done"] == 1
    assert before["skipped"] == 0

    # Make the checkpointed row stale so resume attempts to open/analyse it.
    track.write_bytes(b"changed content")

    if vanish_stage == "before_open_stat":
        def disappear_on_open(path, flags, *args, **kwargs):
            if Path(path) == track:
                track.unlink()
                raise FileNotFoundError("file disappeared before lstat")
            return os.open(path, flags, *args, **kwargs)

        monkeypatch.setattr("app.library.scanner.os.open", disappear_on_open)

    lib.manager.resume()
    lib.manager.join(10)

    after = lib.manager.status()
    assert after["state"] == "done"
    assert after["done"] == before["done"]
    assert after["skipped"] == before["skipped"]
    assert lib.db.stamp(str(track)) is None



def test_analyzer_version_tracks_distributed_sampling_configuration(monkeypatch):
    from app import main
    from app.library.scanner import analyzer_version

    baseline = analyzer_version()
    monkeypatch.setattr(main, "SAMPLE_WINDOW_SECONDS", main.SAMPLE_WINDOW_SECONDS + 1)
    assert analyzer_version() != baseline



def test_spectral_profile_is_persisted_separately_from_source_estimate(tmp_path):
    from app.library.database import Database

    db = Database(tmp_path / "library.db")
    db.save_result(
        "/music/unknown-mode.mp3", 1234, 5678, "v1",
        {
            "status": "inconclusive", "claimed_kbps": 192,
            "estimated_kbps": None, "spectral_profile_kbps": 128,
            "cutoff_hz": 16000, "codec": "mp3", "vbr": None,
            "sample_rate": 44100, "duration": 97.9, "findings": [],
        },
    )
    row = db.get(1)
    assert row["estimated_kbps"] is None
    assert row["spectral_profile_kbps"] == 128
    listed, total = db.list_files(with_result=True)
    assert total == 1
    assert listed[0]["estimated_kbps"] is None
    assert listed[0]["spectral_profile_kbps"] == 128



def test_spectral_indication_sort_uses_reference_profile_before_source_estimate(tmp_path):
    from app.library.database import Database

    db = Database(tmp_path / "library.db")
    for name, estimate, profile in (
        ("lower-reference.mp3", 320, 128),
        ("higher-reference.mp3", None, 256),
        ("source-estimate.mp3", 192, None),
    ):
        db.save_result(
            f"/music/{name}", 1000, 2000, "v1",
            {
                "status": "inconclusive",
                "claimed_kbps": 320,
                "estimated_kbps": estimate,
                "spectral_profile_kbps": profile,
                "cutoff_hz": 16000,
                "codec": "mp3",
                "vbr": None,
                "sample_rate": 44100,
                "duration": 90,
                "findings": [],
            },
        )

    rows, _ = db.list_files(sort="estimated_kbps", order="asc")
    assert [row["path"] for row in rows] == [
        "/music/lower-reference.mp3",
        "/music/source-estimate.mp3",
        "/music/higher-reference.mp3",
    ]


def test_folder_and_file_results_show_outdated_analyzer_for_suspects(client, library):
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    rows = client.get("/api/library/files").json()["items"]
    suspect = next(row for row in rows if row["status"] == "likely_transcoded")
    assert suspect["analyzer_revision"] == 15
    assert suspect["outdated"] is False

    library.db._run(
        "UPDATE files SET analyzer_version=?, analyzer_revision=? WHERE id=?",
        ("old-fingerprint", 13, suspect["id"]),
    )
    stale = client.get(f"/api/library/files/{suspect['id']}").json()
    assert stale["analyzer_revision"] == 13
    assert stale["outdated"] is True
    folders = {item["name"]: item for item in client.get("/api/library/folders").json()["items"]}
    assert folders["A"]["outdated_suspect"] == 1
    assert folders["A"]["suspect"] == 1
    assert folders["A"]["confirmed_transcodes"] == 0

    assert library.db.accept_file(suspect["id"], "indeed_transcode")
    folders = {item["name"]: item for item in client.get("/api/library/folders").json()["items"]}
    assert folders["A"]["suspect"] == 0
    assert folders["A"]["confirmed_transcodes"] == 1
    assert folders["A"]["outdated_suspect"] == 0

    assert library.db.accept_file(suspect["id"], "not_a_transcode")
    folders = {item["name"]: item for item in client.get("/api/library/folders").json()["items"]}
    assert folders["A"]["suspect"] == 0
    assert folders["A"]["confirmed_transcodes"] == 0


def test_legacy_analyzed_row_without_revision_is_outdated_and_reanalysable(library, client):
    from app.library.scanner import ANALYZER_REVISION

    uncertain = touch(library.root / "A" / "uncertain.mp3")
    scan(library)
    rows, _ = library.db.list_files(status="inconclusive")
    row = next(item for item in rows if item["path"] == str(uncertain))
    library.db._run("UPDATE files SET analyzer_revision=NULL WHERE id=?", (row["id"],))

    detail = client.get(f"/api/library/files/{row['id']}").json()
    assert detail["analyzer_revision"] is None
    assert detail["outdated"] is True
    assert library.db.outdated_count("v1", revision=ANALYZER_REVISION) >= 1

    queued = client.post(f"/api/library/reanalysis/files/{row['id']}")
    assert queued.status_code == 202
    library.reanalysis._thread.join(10)
    refreshed = library.db.get(row["id"])
    assert refreshed["analyzer_revision"] == ANALYZER_REVISION


def test_folder_children_includes_lowercase_and_non_bmp_folder_names(library):
    from app.library.scanner import ANALYZER_REVISION

    folder_name = "lower_𐀀"
    track = library.root / folder_name / "Album" / "track.mp3"
    touch(track)
    stat = track.stat()
    library.db.save_result(
        str(track), stat.st_size, stat.st_mtime_ns, "v1",
        {"status": "consistent", "claimed_kbps": 320, "estimated_kbps": 320,
         "codec": "mp3", "vbr": False, "findings": []},
        ANALYZER_REVISION,
    )
    items = library.db.folder_children(
        str(library.root) + "/", "v1", ANALYZER_REVISION,
    )
    assert folder_name in {item["name"] for item in items}


def test_verified_transcode_listing_includes_analyzer_revision(library, client):
    from app.library.scanner import ANALYZER_REVISION

    scan(library)
    fake = next(row for row in library.db.list_files()[0] if row["path"].endswith("fake.mp3"))
    assert library.db.accept_file(fake["id"], "indeed_transcode")
    response = client.get("/api/library/reviews/transcodes")
    assert response.status_code == 200
    item = next(x for x in response.json()["items"] if x["id"] == fake["id"])
    assert item["analyzer_revision"] == ANALYZER_REVISION


def test_database_migrates_pre_revision_files_table(tmp_path):
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE files(
            id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL, analyzer_version TEXT, analyzed_at TEXT,
            status TEXT, reported_kbps INTEGER, estimated_kbps INTEGER, cutoff_hz INTEGER,
            codec TEXT, vbr INTEGER, sample_rate INTEGER, duration REAL, error TEXT,
            result_json TEXT
        )"""
    )
    conn.execute(
        "INSERT INTO files(path,size,mtime_ns,analyzer_version,status) VALUES(?,?,?,?,?)",
        ("/music/legacy.mp3", 100, 200, "legacy-fingerprint", "inconclusive"),
    )
    conn.commit()
    conn.close()

    db = Database(path)
    columns = {row[1] for row in db._all("PRAGMA table_info(files)")}
    assert "analyzer_revision" in columns
    row = db._all("SELECT analyzer_revision FROM files WHERE path=?", ("/music/legacy.mp3",))[0]
    assert row["analyzer_revision"] is None


def test_save_error_persists_current_analyzer_revision_and_is_not_outdated(tmp_path):
    from app.library.database import Database
    from app.library.scanner import ANALYZER_REVISION

    db = Database(tmp_path / "errors.db")
    db.save_error(
        "/music/tool-failure.mp3", 123, 456, "fingerprint-v1",
        "FFmpeg executable unavailable", ANALYZER_REVISION,
    )
    row = db._all(
        "SELECT analyzer_revision, status, error FROM files WHERE path=?",
        ("/music/tool-failure.mp3",),
    )[0]
    assert row["analyzer_revision"] == ANALYZER_REVISION
    assert row["status"] == "error"
    assert db.outdated_count("fingerprint-v1", revision=ANALYZER_REVISION) == 0


def test_folder_children_uses_path_index_for_prefix_range(tmp_path):
    from app.library.database import Database

    db = Database(tmp_path / "folders.db")
    plan = db._all(
        "EXPLAIN QUERY PLAN SELECT path FROM files WHERE path >= ? AND path < ?",
        ("/music/artist/", "/music/artist0"),
    )
    details = " ".join(row["detail"] for row in plan)
    assert "INDEX" in details.upper()
    assert "path" in details.lower()

def test_resumed_scan_progress_includes_replay_but_eta_uses_analysis_rate(library, monkeypatch):
    monkeypatch.setattr("app.library.scanner.time.monotonic", lambda: 1100.0)
    library.manager._state.update(
        state="running", total=100, done=40, replayed=10, session_analyzed=5,
        session_done=10, phase="Replaying saved checkpoints",
    )
    library.manager._eta_started = 100.0
    status = library.manager.status()
    # Replaying files already represented by durable checkpoints must not
    # double-count them in progress.
    assert status["percent"] == 40.0
    # ETA uses analysis throughput, not the faster checkpoint traversal rate.
    assert status["files_per_second"] == 0.005
    assert status["eta_seconds"] == 12000
    assert status["phase"] == "Replaying saved checkpoints"

    # Once traversal passes the durable count, displayed progress advances.
    # Replay itself must not inflate the analysis-rate estimate.
    library.manager._state.update(session_done=55)
    status = library.manager.status()
    assert status["percent"] == 55.0
    assert status["files_per_second"] == 0.005
    assert status["eta_seconds"] == 9000


def test_scan_eta_preserves_low_throughput_precision(library, monkeypatch):
    monkeypatch.setattr("app.library.scanner.time.monotonic", lambda: 1100.0)
    library.manager._state.update(state="running", total=100, done=2, session_analyzed=2, session_done=2)
    library.manager._eta_started = 100.0
    status = library.manager.status()
    assert status["files_per_second"] == 0.002
    assert status["eta_seconds"] == 49000


def test_scan_progress_does_not_reach_100_percent_before_last_file_checkpoint(library):
    library.manager._state.update(
        state="running", total=100, done=99, session_analyzed=0,
    )
    status = library.manager.status()
    assert status["percent"] == 99.0
    assert status["eta_seconds"] is None


def test_resumed_scan_switches_phase_before_first_new_analysis(tmp_path):
    root = tmp_path / "music"
    first_track = touch(root / "artist" / "01-first.mp3")
    second_track = touch(root / "artist" / "02-second.mp3")
    manager_box = {}
    observed = []

    def analyze(path):
        manager = manager_box["manager"]
        if Path(path).name == first_track.name:
            manager.pause()
        else:
            observed.append(manager.status()["phase"])
        return fake_result(path)

    lib = build_library(root, ":memory:", analyze, lambda p: b"", version="v1")
    manager_box["manager"] = lib.manager
    lib.manager.start()
    lib.manager.join(10)
    assert lib.manager.status()["state"] == "paused"
    assert lib.manager.status()["done"] == 1

    lib.manager.resume()
    lib.manager.join(10)
    assert lib.manager.status()["state"] == "done"
    assert observed == ["Analyzing new or changed files"]

def test_folder_review_can_be_undone_without_touching_other_reviews(client, library):
    touch(library.root / "A" / "uncertain.mp3")
    touch(library.root / "A" / "Nested" / "Deeper" / "deep-fake.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    rows = client.get("/api/library/files", params={"path": "A"}).json()["items"]
    suspect = next(row for row in rows if row["status"] == "likely_transcoded")
    # An earlier manual decision on one file must survive the undo of a later bulk review.
    assert client.post(
        f"/api/library/files/{suspect['id']}/accept",
        json={"decision": "indeed_transcode"},
    ).status_code == 200
    queue_before = client.get("/api/library/albums").json()["items"]
    assert any(item["path"] == "A" for item in queue_before)

    reviewed = client.post(
        "/api/library/folders/review",
        json={"path": "A", "decision": "not_a_transcode"},
    ).json()
    assert reviewed["accepted"] >= 1 and reviewed["batch"]
    assert client.get("/api/library/albums").json()["items"] == []

    # Wrong folder scopes and direct-only scope must not remove nested or sibling rows.
    bad = client.post(
        "/api/library/folders/review/undo",
        json={"path": "B", "decision": "not_a_transcode", "batch": reviewed["batch"]},
    )
    assert bad.json() == {"restored": 0}
    bad = client.post(
        "/api/library/folders/review/undo",
        json={"path": "A/Nested", "decision": "not_a_transcode", "batch": reviewed["batch"], "direct_only": True},
    )
    assert bad.json() == {"restored": 0}
    bad = client.post(
        "/api/library/folders/review/undo",
        json={"path": "A", "decision": "indeed_transcode", "batch": reviewed["batch"]},
    )
    assert bad.json() == {"restored": 0}
    bad = client.post(
        "/api/library/folders/review/undo",
        json={"path": "A", "decision": "not_a_transcode", "batch": "1999-01-01T00:00:00+00:00"},
    )
    assert bad.json() == {"restored": 0}
    assert client.get("/api/library/albums").json()["items"] == []

    direct_undo = client.post(
        "/api/library/folders/review/undo",
        json={"path": "A", "decision": "not_a_transcode", "batch": reviewed["batch"], "direct_only": True},
    )
    assert direct_undo.status_code == 200 and direct_undo.json()["restored"] == 1
    remaining = client.get("/api/library/albums").json()["items"]
    # The direct file (uncertain.mp3) is back in the queue; the nested
    # deep-fake.mp3 decision must remain applied until the broader undo.
    assert any(item["path"] == "A" for item in remaining)
    assert not any(item["path"].endswith("Deeper") for item in remaining)

    nested_undo = client.post(
        "/api/library/folders/review/undo",
        json={"path": "A", "decision": "not_a_transcode", "batch": reviewed["batch"]},
    )
    assert nested_undo.status_code == 200 and nested_undo.json()["restored"] == reviewed["accepted"] - 1
    remaining = client.get("/api/library/albums").json()["items"]
    assert any(item["path"].endswith("Deeper") for item in remaining)
    # The earlier manual decision is still in place.
    detail = client.get(f"/api/library/files/{suspect['id']}").json()
    assert detail["review_accepted"] and detail["review_decision"] == "indeed_transcode"
    # The library root can never be targeted.
    assert client.post(
        "/api/library/folders/review/undo",
        json={"path": "", "decision": "not_a_transcode", "batch": reviewed["batch"]},
    ).status_code == 400


def test_completed_scan_prunes_reviews_for_missing_files_only_within_target(tmp_path):
    db = Database(":memory:")
    root = tmp_path / "music"
    gone = str(root / "Artist" / "Removed" / "gone.mp3")
    kept = str(root / "Artist" / "Kept" / "kept.mp3")
    outside = str(root / "Other" / "outside.mp3")

    for path in (gone, kept, outside):
        db._run(
            "INSERT INTO files(path,size,mtime_ns,analyzer_version,status) VALUES(?,?,?,?,?)",
            (path, 100, 1, "v1", "consistent"),
        )
        db._run(
            "INSERT INTO reviews(path,size,mtime_ns,accepted_at,decision) VALUES(?,?,?,?,?)",
            (path, 100, 1, "2026-12-24T00:00:00Z", "indeed_transcode"),
        )

    scan_id = db.start_scan(str(root / "Artist"), 1)
    db.checkpoint_scan_batch(scan_id, [kept], {"done": 1})
    removed = db.remove_missing_for_scan(scan_id, str(root / "Artist"))

    assert removed == 1
    assert [row["path"] for row in db._all("SELECT path FROM files ORDER BY path")] == [
        kept, outside
    ]
    assert [row["path"] for row in db._all("SELECT path FROM reviews ORDER BY path")] == [
        kept, outside
    ]


def test_scan_batches_progress_checkpoints_and_flushes_final_partial_batch(library, monkeypatch):
    import app.library.scanner as scanner_module

    monkeypatch.setattr(scanner_module, "_CHECKPOINT_BATCH_SIZE", 2)
    batches = []
    original = library.db.checkpoint_scan_batch

    def record_batch(scan_id, paths, stats):
        batches.append((list(paths), dict(stats)))
        return original(scan_id, paths, stats)

    monkeypatch.setattr(library.db, "checkpoint_scan_batch", record_batch)

    progress_before_cleanup = []
    original_remove = library.db.remove_missing_for_scan

    def record_cleanup(scan_id, under):
        progress_before_cleanup.append(library.db.progress_count(scan_id))
        return original_remove(scan_id, under)

    monkeypatch.setattr(library.db, "remove_missing_for_scan", record_cleanup)

    result = scan(library)

    assert result["state"] == "done"
    assert [len(paths) for paths, _ in batches] == [2, 1]
    assert sum(len(paths) for paths, _ in batches) == 3
    assert batches[-1][1]["done"] == 3
    # The final partial batch must be visible before missing-file reconciliation.
    assert progress_before_cleanup == [3]
    assert len(library.db._all("SELECT path FROM files")) == 3


def test_checkpoint_flush_failure_preserves_pause_and_existing_error(library, monkeypatch):
    lib = library
    original_analyze = lib.manager.analyze_fn

    def pause_after_analysis(path):
        result = original_analyze(path)
        lib.manager._set(error="Original scan issue")
        lib.manager.pause()
        return result

    lib.manager.analyze_fn = pause_after_analysis

    original_checkpoint = lib.db.checkpoint_scan_batch

    def fail_checkpoint(*args, **kwargs):
        raise OSError("checkpoint disk failure")

    monkeypatch.setattr(lib.db, "checkpoint_scan_batch", fail_checkpoint)
    result = scan(lib)

    assert result["state"] == "paused"
    assert "Original scan issue" in result["error"]
    assert "checkpoint disk failure" in result["error"]
    # Completion progress rolls back because the path was not checkpointed,
    # but analyzed records the successful save_result call.
    assert result["done"] == 0
    assert result["analyzed"] == 1
    assert result["session_analyzed"] == 1
    assert lib.db.last_scan()["done"] == 0

    monkeypatch.setattr(lib.db, "checkpoint_scan_batch", original_checkpoint)
    lib.manager.analyze_fn = original_analyze
    lib.manager.resume()
    lib.manager.join(10)
    resumed = lib.manager.status()
    assert resumed["state"] == "done"
    assert resumed["done"] == resumed["total"] == 3



def test_spectral_profile_confidence_is_persisted_and_returned_in_library_rows(tmp_path):
    from app.library.database import Database

    db = Database(tmp_path / "library.db")
    db.save_result(
        "/music/partial.mp3", 1234, 5678, "v1",
        {
            "status": "inconclusive",
            "claimed_kbps": 192,
            "estimated_kbps": None,
            "spectral_profile_kbps": 320,
            "spectral_profile_confidence": "low",
            "cutoff_hz": 20_200,
            "codec": "mp3",
            "vbr": None,
            "sample_rate": 44_100,
            "duration": 97.9,
            "findings": [],
        },
    )
    row = db.get(1)
    assert row["spectral_profile_kbps"] == 320
    assert row["spectral_profile_confidence"] == "low"
    listed, total = db.list_files(with_result=True)
    assert total == 1
    assert listed[0]["spectral_profile_confidence"] == "low"



def test_migration_marks_existing_spectral_profiles_as_confidence_unknown(tmp_path):
    from app.library.database import Database

    path = tmp_path / "legacy.db"
    db = Database(path)
    db.save_result(
        "/music/legacy.mp3", 1234, 5678, "v1",
        {
            "status": "inconclusive",
            "claimed_kbps": 256,
            "estimated_kbps": None,
            "spectral_profile_kbps": 256,
            "spectral_profile_confidence": "high",
            "cutoff_hz": 19_400,
            "codec": "mp3",
            "vbr": None,
            "sample_rate": 44_100,
            "duration": 97.9,
            "findings": [],
        },
    )
    db._conn.execute("ALTER TABLE files DROP COLUMN spectral_profile_confidence")
    db._conn.commit()
    db._conn.close()

    migrated = Database(path)
    assert migrated.get(1)["spectral_profile_kbps"] == 256
    assert migrated.get(1)["spectral_profile_confidence"] == "unknown"


def test_checkpoint_failure_remains_resumable_and_rolls_back_counters(tmp_path, monkeypatch):
    root = tmp_path / "music"
    touch(root / "a.mp3")
    touch(root / "b.mp3")
    db_path = tmp_path / "library.db"
    lib = build_library(root, db_path, fake_result, lambda p: b"", version="v1")
    monkeypatch.setattr(lib.db, "checkpoint_scan_batch", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    state = scan(lib)
    assert state["state"] == "interrupted"
    assert state["done"] == 0
    assert state["analyzed"] >= 1
    assert lib.db.resumable_scan()["id"] == lib.manager._scan_id
    assert lib.db.progress_count(lib.manager._scan_id) == 0
    restarted = build_library(root, db_path, fake_result, lambda p: b"", version="v1")
    assert restarted.manager.status()["state"] == "interrupted"
    restarted.manager.resume()
    restarted.manager.join(10)
    assert restarted.manager.status()["state"] == "done"
    assert restarted.manager.status()["done"] == 2


def test_checkpoint_transaction_rolls_back_after_counter_update_failure(tmp_path):
    db = Database(tmp_path / "library.db")
    scan_id = db.start_scan("/music", 2)
    with pytest.raises(sqlite3.IntegrityError):
        db.checkpoint_scan_batch(scan_id, ["/music/a.mp3"], {"done": None})
    assert db.progress_count(scan_id) == 0
    assert db.last_scan()["done"] == 0
    db.checkpoint_scan_batch(scan_id, ["/music/a.mp3"], {"done": 1})
    assert db.progress_count(scan_id) == 1
    assert db.last_scan()["done"] == 1


def test_finish_scan_failure_does_not_leave_running_in_memory(tmp_path, monkeypatch):
    root = tmp_path / "music"
    touch(root / "a.mp3")
    lib = build_library(root, tmp_path / "library.db", fake_result, lambda p: b"", version="v1")
    monkeypatch.setattr(lib.db, "finish_scan", lambda *a: (_ for _ in ()).throw(OSError("finish failed")))
    state = scan(lib)
    assert state["state"] == "interrupted"
    assert "finish failed" in state["error"]
    assert lib.db.last_scan()["state"] == "interrupted"
    assert lib.db.progress_count(lib.manager._scan_id) == 1
    restarted = build_library(root, tmp_path / "library.db", fake_result, lambda p: b"", version="v1")
    assert restarted.manager.status()["state"] == "interrupted"


def test_finish_scan_delete_trigger_rolls_back_and_resume_same_manager(tmp_path):
    root = tmp_path / "music"
    touch(root / "a.mp3")
    db_path = tmp_path / "library.db"
    lib = build_library(root, db_path, fake_result, lambda p: b"", version="v1")
    lib.db._run("CREATE TRIGGER fail_progress_delete BEFORE DELETE ON scan_progress BEGIN SELECT RAISE(ABORT, 'delete blocked'); END")
    state = scan(lib)
    assert state["state"] == "interrupted"
    assert lib.db.last_scan()["state"] == "interrupted"
    assert lib.db.progress_count(lib.manager._scan_id) == 1
    assert lib.db.last_scan()["done"] == 1
    lib.db._run("DROP TRIGGER fail_progress_delete")
    lib.manager.resume()
    lib.manager.join(10)
    assert lib.manager.status()["state"] == "done"
    assert lib.manager.status()["done"] == 1


@pytest.mark.parametrize("workers", [1, 2, 3, 4])
def test_parallel_checkpoint_failure_does_not_retry_pending_with_old_counters(tmp_path, monkeypatch, workers):
    import app.library.scanner as scanner_module
    monkeypatch.setattr(scanner_module, "_CHECKPOINT_BATCH_SIZE", 1)
    monkeypatch.setenv("MP3CHECK_SCAN_WORKERS", str(workers))
    root = tmp_path / "music"
    for i in range(6):
        touch(root / f"{i:02d}.mp3")
    lib = build_library(root, tmp_path / "library.db", fake_result, lambda p: b"", version="v1")
    calls = []
    original = lib.db.checkpoint_scan_batch
    def fail_once(scan_id, paths, stats):
        calls.append((list(paths), stats["done"]))
        if len(calls) == 1:
            raise OSError("checkpoint failed")
        return original(scan_id, paths, stats)
    monkeypatch.setattr(lib.db, "checkpoint_scan_batch", fail_once)
    state = scan(lib)
    assert state["state"] == "interrupted"
    assert state["done"] == 0
    assert state["analyzed"] >= 1
    assert lib.db.progress_count(lib.manager._scan_id) == 0
    assert len(calls) == 1
    lib.manager.resume()
    lib.manager.join(10)
    assert lib.manager.status()["state"] == "done"
    assert lib.manager.status()["done"] == 6


def test_both_finalization_and_recovery_fail_then_restart_recovers(tmp_path, monkeypatch):
    root = tmp_path / "music"
    touch(root / "a.mp3")
    db_path = tmp_path / "library.db"
    lib = build_library(root, db_path, fake_result, lambda p: b"", version="v1")
    with monkeypatch.context() as patch:
        patch.setattr(lib.db, "finish_scan", lambda *args: (_ for _ in ()).throw(OSError("finalize failed")))
        patch.setattr(lib.db, "interrupt_scan", lambda *args: (_ for _ in ()).throw(OSError("recovery failed")))
        state = scan(lib)
        scan_id = lib.manager._scan_id
        assert state["state"] == "interrupted"
        assert "finalize failed" in state["error"]
        assert "recovery failed" in state["error"]
        assert lib.db.last_scan()["state"] == "running"
        assert lib.db.progress_count(scan_id) == 1
        from app.library.scanner import ScanError
        with pytest.raises(ScanError, match="no paused or interrupted scan"):
            lib.manager.resume()
    restarted = build_library(root, db_path, fake_result, lambda p: b"", version="v1")
    assert restarted.manager.status()["state"] == "interrupted"
    assert restarted.db.progress_count(scan_id) == 1
    restarted.manager.resume()
    restarted.manager.join(10)
    assert restarted.manager.status()["state"] == "done"
    assert restarted.manager.status()["done"] == 1


def test_session_analyzed_counts_real_work_and_resets_on_resume(tmp_path, monkeypatch):
    root = tmp_path / "music"
    for i in range(3):
        touch(root / f"{i:02d}.mp3")
    monkeypatch.setenv("MP3CHECK_SCAN_WORKERS", "1")
    calls = []
    box = {}
    def analyze(path):
        calls.append(Path(path).name)
        if len(calls) == 1:
            box["manager"].pause()
        return fake_result(path)
    lib = build_library(root, tmp_path / "library.db", analyze, lambda p: b"", version="v1")
    box["manager"] = lib.manager
    first = scan(lib)
    assert first["state"] == "paused"
    assert first["session_analyzed"] == 1
    assert first["analyzed"] == 1
    lib.manager.resume()
    lib.manager.join(10)
    second = lib.manager.status()
    assert second["state"] == "done"
    assert second["session_analyzed"] == 2
    assert second["analyzed"] == 3
    assert calls == ["00.mp3", "01.mp3", "02.mp3"]
    third = scan(lib)
    assert third["session_analyzed"] == 0
    assert third["analyzed"] == 0


def test_disappeared_uncheckpointed_path_is_checkpointed_before_pause(tmp_path, monkeypatch):
    root = tmp_path / "music"
    track = touch(root / "track.mp3")
    lib = build_library(root, tmp_path / "library.db", fake_result, lambda p: b"", version="v1")
    original_open = os.open
    def vanish_on_open(path, flags, *args, **kwargs):
        if Path(path) == track:
            track.unlink()
            lib.manager.pause()
            raise FileNotFoundError("vanished")
        return original_open(path, flags, *args, **kwargs)
    monkeypatch.setattr("app.library.scanner.os.open", vanish_on_open)
    state = scan(lib)
    assert state["state"] == "paused"
    assert state["done"] == 1
    assert lib.db.progress_count(lib.manager._scan_id) == 1
    assert lib.db.is_processed(lib.manager._scan_id, str(track))


def test_interrupted_status_displays_only_durable_percent(tmp_path):
    root = tmp_path / "music"
    touch(root / "track.mp3")
    lib = build_library(root, ":memory:", fake_result, lambda p: b"", version="v1")
    lib.manager._set(state="interrupted", total=10, done=2, session_done=9)
    assert lib.manager.status()["percent"] == 20.0
    lib.manager._set(state="running")
    assert lib.manager.status()["percent"] == 90.0


@pytest.mark.parametrize("workers", [2, 3, 4])
def test_later_checkpoint_failure_preserves_earlier_batch_and_resume(tmp_path, monkeypatch, workers):
    import app.library.scanner as scanner_module
    monkeypatch.setattr(scanner_module, "_CHECKPOINT_BATCH_SIZE", 1)
    monkeypatch.setenv("MP3CHECK_SCAN_WORKERS", str(workers))
    root = tmp_path / "music"
    for i in range(7):
        touch(root / f"{i:02d}.mp3")
    calls = []
    def analyze(path):
        calls.append(Path(path).name)
        return fake_result(path)
    lib = build_library(root, tmp_path / "library.db", analyze, lambda p: b"", version="v1")
    original = lib.db.checkpoint_scan_batch
    count = {"n": 0}
    def fail_second(scan_id, paths, stats):
        count["n"] += 1
        if count["n"] == 2:
            raise OSError("second batch fails")
        return original(scan_id, paths, stats)
    with monkeypatch.context() as patch:
        patch.setattr(lib.db, "checkpoint_scan_batch", fail_second)
        first = scan(lib)
    scan_id = lib.manager._scan_id
    assert first["state"] == "interrupted"
    assert first["done"] == 1
    assert first["analyzed"] >= 1
    assert lib.db.progress_count(scan_id) == 1
    assert lib.db.last_scan()["done"] == 1
    assert count["n"] == 2
    lib.manager.resume()
    lib.manager.join(10)
    final = lib.manager.status()
    assert final["state"] == "done"
    assert final["done"] == 7
    assert 1 <= final["analyzed"] <= 7
    assert len(calls) >= 2


@pytest.mark.parametrize("method", ["checkpoint_scan_batch", "finish_scan", "interrupt_scan"])
def test_failed_begin_does_not_rollback_unowned_transaction(tmp_path, method):
    db = Database(tmp_path / "library.db")
    scan_id = db.start_scan("/music", 1)
    db._conn.execute("BEGIN IMMEDIATE")
    db._conn.execute(
        "INSERT INTO reviews(path,size,mtime_ns,accepted_at) VALUES('/test',1,1,'now')"
    )
    try:
        with pytest.raises(sqlite3.OperationalError, match="within a transaction"):
            if method == "checkpoint_scan_batch":
                db.checkpoint_scan_batch(scan_id, ["/music/a.mp3"], {"done": 1})
            elif method == "finish_scan":
                db.finish_scan(scan_id, "paused", {"done": 1})
            else:
                db.interrupt_scan(scan_id, {"done": 1, "analyzed": 1, "skipped": 0, "errors": 0})
        assert db._conn.in_transaction
        assert db._conn.execute("SELECT COUNT(*) FROM reviews WHERE path='/test'").fetchone()[0] == 1
    finally:
        db._conn.rollback()


@pytest.mark.parametrize("workers", [3, 4])
def test_later_checkpoint_failure_with_two_live_workers(tmp_path, monkeypatch, workers):
    import app.library.scanner as scanner_module
    monkeypatch.setattr(scanner_module, "_CHECKPOINT_BATCH_SIZE", 1)
    monkeypatch.setenv("MP3CHECK_SCAN_WORKERS", str(workers))
    root = tmp_path / "music"
    for i in range(8):
        touch(root / f"{i:02d}.mp3")
    release = threading.Event()
    both_running = threading.Event()
    lock = threading.Lock()
    active = {"n": 0}
    def analyze(path):
        if Path(path).name in ("02.mp3", "03.mp3"):
            with lock:
                active["n"] += 1
                if active["n"] == 2:
                    both_running.set()
            assert release.wait(15), "Workers were not released"
        return fake_result(path)
    lib = build_library(root, tmp_path / "library.db", analyze, lambda p: b"", version="v1")
    original = lib.db.checkpoint_scan_batch
    count = {"n": 0}
    def fail_second(scan_id, paths, stats):
        count["n"] += 1
        if count["n"] == 2:
            try:
                assert both_running.wait(15)
                with lock:
                    assert active["n"] == 2
            finally:
                release.set()
            raise OSError("second checkpoint failed")
        return original(scan_id, paths, stats)
    with monkeypatch.context() as patch:
        patch.setattr(lib.db, "checkpoint_scan_batch", fail_second)
        state = scan(lib)
    assert state["state"] == "interrupted"
    assert state["done"] == 1
    assert lib.db.progress_count(lib.manager._scan_id) == 1
    lib.manager.resume()
    lib.manager.join(10)
    assert lib.manager.status()["state"] == "done"
    assert lib.manager.status()["done"] == 8


def test_failed_run_write_rolls_back_shared_connection(tmp_path):
    db = Database(tmp_path / "library.db")
    with pytest.raises(sqlite3.IntegrityError):
        db._run(
            "INSERT INTO reviews(path,size,mtime_ns,accepted_at) "
            "VALUES('/music/invalid.mp3',NULL,1,'now')"
        )
    assert not db._conn.in_transaction
    db.start_scan("/music", 1)
    db.checkpoint_scan_batch(1, ["/music/a.mp3"], {"done": 1})
    assert db.progress_count(1) == 1


def test_checkpoint_failure_plus_inflight_persistence_failure_stays_resumable(
    tmp_path, monkeypatch
):
    import app.library.scanner as scanner_module

    monkeypatch.setattr(scanner_module, "_CHECKPOINT_BATCH_SIZE", 1)
    monkeypatch.setenv("MP3CHECK_SCAN_WORKERS", "3")
    root = tmp_path / "music"
    for i in range(8):
        touch(root / f"{i:02d}.mp3")

    release = threading.Event()
    both_running = threading.Event()
    lock = threading.Lock()
    active = {"n": 0}

    def analyze(path):
        if Path(path).name in ("02.mp3", "03.mp3"):
            with lock:
                active["n"] += 1
                if active["n"] == 2:
                    both_running.set()
            assert release.wait(15), "Workers were not released"
        return fake_result(path)

    lib = build_library(
        root, tmp_path / "library.db", analyze, lambda p: b"", version="v1"
    )
    original_checkpoint = lib.db.checkpoint_scan_batch
    calls = {"n": 0}

    def fail_second_checkpoint(scan_id, paths, stats):
        calls["n"] += 1
        if calls["n"] == 2:
            try:
                assert both_running.wait(15)
            finally:
                release.set()
            raise OSError("second checkpoint failed")
        return original_checkpoint(scan_id, paths, stats)

    original_save_result = lib.db.save_result
    original_save_error = lib.db.save_error

    def fail_result_for_02(path, *args, **kwargs):
        if Path(path).name == "02.mp3":
            raise sqlite3.OperationalError("simulated result write failure")
        return original_save_result(path, *args, **kwargs)

    def fail_error_for_02(path, *args, **kwargs):
        if Path(path).name == "02.mp3":
            raise sqlite3.OperationalError("simulated error write failure")
        return original_save_error(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(lib.db, "checkpoint_scan_batch", fail_second_checkpoint)
        patch.setattr(lib.db, "save_result", fail_result_for_02)
        patch.setattr(lib.db, "save_error", fail_error_for_02)
        state = scan(lib)

    assert state["state"] == "interrupted"
    assert "simulated error write failure" in state["error"]
    assert lib.db.last_scan()["state"] == "interrupted"
    assert lib.db.progress_count(lib.manager._scan_id) >= 1


def test_scan_status_exposes_performance_metrics(library):
    result = scan(library)

    assert result["state"] == "done"
    performance = result["performance"]
    assert performance["wall_clock_ms"] >= 0
    expected = {
        "inventory", "checkpoint_lookup", "metadata_lookup",
        "audio_analysis", "result_write", "checkpoint_write",
    }
    assert expected <= performance.keys()
    assert performance["inventory"]["calls"] == 1
    assert performance["checkpoint_lookup"]["calls"] == 3
    assert performance["metadata_lookup"]["calls"] == 3
    assert performance["audio_analysis"]["calls"] == 2
    assert performance["result_write"]["calls"] == 3
    assert performance["checkpoint_write"]["calls"] == 1
    for name in expected:
        assert performance[name]["total_ms"] >= 0


def test_performance_measurement_is_thread_safe_and_preserves_exceptions(library):
    manager = library.manager
    workers = 4
    calls_per_worker = 100
    threads = []

    def worker():
        for _ in range(calls_per_worker):
            assert manager._measure("audio_analysis", lambda: 42) == 42

    for _ in range(workers):
        thread = threading.Thread(target=worker)
        threads.append(thread)
        thread.start()
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()

    performance = manager.status()["performance"]
    assert performance["audio_analysis"]["calls"] == workers * calls_per_worker
    assert performance["audio_analysis"]["total_ms"] >= 0

    expected_error = RuntimeError("unchanged exception")
    def fail():
        raise expected_error

    with pytest.raises(RuntimeError) as caught:
        manager._measure("result_write", fail)
    assert caught.value is expected_error
    assert manager.status()["performance"]["result_write"]["calls"] == 1


def test_performance_metrics_reset_for_each_resumed_execution(library, monkeypatch):
    manager = library.manager
    original = manager.analyze_fn

    def pause_after_first(path):
        result = original(path)
        manager.pause()
        return result

    manager.analyze_fn = pause_after_first
    manager.start()
    manager.join(10)
    paused = manager.status()
    assert paused["state"] == "paused"
    assert paused["performance"]["audio_analysis"]["calls"] == 1

    manager.analyze_fn = original
    manager.resume()
    manager.join(10)
    resumed = manager.status()
    assert resumed["state"] == "done"
    # This is the second execution's instrumentation, not a lifetime total.
    assert resumed["performance"]["inventory"]["calls"] == 1
    assert resumed["performance"]["audio_analysis"]["calls"] == 1


@pytest.mark.parametrize("worker_count", [1, 2, 3, 4])
def test_performance_metrics_cover_parallel_worker_counts(tmp_path, monkeypatch, worker_count):
    monkeypatch.setenv("MP3CHECK_SCAN_WORKERS", str(worker_count))
    root = tmp_path / "music"
    for index in range(8):
        touch(root / "album" / f"{index:02}.mp3")

    active = 0
    peak_active = 0
    guard = threading.Lock()

    def analyze(path):
        nonlocal active, peak_active
        with guard:
            active += 1
            peak_active = max(peak_active, active)
        try:
            time.sleep(0.01)
            return fake_result(path)
        finally:
            with guard:
                active -= 1

    lib = build_library(root, ":memory:", analyze, lambda p: b"image", version="v1")
    result = scan(lib)

    assert result["state"] == "done"
    metrics = result["performance"]
    assert metrics["audio_analysis"]["calls"] == 8
    assert metrics["result_write"]["calls"] == 8
    assert metrics["checkpoint_lookup"]["calls"] == 8
    assert metrics["metadata_lookup"]["calls"] == 8
    assert metrics["inventory"]["calls"] == 1
    assert metrics["checkpoint_write"]["calls"] == 1
    assert peak_active <= worker_count
    if worker_count > 1:
        assert peak_active >= 2


def test_performance_metrics_reset_before_scan_enters_running_state(library, monkeypatch):
    manager = library.manager
    assert manager.status()["performance"]["wall_clock_ms"] == 0.0

    # Seed a non-zero idle metric to prove start resets it before publishing
    # the running state or launching the worker thread.
    manager._measure("audio_analysis", lambda: None)
    entered = threading.Event()
    release = threading.Event()

    def held_run(*args):
        entered.set()
        assert release.wait(5)
        with manager._lock:
            manager._perf_finished_ns = time.perf_counter_ns()
            manager._state["state"] = "paused"

    monkeypatch.setattr(manager, "_run", held_run)
    manager.start()
    assert entered.wait(5)
    running = manager.status()
    assert running["state"] == "running"
    assert running["performance"]["audio_analysis"]["calls"] == 0
    assert running["performance"]["wall_clock_ms"] > 0

    release.set()
    manager.join(5)
    assert manager.status()["state"] == "paused"


def test_library_review_filter_includes_legacy_reviewed_rows_and_stale_reviews_are_unreviewed(library, client):
    touch(library.root / "A" / "real.mp3")
    touch(library.root / "A" / "stale-fake.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    rows = {
        row["path"]: row
        for row in client.get("/api/library/files", params={"path": "A"}).json()["items"]
    }
    real = rows["A/real.mp3"]
    stale = rows["A/stale-fake.mp3"]
    real_meta = library.db._all(
        "SELECT path,size,mtime_ns FROM files WHERE id=?", (real["id"],)
    )[0]
    stale_meta = library.db._all(
        "SELECT path,size,mtime_ns FROM files WHERE id=?", (stale["id"],)
    )[0]
    library.db._run(
        "INSERT INTO reviews(path,size,mtime_ns,accepted_at) VALUES(?,?,?,?)",
        (real_meta["path"], real_meta["size"], real_meta["mtime_ns"], "2026-12-22T00:00:00Z"),
    )
    library.db._run(
        "INSERT INTO reviews(path,size,mtime_ns,accepted_at,decision) VALUES(?,?,?,?,?)",
        (stale_meta["path"], stale_meta["size"] + 1, stale_meta["mtime_ns"], "2026-12-22T00:00:00Z", "indeed_transcode"),
    )

    legacy = client.get("/api/library/files", params={"review_decision": "reviewed"})
    unreviewed = client.get(
        "/api/library/files",
        params={"review_decision": "unreviewed", "exclude_review_queue": "true"},
    )
    assert legacy.status_code == 200
    assert legacy.json()["total"] == 1
    assert legacy.json()["items"][0]["path"] == "A/real.mp3"
    assert unreviewed.status_code == 200
    assert unreviewed.json()["total"] == 3
    assert {row["path"] for row in unreviewed.json()["items"]} == {
        "A/fake.mp3", "A/stale-fake.mp3", "B/song.flac"
    }




def test_folder_rollup_keeps_reviewed_inconclusive_out_of_unreviewed_count(library, client):
    touch(library.root / "A" / "uncertain.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    rows = client.get("/api/library/files", params={"path": "A"}).json()["items"]
    uncertain = next(row for row in rows if row["path"] == "A/uncertain.mp3")
    assert uncertain["status"] == "inconclusive"
    assert client.post(
        f"/api/library/files/{uncertain['id']}/accept",
        json={"decision": "not_a_transcode"},
    ).status_code == 200
    folder = next(
        item for item in client.get("/api/library/folders").json()["items"]
        if item["name"] == "A"
    )
    assert folder["inconclusive"] == 0
    assert folder["reviewed_false_positives"] == 1




def test_reviewed_inconclusive_track_keeps_folder_assessment_orange(library, client):
    touch(library.root / "A" / "uncertain.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)

    files = client.get("/api/library/files", params={"path": "A"}).json()["items"]
    inconclusive = next(item for item in files if item["status"] == "inconclusive")
    likely = next(item for item in files if item["status"] == "likely_transcoded")
    for item in (inconclusive, likely):
        response = client.post(
            f"/api/library/files/{item['id']}/accept",
            json={"decision": "not_a_transcode"},
        )
        assert response.status_code == 200

    folder = next(
        item for item in client.get("/api/library/folders").json()["items"]
        if item["name"] == "A"
    )
    assert folder["inconclusive"] == 0
    assert folder["assessment_inconclusive"] == 1
    assert folder["assessment"] == "orange"



def test_album_review_queue_shows_whole_album_context_and_prioritizes_album_wide_patterns(tmp_path):
    db = Database(":memory:")
    root = tmp_path / "music"
    album_wide = root / "Album Wide"
    isolated = root / "Isolated Outlier"
    rows = []
    for index, status in enumerate(
        ["likely_transcoded", "likely_transcoded", "inconclusive", "consistent"]
    ):
        rows.append((str(album_wide / f"{index:02}.mp3"), status))
    for index, status in enumerate(
        ["likely_transcoded"] + ["consistent"] * 9
    ):
        rows.append((str(isolated / f"{index:02}.mp3"), status))
    for path, status in rows:
        db._run(
            "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,vbr) "
            "VALUES(?,?,?,?,?,?,0)",
            (path, 100, 1, "v1", status, "mp3"),
        )

    albums = db.albums_needing_review(str(root))
    assert [album["name"] for album in albums] == ["Album Wide", "Isolated Outlier"]

    wide = albums[0]
    assert wide["tracks"] == 3
    assert wide["total_tracks"] == 4
    assert wide["likely_transcoded"] == 2
    assert wide["inconclusive"] == 1
    assert wide["consistent"] == 1
    assert wide["flagged_percent"] == 75.0

    isolated_result = albums[1]
    assert isolated_result["tracks"] == 1
    assert isolated_result["total_tracks"] == 10
    assert isolated_result["likely_transcoded"] == 1
    assert isolated_result["consistent"] == 9
    assert isolated_result["flagged_percent"] == 10.0


def test_album_review_queue_does_not_count_reviewed_tracks_as_unresolved(tmp_path):
    db = Database(":memory:")
    root = tmp_path / "music"
    album = root / "Album"
    for index, status in enumerate(["likely_transcoded", "consistent"]):
        db._run(
            "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,vbr) "
            "VALUES(?,?,?,?,?,?,0)",
            (str(album / f"{index:02}.mp3"), 100, 1, "v1", status, "mp3"),
        )
    suspect_id = db._all(
        "SELECT id FROM files WHERE path=?", (str(album / "00.mp3"),)
    )[0]["id"]
    assert db.accept_file(suspect_id, "not_a_transcode") is True
    assert db.albums_needing_review(str(root)) == []


def test_album_review_queue_keeps_partly_reviewed_album_and_counts_full_denominator(tmp_path):
    db = Database(":memory:")
    root = tmp_path / "music"
    album = root / "Album"
    for index, status in enumerate(["likely_transcoded", "inconclusive"]):
        db._run(
            "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,vbr) "
            "VALUES(?,?,?,?,?,?,0)",
            (str(album / f"{index:02}.mp3"), 100, 1, "v1", status, "mp3"),
        )
    reviewed_id = db._all(
        "SELECT id FROM files WHERE path=?", (str(album / "00.mp3"),)
    )[0]["id"]
    assert db.accept_file(reviewed_id, "not_a_transcode") is True
    queued = db.albums_needing_review(str(root))
    assert len(queued) == 1
    item = queued[0]
    assert item["tracks"] == 1
    assert item["total_tracks"] == 2
    assert item["reviewed"] == 1
    assert item["flagged_percent"] == 50.0


def test_album_review_queue_counts_failed_and_pending_files_in_denominator(tmp_path):
    db = Database(":memory:")
    root = tmp_path / "music"
    album = root / "Album"
    for index, status in enumerate(["likely_transcoded", "error", "not_analyzed", "consistent"]):
        db._run(
            "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,vbr) "
            "VALUES(?,?,?,?,?,?,0)",
            (str(album / f"{index:02}.mp3"), 100, 1, "v1", status, "mp3"),
        )
    item = db.albums_needing_review(str(root))[0]
    assert item["tracks"] == 1 and item["total_tracks"] == 4
    assert item["likely_transcoded"] == 1
    assert item["flagged_percent"] == 25.0
    assert item["error"] == 1 and item["not_analyzed"] == 1
    assert item["analysis_coverage_percent"] == 50.0


def test_album_review_queue_includes_paths_with_unicode_above_bmp(tmp_path):
    db = Database(":memory:")
    root = tmp_path / "music"
    album = root / "🎵 Album"
    db._run(
        "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,vbr) "
        "VALUES(?,?,?,?,?,?,0)",
        (str(album / "track.mp3"), 100, 1, "v1", "likely_transcoded", "mp3"),
    )
    queued = db.albums_needing_review(str(root))
    assert len(queued) == 1 and queued[0]["name"] == "🎵 Album"


def test_album_review_queue_sorts_by_unrounded_flagged_ratio(tmp_path):
    db = Database(":memory:")
    root = tmp_path / "music"
    for name, flagged, total in [("Lower", 43, 93), ("Higher", 37, 80)]:
        album = root / name
        for index in range(total):
            status = "likely_transcoded" if index < flagged else "consistent"
            db._run(
                "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,vbr) "
                "VALUES(?,?,?,?,?,?,0)",
                (str(album / f"{index:03}.mp3"), 100, 1, "v1", status, "mp3"),
            )
    queued = db.albums_needing_review(str(root))
    assert [item["name"] for item in queued] == ["Higher", "Lower"]




def test_album_review_context_does_not_count_nested_disc_tracks_twice(library, client):
    touch(library.root / "Album" / "fake.mp3")
    touch(library.root / "Album" / "consistent.mp3")
    touch(library.root / "Album" / "Disc 1" / "nested_fake.mp3")
    touch(library.root / "Album" / "Disc 1" / "nested_consistent.mp3")
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)

    albums = {
        Path(item["path"]).relative_to(library.root).as_posix(): item
        for item in library.db.albums_needing_review(str(library.root))
    }

    album = albums["Album"]
    disc = albums["Album/Disc 1"]
    assert (album["tracks"], album["likely_transcoded"], album["total_tracks"], album["consistent"]) == (1, 1, 2, 1)
    assert (disc["tracks"], disc["likely_transcoded"], disc["total_tracks"], disc["consistent"]) == (1, 1, 2, 1)



def test_likely_transcoded_mp3s_are_replacement_candidates_regardless_of_bitrate(tmp_path):
    db = Database(":memory:")
    root = tmp_path / "music"
    album = root / "Artist" / "Album"
    rows = [
        ("low128.mp3", "consistent", 128),
        ("suspect192.mp3", "likely_transcoded", 192),
        ("suspect320.mp3", "likely_transcoded", 320),
        ("uncertain160.mp3", "inconclusive", 160),
        ("reviewed160.mp3", "inconclusive", 160),
        ("confirmed160.mp3", "inconclusive", 160),
    ]
    for name, status, bitrate in rows:
        db._run(
            "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,vbr,reported_kbps) "
            "VALUES(?,?,?,?,?,?,0,?)",
            (str(album / name), 100, 1, "v1", status, "mp3", bitrate),
        )
    reviewed_id = db._all(
        "SELECT id FROM files WHERE path=?", (str(album / "reviewed160.mp3"),)
    )[0]["id"]
    assert db.accept_file(reviewed_id, "not_a_transcode") is True
    confirmed_id = db._all(
        "SELECT id FROM files WHERE path=?", (str(album / "confirmed160.mp3"),)
    )[0]["id"]
    assert db.accept_file(confirmed_id, "indeed_transcode") is True

    queued = db.albums_needing_review(str(root), include_details=False)
    assert len(queued) == 1
    assert queued[0]["tracks"] == 3
    assert queued[0]["likely_transcoded"] == 2
    assert queued[0]["inconclusive"] == 1
    assert queued[0]["automatic_likely_transcoded"] == 2

    transcode_rows, total = db.list_files(transcodes_only=True, limit=None)
    transcode_paths = {row["path"] for row in transcode_rows}
    assert total == 3
    assert str(album / "suspect192.mp3") in transcode_paths
    assert str(album / "suspect320.mp3") in transcode_paths
    assert str(album / "low128.mp3") not in transcode_paths
    assert str(album / "uncertain160.mp3") not in transcode_paths
    assert str(album / "reviewed160.mp3") not in transcode_paths
    assert str(album / "confirmed160.mp3") in transcode_paths

    folders = db.folder_children(str(root) + "/")
    artist = next(item for item in folders if item["name"] == "Artist")
    assert artist["automatic_likely_transcoded"] == 2
    assert artist["suspect"] == 2

    counts = db.counts()
    assert counts["likely_transcoded"] == 2
    assert counts["reviewed_false_positive"] == 1
    assert counts["confirmed_transcode"] == 1



def test_low_bitrate_mp3_candidate_is_exposed_to_file_api(library, client):
    path = library.root / "A" / "low-bitrate.mp3"
    touch(path)
    assert scan(library)["state"] == "done"
    stat = path.stat()
    library.db.save_result(
        str(path), stat.st_size, stat.st_mtime_ns, "v1",
        {**fake_result(str(path)), "status": "likely_transcoded", "claimed_kbps": 128,
         "estimated_kbps": None, "codec": "mp3", "vbr": False},
    )
    response = client.get("/api/library/files", params={"transcodes_only": "true"})
    assert response.status_code == 200
    item = next(x for x in response.json()["items"] if x["path"].endswith("low-bitrate.mp3"))
    assert item["automatic_replacement_candidate"] is True



def test_album_queue_excludes_legacy_reviewed_tracks_from_replacement_details(tmp_path):
    db = Database(":memory:")
    root = tmp_path / "music"
    album = root / "Artist" / "Album"
    legacy = album / "legacy-reviewed.mp3"
    unresolved = album / "unresolved.mp3"

    for path in (legacy, unresolved):
        db._run(
            "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,vbr,reported_kbps,spectral_profile_kbps) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (str(path), 100, 1, "v1", "likely_transcoded", "mp3", 0, 192, 128),
        )
    db._run(
        "INSERT INTO reviews(path,size,mtime_ns,accepted_at,decision) VALUES(?,?,?,?,?)",
        (str(legacy), 100, 1, "2026-12-23T00:00:00Z", "reviewed"),
    )

    queued = db.albums_needing_review(str(root))
    assert len(queued) == 1
    item = queued[0]
    assert item["tracks"] == 1
    assert item["automatic_likely_transcoded"] == 1
    assert [track["path"] for track in item["replacement_tracks"]] == [str(unresolved)]
    assert {track["path"] for track in item["suspicious_tracks"]} == {
        str(legacy), str(unresolved)
    }

def test_album_queue_includes_album_with_only_automatic_replacement_candidates(tmp_path):
    db = Database(":memory:")
    root = tmp_path / "music"
    album = root / "Artist" / "Album"
    path = album / "track-192.mp3"
    db._run(
        "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,vbr,reported_kbps,spectral_profile_kbps) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (str(path), 100, 1, "v1", "likely_transcoded", "mp3", 0, 192, 128),
    )

    queued = db.albums_needing_review(str(root))
    assert len(queued) == 1
    item = queued[0]
    assert item["tracks"] == 1
    assert item["likely_transcoded"] == 1
    assert item["automatic_likely_transcoded"] == 1
    assert item["inconclusive"] == 0
    assert item["flagged_percent"] == 100.0
    assert item["replacement_tracks"][0]["reported_kbps"] == 192
    assert item["replacement_tracks"][0]["spectral_profile_kbps"] == 128
    assert [track["path"] for track in item["suspicious_tracks"]] == [str(path)]

    rows, total = db.list_files(transcodes_only=True, limit=None)
    assert total == 1
    assert rows[0]["path"] == str(path)
    assert db.count_folder_review_candidates(str(album)) == 1


def test_review_only_assessments_are_excluded_from_all_folder_bulk_actions(library):
    folder = library.root / "ReviewOnly"
    reject_folder = library.root / "ReviewOnlyReject"
    eligible = folder / "eligible.mp3"
    review_only = folder / "review-only.mp3"
    reject_only = reject_folder / "review-only.mp3"
    for path, marker in (
        (eligible, "{}"),
        (review_only, '{"bulk_confirmation_eligible": false}'),
        (reject_only, '{"bulk_confirmation_eligible": false}'),
    ):
        library.db._run(
            "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,vbr,reported_kbps,result_json) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (str(path), 100, 1, "v1", "inconclusive", "mp3", 0, 320, marker),
        )

    assert library.db.count_folder_review_candidates(str(folder)) == 1
    assert library.db.accept_folder_transcodes(str(folder)) == 1
    reviews = {
        row["path"]: row["decision"]
        for row in library.db._all("SELECT path,decision FROM reviews")
    }
    assert reviews == {str(eligible): "indeed_transcode"}
    assert library.db.count_folder_review_candidates(str(folder)) == 0

    # Review-only candidates also remain untouched by folder-level false-positive
    # decisions; they require an explicit per-file human decision.
    assert library.db.review_folder_unreviewed(
        str(reject_folder), "not_a_transcode"
    ) == 0
    reject_id = library.db._all(
        "SELECT id FROM files WHERE path=?", (str(reject_only),)
    )[0]["id"]
    assert library.db.accept_file(reject_id, "indeed_transcode") is True



def test_album_bulk_review_count_excludes_review_only_tracks_but_keeps_them_visible(library):
    album = library.root / "Mixed Album"
    eligible = album / "eligible.mp3"
    review_only = album / "review-only.mp3"
    for path, result_json in (
        (eligible, "{}"),
        (review_only, '{"bulk_confirmation_eligible": false}'),
    ):
        library.db._run(
            "INSERT INTO files(path,size,mtime_ns,analyzer_version,status,codec,vbr,reported_kbps,result_json) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (str(path), 100, 1, "v1", "inconclusive", "mp3", 0, 320, result_json),
        )

    albums = library.db.albums_needing_review(str(library.root), include_details=True)
    summary = next(item for item in albums if item["path"] == str(album))

    assert summary["tracks"] == 2
    assert summary["inconclusive"] == 2
    assert summary["bulk_review_tracks"] == 1
    assert {track["name"] for track in summary["suspicious_tracks"]} == {
        "eligible.mp3", "review-only.mp3"
    }
