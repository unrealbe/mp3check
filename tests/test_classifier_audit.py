import json

from scripts.audit_inconclusive import summarize_rows


def _row(**overrides):
    values = {
        "status": "inconclusive",
        "codec": "mp3",
        "reported_kbps": 320,
        "vbr": None,
        "sample_rate": 44100,
        "spectral_profile_kbps": 192,
        "spectral_profile_confidence": "high",
        "result_json": json.dumps({
            "cutoff_stable": True,
            "valid_segment_count": 6,
            "total_segment_count": 6,
            "valid_segment_ratio": 1.0,
            "cutoff_spread_hz": 80,
            "findings": [{"key": "encoding_mode_unknown"}],
        }),
    }
    values.update(overrides)
    return values


def test_audit_identifies_strong_unknown_mode_320_to_192_evidence_without_verdict():
    report = summarize_rows([_row()])
    assert report["inconclusive_total"] == 1
    assert report["inconclusive_by_encoding_mode"] == {"unknown": 1}
    assert report["inconclusive_320_kbps_mp3_high_quality_profile_le_192"] == {
        "total": 1,
        "by_encoding_mode": {"unknown": 1},
    }
    assert report["finding_key_counts"] == {"encoding_mode_unknown": 1}
    assert "do not change any verdict" in report["interpretation"]


def test_audit_excludes_vbr_from_cbr_equivalent_candidate_count():
    vbr = _row(vbr=1)
    unknown = _row()
    weak = _row(result_json=json.dumps({
        "cutoff_stable": False,
        "valid_segment_count": 2,
        "total_segment_count": 6,
        "valid_segment_ratio": 0.33,
        "cutoff_spread_hz": 900,
        "findings": [],
    }))
    report = summarize_rows([vbr, unknown, weak])
    assert report["inconclusive_320_kbps_mp3_high_quality_profile_le_192"] == {
        "total": 1,
        "by_encoding_mode": {"unknown": 1},
    }
    assert report["inconclusive_by_encoding_mode"] == {
        "unknown": 2,
        "vbr": 1,
    }


def test_audit_counts_all_statuses_and_missing_profiles():
    report = summarize_rows([
        _row(status="likely_transcoded"),
        _row(spectral_profile_kbps=None, spectral_profile_confidence=None),
    ])
    assert report["total_indexed_rows"] == 2
    assert report["status_counts"] == {"inconclusive": 1, "likely_transcoded": 1}
    assert report["missing_spectral_profile"] == 1


def test_audit_handles_malformed_result_json_and_null_findings():
    malformed = _row(result_json="{")
    null_findings = _row(result_json=json.dumps({"findings": None}))
    report = summarize_rows([malformed, null_findings])
    assert report["malformed_or_missing_result_json"] == 1
    assert report["finding_key_counts"] == {}
    assert report["inconclusive_320_kbps_mp3_high_quality_profile_le_192"]["total"] == 0


def test_audit_consumes_rows_as_an_iterable_in_one_pass():
    consumed = []

    def rows():
        for index in range(3):
            consumed.append(index)
            yield _row(status="consistent" if index == 0 else "inconclusive")

    report = summarize_rows(rows())
    assert consumed == [0, 1, 2]
    assert report["total_indexed_rows"] == 3
    assert report["inconclusive_total"] == 2



def test_audit_strict_candidates_require_high_profile_confidence():
    rows = [
        _row(spectral_profile_confidence="high"),
        _row(spectral_profile_confidence="medium"),
        _row(spectral_profile_confidence="low"),
        _row(spectral_profile_confidence="unknown"),
        _row(spectral_profile_confidence=None),
    ]
    report = summarize_rows(rows)
    assert report["inconclusive_320_kbps_mp3_high_quality_profile_le_192"] == {
        "total": 1,
        "by_encoding_mode": {"unknown": 1},
    }


def test_audit_distinguishes_valid_empty_json_from_malformed_json():
    report = summarize_rows([
        _row(result_json="{}"),
        _row(result_json="{"),
        _row(result_json=None),
    ])
    assert report["malformed_or_missing_result_json"] == 2
    assert report["inconclusive_320_kbps_mp3_high_quality_profile_le_192"]["total"] == 0
