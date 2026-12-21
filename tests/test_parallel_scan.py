import json
import threading
import time
from pathlib import Path

from app.library import build_library


def _touch(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"test audio placeholder")
    return path


def _result(path):
    return {
        "status": "consistent",
        "claimed_kbps": 320,
        "estimated_kbps": 320,
        "cutoff_hz": 20100,
        "codec": "mp3",
        "vbr": False,
        "sample_rate": 44100,
        "duration": 30.0,
        "explanation": f"analysed {Path(path).name}",
        "findings": [],
    }


def test_parallel_scan_runs_multiple_analyzers_but_keeps_database_writes_on_coordinator(
    monkeypatch, tmp_path
):
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps({"theme": "system", "advanced_mode": False, "max_workers": 3})
    )
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))

    root = tmp_path / "music"
    for index in range(8):
        _touch(root / "artist" / f"{index:02d}.mp3")

    active = 0
    maximum_active = 0
    lock = threading.Lock()
    all_workers_started = threading.Barrier(3)
    analysis_threads = set()
    database_threads = []
    calls = 0

    def analyze(path):
        nonlocal active, maximum_active, calls
        with lock:
            calls += 1
            call_number = calls
            active += 1
            maximum_active = max(maximum_active, active)
            analysis_threads.add(threading.current_thread().name)
        if call_number <= 3:
            all_workers_started.wait(timeout=5)
        time.sleep(0.06)
        with lock:
            active -= 1
        return _result(path)

    library = build_library(root, tmp_path / "library.db", analyze, lambda path: b"", version="test")
    original_run = library.db._run

    def database_write(sql, args=()):
        database_threads.append(threading.current_thread().name)
        return original_run(sql, args)

    # Database._run is the common commit path for scanner writes (results,
    # errors, pending-lossless rows, checkpoints and scan state).
    library.db._run = database_write
    library.manager.start()
    library.manager.join(10)

    status = library.manager.status()
    assert status["state"] == "done"
    assert status["analyzed"] == 8
    assert maximum_active == 3
    assert len(analysis_threads) >= 2
    assert database_threads
    assert all(not name.startswith("mp3check-analysis") for name in database_threads)
    assert len(library.db.list_files()[0]) == 8


def test_scan_defaults_to_one_worker_when_setting_is_missing(monkeypatch, tmp_path):
    monkeypatch.delenv("MP3CHECK_SETTINGS", raising=False)
    monkeypatch.setenv("MP3CHECK_DB", str(tmp_path / "mp3check.db"))

    root = tmp_path / "music"
    for index in range(4):
        _touch(root / f"{index:02d}.mp3")

    active = 0
    maximum_active = 0
    lock = threading.Lock()

    def analyze(path):
        nonlocal active, maximum_active
        with lock:
            active += 1
            maximum_active = max(maximum_active, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return _result(path)

    library = build_library(root, tmp_path / "library.db", analyze, lambda path: b"", version="test")
    library.manager.start()
    library.manager.join(10)

    assert library.manager.status()["state"] == "done"
    assert maximum_active == 1


def test_pause_drains_in_flight_workers_and_resume_finishes_without_losing_results(
    monkeypatch, tmp_path
):
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps({"theme": "system", "advanced_mode": False, "max_workers": 3})
    )
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))

    root = tmp_path / "music"
    for index in range(8):
        _touch(root / f"{index:02d}.mp3")

    library_box = {}
    calls = []
    lock = threading.Lock()
    pause_requested = threading.Event()

    def analyze(path):
        with lock:
            calls.append(Path(path).name)
            first = len(calls) == 1
        if first:
            library_box["library"].manager.pause()
            pause_requested.set()
        time.sleep(0.04)
        return _result(path)

    library = build_library(root, tmp_path / "library.db", analyze, lambda path: b"", version="test")
    library_box["library"] = library
    library.manager.start()
    library.manager.join(10)

    paused = library.manager.status()
    assert pause_requested.is_set()
    assert paused["state"] == "paused"
    assert paused["analyzed"] == len(calls)
    assert 0 < paused["analyzed"] < 8

    library.manager.resume()
    library.manager.join(10)

    finished = library.manager.status()
    assert finished["state"] == "done"
    assert finished["analyzed"] == 8
    assert len(calls) == 8
    assert len(library.db.list_files()[0]) == 8



def test_worker_count_is_snapshotted_before_scan_thread_starts(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps({"theme": "system", "advanced_mode": False, "max_workers": 3})
    )
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))

    root = tmp_path / "music"
    _touch(root / "01.mp3")
    library = build_library(root, tmp_path / "library.db", lambda path: _result(path),
                            lambda path: b"", version="test")

    entered = threading.Event()
    release = threading.Event()
    captured = []
    original_run = library.manager._run

    def delayed_run(target, scan_id, mode, worker_count):
        captured.append(worker_count)
        entered.set()
        assert release.wait(5)
        return original_run(target, scan_id, mode, worker_count)

    library.manager._run = delayed_run
    library.manager.start()
    assert entered.wait(5)

    from app.settings import write_settings
    write_settings({"theme": "system", "advanced_mode": False, "max_workers": 1})
    release.set()
    library.manager.join(10)

    assert captured == [3]
    assert library.manager.status()["state"] == "done"


def test_coordinator_collects_completed_workers_without_waiting_for_oldest(
    monkeypatch, tmp_path
):
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps({"theme": "system", "advanced_mode": False, "max_workers": 3})
    )
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    monkeypatch.delenv("MP3CHECK_SCAN_WORKERS", raising=False)

    root = tmp_path / "music"
    for index in range(6):
        _touch(root / f"{index:02d}.mp3")

    first_started = threading.Event()
    first_finished = threading.Event()
    later_started_before_first_finished = threading.Event()
    started = 0
    lock = threading.Lock()

    def analyze(path):
        nonlocal started
        name = Path(path).name
        with lock:
            started += 1
            call_number = started
        if name == "00.mp3":
            first_started.set()
            time.sleep(0.25)
            first_finished.set()
        else:
            if call_number >= 4 and not first_finished.is_set():
                later_started_before_first_finished.set()
            time.sleep(0.02)
        return _result(path)

    library = build_library(root, tmp_path / "library.db", analyze, lambda path: b"", version="test")
    library.manager.start()
    library.manager.join(10)

    assert first_started.is_set()
    assert library.manager.status()["state"] == "done"
    assert later_started_before_first_finished.is_set()


def test_environment_worker_override_is_bounded(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps({"theme": "system", "advanced_mode": False, "max_workers": 3})
    )
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))

    from app.library.scanner import configured_worker_count

    monkeypatch.setenv("MP3CHECK_SCAN_WORKERS", "3")
    assert configured_worker_count() == 3
    monkeypatch.setenv("MP3CHECK_SCAN_WORKERS", "5")
    assert configured_worker_count() == 1
    monkeypatch.setenv("MP3CHECK_SCAN_WORKERS", "0")
    assert configured_worker_count() == 1
    monkeypatch.setenv("MP3CHECK_SCAN_WORKERS", "not-a-number")
    assert configured_worker_count() == 1
    monkeypatch.delenv("MP3CHECK_SCAN_WORKERS")
    assert configured_worker_count() == 3
