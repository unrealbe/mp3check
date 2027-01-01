import json

from scripts.audit_stable_inconclusive import summarize_rows


def _row(**overrides):
    row = {
        "status": "inconclusive",
        "reported_kbps": 320,
        "vbr": None,
        "spectral_profile_kbps": 192,
        "spectral_profile_confidence": "high",
        "result_json": json.dumps({
            "cutoff_stable": True,
            "valid_segment_count": 6,
            "total_segment_count": 6,
            "valid_segment_ratio": 1.0,
            "cutoff_spread_hz": 180,
            "estimated_kbps": 192,
            "findings": [
                {"key": "encoding_mode_unknown"},
                {"key": "spectral_profile_indication"},
            ],
        }),
    }
    row.update(overrides)
    return row


def test_summarize_rows_breaks_down_stable_inconclusive_cohort():
    report = summarize_rows([
        _row(),
        _row(vbr=False, reported_kbps=256, spectral_profile_kbps=160,
             spectral_profile_confidence="medium"),
        _row(result_json=json.dumps({
            "cutoff_stable": False,
            "valid_segment_count": 3,
            "total_segment_count": 6,
            "valid_segment_ratio": 0.5,
            "cutoff_spread_hz": 500,
            "findings": [{"key": "sampling_coverage"}],
        })),
    ])

    assert report["stable_high_coverage_inconclusive"] == 2
    assert report["by_encoding_mode_and_reported_kbps"] == {
        "cbr|256": 1,
        "unknown|320": 1,
    }
    assert report["by_encoding_mode_and_spectral_profile"] == {
        "cbr|160": 1,
        "unknown|192": 1,
    }
    assert report["by_primary_finding"] == {
        "encoding_mode_unknown": 1,
        "no_finding_key": 1,
    }
    assert report["reported_kbps_vs_estimated_kbps"] == {
        "256|none": 1,
        "320|192": 1,
    }


def test_stable_cohort_rejects_bad_or_incomplete_measurement_metadata():
    report = summarize_rows([
        _row(result_json=json.dumps({
            "cutoff_stable": True,
            "valid_segment_count": 4,
            "total_segment_count": 4,
            "valid_segment_ratio": 0.89,
            "cutoff_spread_hz": 100,
        })),
        _row(result_json="{broken"),
    ])

    assert report["stable_high_coverage_inconclusive"] == 0
    assert report["malformed_result_json"] == 1
