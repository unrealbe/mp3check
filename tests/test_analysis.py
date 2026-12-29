import numpy as np
import pytest

from app.analysis import analyze_segments, assess_file, estimate_mp3_bitrate


SAMPLE_RATE = 44_100
N_FFT = 4096
HOP = 2048


def spectrum_with_cutoff(cutoff_hz, frames=2_586):
    freqs = np.fft.rfftfreq(N_FFT, 1 / SAMPLE_RATE)
    profile = np.where(freqs <= cutoff_hz, -10.0, -70.0)
    return np.tile(profile, (frames, 1)).astype(np.float32)


def test_segment_analysis_detects_stable_cutoff():
    result = analyze_segments(spectrum_with_cutoff(16_000), SAMPLE_RATE, HOP, N_FFT)
    assert result["cutoff_hz"] is not None
    assert abs(result["cutoff_hz"] - 16_000) < 500
    assert result["cutoff_stable"] is True
    assert result["valid_segment_ratio"] == 1.0


def test_segment_analysis_reports_no_cutoff_for_full_band_signal():
    spectrum = np.full((430, N_FFT // 2 + 1), -10.0, dtype=np.float32)
    result = analyze_segments(spectrum, SAMPLE_RATE, HOP, N_FFT)
    assert result["cutoff_hz"] is None
    assert result["cutoff_stable"] is False
    assert result["valid_segment_ratio"] == 0.0


def test_segment_analysis_marks_inconsistent_cutoffs_unstable():
    first = spectrum_with_cutoff(15_000, frames=1_293)
    second = spectrum_with_cutoff(19_000, frames=1_293)
    result = analyze_segments(np.vstack((first, second)), SAMPLE_RATE, HOP, N_FFT)
    assert result["cutoff_spread_hz"] > 1_200
    assert result["cutoff_stable"] is False
    assert result["valid_segment_count"] == 6
    assert result["total_segment_count"] == 6


def test_segment_analysis_requires_four_confirming_segments_out_of_six():
    good = spectrum_with_cutoff(16_000, frames=4 * 431)
    no_cliff = np.full((2 * 431, N_FFT // 2 + 1), -10.0, dtype=np.float32)
    result = analyze_segments(np.vstack((good, no_cliff)), SAMPLE_RATE, HOP, N_FFT)
    assert result["valid_segment_count"] == 4
    assert result["total_segment_count"] == 6
    assert result["cutoff_stable"] is True


def test_segment_analysis_rejects_one_valid_segment_out_of_six():
    good = spectrum_with_cutoff(16_000, frames=431)
    no_cliff = np.full((5 * 431, N_FFT // 2 + 1), -10.0, dtype=np.float32)
    result = analyze_segments(np.vstack((good, no_cliff)), SAMPLE_RATE, HOP, N_FFT)
    assert result["valid_segment_count"] == 1
    assert result["total_segment_count"] == 6
    assert result["valid_segment_ratio"] == round(1 / 6, 3)
    assert result["cutoff_stable"] is False


def test_mp3_bitrate_estimate_is_only_a_lame_cbr_tier_lookup():
    measured = {
        15_300: 112, 16_677: 128, 17_377: 160,
        18_750: 192, 19_434: 256, 20_123: 320,
    }
    for cutoff, expected in measured.items():
        assert estimate_mp3_bitrate(cutoff) == expected
    assert estimate_mp3_bitrate(None) is None
    assert estimate_mp3_bitrate(14_000) is None


def _mp3_measurements(cutoff=16_700):
    return {
        "cutoff_hz": cutoff,
        "cutoff_stable": True,
        "valid_segment_count": 6,
        "total_segment_count": 6,
        "valid_segment_ratio": 1.0,
        "cutoff_spread_hz": 0,
        "coverage_unknown": False,
    }


def test_mp3_metadata_mismatch_is_flagged_with_explanation():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100},
        _mp3_measurements(),
    )
    assert result["status"] == "likely_transcoded"
    assert result["estimated_kbps"] == 128
    assert result["findings"]
    assert "does not prove" in result["explanation"]


def test_complete_320_cbr_without_cliff_is_consistent_for_practical_library_review():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100},
        {
            "cutoff_hz": None,
            "cutoff_stable": False,
            "valid_segment_count": 0,
            "total_segment_count": 6,
            "valid_segment_ratio": 0.0,
            "cutoff_spread_hz": None,
            "sampled_windows": [
                {"start_seconds": float(i * 20), "end_seconds": float((i + 1) * 20)}
                for i in range(6)
            ],
            "skipped_windows": [],
        },
    )
    assert result["status"] == "consistent"
    assert result["estimated_kbps"] is None
    finding = next(f for f in result["findings"] if f["key"] == "high_bitrate_no_cliff_compatibility")
    assert finding["level"] == "neutral"
    assert "cannot be ruled out" in finding["detail"]
    assert "does not prove" in result["explanation"]


@pytest.mark.parametrize("change", [
    {"vbr": True},
    {"sample_rate": 48_000},
    {"claimed_kbps": 256},
])
def test_no_cliff_compatibility_does_not_apply_outside_320_cbr_44100(change):
    info = {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100}
    info.update(change)
    result = assess_file(
        info,
        {
            "cutoff_hz": None,
            "valid_segment_count": 0,
            "total_segment_count": 6,
            "sampled_windows": [{"start_seconds": i * 20, "end_seconds": (i + 1) * 20} for i in range(6)],
            "skipped_windows": [],
        },
    )
    assert result["status"] == "inconclusive"





def test_no_cliff_320_cbr_with_too_few_sample_windows_stays_inconclusive():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100},
        {
            "cutoff_hz": None,
            "valid_segment_count": 0,
            "total_segment_count": 6,
            "sampled_windows": [{"start_seconds": 0, "end_seconds": 20}],
            "skipped_windows": [],
        },
    )
    assert result["status"] == "inconclusive"


