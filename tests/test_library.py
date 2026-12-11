import os
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.library import build_library
from app.library.api import make_router
from app.library.database import Database
from app.library.scanner import iter_audio_files


def fake_result(path):
    n = os.path.basename(path)
    status = "likely_transcoded" if "fake" in n else "consistent"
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
    assert (first["state"], first["total"], first["analyzed"], first["skipped"]) == ("done", 3, 3, 0)
    second = scan(library)
    assert (second["analyzed"], second["skipped"]) == (0, 3)
    changed = library.root / "A" / "real.mp3"
    changed.write_bytes(b"xx-changed")
    third = scan(library)
    assert (third["analyzed"], third["skipped"]) == (1, 2)


def test_new_analyzer_version_triggers_full_rescan(library):
    scan(library)
    library.manager.version = "v2"
    assert scan(library)["analyzed"] == 3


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
    assert client.post("/api/library/scan").status_code == 202
    library.manager.join(10)
    overview = client.get("/api/library").json()
    assert overview["counts"] == {"consistent": 2, "likely_transcoded": 1}
    assert overview["last_scan"]["state"] == "done"
    items = client.get("/api/library/files", params={"sort": "suspicion"}).json()
    assert items["total"] == 3 and items["items"][0]["path"] == "A/fake.mp3"
    assert items["items"][0]["reported_bitrate_kbps"] == 320
    assert items["items"][0]["estimated_source_bitrate_kbps"] == 128
    only = client.get("/api/library/files", params={"status": "consistent", "q": "song"}).json()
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
    assert len(client.get("/api/library/export.json").json()) == 3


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


def test_cancel_stops_between_files(tmp_path):
    root = tmp_path / "m"
    for i in range(5):
        touch(root / f"{i}.mp3")

    def analyze(path):
        if path.endswith("0.mp3"):
            lib.manager.cancel()
        return fake_result(path)

    lib = build_library(root, ":memory:", analyze, lambda p: b"", version="v")
    state = scan(lib)
    assert state["state"] == "cancelled" and state["analyzed"] < 5
    assert state["removed"] == 0



def test_empty_scan_never_prunes_existing_library_records(library):
    scan(library)
    for path in library.root.rglob("*"):
        if path.is_file():
            path.unlink()
    state = scan(library)
    assert state["state"] == "done" and state["total"] == 0
    assert state["removed"] == 0
    assert library.db.list_files()[1] == 3


def test_file_changed_during_analysis_is_retried(tmp_path):
    root = tmp_path / "music"
    target = touch(root / "track.mp3", b"before")
    changed = {"done": False}

    def analyze(path):
        if not changed["done"]:
            changed["done"] = True
            target.write_bytes(b"after-with-different-size")
        return fake_result(path)

    lib = build_library(root, ":memory:", analyze, lambda p: b"", version="v1")
    first = scan(lib)
    assert first["analyzed"] == 0 and first["errors"] == 1
    assert lib.db.stamp(str(target))["size"] == len(b"before")
    second = scan(lib)
    assert second["analyzed"] == 1 and second["errors"] == 0


def test_csv_export_neutralizes_formula_like_paths(client, library):
    touch(library.root / "=1+1.mp3")
    scan(library)
    response = client.get("/api/library/export.csv")
    assert response.status_code == 200
    assert "'=1+1.mp3" in response.text


def test_database_marks_abandoned_scans_interrupted(tmp_path):
    path = tmp_path / "library.db"
    db = Database(path)
    db.start_scan("/music")
    reopened = Database(path)
    assert reopened.last_scan()["state"] == "interrupted"
