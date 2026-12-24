from pathlib import Path

from app.library.database import Database


def _result(status="consistent"):
    return {
        "status": status,
        "claimed_kbps": 320,
        "estimated_kbps": None,
        "cutoff_hz": 20000,
        "codec": "mp3",
        "vbr": False,
        "sample_rate": 44100,
        "duration": 12.0,
    }


def test_outdated_count_and_folder_selection_exclude_pending_lossless(tmp_path):
    db = Database(tmp_path / "library.db")
    old = "old-version"
    current = "new-version"
    db.save_result("/music/a.mp3", 100, 1, old, _result())
    db.save_result("/music/album/b.mp3", 100, 1, old, _result("inconclusive"))
    db.save_pending_lossless("/music/album/c.flac", 100, 1, old)

    assert db.outdated_count(current) == 2
    assert [r["path"] for r in db.outdated_files(current, "/music/album")] == [
        "/music/album/b.mp3"
    ]


def test_reanalysis_queue_is_persistent_and_keeps_manual_review(tmp_path):
    path = tmp_path / "library.db"
    db = Database(path)
    db.save_result("/music/a.mp3", 100, 1, "old-version", _result("inconclusive"))
    row = db._all("SELECT id FROM files WHERE path=?", ("/music/a.mp3",))[0]
    assert db.accept_file(row["id"], "not_a_transcode")

    queued = db.outdated_files("new-version")
    run_id = db.start_reanalysis("new-version", "/music", queued)
    pending = db.reanalysis_pending(run_id)
    assert len(pending) == 1
    assert pending[0]["path"] == "/music/a.mp3"

    db.save_result("/music/a.mp3", 100, 1, "new-version", _result("consistent"))
    db.finish_reanalysis_item(run_id, pending[0]["file_id"], "success")
    db.finish_reanalysis(run_id, "paused")

    reopened = Database(path)
    saved = reopened.reanalysis_run(run_id)
    assert saved["state"] == "paused"
    assert saved["done"] == 1
    assert reopened.reanalysis_pending(run_id) == []
    reviewed = reopened.get(row["id"])
    assert reviewed["review_decision"] == "not_a_transcode"


def test_reanalysis_run_can_be_resumed_without_requeueing_completed_files(tmp_path):
    db = Database(tmp_path / "library.db")
    for name in ("one.mp3", "two.mp3"):
        db.save_result(f"/music/{name}", 100, 1, "old-version", _result())
    run_id = db.start_reanalysis("new-version", "/music", db.outdated_files("new-version"))
    first = db.reanalysis_pending(run_id)[0]
    db.finish_reanalysis_item(run_id, first["file_id"], "success")
    db.finish_reanalysis(run_id, "interrupted")
    db.resume_reanalysis(run_id)

    remaining = db.reanalysis_pending(run_id)
    assert len(remaining) == 1
    assert remaining[0]["path"] != first["path"]
    assert db.reanalysis_run(run_id)["state"] == "running"


def test_outdated_count_includes_null_status_but_excludes_pending_lossless(tmp_path):
    db = Database(tmp_path / "library.db")
    db._run(
        "INSERT INTO files(path,size,mtime_ns,analyzer_version,status) VALUES(?,?,?,?,?)",
        ("/music/unknown.mp3", 10, 1, None, None),
    )
    db.save_pending_lossless("/music/pending.flac", 10, 1, "old-version")
    assert db.outdated_count("current") == 1
    assert [r["path"] for r in db.outdated_files("current")] == ["/music/unknown.mp3"]


def test_stopping_paused_reanalysis_is_terminal(tmp_path):
    from types import SimpleNamespace
    from app.library.reanalysis import ReanalysisManager

    db = Database(tmp_path / "library.db")
    db.save_result("/music/a.mp3", 100, 1, "old-version", _result())
    run_id = db.start_reanalysis("new-version", "/music", db.outdated_files("new-version"))
    db.finish_reanalysis(run_id, "paused")

    manager = ReanalysisManager(db, SimpleNamespace(), tmp_path, lambda path: _result(), lambda: "new-version")
    assert manager.cancel()["state"] == "stopped"
    assert db.latest_active_reanalysis() is None