def test_no_cliff_320_with_incomplete_sampling_remains_inconclusive():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100},
        {
            "cutoff_hz": None,
            "valid_segment_count": 0,
            "total_segment_count": 6,
            "sampled_windows": [{"start_seconds": 0, "end_seconds": 20}],
            "skipped_windows": [{"start_seconds": 20, "end_seconds": 40}],
        },
    )
    assert result["status"] == "inconclusive"


def test_lossless_file_with_cutoff_is_inconclusive_not_fake():
    result = assess_file(
        {"codec": "flac", "lossless": True, "claimed_kbps": 900},
        _mp3_measurements(),
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None


def test_non_mp3_lossy_codec_does_not_use_mp3_bitrate_mapping():
    result = assess_file(
        {"codec": "aac", "lossless": False, "claimed_kbps": 256},
        _mp3_measurements(),
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None


def test_mp3_cutoff_below_calibrated_range_is_inconclusive():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100},
        _mp3_measurements(14_000),
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None
    assert any(item["key"] == "calibration_range" for item in result["findings"])


def _profile_spectrum(db_at_hz, frames=430):
    freqs = np.fft.rfftfreq(N_FFT, 1 / SAMPLE_RATE)
    return np.tile(db_at_hz(freqs), (frames, 1)).astype(np.float32)


def test_gradual_natural_rolloff_is_not_detected_as_a_cutoff():
    spectrum = _profile_spectrum(lambda f: -10.0 - 4.0 * np.maximum(f - 10_000, 0) / 1_000)
    result = analyze_segments(spectrum, SAMPLE_RATE, HOP, N_FFT)
    assert result["cutoff_hz"] is None


def test_cliff_on_top_of_gradual_rolloff_is_detected():
    spectrum = _profile_spectrum(
        lambda f: np.where(f <= 18_800, -10.0 - 3.0 * np.maximum(f - 10_000, 0) / 1_000, -85.0)
    )
    result = analyze_segments(spectrum, SAMPLE_RATE, HOP, N_FFT)
    assert abs(result["cutoff_hz"] - 18_800) < 300
    assert result["cutoff_stable"] is True


def test_cliff_near_nyquist_is_treated_as_anti_alias_filter_not_mp3_lowpass():
    spectrum = _profile_spectrum(lambda f: np.where(f <= 21_500, -10.0, -90.0))
    assert analyze_segments(spectrum, SAMPLE_RATE, HOP, N_FFT)["cutoff_hz"] is None


def test_vbr_mp3_gets_no_cbr_estimate_or_transcode_verdict():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": True, "sample_rate": 44_100},
        _mp3_measurements(),
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None
    assert any(f["key"] == "vbr_not_calibrated" for f in result["findings"])


def test_unknown_mp3_mode_shows_stable_lame_reference_profile_without_verdict():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 192, "vbr": None, "sample_rate": 44_100},
        _mp3_measurements(16_000),
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None
    assert result["spectral_profile_kbps"] == 128
    assert any(f["key"] == "encoding_mode_unknown" for f in result["findings"])
    profile = next(f for f in result["findings"] if f["key"] == "unknown_mode_spectral_profile")
    assert "128 kbps" in profile["label"]
    assert "not proof of a transcode" in profile["detail"]
    assert "not a source-bitrate estimate" in result["explanation"]
    profile_findings = [
        item for item in result["findings"]
        if item["key"] in ("unknown_mode_spectral_profile", "spectral_profile_indication")
    ]
    assert len(profile_findings) == 1
    assert profile_findings[0]["level"] == "neutral"


