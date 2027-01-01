import json

from scripts.audit_inconclusive import summarize_rows


def _row(**overrides):
    row = {
        "status": "inconclusive",
        "codec": "mp3",
        "reported_kbps": 320,
        "vbr": None,
        "sample_rate": 44100,
        "spectral_profile_kbps": None,
        "spectral_profile_confidence": None,
        "result_json": json.dumps({
            "valid_segment_count": 4,
            "total_segment_count": 6,
            "valid_segment_ratio": 4 / 6,
            "cutoff_spread_hz": 250,
            "findings": [
                {"key": "spectral_cutoff"},
                {"key": "encoding_mode_unknown"},
            ],
        }),
    }
    row.update(overrides)
    return row


def test_summarize_rows_reports_primary_findings_and_measurement_quality():
    report = summarize_rows([
        _row(),
        _row(result_json=json.dumps({
            "valid_segment_count": 1,
            "total_segment_count": 6,
            "valid_segment_ratio": 1 / 6,
            "cutoff_spread_hz": 500,
            "findings": [{"key": "encoding_mode_unknown"}],
        })),
        _row(codec="aac", vbr=False, sample_rate=48000),
    ])

    assert report["inconclusive_by_primary_finding"] == {
        "encoding_mode_unknown": 1,
        "spectral_cutoff": 2,
    }
    assert report["inconclusive_by_codec_mode_reported_kbps"] == {
        "aac|cbr|320": 1,
        "mp3|unknown|320": 2,
    }
    assert report["inconclusive_by_sample_rate"] == {
        "44100": 2,
        "48000": 1,
    }
    assert report["inconclusive_measurement_quality"] == {
        "one_or_two_valid_segments": 1,
        "partial_coverage_50_to_89": 2,
    }


def test_summarize_rows_separates_missing_measurement_metadata():
    report = summarize_rows([
        _row(result_json=json.dumps({"findings": [{"key": "spectral_cutoff"}]})),
        _row(result_json="{malformed"),
    ])

    assert report["inconclusive_measurement_quality"] == {
        "segment_counts_missing": 1,
        "segment_counts_missing": 1,
    }
    assert report["malformed_or_missing_result_json"] == 1
