#!/usr/bin/env python3
"""Bulk-confirm current MP3Check likely-transcoded results.

Dry-run is the default. The script changes only MP3Check's SQLite review
records; it never opens or modifies audio files. Only current analyzer results
with status='likely_transcoded' are eligible. Inconclusive results are untouched.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

# Direct execution sets sys.path[0] to /srv/scripts, not /srv.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.library.scanner import ANALYZER_REVISION, analyzer_version


def _candidate_rows(connection: sqlite3.Connection, version: str):
    return connection.execute(
        """
        SELECT f.id, f.path, f.size, f.mtime_ns
        FROM files AS f
        LEFT JOIN reviews AS r
          ON r.path=f.path AND r.size=f.size AND r.mtime_ns=f.mtime_ns
        WHERE f.status='likely_transcoded'
          AND coalesce(f.compatibility_override,0)=0
          AND lower(coalesce(f.codec,'')) NOT IN
              ('flac','alac','ape','wavpack','wv','tta','wav')
          AND lower(coalesce(f.codec,'')) NOT LIKE 'pcm_%'
          AND NOT (
              lower(coalesce(f.codec,''))='mp3'
              AND f.vbr IS NOT NULL AND coalesce(f.vbr,0) != 0
          )
          AND f.analyzer_version=?
          AND f.analyzer_revision=?
          AND coalesce(json_extract(CASE WHEN json_valid(f.result_json) THEN f.result_json ELSE '{}' END, '$.bulk_confirmation_eligible'), 1)=1
          AND r.path IS NULL
          AND NOT EXISTS (
              SELECT 1
              FROM reanalysis_items i
              JOIN reanalysis_runs rr ON rr.id=i.run_id
              WHERE i.file_id=f.id AND i.processed=0
                AND rr.state IN ('running', 'paused', 'interrupted')
          )
        ORDER BY f.path COLLATE NOCASE
        """,
        (version, ANALYZER_REVISION),
    ).fetchall()


def _backup_database(connection: sqlite3.Connection, db_path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = db_path.with_name(f"{db_path.name}.before-confirm-likely-{stamp}.bak")
    suffix = 1
    while backup.exists():
        backup = db_path.with_name(
            f"{db_path.name}.before-confirm-likely-{stamp}-{suffix}.bak"
        )
        suffix += 1
    target = sqlite3.connect(str(backup))
    try:
        connection.backup(target)
    finally:
        target.close()
    return backup


def migrate_database(db_path: str | Path, apply: bool = False) -> dict:
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"Database not found: {path}")

    connection = sqlite3.connect(
        str(path) if apply else path.resolve().as_uri() + "?mode=ro",
        uri=not apply,
    )
    connection.row_factory = sqlite3.Row
    try:
        tables = {
            row["name"] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if not {"files", "reviews", "reanalysis_runs", "reanalysis_items"}.issubset(tables):
            raise RuntimeError(
                "Database is missing file, review, or reanalysis tables; "
                "start the updated MP3Check container first."
            )

        version = analyzer_version()
        backup = None
        if apply:
            if _candidate_rows(connection, version):
                backup = str(_backup_database(connection, path))
            connection.execute("BEGIN IMMEDIATE")

        try:
            rows = _candidate_rows(connection, version)
            report = {
                "database": str(path),
                "mode": "apply" if apply else "dry-run",
                "current_analyzer_version": version,
                "current_analyzer_revision": ANALYZER_REVISION,
                "likely_transcodes_to_confirm": len(rows),
                "sample_paths": [row["path"] for row in rows[:20]],
                "decision": "indeed_transcode",
                "inconclusive_results_changed": 0,
                "backup": backup,
            }
            if not apply:
                return report

            accepted_at = (
                datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                + "-" + uuid.uuid4().hex
            )
            changed = 0
            for row in rows:
                cursor = connection.execute(
                    """
                    INSERT INTO reviews(path,size,mtime_ns,accepted_at,decision)
                    SELECT f.path,f.size,f.mtime_ns,?,'indeed_transcode'
                    FROM files AS f
                    WHERE f.id=? AND f.path=? AND f.size=? AND f.mtime_ns=?
                      AND f.status='likely_transcoded'
                      AND coalesce(f.compatibility_override,0)=0
                      AND lower(coalesce(f.codec,'')) NOT IN
                          ('flac','alac','ape','wavpack','wv','tta','wav')
                      AND lower(coalesce(f.codec,'')) NOT LIKE 'pcm_%'
                      AND NOT (
                          lower(coalesce(f.codec,''))='mp3'
                          AND f.vbr IS NOT NULL AND coalesce(f.vbr,0) != 0
                      )
                      AND f.analyzer_version=? AND f.analyzer_revision=?
                      AND coalesce(json_extract(CASE WHEN json_valid(f.result_json) THEN f.result_json ELSE '{}' END, '$.bulk_confirmation_eligible'), 1)=1
                      AND NOT EXISTS (
                          SELECT 1 FROM reviews r
                          WHERE r.path=f.path AND r.size=f.size AND r.mtime_ns=f.mtime_ns
                      )
                      AND NOT EXISTS (
                          SELECT 1
                          FROM reanalysis_items i
                          JOIN reanalysis_runs rr ON rr.id=i.run_id
                          WHERE i.file_id=f.id AND i.processed=0
                            AND rr.state IN ('running', 'paused', 'interrupted')
                      )
                    ON CONFLICT(path) DO UPDATE SET
                        size=excluded.size, mtime_ns=excluded.mtime_ns,
                        accepted_at=excluded.accepted_at, decision=excluded.decision
                    WHERE reviews.size != excluded.size OR reviews.mtime_ns != excluded.mtime_ns
                    """,
                    (
                        accepted_at, row["id"], row["path"], row["size"], row["mtime_ns"],
                        version, ANALYZER_REVISION,
                    ),
                )
                changed += cursor.rowcount
            connection.commit()
            report["confirmed"] = changed
            return report
        except Exception:
            if apply:
                connection.rollback()
            raise
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=os.environ.get("MP3CHECK_DB", "/data/mp3check.db"))
    parser.add_argument(
        "--apply", action="store_true",
        help="write confirmations (default is a read-only dry-run)",
    )
    args = parser.parse_args()
    report = migrate_database(args.db, apply=args.apply)
    import json
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if not args.apply:
        print("\nDry-run only: no database changes were made. Add --apply to write.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