def test_new_reanalysis_is_rejected_while_previous_queue_is_paused(tmp_path):
    import threading
    from types import SimpleNamespace
    import pytest
    from app.library.reanalysis import ReanalysisManager
    from app.library.scanner import ScanBusy

    db = Database(tmp_path / "library.db")
    db.save_result("/music/a.mp3", 100, 1, "old-version", _result())
    run_id = db.start_reanalysis("new-version", "/music", db.outdated_files("new-version"))
    db.finish_reanalysis(run_id, "paused")
    scanner = SimpleNamespace(
        _operation_lock=threading.Lock(), _lock=threading.RLock(),
        _state={"state": "done"}, _thread=None, db=db,
    )
    manager = ReanalysisManager(db, scanner, tmp_path, lambda path: _result(), lambda: "new-version")
    with pytest.raises(ScanBusy):
        manager.start()
    assert db.latest_active_reanalysis()["id"] == run_id


def test_reanalysis_uses_open_descriptor_and_preserves_review(tmp_path):
    import threading
    from types import SimpleNamespace
    from app.library.reanalysis import ReanalysisManager

    root = tmp_path / "music"
    root.mkdir()
    track = root / "track.mp3"
    track.write_bytes(b"test audio bytes")
    db = Database(tmp_path / "library.db")
    db.save_result(str(track), track.stat().st_size, track.stat().st_mtime_ns,
                   "old-version", _result("inconclusive"))
    row = db._all("SELECT id FROM files WHERE path=?", (str(track),))[0]
    assert db.accept_file(row["id"], "not_a_transcode")

    unrelated_missing = root / "unrelated-removed.mp3"
    db.save_result(str(unrelated_missing), 100, 1, "old-version", _result("inconclusive"))
    unrelated_row = db._all("SELECT id FROM files WHERE path=?", (str(unrelated_missing),))[0]
    assert db.accept_file(unrelated_row["id"], "not_a_transcode")

    scanner = SimpleNamespace(
        _operation_lock=threading.Lock(), _lock=threading.RLock(),
        _state={"state": "done"}, _thread=None, db=db,
    )
    seen = []
    def analyze(path):
        assert str(path).startswith("/proc/") and "/fd/" in str(path)
        seen.append(Path(path).read_bytes())
        return _result("consistent")

    manager = ReanalysisManager(db, scanner, root, analyze, lambda: "new-version")
    manager.start(file_id=row["id"])
    manager._thread.join(timeout=5)

    assert not manager._thread.is_alive()
    assert manager.status()["state"] == "done"
    assert seen == [b"test audio bytes"]
    refreshed = db.get(row["id"])
    from app.library.scanner import ANALYZER_REVISION
    assert refreshed["analyzer_revision"] == ANALYZER_REVISION
    assert refreshed["analyzer_version"] == "new-version"
    assert refreshed["review_decision"] == "not_a_transcode"
    assert db.get(unrelated_row["id"])["review_decision"] == "not_a_transcode"


def test_reanalysis_skips_path_replaced_during_analysis(tmp_path):
    import threading
    from types import SimpleNamespace
    from app.library.reanalysis import ReanalysisManager

    root = tmp_path / "music"
    root.mkdir()
    track = root / "track.mp3"
    track.write_bytes(b"original")
    db = Database(tmp_path / "library.db")
    db.save_result(str(track), track.stat().st_size, track.stat().st_mtime_ns,
                   "old-version", _result("inconclusive"))
    row = db._all("SELECT id FROM files WHERE path=?", (str(track),))[0]
    scanner = SimpleNamespace(
        _operation_lock=threading.Lock(), _lock=threading.RLock(),
        _state={"state": "done"}, _thread=None, db=db,
    )
    def analyze(descriptor):
        track.unlink()
        track.write_bytes(b"replacement")
        return _result("consistent")

    manager = ReanalysisManager(db, scanner, root, analyze, lambda: "new-version")
    manager.start(file_id=row["id"])
    manager._thread.join(timeout=5)
    assert not manager._thread.is_alive()
    assert manager.status()["skipped"] == 1
    assert db.get(row["id"])["analyzer_version"] == "old-version"