def test_unknown_mode_320_with_stable_20khz_cliff_is_consistent_without_bitrate_estimate():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": None, "sample_rate": 44_100},
        _mp3_measurements(20_000),
    )
    assert result["status"] == "consistent"
    assert result["estimated_kbps"] is None
    assert any(f["key"] == "high_bitrate_spectral_compatibility" for f in result["findings"])
    assert "encoding mode is unknown" in result["explanation"]


def test_unknown_mode_320_with_lower_cutoff_remains_inconclusive():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": None, "sample_rate": 44_100},
        _mp3_measurements(19_700),
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None
    assert result["spectral_profile_kbps"] == 256


def test_unknown_mode_non_320_does_not_get_high_bitrate_compatibility_pass():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 192, "vbr": None, "sample_rate": 44_100},
        _mp3_measurements(20_000),
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None
    assert result["spectral_profile_kbps"] == 320


def test_unknown_mode_unstable_cliff_gets_low_confidence_reference_profile():
    measurements = _mp3_measurements(16_000)
    measurements["cutoff_spread_hz"] = 301
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 192, "vbr": None, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None
    assert result["spectral_profile_kbps"] == 128
    assert result["spectral_profile_confidence"] == "low"


def test_uncalibrated_sample_rate_gets_no_bitrate_estimate():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 48_000},
        _mp3_measurements(),
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None
    assert any(f["key"] == "sample_rate_not_calibrated" for f in result["findings"])



def test_320_kbps_near_320_cutoff_passes_when_segments_are_exceptionally_stable():
    # Real NAS observation: Behexen, "The Wand Of Shadows", with a stable
    # cutoff around 20.1 kHz across six segments (8 Hz spread).
    measurements = _mp3_measurements(20_100)
    measurements["cutoff_spread_hz"] = 8
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "consistent"
    assert result["estimated_kbps"] == 320
    assert any(f["key"] == "high_bitrate_spectral_compatibility" for f in result["findings"])


def test_320_kbps_upper_transition_cutoff_passes_with_full_segment_agreement():
    # Real NAS observation: Hellhammer, "Revelations of Doom" (Demon Entrails),
    # reported 320 CBR; measured cutoff about 19.9 kHz, 6/6 segments, 46 Hz spread.
    measurements = _mp3_measurements(19_900)
    measurements["cutoff_spread_hz"] = 46
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "consistent"
    assert result["estimated_kbps"] == 320
    assert any(f["key"] == "high_bitrate_spectral_compatibility" for f in result["findings"])
    assert "not proof" in result["explanation"]


