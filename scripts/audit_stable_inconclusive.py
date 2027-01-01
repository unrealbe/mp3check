#!/usr/bin/env python3
"""Read-only breakdown of inconclusive tracks with stable, high-coverage cutoffs.

Uses stored SQLite measurements only. It never opens audio files or modifies the DB.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any


def _json_object(raw: Any) -> dict:
    try:
        value = json.loads(raw or "")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _mode(value: Any) -> str:
    return "unknown" if value is None else ("vbr" if bool(value) else "cbr")


def _stable_high_coverage(result: dict) -> bool:
    """Match the audit's 4+ segments, >=90% coverage, <=300 Hz spread cohort."""
    valid = result.get("valid_segment_count")
    total = result.get("total_segment_count")
    try:
        ratio = float(result.get("valid_segment_ratio"))
        spread = float(result.get("cutoff_spread_hz"))
    except (TypeError, ValueError, OverflowError):
        return False
    return bool(
        type(valid) is int and type(total) is int
        and total >= 4 and valid >= 4 and valid <= total
        and math.isfinite(ratio) and ratio >= 0.9 and ratio <= 1.0
        and math.isfinite(spread) and spread <= 300
        and result.get("cutoff_stable") is True
    )


def summarize_rows(rows) -> dict:
    total_inconclusive = 0
    selected = 0
    by_mode_reported = Counter()
    by_mode_profile = Counter()
    by_profile_confidence = Counter()
    by_primary_finding = Counter()
    by_finding = Counter()
    by_mode_primary = Counter()
    by_claimed_estimate = Counter()
    malformed_json = 0
    examples_without_findings = 0

    for row in rows:
        if row["status"] != "inconclusive":
            continue
        total_inconclusive += 1
        raw = row["result_json"]
        result = _json_object(raw)
        if not result and raw:
            malformed_json += 1
        if not _stable_high_coverage(result):
            continue

        selected += 1
        mode = _mode(row["vbr"])
        reported = "unknown" if row["reported_kbps"] is None else str(row["reported_kbps"])
        profile = "unknown" if row["spectral_profile_kbps"] is None else str(row["spectral_profile_kbps"])
        confidence = row["spectral_profile_confidence"] or "unknown"
        findings = result.get("findings")
        keys = []
        if isinstance(findings, list):
            for item in findings:
                if isinstance(item, dict) and item.get("key"):
                    key = str(item["key"])
                    keys.append(key)
                    by_finding[key] += 1
        primary = keys[0] if keys else "no_finding_key"
        if not keys:
            examples_without_findings += 1

        by_mode_reported[f"{mode}|{reported}"] += 1
        by_mode_profile[f"{mode}|{profile}"] += 1
        by_profile_confidence[f"{profile}|{confidence}"] += 1
        by_primary_finding[primary] += 1
        by_mode_primary[f"{mode}|{primary}"] += 1
        estimate = result.get("estimated_kbps")
        estimate_bucket = "none" if estimate is None else str(estimate)
        by_claimed_estimate[f"{reported}|{estimate_bucket}"] += 1

    def ordered(counter: Counter) -> dict:
        return dict(sorted(counter.items(), key=lambda item: (-item[1], item[0])))

    return {
        "mode": "read-only",
        "total_inconclusive": total_inconclusive,
        "stable_high_coverage_inconclusive": selected,
        "definition": (
            "MP3Check cutoff_stable=true, at least 4 valid of at least 4 total segments, "
            "valid_segment_ratio >= 0.90, cutoff_spread_hz <= 300."
        ),
        "by_encoding_mode_and_reported_kbps": ordered(by_mode_reported),
        "by_encoding_mode_and_spectral_profile": ordered(by_mode_profile),
        "by_profile_and_confidence": ordered(by_profile_confidence),
        "by_primary_finding": ordered(by_primary_finding),
        "by_encoding_mode_and_primary_finding": ordered(by_mode_primary),
        "reported_kbps_vs_estimated_kbps": ordered(by_claimed_estimate),
        "all_finding_key_counts": ordered(by_finding),
        "without_finding_keys": examples_without_findings,
        "malformed_result_json": malformed_json,
        "interpretation": (
            "Diagnostic grouping only. A stable spectral profile is not proof of source bitrate "
            "or transcode history. No verdicts are changed."
        ),
    }


def audit_database(db_path: str | Path) -> dict:
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Database not found: {path}")
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(files)")}
        required = {
            "status", "reported_kbps", "vbr", "spectral_profile_kbps",
            "spectral_profile_confidence", "result_json",
        }
        missing = required - columns
        if missing:
            raise RuntimeError("Database schema is missing: " + ", ".join(sorted(missing)))
        rows = connection.execute(
            """SELECT status, reported_kbps, vbr, spectral_profile_kbps,
                      spectral_profile_confidence, result_json
               FROM files WHERE status = 'inconclusive'"""
        )
        report = summarize_rows(rows)
        report["database"] = str(path)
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
