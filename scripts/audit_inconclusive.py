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
        return None
    return value if isinstance(value, dict) else None


def _is_high_quality_profile(result: dict, row: sqlite3.Row) -> bool:
    """Identify strong stored evidence without assigning a transcode verdict."""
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
            and row["spectral_profile_confidence"] == "high"
            and result.get("cutoff_stable") is True
            and type(valid) is int and type(total) is int
            and total >= 4 and valid >= 4 and valid <= total
            and ratio >= 0.9
            and spread <= 300
        )
    except (TypeError, ValueError, OverflowError):
        return False


def summarize_rows(rows) -> dict:
    """Aggregate an iterable in one pass; does not retain file rows."""
    status_counts = Counter()
    by_mode = Counter()
    by_reported = Counter()
    by_profile = Counter()
    by_confidence = Counter()
    finding_keys = Counter()
    by_mode_profile = defaultdict(Counter)
    profile_unknown_mode = Counter()
    high_quality_320 = Counter()
    by_finding = Counter()
    by_codec_mode_reported = Counter()
    by_sample_rate = Counter()
    measurement_quality = Counter()
    malformed_json = 0
    missing_profile = 0
    inconclusive_total = 0
    total_rows = 0

    for row in rows:
        status = row["status"]
        status_counts[_bucket(status)] += 1
        total_rows += 1
        if status != "inconclusive":
            continue

        inconclusive_total += 1
        result = _stored_result(row["result_json"])
        if result is None:
            malformed_json += 1
            result = {}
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

        findings = result.get("findings")
        finding_names = []
        if isinstance(findings, list):
            for finding in findings:
                if isinstance(finding, dict) and finding.get("key"):
                    key = str(finding["key"])
                    finding_keys[key] += 1
                    finding_names.append(key)
        if finding_names:
            # Count one primary finding per track to keep this distribution
            # mutually exclusive and useful for prioritising large cohorts.
            by_finding[finding_names[0]] += 1
        by_codec_mode_reported[
            f"{_bucket(row['codec'])}|{mode}|{reported}"
        ] += 1
        by_sample_rate[_bucket(row["sample_rate"])] += 1

        valid = result.get("valid_segment_count")
        total = result.get("total_segment_count")
        if type(valid) is not int or type(total) is not int:
            quality = "segment_counts_missing"
        elif total <= 0 or valid < 0 or valid > total:
            quality = "segment_counts_invalid"
        elif valid == 0:
            quality = "no_valid_segments"
        elif valid < 3:
            quality = "one_or_two_valid_segments"
        elif valid < 4:
            quality = "three_valid_segments"
        else:
            try:
                ratio = float(result.get("valid_segment_ratio"))
                spread = float(result.get("cutoff_spread_hz"))
                if ratio < 0.5:
                    quality = "four_plus_but_low_coverage"
                elif ratio < 0.9:
                    quality = "partial_coverage_50_to_89"
                elif spread > 300:
                    quality = "high_spread_over_300hz"
                else:
                    quality = "stable_high_coverage"
            except (TypeError, ValueError, OverflowError):
                quality = "measurement_fields_invalid"
        measurement_quality[quality] += 1

        # The calibrated profile is CBR-equivalent. Keep unknown-mode rows
        # visible as candidates for further validation, but never include VBR.
        if (mode != "vbr" and row["codec"] == "mp3"
                and row["reported_kbps"] == 320
                and _is_high_quality_profile(result, row)):
            high_quality_320[mode] += 1

    return {
        "total_indexed_rows": total_rows,
        "status_counts": dict(sorted(status_counts.items())),
        "inconclusive_total": inconclusive_total,
        "inconclusive_by_encoding_mode": dict(sorted(by_mode.items())),
        "inconclusive_by_reported_kbps": dict(sorted(by_reported.items())),
        "inconclusive_by_spectral_profile_kbps": dict(sorted(by_profile.items())),
        "inconclusive_by_profile_confidence": dict(sorted(by_confidence.items())),
        "inconclusive_by_primary_finding": dict(sorted(by_finding.items())),
        "inconclusive_by_codec_mode_reported_kbps": dict(
            sorted(by_codec_mode_reported.items(), key=lambda item: (-item[1], item[0]))
        ),
        "inconclusive_by_sample_rate": dict(sorted(by_sample_rate.items())),
        "inconclusive_measurement_quality": dict(sorted(measurement_quality.items())),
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
            "VBR rows are excluded from the CBR-equivalent candidate count; unknown-mode "
            "rows remain visible for further validation, not as confirmed transcodes."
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
        cursor = connection.execute(
            """
            SELECT status, codec, reported_kbps, vbr, sample_rate,
                   spectral_profile_kbps, spectral_profile_confidence, result_json
            FROM files
            ORDER BY id
            """
        )
        report = summarize_rows(cursor)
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
