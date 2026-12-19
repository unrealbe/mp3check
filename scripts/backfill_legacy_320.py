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
import sys
from datetime import datetime, timezone
from pathlib import Path

# Direct execution sets sys.path[0] to /srv/scripts, not /srv.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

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
    try:
        valid_count = result.get("valid_segment_count")
        total_count = result.get("total_segment_count")
        ratio = result.get("valid_segment_ratio")
        # Require the segment accounting written by the analyzer. A legacy
        # row with only a median cutoff/stability flag is not enough evidence
        # to safely apply the compatibility override.
        if (type(valid_count) is not int or type(total_count) is not int
                or total_count <= 0 or valid_count < min(4, total_count)
                or valid_count > total_count or ratio is None
                or float(ratio) < 0.9
                or abs(float(ratio) - round(valid_count / total_count, 3)) > 0.001):
            return {}
        if not is_high_320_compatible(info, measurements):
            return {}
        return assess_file(info, measurements)
    except (TypeError, ValueError, KeyError, OverflowError):
        # One malformed legacy JSON record must never abort the whole backfill.
        return {}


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


def _candidate_rows(connection: sqlite3.Connection, current_version: str):
    return connection.execute(
        """
        SELECT f.id, f.path, f.size, f.mtime_ns, f.analyzer_version,
               f.analyzer_revision, f.result_json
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
          AND NOT EXISTS (
              SELECT 1
              FROM reanalysis_items i
              JOIN reanalysis_runs rr ON rr.id=i.run_id
              WHERE i.file_id=f.id AND i.processed=0
                AND rr.state IN ('running', 'paused', 'interrupted')
          )
        ORDER BY f.path COLLATE NOCASE
        """,
        (current_version, ANALYZER_REVISION),
    ).fetchall()


def migrate_database(db_path: str | Path, apply: bool = False) -> dict:
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"Database not found: {path}")

    # Dry-run is genuinely read-only. Apply mode takes a SQLite-consistent
    # backup, then reserves the writer before selecting any candidate rows.
    if apply:
        connection = sqlite3.connect(str(path))
    else:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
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
        tables = {row["name"] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        if not {"reviews", "reanalysis_runs", "reanalysis_items"}.issubset(tables):
            raise RuntimeError("Database is missing review or reanalysis tables; start the updated container first.")

        current_version = analyzer_version()
        backup = str(_backup_database(connection, path)) if apply else None
        if apply:
            connection.execute("BEGIN IMMEDIATE")

        try:
            rows = _candidate_rows(connection, current_version)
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
                if not assessment or assessment.get("status") != "consistent":
                    skipped_invalid += 1
                    continue
                # Remove stale low-confidence/profile fields before merging the
                # new assessment, since the current assessment may omit them.
                updated = {
                    key: value for key, value in stored.items()
                    if key not in ("estimate_confidence", "spectral_profile_kbps")
                }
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
                "backup": backup,
            }
            if not apply:
                return report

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
                      AND NOT EXISTS (
                          SELECT 1
                          FROM reanalysis_items i
                          JOIN reanalysis_runs rr ON rr.id=i.run_id
                          WHERE i.file_id=files.id AND i.processed=0
                            AND rr.state IN ('running', 'paused', 'interrupted')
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