def test_completed_outdated_reanalysis_prunes_missing_files_and_reviews_only_in_scope(tmp_path):
    import threading
    from types import SimpleNamespace
    from app.library.reanalysis import ReanalysisManager
    from app.library.scanner import ANALYZER_REVISION

    root = tmp_path / "music"
    root.mkdir()
    present = root / "present.mp3"
    present.write_bytes(b"still here")
    missing = root / "removed.mp3"
    outside = tmp_path / "outside.mp3"
    outside.write_bytes(b"outside target")

    db = Database(tmp_path / "library.db")
    db.save_result(str(missing), 100, 1, "old-version", _result("inconclusive"), ANALYZER_REVISION)
    missing_row = db._all("SELECT id FROM files WHERE path=?", (str(missing),))[0]
    assert db.accept_file(missing_row["id"], "not_a_transcode")
    orphan_review = root / "orphan-review.mp3"
    db._run(
        "INSERT INTO reviews(path,size,mtime_ns,accepted_at,decision) VALUES(?,?,?,?,?)",
        (str(orphan_review), 100, 1, "2026-12-24T00:00:00Z", "not_a_transcode"),
    )

    # Make this a genuinely outdated, existing queue item so the analyzer
    # runs before scope reconciliation.
    db.save_result(str(present), present.stat().st_size, present.stat().st_mtime_ns,
                   "old-version", _result("inconclusive"), ANALYZER_REVISION)
    present_row = db._all("SELECT id FROM files WHERE path=?", (str(present),))[0]
    assert db.accept_file(present_row["id"], "not_a_transcode")

    db.save_result(str(outside), outside.stat().st_size, outside.stat().st_mtime_ns,
                   "old-version", _result("inconclusive"), ANALYZER_REVISION)
    outside_row = db._all("SELECT id FROM files WHERE path=?", (str(outside),))[0]
    assert db.accept_file(outside_row["id"], "not_a_transcode")

    scanner = SimpleNamespace(
        _operation_lock=threading.Lock(), _lock=threading.RLock(),
        _state={"state": "done"}, _thread=None, db=db,
    )
    analyzed = []
    def analyze(path):
        analyzed.append(path)
        return _result()

    manager = ReanalysisManager(db, scanner, root, analyze, lambda: "new-version")
    manager.start()
    manager._thread.join(timeout=5)

    assert not manager._thread.is_alive()
    assert manager.status()["state"] == "done"
    assert manager.status()["analyzed"] == 1
    assert len(analyzed) == 1
    assert db.get(missing_row["id"]) is None
    assert db._all("SELECT path FROM reviews WHERE path=?", (str(missing),)) == []
    assert db._all("SELECT path FROM reviews WHERE path=?", (str(orphan_review),)) == []
    assert db.get(present_row["id"])["review_decision"] == "not_a_transcode"
    assert db.get(outside_row["id"])["review_decision"] == "not_a_transcode"