def test_320_kbps_upper_transition_cutoff_stays_inconclusive_with_wide_spread():
    measurements = _mp3_measurements(19_900)
    measurements["cutoff_spread_hz"] = 101
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"


def test_320_kbps_near_320_cutoff_stays_inconclusive_without_strong_segment_agreement():
    measurements = _mp3_measurements(20_000)
    measurements["valid_segment_ratio"] = 0.83
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"


def test_320_kbps_near_320_cutoff_stays_inconclusive_with_wide_spread():
    measurements = _mp3_measurements(20_000)
    measurements["cutoff_spread_hz"] = 200
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"


def test_320_kbps_cutoff_near_256_320_boundary_is_not_flagged():
    for cutoff, expected_tier in ((19_700, 256), (19_800, 320)):
        result = assess_file(
            {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100},
            _mp3_measurements(cutoff),
        )
        assert result["status"] == "inconclusive"
        assert result["estimated_kbps"] == expected_tier
        assert any(f["key"] == "high_bitrate_boundary" for f in result["findings"])
        assert "does not meet the stricter stability criteria" in result["explanation"]


def test_320_kbps_cutoff_clearly_below_boundary_remains_suspect():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100},
        _mp3_measurements(19_434),
    )
    assert result["status"] == "likely_transcoded"
    assert result["estimated_kbps"] == 256



def test_adjacent_lower_spectral_tier_is_flagged_for_review():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 192, "vbr": False, "sample_rate": 44_100},
        _mp3_measurements(17_400),
    )
    assert result["status"] == "likely_transcoded"
    assert result["estimated_kbps"] == 160
    assert any(f["key"] == "bitrate_mismatch" for f in result["findings"])
    assert "does not prove" in result["explanation"]


def test_unknown_mode_320_with_clearly_lower_256_profile_is_flagged_for_review():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": None, "sample_rate": 44_100},
        _mp3_measurements(19_434),
    )
    assert result["status"] == "likely_transcoded"
    assert result["estimated_kbps"] is None
    assert result["spectral_profile_kbps"] == 256
    assert any(f["key"] == "strong_spectral_profile_mismatch" for f in result["findings"])


def test_unknown_mode_320_inside_256_320_transition_band_stays_inconclusive():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": None, "sample_rate": 44_100},
        _mp3_measurements(19_700),
    )
    assert result["status"] == "inconclusive"
    assert result["spectral_profile_kbps"] == 256


def test_adjacent_mismatch_with_insufficient_repeatability_stays_inconclusive():
    measurements = _mp3_measurements(17_400)
    measurements["cutoff_spread_hz"] = 301
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 192, "vbr": False, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] == 160
    assert any(f["key"] == "bitrate_mismatch_uncertain" for f in result["findings"])


def test_two_tier_upward_mismatch_remains_likely_transcoded():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 192, "vbr": False, "sample_rate": 44_100},
        _mp3_measurements(16_800),
    )
    assert result["status"] == "likely_transcoded"
    assert result["estimated_kbps"] == 128


def test_bestial_mockery_192_cbr_19400_hz_is_not_auto_classified_as_transcode():
    # Real NAS pattern: all sampled tracks report 192 kbps CBR, with a
    # stable cutoff near 19.4 kHz (IQR 51 Hz). This remains an inconclusive
    # opposite-direction comparison; it is not proof of a 192 -> 256 transcode.
    measurements = _mp3_measurements(19_400)
    measurements["cutoff_spread_hz"] = 51
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 192, "vbr": False, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] == 256
    assert any(f["key"] == "bitrate_direction_mismatch" for f in result["findings"])


def test_wide_spread_guard_also_precedes_low_confidence_transcode_path():
    measurements = _mp3_measurements(20_100)
    measurements.update({
        "cutoff_stable": False,
        "valid_segment_count": 3,
        "total_segment_count": 6,
        "valid_segment_ratio": 0.5,
        "cutoff_spread_hz": 668,
    })
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 128, "vbr": False, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None
    assert any(f["key"] == "spectral_profile_unstable" for f in result["findings"])


