import json

from app.library.database import Database


def test_database_backfills_spectral_profile_from_saved_result_json(tmp_path):
    path = tmp_path / "library.db"
    db = Database(path)
    db.save_result(
        "/music/unknown-mode.mp3",
        1234,
        5678,
        "v14",
        {
            "status": "inconclusive",
            "claimed_kbps": 128,
            "estimated_kbps": None,
            "spectral_profile_kbps": 128,
            "cutoff_hz": 16000,
            "codec": "mp3",
            "vbr": None,
            "sample_rate": 44100,
            "findings": [
                {
                    "key": "unknown_mode_spectral_profile",
                    "label": "Closest LAME CBR reference profile: 128 kbps",
                }
            ],
        },
    )

    # Simulate a row from a build that retained the profile in result_json
    # but did not populate the dedicated indexed column.
    db._run(
        "UPDATE files SET spectral_profile_kbps=NULL WHERE path=?",
        ("/music/unknown-mode.mp3",),
    )
    stored = db._all(
        "SELECT result_json FROM files WHERE path=?",
        ("/music/unknown-mode.mp3",),
    )[0]
    assert json.loads(stored["result_json"])["spectral_profile_kbps"] == 128
    db._conn.close()

    reopened = Database(path)
    row = reopened.get(1)
    assert row["estimated_kbps"] is None
    assert row["spectral_profile_kbps"] == 128

    # The migration must be safe when unrelated legacy result JSON is invalid.
    reopened._run(
        "INSERT INTO files(path,size,mtime_ns,status,result_json) VALUES(?,?,?,?,?)",
        ("/music/malformed.mp3", 1, 1, "inconclusive", "{not-json"),
    )
    reopened._conn.close()
    Database(path)