def test_reanalysis_prunes_symlink_files_and_paths_below_symlink_directories(tmp_path):
    import pytest
    from types import SimpleNamespace
    from app.library.reanalysis import ReanalysisManager
    from app.library.scanner import ANALYZER_REVISION

    root = tmp_path / "music"
    root.mkdir()
    present = root / "present.mp3"
    present.write_bytes(b"real library audio")
    outside = tmp_path / "outside"
    outside.mkdir()
    external_track = outside / "external.mp3"
    external_track.write_bytes(b"outside audio")

    directory_link = root / "linked-directory"
    file_link = root / "linked-file.mp3"
    try:
        directory_link.symlink_to(outside, target_is_directory=True)
        file_link.symlink_to(external_track)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks are not supported on this platform")

    db = Database(tmp_path / "library.db")
    indexed_paths = [directory_link / "external.mp3", file_link]
    indexed_ids = []
    for path in indexed_paths:
        db.save_result(str(path), external_track.stat().st_size,
                       external_track.stat().st_mtime_ns, "old-version",
                       _result("inconclusive"), ANALYZER_REVISION)
        row = db._all("SELECT id FROM files WHERE path=?", (str(path),))[0]
        indexed_ids.append(row["id"])
        assert db.accept_file(row["id"], "not_a_transcode")

    manager = ReanalysisManager(db, SimpleNamespace(), root, lambda path: _result(), lambda: "new-version")
    assert manager._prune_missing(str(root)) == 2
    for file_id in indexed_ids:
        assert db.get(file_id) is None
    for path in indexed_paths:
        assert db._all("SELECT path FROM reviews WHERE path=?", (str(path),)) == []


def test_reanalysis_does_not_prune_when_an_analysis_has_errors(tmp_path):
    import threading
    from types import SimpleNamespace
    from app.library.reanalysis import ReanalysisManager
    from app.library.scanner import ANALYZER_REVISION

    root = tmp_path / "music"
    root.mkdir()
    broken = root / "broken.mp3"
    broken.write_bytes(b"cannot analyze")
    missing = root / "removed.mp3"

    db = Database(tmp_path / "library.db")
    db.save_result(str(broken), broken.stat().st_size, broken.stat().st_mtime_ns,
                   "old-version", _result("inconclusive"), ANALYZER_REVISION)
    db.save_result(str(missing), 100, 1, "old-version", _result("inconclusive"), ANALYZER_REVISION)
    missing_row = db._all("SELECT id FROM files WHERE path=?", (str(missing),))[0]
    assert db.accept_file(missing_row["id"], "not_a_transcode")

    scanner = SimpleNamespace(
        _operation_lock=threading.Lock(), _lock=threading.RLock(),
        _state={"state": "done"}, _thread=None, db=db,
    )
    def fail_analysis(path):
        raise RuntimeError("simulated analyzer failure")

    manager = ReanalysisManager(db, scanner, root, fail_analysis, lambda: "new-version")
    manager.start()
    manager._thread.join(timeout=5)

    assert not manager._thread.is_alive()
    assert manager.status()["state"] == "done"
    assert manager.status()["errors"] == 1
    assert db.get(missing_row["id"]) is not None
    assert db._all("SELECT path FROM reviews WHERE path=?", (str(missing),))


def test_paused_reanalysis_keeps_missing_file_and_review_records(tmp_path):
    import threading
    from types import SimpleNamespace
    from app.library.reanalysis import ReanalysisManager
    from app.library.scanner import ANALYZER_REVISION

    root = tmp_path / "music"
    root.mkdir()
    (root / "present.mp3").write_bytes(b"mount is available")
    missing = root / "removed.mp3"
    db = Database(tmp_path / "library.db")
    db.save_result(str(missing), 100, 1, "old-version",
                   _result("inconclusive"), ANALYZER_REVISION)
    row = db._all("SELECT id FROM files WHERE path=?", (str(missing),))[0]
    assert db.accept_file(row["id"], "not_a_transcode")
    run_id = db.start_reanalysis(
        "new-version", str(root), db.outdated_files("new-version", str(root)),
        reconcile_missing=True,
    )
    scanner = SimpleNamespace(
        _operation_lock=threading.Lock(), _lock=threading.RLock(),
        _state={"state": "done"}, _thread=None, db=db,
    )
    manager = ReanalysisManager(db, scanner, root, lambda path: _result(), lambda: "new-version")
    manager._pause.set()
    assert scanner._operation_lock.acquire(blocking=False)
    manager._run(run_id)

    assert manager.status()["state"] == "paused"
    assert db.get(row["id"]) is not None
    assert db._all("SELECT path FROM reviews WHERE path=?", (str(missing),))