def test_reported_lower_bitrate_with_wide_cutoff_spread_has_no_profile_estimate():
    # Real NAS pattern: Kutschurft reports 256 kbps, median cutoff near
    # 20.1 kHz, but the interquartile spread is too wide (668 Hz) for a
    # reliable LAME CBR profile indication.
    measurements = _mp3_measurements(20_100)
    measurements["cutoff_spread_hz"] = 668
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 256, "vbr": False, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None
    assert result["spectral_profile_kbps"] == 320
    assert result["spectral_profile_confidence"] == "low"
    assert any(f["key"] == "spectral_profile_unstable" for f in result["findings"])
    assert "not evidence of a transcode" in result["explanation"]


def test_reported_bitrate_below_spectral_indication_is_inconclusive():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 132, "vbr": False, "sample_rate": 44_100},
        _mp3_measurements(18_100),
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] == 192
    assert any(f["key"] == "bitrate_direction_mismatch" for f in result["findings"])


def test_matching_reported_and_spectral_tier_remains_consistent():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 192, "vbr": False, "sample_rate": 44_100},
        _mp3_measurements(18_750),
    )
    assert result["status"] == "consistent"
    assert result["estimated_kbps"] == 192

def test_coherent_partial_cliff_can_confirm_transcode_without_precise_bitrate_claim():
    measurements = {
        "cutoff_hz": 16_900,
        "cutoff_stable": False,
        "valid_segment_ratio": 0.54,
        "cutoff_spread_hz": 576,
    }
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "likely_transcoded"
    assert result["estimated_kbps"] == 128
    assert result["estimate_confidence"] == "low"
    assert any(f["key"] == "transcode_indicator" for f in result["findings"])
    assert any(f["key"] == "source_bitrate_confidence" for f in result["findings"])


def test_partial_cliff_without_coherent_cutoffs_stays_inconclusive():
    measurements = {
        "cutoff_hz": 16_900,
        "cutoff_stable": False,
        "valid_segment_ratio": 0.54,
        "cutoff_spread_hz": 1_800,
    }
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"


