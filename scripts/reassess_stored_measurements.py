#!/usr/bin/env python3
"""Reassess stored MP3Check measurements without opening audio files.

Dry-run is the default. Pass --apply to update assessments after making a
SQLite-consistent backup. This does not change ANALYZER_REVISION.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import stat
import sys
import math

# Direct execution sets sys.path[0] to scripts/, not the repository root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.analysis import assess_file

ASSESSMENT_REVISION = 5
LOSSLESS_CODECS = {"flac", "alac", "ape", "wavpack", "wv", "tta", "tak", "wav"}
MEASUREMENT_KEYS = {
    "cutoff_hz", "segment_cutoffs_hz", "valid_segment_count",
    "total_segment_count", "valid_segment_ratio", "cutoff_spread_hz",
    "cutoff_stable", "sampled_windows", "skipped_windows",
    "decoded_duration_seconds", "decode_stopped_at_seconds",
    "decode_interrupted", "coverage_unknown",
}


def _connect(path: Path, readonly: bool) -> sqlite3.Connection:
    if readonly:
        uri = f"file:{path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=30)
    else:
        conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _active_operation(conn: sqlite3.Connection) -> str | None:
    for table in ("scans", "reanalysis_runs"):
        row = conn.execute(
            f"SELECT state FROM {table} "
            "WHERE state IN ('running','paused','interrupted') "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row:
            return f"{table} is {row['state']}"
    return None


def _decode_result(raw: str | None):
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _assessment_input(stored: dict, row: sqlite3.Row):
    # These fields are emitted by analyze_segments. Requiring their presence
    # avoids turning incomplete/legacy metadata into a fresh verdict.
    required = (
        "cutoff_hz", "segment_cutoffs_hz", "valid_segment_count",
        "total_segment_count", "valid_segment_ratio", "cutoff_spread_hz",
        "cutoff_stable",
    )
    if any(key not in stored for key in required):
        return None
    # Reject parseable but malformed JSON before it reaches assess_file(),
    # where bool("false") would silently become True.
    for key in ("valid_segment_count", "total_segment_count"):
        value = stored[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
    if stored["total_segment_count"] < 1 or stored["valid_segment_count"] > stored["total_segment_count"]:
        return None
    ratio = stored["valid_segment_ratio"]
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not math.isfinite(ratio) or not 0 <= ratio <= 1:
        return None
    if not isinstance(stored["cutoff_stable"], bool):
        return None
    if "decode_interrupted" in stored and not isinstance(stored["decode_interrupted"], bool):
        return None
    if "coverage_unknown" in stored and not isinstance(stored["coverage_unknown"], bool):
        return None
    for key, minimum in (("cutoff_hz", 0), ("cutoff_spread_hz", 0)):
        value = stored[key]
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value < minimum
            or (key == "cutoff_hz" and value == 0)
        ):
            return None
    cutoffs = stored["segment_cutoffs_hz"]
    if not isinstance(cutoffs, list) or len(cutoffs) != stored["total_segment_count"]:
        return None
    if any(value is not None and (
        isinstance(value, bool) or not isinstance(value, (int, float))
        or not math.isfinite(value) or value <= 0
    ) for value in cutoffs):
        return None
    for key in ("sampled_windows", "skipped_windows"):
        if key not in stored:
            continue
        if not isinstance(stored[key], list):
            return None
        for window in stored[key]:
            if not isinstance(window, dict):
                return None
            start, end = window.get("start_seconds"), window.get("end_seconds")
            if (
                isinstance(start, bool) or not isinstance(start, (int, float))
                or isinstance(end, bool) or not isinstance(end, (int, float))
                or not math.isfinite(start) or not math.isfinite(end)
                or start < 0 or end <= start
            ):
                return None
    for key in ("decoded_duration_seconds", "decode_stopped_at_seconds"):
        value = stored.get(key)
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value < 0
        ):
            return None

    codec = str(stored.get("codec") or row["codec"] or "").lower()
    info = {
        "codec": codec,
        "lossless": bool(stored.get("lossless")) or codec in LOSSLESS_CODECS,
        "claimed_kbps": stored.get("claimed_kbps", row["reported_kbps"]),
        "vbr": stored.get("vbr", None if row["vbr"] is None else bool(row["vbr"])),
        "sample_rate": stored.get("sample_rate", row["sample_rate"]),
        "duration": stored.get("duration", row["duration"]),
    }
    measurements = {key: stored[key] for key in MEASUREMENT_KEYS if key in stored}
    # Legacy results may omit an empty skipped_windows list. That means
    # coverage is unknown; it is not evidence of an actual decoder error.
    # Keep this separate so the assessor can withhold full-coverage
    # compatibility verdicts without displaying a false decode warning.
    if "coverage_unknown" not in stored and "skipped_windows" not in stored and not all(
        key in stored for key in (
            "decoded_duration_seconds", "decode_stopped_at_seconds",
            "decode_interrupted",
        )
    ):
        # Legacy sparse records remain conservative. New live results persist
        # this flag explicitly, including the known-clean (False) case.
        measurements["coverage_unknown"] = True
    return info, measurements


def _calculate(row: sqlite3.Row):
    stored = _decode_result(row["result_json"])
    if stored is None:
        return None, "invalid_json"
    required = (
        "cutoff_hz", "segment_cutoffs_hz", "valid_segment_count",
        "total_segment_count", "valid_segment_ratio", "cutoff_spread_hz",
        "cutoff_stable",
    )
    if any(key not in stored for key in required):
        return None, "missing_measurements"
    inputs = _assessment_input(stored, row)
    if inputs is None:
        return None, "invalid_measurements"
    try:
        info, measurements = inputs
        assessment = assess_file(info, measurements)
    except (TypeError, ValueError, OverflowError, KeyError):
        return None, "invalid_measurements"
    coverage_incomplete = bool(
        measurements.get("coverage_unknown")
        or measurements.get("skipped_windows")
        or measurements.get("decode_interrupted")
        or measurements.get("decode_stopped_at_seconds") is not None
    )
    # This assessment-only backfill introduces a new review cohort; it must
    # not revoke a verdict that the previous analyzer already exposed merely
    # because older measurements now fail the stricter coverage gate. Preserve
    # existing verdicts on incomplete/legacy coverage, while withholding any
    # new promotion from those same measurements.
    if row["status"] in ("likely_transcoded", "consistent") and coverage_incomplete:
        preserved = dict(stored)
        preserved["assessment_revision"] = ASSESSMENT_REVISION
        return preserved, None

    # A previous review-only marker is assessment output, not measurement
    # evidence. Remove it before merging so it cannot survive when the new
    # assessment no longer emits that restriction.
    updated = {
        key: value for key, value in stored.items()
        if key != "bulk_confirmation_eligible"
    }
    updated.update(assessment)
    updated["assessment_revision"] = ASSESSMENT_REVISION
    if "message" in updated:
        updated["message"] = assessment.get("explanation", updated.get("message"))
    return updated, None


def _matches_library_file(row: sqlite3.Row, library_root: str | Path | None) -> bool:
    """Check path identity and metadata without opening or reading audio bytes."""
    if library_root is None:
        return True
    root = Path(library_root).resolve()
    candidate = Path(row["path"])
    try:
        entry = candidate.lstat()
        if stat.S_ISLNK(entry.st_mode) or not stat.S_ISREG(entry.st_mode):
            return False
        resolved = candidate.resolve(strict=True)
        if resolved != root and root not in resolved.parents:
            return False
        metadata = resolved.stat()
    except (OSError, RuntimeError):
        return False
    return metadata.st_size == row["size"] and metadata.st_mtime_ns == row["mtime_ns"]


def _select_candidates(conn: sqlite3.Connection):
    return conn.execute(
        """
        SELECT f.*
        FROM files f
        WHERE f.result_json IS NOT NULL
          AND f.status NOT IN ('error', 'not_analyzed')
          AND COALESCE(f.compatibility_override, 0) = 0
          AND NOT EXISTS (
              SELECT 1 FROM reviews r
              WHERE r.path=f.path AND r.size=f.size AND r.mtime_ns=f.mtime_ns
          )
        ORDER BY f.id
        """
    ).fetchall()


def reassess_database(
    db_path: str | Path, apply: bool = False,
    library_root: str | Path | None = None,
) -> dict:
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"Database not found: {path}")

    conn = _connect(path, readonly=not apply)
    backup_path = None
    try:
        if apply:
            conn.execute("BEGIN IMMEDIATE")
            active = _active_operation(conn)
            if active:
                conn.rollback()
                raise RuntimeError(f"Cannot apply while {active}; wait until it has finished.")

        rows = _select_candidates(conn)
        counts = Counter()
        updates = []
        for row in rows:
            counts["examined"] += 1
            if not _matches_library_file(row, library_root):
                counts["missing_or_changed_file"] += 1
                continue
            updated, skipped = _calculate(row)
            if skipped:
                counts[skipped] += 1
                continue
            current = _decode_result(row["result_json"])
            try:
                current_revision = int(current.get("assessment_revision") or 0)
            except (TypeError, ValueError, OverflowError):
                current_revision = 0
            if current_revision >= ASSESSMENT_REVISION:
                counts["already_current"] += 1
                continue
            old_status = row["status"]
            new_status = updated.get("status")
            if (
                old_status != new_status
                or row["estimated_kbps"] != updated.get("estimated_kbps")
                or row["spectral_profile_kbps"] != updated.get("spectral_profile_kbps")
                or row["spectral_profile_confidence"] != updated.get("spectral_profile_confidence")
                or row["result_json"] != json.dumps(updated, default=str)
            ):
                counts[f"status_{new_status}"] += 1
                counts["would_update"] += 1
            else:
                counts["would_update"] += 1
            updates.append((updated, row))

        if apply and updates:
            # SQLite's backup API includes committed WAL contents and creates a
            # consistent snapshot without copying a live database file blindly.
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup_path = path.with_name(f"{path.name}.before-assessment-{stamp}.bak")
            suffix = 1
            while True:
                try:
                    # Reserve a unique destination; never overwrite a prior snapshot.
                    with backup_path.open("xb"):
                        pass
                    break
                except FileExistsError:
                    backup_path = path.with_name(
                        f"{path.name}.before-assessment-{stamp}-{suffix}.bak"
                    )
                    suffix += 1
            backup_conn = sqlite3.connect(backup_path)
            source_conn = _connect(path, readonly=True)
            try:
                source_conn.backup(backup_conn)
            finally:
                source_conn.close()
                backup_conn.close()

            for updated, row in updates:
                if library_root is not None and not _matches_library_file(row, library_root):
                    counts["missing_or_changed_file"] += 1
                    continue
                payload = json.dumps(updated, ensure_ascii=False, default=str)
                cur = conn.execute(
                    """
                    UPDATE files
                    SET status=?, estimated_kbps=?, spectral_profile_kbps=?,
                        spectral_profile_confidence=?, result_json=?
                    WHERE id=? AND size=? AND mtime_ns=? AND result_json=?
                    """,
                    (
                        updated.get("status"), updated.get("estimated_kbps"),
                        updated.get("spectral_profile_kbps"),
                        updated.get("spectral_profile_confidence"), payload,
                        row["id"], row["size"], row["mtime_ns"], row["result_json"],
                    ),
                )
                if cur.rowcount != 1:
                    raise RuntimeError(
                        f"File row {row['id']} changed during reassessment; transaction aborted."
                    )
            conn.commit()
        elif apply:
            conn.commit()

        return {
            "mode": "apply" if apply else "dry-run",
            "assessment_revision": ASSESSMENT_REVISION,
            "analyzer_revision_changed": False,
            "audio_files_read": False,
            "examined": counts["examined"],
            "would_update": counts["would_update"],
            "already_current": counts["already_current"],
            "missing_measurements": counts["missing_measurements"],
            "invalid_json": counts["invalid_json"],
            "invalid_measurements": counts["invalid_measurements"],
            "missing_or_changed_file": counts["missing_or_changed_file"],
            "library_root_verified": library_root is not None,
            "backup": str(backup_path) if backup_path else None,
            "status_counts": {
                key.removeprefix("status_"): value
                for key, value in counts.items() if key.startswith("status_")
            },
        }
    except Exception:
        if apply and conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="/data/mp3check.db", help="Path to mp3check.db")
    parser.add_argument(
        "--library-root", default="/music",
        help="Library mount used to verify path, size and mtime without reading audio bytes",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="Apply assessments and create a SQLite-consistent backup (default: dry-run)",
    )
    args = parser.parse_args(argv)
    try:
        result = reassess_database(args.db, apply=args.apply, library_root=args.library_root)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