def test_all_outdated_reconciles_missing_files_when_reanalysis_queue_is_empty(tmp_path):
    import threading
    from types import SimpleNamespace
    from app.library.reanalysis import ReanalysisManager
    from app.library.scanner import ANALYZER_REVISION

    root = tmp_path / "music"
    root.mkdir()
    present = root / "present.mp3"
    present.write_bytes(b"present")
    missing = root / "removed.mp3"
    db = Database(tmp_path / "library.db")
    db.save_result(str(present), present.stat().st_size, present.stat().st_mtime_ns,
                   "current-version", _result(), ANALYZER_REVISION)
    db.save_result(str(missing), 100, 1, "current-version", _result("inconclusive"), ANALYZER_REVISION)
    missing_row = db._all("SELECT id FROM files WHERE path=?", (str(missing),))[0]
    assert db.accept_file(missing_row["id"], "not_a_transcode")
    assert db.outdated_files("current-version", str(root), revision=ANALYZER_REVISION) == []

    scanner = SimpleNamespace(
        _operation_lock=threading.Lock(), _lock=threading.RLock(),
        _state={"state": "done"}, _thread=None, db=db,
    )
    manager = ReanalysisManager(db, scanner, root, lambda path: _result(), lambda: "current-version")
    manager.start()
    manager._thread.join(timeout=5)

    assert not manager._thread.is_alive()
    assert manager.status()["state"] == "done"
    assert db.get(missing_row["id"]) is None
    assert db._all("SELECT path FROM reviews WHERE path=?", (str(missing),)) == []
    assert db._all("SELECT path FROM files WHERE path=?", (str(present),))


def test_reanalysis_cleanup_refuses_to_prune_when_library_is_empty(tmp_path):
    import pytest
    from types import SimpleNamespace
    from app.library.reanalysis import ReanalysisManager
    from app.library.scanner import ScanError

    root = tmp_path / "music"
    root.mkdir()
    db = Database(tmp_path / "library.db")
    db.save_result(str(root / "missing.mp3"), 100, 1, "old-version", _result("inconclusive"))
    manager = ReanalysisManager(db, SimpleNamespace(), root, lambda path: _result(), lambda: "new-version")

    with pytest.raises(ScanError, match="empty or unavailable"):
        manager._prune_missing(str(root))
    rows = db._all("SELECT path FROM files")
    assert len(rows) == 1
    assert rows[0]["path"] == str(root / "missing.mp3")


def test_reanalysis_rejects_fifo_without_blocking(tmp_path):
    import os
    import threading
    from types import SimpleNamespace
    from app.library.reanalysis import ReanalysisManager

    root = tmp_path / "music"
    root.mkdir()
    fifo = root / "pipe.mp3"
    os.mkfifo(fifo)
    db = Database(tmp_path / "library.db")
    db.save_result(str(fifo), 0, fifo.lstat().st_mtime_ns,
                   "old-version", _result("inconclusive"))
    row = db._all("SELECT id FROM files WHERE path=?", (str(fifo),))[0]
    scanner = SimpleNamespace(
        _operation_lock=threading.Lock(), _lock=threading.RLock(),
        _state={"state": "done"}, _thread=None, db=db,
    )
    analyzed = []
    manager = ReanalysisManager(db, scanner, root, lambda path: analyzed.append(path) or _result(), lambda: "new-version")
    manager.start()
    manager._thread.join(timeout=5)
    assert not manager._thread.is_alive()
    assert manager.status()["skipped"] == 1
    assert analyzed == []