def test_lossless_without_spectral_cliff_explains_limits_of_provenance():
    from app.analysis import assess_file

    result = assess_file(
        {"codec": "flac", "lossless": True, "claimed_kbps": 900},
        {"cutoff_hz": None},
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None
    assert "Exact Audio Copy" in result["explanation"]
    assert result["findings"][0]["key"] == "lossless_interpretation"


def test_real_nas_ulver_preface_with_unstable_cutoff_remains_inconclusive():
    # Original NAS observation: Ulver / Svidd neger / "01 Preface.mp3".
    # It reported 320 CBR, but the measured cutoff (16,031 Hz) varied by
    # 1,494 Hz across segments; this is not reliable source-bitrate evidence.
    measurements = _mp3_measurements(16_031)
    measurements["cutoff_spread_hz"] = 1_494
    measurements["cutoff_stable"] = False
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": False, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"
    assert result["estimate_confidence"] == "low"
    assert "do not provide enough coherent evidence" in result["explanation"]



def test_high_320_compatibility_predicate_matches_strict_legacy_thresholds():
    from app.analysis import is_high_320_compatible

    info = {"codec": "mp3", "lossless": False, "vbr": False,
            "sample_rate": 44100, "claimed_kbps": 320}
    measurements = {"cutoff_hz": 19_900, "cutoff_stable": True,
                    "valid_segment_ratio": 0.9, "cutoff_spread_hz": 100}
    assert is_high_320_compatible(info, measurements)
    assert is_high_320_compatible(info, {**measurements, "cutoff_hz": 19_850})
    for change in (
        {"cutoff_hz": 19_849}, {"cutoff_stable": False},
        {"valid_segment_ratio": 0.899}, {"cutoff_spread_hz": 101},
    ):
        assert not is_high_320_compatible(info, {**measurements, **change})
    assert not is_high_320_compatible({**info, "vbr": None}, measurements)
    assert not is_high_320_compatible({**info, "sample_rate": 48000}, measurements)


def test_real_nas_vbr_compilation_has_no_cbr_source_estimate():
    # Original NAS observation: Northern Black Metal compilation track,
    # VBR average 204 kbps, cutoff around 18.6 kHz, 6/6 segments, 35 Hz spread.
    measurements = _mp3_measurements(18_600)
    measurements["cutoff_spread_hz"] = 35
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 204, "vbr": True, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None



def test_distributed_sampling_coverage_is_explained_in_assessment():
    result = assess_file(
        {"codec": "aac", "lossless": False, "claimed_kbps": 131},
        {
            "cutoff_hz": None,
            "sampled_windows": [
                {"start_seconds": 0.0, "end_seconds": 20.0},
                {"start_seconds": 76.4, "end_seconds": 96.4},
                {"start_seconds": 152.8, "end_seconds": 172.8},
                {"start_seconds": 229.2, "end_seconds": 249.2},
                {"start_seconds": 305.6, "end_seconds": 325.6},
                {"start_seconds": 382.3, "end_seconds": 402.3},
            ],
        },
    )

    coverage = next(item for item in result["findings"] if item["key"] == "sampling_coverage")
    assert coverage["label"] == "Distributed samples across the full track"
    assert "analysed 6 windows" in coverage["detail"]
    assert "382.3–402.3s" in coverage["detail"]



def test_partial_unknown_mode_mp3_always_gets_low_confidence_spectral_indication():
    measurements = {
        "cutoff_hz": 20_200,
        "cutoff_stable": False,
        "valid_segment_count": 2,
        "total_segment_count": 6,
        "valid_segment_ratio": 1 / 3,
        "cutoff_spread_hz": 44,
    }
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 192, "vbr": None, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None
    assert result["spectral_profile_kbps"] == 320
    assert result["spectral_profile_confidence"] == "low"
    finding = next(x for x in result["findings"] if x["key"] == "spectral_profile_indication")
    assert "approximately 320 kbps" in finding["label"]
    assert "not a recovered source bitrate" in finding["detail"]


@pytest.mark.parametrize(
    "valid_count,ratio,spread,skipped,expected",
    [
        (4, 4 / 6, 250, [], "likely_transcoded"),
        (3, 0.5, 1_100, [], "likely_transcoded"),
        (4, 4 / 6, 1_201, [], "inconclusive"),
        (2, 2 / 6, 100, [], "inconclusive"),
        (4, 4 / 6, 250, [{"start_seconds": 20.0, "end_seconds": 40.0}], "inconclusive"),
    ],
)
def test_unknown_mode_320_coherent_partial_profile_review_thresholds(
    valid_count, ratio, spread, skipped, expected
):
    measurements = _mp3_measurements(18_750)
    measurements.update({
        "cutoff_stable": ratio >= 0.6 and spread <= 1_200,
        "valid_segment_count": valid_count,
        "total_segment_count": 6,
        "valid_segment_ratio": ratio,
        "cutoff_spread_hz": spread,
        "skipped_windows": skipped,
    })
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": None, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == expected
    assert result["estimated_kbps"] is None
    if expected == "likely_transcoded":
        assert result["spectral_profile_kbps"] == 192
        assert result["bulk_confirmation_eligible"] is False
        assert any(f["key"] == "strong_spectral_profile_mismatch" for f in result["findings"])

def test_unknown_mode_320_partial_profile_requires_explicit_known_coverage():
    measurements = _mp3_measurements(18_750)
    measurements.pop("coverage_unknown")
    measurements.update({
        "valid_segment_count": 4,
        "total_segment_count": 6,
        "valid_segment_ratio": 4 / 6,
        "cutoff_spread_hz": 250,
    })
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": None, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"



def test_unknown_mode_320_partial_profile_rejects_unknown_coverage_and_decode_errors():
    for changes in (
        {"coverage_unknown": True},
        {"decode_interrupted": True},
        {"decode_stopped_at_seconds": 80.0},
    ):
        measurements = _mp3_measurements(18_750)
        measurements.update({
            "valid_segment_count": 4,
            "total_segment_count": 6,
            "valid_segment_ratio": 4 / 6,
            "cutoff_spread_hz": 250,
            **changes,
        })
        result = assess_file(
            {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": None, "sample_rate": 44_100},
            measurements,
        )
        assert result["status"] == "inconclusive"


def test_unknown_mode_320_with_high_confidence_profile_at_or_below_192_is_likely_transcoded():
    for cutoff, expected_profile in ((16_700, 128), (18_750, 192)):
        measurements = _mp3_measurements(cutoff)
        measurements.update({
            "cutoff_stable": True, "valid_segment_count": 6,
            "total_segment_count": 6, "valid_segment_ratio": 1.0,
            "cutoff_spread_hz": 24,
        })
        result = assess_file(
            {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": None, "sample_rate": 44_100},
            measurements,
        )
        assert result["status"] == "likely_transcoded"
        assert result["estimated_kbps"] is None
        assert result["spectral_profile_kbps"] == expected_profile
        assert result["spectral_profile_confidence"] == "high"
        # These profiles already met the pre-existing high-confidence bulk
        # confirmation policy before the lower-confidence cohort was added.
        assert result["bulk_confirmation_eligible"] is True
        assert any(f["key"] == "strong_spectral_profile_mismatch" for f in result["findings"])
        assert "not a recovered source bitrate" in result["explanation"]


def test_unknown_mode_320_stable_profile_requires_complete_known_coverage():
    for changes in (
        {"coverage_unknown": True},
        {"skipped_windows": [{"start_seconds": 20.0, "end_seconds": 40.0}]},
        {"decode_interrupted": True},
        {"decode_stopped_at_seconds": 80.0},
    ):
        measurements = _mp3_measurements(18_750)
        measurements.update({
            "cutoff_stable": True,
            "valid_segment_count": 6,
            "total_segment_count": 6,
            "valid_segment_ratio": 1.0,
            "cutoff_spread_hz": 24,
            **changes,
        })
        result = assess_file(
            {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": None, "sample_rate": 44_100},
            measurements,
        )
        assert result["status"] == "inconclusive"


def test_unknown_mode_320_short_track_does_not_bypass_high_confidence_guard():
    measurements = _mp3_measurements(16_700)
    measurements.update({
        "cutoff_stable": True, "valid_segment_count": 2,
        "total_segment_count": 2, "valid_segment_ratio": 1.0,
        "cutoff_spread_hz": 24,
    })
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": None, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"
    assert result["spectral_profile_kbps"] == 128
    assert result["spectral_profile_confidence"] != "high"
    assert not any(f["key"] == "strong_spectral_profile_mismatch" for f in result["findings"])
def test_unknown_mode_320_profile_256_stays_inconclusive_at_ambiguous_boundary():
    measurements = _mp3_measurements(19_700)
    measurements.update({
        "cutoff_stable": True, "valid_segment_count": 6,
        "total_segment_count": 6, "valid_segment_ratio": 1.0,
        "cutoff_spread_hz": 24,
    })
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": None, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"
    assert result["spectral_profile_kbps"] == 256
    assert not any(f["key"] == "strong_spectral_profile_mismatch" for f in result["findings"])


def test_vbr_mp3_gets_cbr_equivalent_spectral_indication_without_source_estimate():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 204, "vbr": True, "sample_rate": 44_100},
        _mp3_measurements(18_600),
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None
    assert result["spectral_profile_kbps"] == 192
    assert result["spectral_profile_confidence"] == "high"
    finding = next(x for x in result["findings"] if x["key"] == "spectral_profile_indication")
    assert "CBR-equivalent" in finding["detail"]
    assert "VBR preset bitrate cannot be inferred" in finding["detail"]


def test_unstable_cbr_mp3_keeps_spectral_tier_separate_from_verdict_estimate():
    measurements = _mp3_measurements(20_100)
    measurements.update({"cutoff_stable": False, "valid_segment_ratio": 0.5, "cutoff_spread_hz": 668})
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 256, "vbr": False, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None
    assert result["spectral_profile_kbps"] == 320
    assert result["spectral_profile_confidence"] == "low"


def test_spectral_profile_confidence_is_high_only_for_repeatable_full_coverage():
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 192, "vbr": False, "sample_rate": 44_100},
        _mp3_measurements(18_750),
    )
    assert result["spectral_profile_kbps"] == 192
    assert result["spectral_profile_confidence"] == "high"

    medium_measurements = _mp3_measurements(18_750)
    medium_measurements.update({
        "valid_segment_count": 4,
        "total_segment_count": 6,
        "valid_segment_ratio": 4 / 6,
        "cutoff_spread_hz": 250,
    })
    medium = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 192, "vbr": False, "sample_rate": 44_100},
        medium_measurements,
    )
    assert medium["spectral_profile_confidence"] == "medium"

    short_measurements = _mp3_measurements(18_750)
    short_measurements.update({
        "valid_segment_count": 1,
        "total_segment_count": 1,
        "valid_segment_ratio": 1.0,
    })
    short_clip = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 192, "vbr": False, "sample_rate": 44_100},
        short_measurements,
    )
    assert short_clip["spectral_profile_confidence"] == "medium"



