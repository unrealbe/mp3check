#!/usr/bin/env python3
"""Backfill strong unknown-mode 320 kbps spectral mismatches from saved measurements.

Dry-run is the default. Never opens audio files or changes analyzer provenance.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.analysis import assess_file


def _assessment(stored: dict) -> dict:
    info = {
        "codec": stored.get("codec"), "lossless": bool(stored.get("lossless", False)),
        "vbr": stored.get("vbr"), "sample_rate": stored.get("sample_rate"),
        "claimed_kbps": stored.get("claimed_kbps"), "duration": stored.get("duration"),
    }
    measurements = {
        key: stored.get(key) for key in (
            "cutoff_hz", "cutoff_stable", "valid_segment_ratio",
            "cutoff_spread_hz", "valid_segment_count", "total_segment_count",
            "segment_cutoffs_hz", "sampled_windows", "skipped_windows",
            "decoded_duration_seconds", "decode_stopped_at_seconds", "decode_interrupted",
        )
    }
    try:
        result = assess_file(info, measurements)
    except (TypeError, ValueError, KeyError, OverflowError):
        return {}
    if (
        result.get("status") != "likely_transcoded"
        or result.get("estimated_kbps") is not None
        or result.get("spectral_profile_confidence") != "high"
        or not 0 < int(result.get("spectral_profile_kbps") or 0) <= 192
        or not any(
            isinstance(item, dict) and item.get("key") == "strong_spectral_profile_mismatch"
            for item in result.get("findings", [])
        )
    ):
        return {}
    return result


def _candidate_rows(connection):
    return connection.execute(
        """
        SELECT f.id, f.path, f.size, f.mtime_ns, f.result_json, f.spectral_profile_kbps
        FROM files f
        LEFT JOIN reviews r
          ON r.path=f.path AND r.size=f.size AND r.mtime_ns=f.mtime_ns
        WHERE f.status='inconclusive'
          AND lower(coalesce(f.codec,''))='mp3'
          AND f.vbr IS NULL AND f.sample_rate=44100 AND f.reported_kbps=320
          AND f.spectral_profile_kbps BETWEEN 1 AND 192
          AND f.spectral_profile_confidence='high' AND f.cutoff_stable=1
          AND f.valid_segment_count>=4 AND f.total_segment_count>=4
          AND f.valid_segment_count<=f.total_segment_count
          AND f.valid_segment_ratio>=0.9 AND f.cutoff_spread_hz<=300
          AND coalesce(f.compatibility_override,0)=0 AND r.path IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM reanalysis_items i
              JOIN reanalysis_runs rr ON rr.id=i.run_id
              WHERE i.file_id=f.id AND i.processed=0
                AND rr.state IN ('running','paused','interrupted')
          )
        ORDER BY f.path COLLATE NOCASE
        """
    )


def _eligible(connection):
    candidates, skipped = [], 0
    cursor = _candidate_rows(connection)
    while True:
        batch = cursor.fetchmany(250)
        if not batch:
            break
        for row in batch:
            try:
                stored = json.loads(row["result_json"] or "")
            except (TypeError, json.JSONDecodeError):
                skipped += 1
                continue
            if not isinstance(stored, dict):
                skipped += 1
                continue
            result = _assessment(stored)
            if (
                not result or stored.get("vbr") is not None
                or str(stored.get("codec") or "").lower() != "mp3"
                or stored.get("claimed_kbps") != 320
                or stored.get("sample_rate") != 44100
                or result.get("spectral_profile_kbps") != row["spectral_profile_kbps"]
            ):
                skipped += 1
                continue
            candidates.append((row, {**stored, **result}))
    return candidates, skipped


def _backup(connection, db_path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target_path = db_path.with_name(f"{db_path.name}.before-strong-unknown-320-{stamp}.bak")
    suffix = 1
    while target_path.exists():
        target_path = db_path.with_name(f"{db_path.name}.before-strong-unknown-320-{stamp}-{suffix}.bak")
        suffix += 1
    target = sqlite3.connect(str(target_path))
    try:
        connection.backup(target)
    finally:
        target.close()
    return target_path


def _active_operations(connection):
    active = []
    if connection.execute("SELECT 1 FROM scans WHERE state='running' LIMIT 1").fetchone():
        active.append("library scan")
    if connection.execute("SELECT 1 FROM reanalysis_runs WHERE state='running' LIMIT 1").fetchone():
        active.append("reanalysis")
    return active


def migrate_database(db_path: str | Path, apply: bool = False) -> dict:
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"Database not found: {path}")
    connection = (
        sqlite3.connect(str(path)) if apply
        else sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    )
    connection.row_factory = sqlite3.Row
    try:
        required = {"files", "reviews", "reanalysis_runs", "reanalysis_items", "scans"}
        tables = {row["name"] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        missing = required - tables
        if missing:
            raise RuntimeError("Database is missing required tables: " + ", ".join(sorted(missing)))

        if not apply:
            candidates, skipped = _eligible(connection)
            return {
                "database": str(path), "mode": "dry-run", "candidate_count": len(candidates),
                "skipped_invalid": skipped, "sample_paths": [r["path"] for r, _ in candidates[:20]],
                "backup": None, "analyzer_revision_changed": False, "audio_files_read": False,
                "interpretation": (
                    "Strong spectral mismatch for review. Encoding mode is unknown; the "
                    "CBR-equivalent profile is not a recovered source bitrate or proof of a "
                    "transcode. Other encoders and naturally band-limited masters can look similar."
                ),
            }

        active = _active_operations(connection)
        if active:
            raise RuntimeError(
                "Refusing to apply while a " + " or ".join(active) +
                " is running. Wait until it has stopped, then retry."
            )
        preflight, _ = _eligible(connection)
        backup_path = str(_backup(connection, path)) if preflight else None
        connection.execute("BEGIN IMMEDIATE")
        try:
            active = _active_operations(connection)
            if active:
                raise RuntimeError(
                    "Refusing to apply while a " + " or ".join(active) +
                    " is running. Wait until it has stopped, then retry."
                )
            candidates, skipped = _eligible(connection)
            changed, samples = 0, []
            for row, updated in candidates:
                cursor = connection.execute(
                    """
                    UPDATE files
                    SET status='likely_transcoded', estimated_kbps=NULL, result_json=?
                    WHERE id=? AND path=? AND size=? AND mtime_ns=?
                      AND status='inconclusive' AND lower(coalesce(codec,''))='mp3'
                      AND vbr IS NULL AND sample_rate=44100 AND reported_kbps=320
                      AND spectral_profile_kbps BETWEEN 1 AND 192
                      AND spectral_profile_confidence='high' AND cutoff_stable=1
                      AND valid_segment_count>=4 AND total_segment_count>=4
                      AND valid_segment_count<=total_segment_count
                      AND valid_segment_ratio>=0.9 AND cutoff_spread_hz<=300
                      AND coalesce(compatibility_override,0)=0
                      AND NOT EXISTS (
                          SELECT 1 FROM reviews r
                          WHERE r.path=files.path AND r.size=files.size AND r.mtime_ns=files.mtime_ns
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM reanalysis_items i
                          JOIN reanalysis_runs rr ON rr.id=i.run_id
                          WHERE i.file_id=files.id AND i.processed=0
                            AND rr.state IN ('running','paused','interrupted')
                      )
                    """,
                    (json.dumps(updated, default=str), row["id"], row["path"], row["size"], row["mtime_ns"]),
                )
                changed += cursor.rowcount
                if cursor.rowcount and len(samples) < 20:
                    samples.append(row["path"])
            connection.commit()
            return {
                "database": str(path), "mode": "apply", "candidate_count": len(candidates),
                "marked_likely_transcoded": changed, "skipped_invalid_or_changed": skipped + len(candidates) - changed,
                "sample_paths": samples, "backup": backup_path,
                "analyzer_revision_changed": False, "audio_files_read": False,
                "interpretation": (
                    "Strong spectral mismatch for review, not a confirmed transcode. The encoding "
                    "mode is unknown and the spectral profile is not a recovered source bitrate."
                ),
            }
        except Exception:
            connection.rollback()
            raise
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="/data/mp3check.db", help="Path to MP3Check SQLite database")
    parser.add_argument("--apply", action="store_true", help="Apply the backfill after creating a database backup")
    parser.add_argument("--output", help="Write the JSON report to this path instead of stdout")
    args = parser.parse_args()
    report = migrate_database(args.db, apply=args.apply)
    payload = json.dumps(report, indent=2)
    if args.output:
        Path(args.output).write_text(payload + "\\n", encoding="utf-8")
    else:
        print(payload)


if __name__ == "__main__":
    main()
