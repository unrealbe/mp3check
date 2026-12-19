import json

from app.library.database import Database


def test_database_backfills_spectral_profile_once_and_ignores_invalid_results(tmp_path):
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

    # Simulate a legacy row whose detail JSON has the profile but whose
    # dedicated indexed column was never populated.
    db._run(
        "UPDATE files SET spectral_profile_kbps=NULL WHERE path=?",
        ("/music/unknown-mode.mp3",),
    )
    stored = db._all(
        "SELECT result_json FROM files WHERE path=?",
        ("/music/unknown-mode.mp3",),
    )[0]
    assert json.loads(stored["result_json"])["spectral_profile_kbps"] == 128

    invalid_rows = [
        ("/music/malformed.mp3", "{not-json"),
        ("/music/array.json", '["spectral_profile_kbps", 128]'),
        ("/music/zero.mp3", '{"spectral_profile_kbps": 0}'),
        ("/music/negative.mp3", '{"spectral_profile_kbps": -128}'),
        ("/music/boolean.mp3", '{"spectral_profile_kbps": true}'),
        ("/music/overflow.mp3", '{"spectral_profile_kbps": 9223372036854775808}'),
    ]
    for file_path, result_json in invalid_rows:
        db._run(
            "INSERT INTO files(path,size,mtime_ns,status,result_json) VALUES(?,?,?,?,?)",
            (file_path, 1, 1, "inconclusive", result_json),
        )

    # The first Database() call created the current schema and migration
    # marker. Remove that marker to model a database created by an older
    # release, before this backfill existed.
    db._run(
        "DELETE FROM schema_migrations WHERE name=?",
        ("backfill_spectral_profile_kbps_v1",),
    )
    db._conn.close()

    reopened = Database(path)
    row = reopened.get(1)
    assert row["estimated_kbps"] is None
    assert row["spectral_profile_kbps"] == 128
    for file_path, _ in invalid_rows:
        invalid = reopened._all(
            "SELECT estimated_kbps, spectral_profile_kbps FROM files WHERE path=?",
            (file_path,),
        )[0]
        assert invalid["estimated_kbps"] is None
        assert invalid["spectral_profile_kbps"] is None

    # A second startup must preserve the migrated value and leave invalid
    # legacy rows untouched; the migration marker prevents another full scan.
    reopened._conn.close()
    reopened_again = Database(path)
    assert reopened_again.get(1)["spectral_profile_kbps"] == 128
    for file_path, _ in invalid_rows:
        invalid = reopened_again._all(
            "SELECT spectral_profile_kbps FROM files WHERE path=?",
            (file_path,),
        )[0]
        assert invalid["spectral_profile_kbps"] is None
    reopened_again._conn.close()