@pytest.mark.parametrize(
    "coverage_change",
    [
        {"coverage_unknown": True},
        {"skipped_windows": [{"start_seconds": 20.0, "end_seconds": 40.0}]},
        {"decode_interrupted": True},
        {"decode_stopped_at_seconds": 80.0},
    ],
)
def test_unknown_mode_320_stable_256_profile_rejects_incomplete_coverage(coverage_change):
    measurements = _mp3_measurements(19_400)
    measurements.update({
        "cutoff_stable": True,
        "valid_segment_count": 6,
        "total_segment_count": 6,
        "valid_segment_ratio": 1.0,
        "cutoff_spread_hz": 24,
        **coverage_change,
    })

    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": None, "sample_rate": 44_100},
        measurements,
    )

    assert result["status"] == "inconclusive"


@pytest.mark.parametrize(
    "coverage_change",
    [
        {"coverage_unknown": True},
        {"skipped_windows": [{"start_seconds": 20.0, "end_seconds": 40.0}]},
        {"decode_interrupted": True},
        {"decode_stopped_at_seconds": 80.0},
    ],
)
def test_unknown_mode_320_20khz_compatibility_rejects_incomplete_coverage(coverage_change):
    measurements = _mp3_measurements(20_000)
    measurements.update({
        "cutoff_stable": True,
        "valid_segment_count": 6,
        "total_segment_count": 6,
        "valid_segment_ratio": 1.0,
        "cutoff_spread_hz": 24,
        **coverage_change,
    })

    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": None, "sample_rate": 44_100},
        measurements,
    )

    assert result["status"] == "inconclusive"


@pytest.mark.parametrize(
    "cutoff,expected",
    [
        (19_089, "likely_transcoded"),
        (19_090, "inconclusive"),
    ],
)
def test_unknown_mode_320_lower_profile_boundary_at_192_to_256_reference(cutoff, expected):
    measurements = _mp3_measurements(cutoff)
    measurements.update({
        "cutoff_stable": False,
        "valid_segment_count": 3,
        "total_segment_count": 6,
        "valid_segment_ratio": 0.5,
        "cutoff_spread_hz": 1_200,
        "coverage_unknown": False,
    })
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320, "vbr": None, "sample_rate": 44_100},
        measurements,
    )
    assert result["status"] == expected
    if expected == "likely_transcoded":
        assert result["spectral_profile_kbps"] == 192
        assert result["bulk_confirmation_eligible"] is False
    else:
        assert result["spectral_profile_kbps"] == 256
