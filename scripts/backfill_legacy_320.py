#!/usr/bin/env python3
"""One-time backfill for legacy 320 kbps-compatible MP3 assessments.

Dry-run is the default. This script reads and updates only MP3Check's SQLite
database; it never opens or changes audio files.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from app.analysis import assess_file, is_high_320_compatible
from app.library.scanner import ANALYZER_REVISION, analyzer_version


def _assessment_from_stored_result(result: dict) -> dict:
    info = {
        "codec": result.get("codec"),
        "lossless": bool(result.get("lossless", False)),
        "vbr": result.get("vbr"),
        "sample_rate": result.get("sample_rate"),
        "claimed_kbps": result.get("claimed_kbps"),
    }
    measurements = {
        "cutoff_hz": result.get("cutoff_hz"),
        "cutoff_stable": result.get("cutoff_stable"),
        "valid_segment_ratio": result.get("valid_segment_ratio"),
        "cutoff_spread_hz": result.get("cutoff_spread_hz"),
        "valid_segment_count": result.get("valid_segment_count"),
        "total_segment_count": result.get("total_segment_count"),
        "segment_cutoffs_hz": result.get("segment_cutoffs_hz"),
        "sampled_windows": result.get("sampled_windows"),
    }
    if not is_high_320_compatible(info, measurements):
        return {}
    return assess_file(info, measurements)


def _backup_database(connection: sqlite3.Connection, db_path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = db_path.with_name(f"{db_path.name}.before-legacy-320-{stamp}.bak")
    suffix = 1
    while backup.exists():
        backup = db_path.with_name(f"{db_path.name}.before-legacy-320-{stamp}-{suffix}.bak")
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
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    try:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(files)")}
        required = {"compatibility_override", "analyzer_revision", "result_json"}
        missing = required - columns
        if missing:
            raise RuntimeError(
                "Database schema is missing " + ", ".join(sorted(missing)) +
                ". Start the updated MP3Check container once before running this script."
            )

        current_version = analyzer_version()
        rows = connection.execute(
            """
            SELECT f.id, f.path, f.size, f.mtime_ns, f.analyzer_revision,
                   f.result_json
            FROM files AS f
            LEFT JOIN reviews AS r
              ON r.path=f.path AND r.size=f.size AND r.mtime_ns=f.mtime_ns
            WHERE f.status IN ('likely_transcoded', 'inconclusive')
              AND lower(coalesce(f.codec, '')) = 'mp3'
              AND f.vbr = 0
              AND f.sample_rate = 44100
              AND f.reported_kbps = 320
              AND coalesce(f.compatibility_override, 0) = 0
              AND (f.analyzer_version IS NULL OR f.analyzer_version != ?
                   OR f.analyzer_revision IS NULL OR f.analyzer_revision != ?)
              AND r.path IS NULL
            ORDER BY f.path COLLATE NOCASE
            """,
            (current_version, ANALYZER_REVISION),
        ).fetchall()

        candidates = []
        skipped_invalid = 0
        for row in rows:
            try:
                stored = json.loads(row["result_json"] or "")
            except (TypeError, json.JSONDecodeError):
                skipped_invalid += 1
                continue
            if not isinstance(stored, dict):
                skipped_invalid += 1
                continue
            assessment = _assessment_from_stored_result(stored)
            if assessment:
                updated = dict(stored)
                updated.update(assessment)
                updated["message"] = assessment["explanation"]
                candidates.append((row, updated, assessment))

        report = {
            "database": str(path),
            "mode": "apply" if apply else "dry-run",
            "current_analyzer_version": current_version,
            "current_analyzer_revision": ANALYZER_REVISION,
            "eligible_candidates": len(candidates),
            "skipped_invalid_results": skipped_invalid,
            "sample_paths": [row["path"] for row, _, _ in candidates[:20]],
            "backup": None,
        }
        if not apply or not candidates:
            return report

        report["backup"] = str(_backup_database(connection, path))
        connection.execute("BEGIN IMMEDIATE")
        try:
            changed = 0
            for row, updated, assessment in candidates:
                cursor = connection.execute(
                    """
                    UPDATE files
                    SET status='consistent',
                        estimated_kbps=?,
                        spectral_profile_kbps=NULL,
                        compatibility_override=1,
                        result_json=?
                    WHERE id=? AND path=? AND size=? AND mtime_ns=?
                      AND coalesce(compatibility_override, 0)=0
                      AND (analyzer_version IS NULL OR analyzer_version != ?
                           OR analyzer_revision IS NULL OR analyzer_revision != ?)
                      AND status IN ('likely_transcoded', 'inconclusive')
                      AND lower(coalesce(codec, ''))='mp3' AND vbr=0
                      AND sample_rate=44100 AND reported_kbps=320
                      AND NOT EXISTS (
                          SELECT 1 FROM reviews r
                          WHERE r.path=files.path AND r.size=files.size
                            AND r.mtime_ns=files.mtime_ns
                      )
                    """,
                    (
                        assessment.get("estimated_kbps"),
                        json.dumps(updated, ensure_ascii=False, default=str),
                        row["id"], row["path"], row["size"], row["mtime_ns"],
                        current_version, ANALYZER_REVISION,
                    ),
                )
                changed += cursor.rowcount
            connection.commit()
            report["updated"] = changed
        except Exception:
            connection.rollback()
            raise
        return report
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=os.environ.get("MP3CHECK_DB", "/data/mp3check.db"))
    parser.add_argument("--apply", action="store_true",
                        help="write eligible changes (default is a read-only dry-run)")
    args = parser.parse_args()
    report = migrate_database(args.db, apply=args.apply)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if not args.apply:
        print("\nDry-run only: no database changes were made. Add --apply to write.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
