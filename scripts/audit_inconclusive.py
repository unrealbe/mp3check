#!/usr/bin/env python3
"""Read-only audit of inconclusive MP3 library assessments.

The default mode opens SQLite with mode=ro and never updates the database.
It uses only stored file columns and result_json; audio files are never opened.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any


def _bucket(value: Any) -> str:
    return "unknown" if value is None else str(value)


def _stored_result(raw: Any) -> dict:
    try:
        value = json.loads(raw or "")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _is_high_quality_profile(result: dict, row: sqlite3.Row) -> bool:
    """Strictly identify stored high-confidence evidence; do not make a verdict."""
    try:
        valid = result.get("valid_segment_count")
        total = result.get("total_segment_count")
        ratio = float(result.get("valid_segment_ratio"))
        spread = float(result.get("cutoff_spread_hz"))
        profile = row["spectral_profile_kbps"]
        return bool(
            row["codec"] == "mp3"
            and row["sample_rate"] == 44100
            and profile is not None
            and int(profile) <= 192
            and result.get("cutoff_stable") is True
            and type(valid) is int and type(total) is int
            and total >= 4 and valid >= 4 and valid <= total
            and ratio >= 0.9
            and spread <= 300
        )
    except (TypeError, ValueError, OverflowError):
        return False


def summarize_rows(rows) -> dict:
    """Summarize rows from files without changing or interpreting their verdict."""
    status_counts = Counter()
    inconclusive = []
    for row in rows:
        status_counts[_bucket(row["status"])] += 1
        if row["status"] == "inconclusive":
            inconclusive.append(row)

    by_mode = Counter()
    by_reported = Counter()
    by_profile = Counter()
    by_confidence = Counter()
    finding_keys = Counter()
    by_mode_profile = defaultdict(Counter)
    profile_unknown_mode = Counter()
    high_quality_320 = Counter()
    malformed_json = 0
    missing_profile = 0

    for row in inconclusive:
        result = _stored_result(row["result_json"])
        if not result:
            malformed_json += 1
        mode = "unknown" if row["vbr"] is None else ("vbr" if bool(row["vbr"]) else "cbr")
        reported = _bucket(row["reported_kbps"])
        profile = _bucket(row["spectral_profile_kbps"])
        confidence = _bucket(row["spectral_profile_confidence"])
        by_mode[mode] += 1
        by_reported[reported] += 1
        by_profile[profile] += 1
        by_confidence[confidence] += 1
        by_mode_profile[mode][profile] += 1
        if row["spectral_profile_kbps"] is None:
            missing_profile += 1
        if mode == "unknown":
            profile_unknown_mode[profile] += 1
        for finding in result.get("findings", []):
            if isinstance(finding, dict) and finding.get("key"):
                finding_keys[str(finding["key"])] += 1

        if row["codec"] == "mp3" and row["reported_kbps"] == 320:
            if _is_high_quality_profile(result, row):
                high_quality_320[mode] += 1

    return {
        "total_indexed_rows": sum(status_counts.values()),
        "status_counts": dict(sorted(status_counts.items())),
        "inconclusive_total": len(inconclusive),
        "inconclusive_by_encoding_mode": dict(sorted(by_mode.items())),
        "inconclusive_by_reported_kbps": dict(sorted(by_reported.items())),
        "inconclusive_by_spectral_profile_kbps": dict(sorted(by_profile.items())),
        "inconclusive_by_profile_confidence": dict(sorted(by_confidence.items())),
        "inconclusive_by_mode_and_profile": {
            mode: dict(sorted(counts.items()))
            for mode, counts in sorted(by_mode_profile.items())
        },
        "unknown_mode_profile_distribution": dict(sorted(profile_unknown_mode.items())),
        "inconclusive_320_kbps_mp3_high_quality_profile_le_192": {
            "total": sum(high_quality_320.values()),
            "by_encoding_mode": dict(sorted(high_quality_320.items())),
        },
        "missing_spectral_profile": missing_profile,
        "malformed_or_missing_result_json": malformed_json,
        "finding_key_counts": dict(sorted(finding_keys.items())),
        "interpretation": (
            "Audit only: counts describe stored evidence and do not change any verdict. "
            "A CBR-equivalent spectral profile is not a recovered source bitrate. "
            "Unknown-mode and VBR rows must not inherit CBR transcode rules without validation."
        ),
    }


def audit_database(db_path: str | Path) -> dict:
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Database not found: {path}")
    uri = path.as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    try:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(files)")}
        required = {
            "status", "codec", "reported_kbps", "vbr", "sample_rate",
            "spectral_profile_kbps", "spectral_profile_confidence", "result_json",
        }
        missing = required - columns
        if missing:
            raise RuntimeError("Database schema is missing: " + ", ".join(sorted(missing)))
        rows = connection.execute(
            """
            SELECT status, codec, reported_kbps, vbr, sample_rate,
                   spectral_profile_kbps, spectral_profile_confidence, result_json
            FROM files
            ORDER BY id
            """
        ).fetchall()
        report = summarize_rows(rows)
        report["database"] = str(path)
        report["mode"] = "read-only"
        return report
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=os.environ.get("MP3CHECK_DB", "/data/mp3check.db"))
    args = parser.parse_args()
    print(json.dumps(audit_database(args.db), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
