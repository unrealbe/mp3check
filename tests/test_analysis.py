import numpy as np

from app.analysis import analyze_segments, assess_file, estimate_mp3_bitrate


SAMPLE_RATE = 44_100
N_FFT = 4096
HOP = 2048


def spectrum_with_cutoff(cutoff_hz, frames=430):
    freqs = np.fft.rfftfreq(N_FFT, 1 / SAMPLE_RATE)
    profile = np.where(freqs <= cutoff_hz, -10.0, -70.0)
    return np.tile(profile, (frames, 1)).astype(np.float32)


def test_segment_analysis_detects_stable_cutoff():
    result = analyze_segments(
        spectrum_with_cutoff(16_000), SAMPLE_RATE, HOP, N_FFT
    )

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
    first = spectrum_with_cutoff(15_000, frames=215)
    second = spectrum_with_cutoff(19_000, frames=215)
    result = analyze_segments(
        np.vstack((first, second)), SAMPLE_RATE, HOP, N_FFT
    )

    assert result["cutoff_spread_hz"] > 1_200
    assert result["cutoff_stable"] is False


def test_mp3_bitrate_estimate_is_only_a_tier_lookup():
    assert estimate_mp3_bitrate(17_400) == 128
    assert estimate_mp3_bitrate(None) is None
    assert estimate_mp3_bitrate(15_200) is None
    assert estimate_mp3_bitrate(18_900) == 192
    assert estimate_mp3_bitrate(20_000) == 256


def test_mp3_metadata_mismatch_is_flagged_with_explanation():
    measurements = {
        "cutoff_hz": 17_400,
        "cutoff_stable": True,
        "valid_segment_ratio": 1.0,
        "cutoff_spread_hz": 0,
    }
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320},
        measurements,
    )

    assert result["status"] == "likely_transcoded"
    assert result["estimated_kbps"] == 128
    assert result["findings"]
    assert "does not prove" in result["explanation"]


def test_lossless_file_with_cutoff_is_inconclusive_not_fake():
    measurements = {
        "cutoff_hz": 16_000,
        "cutoff_stable": True,
        "valid_segment_ratio": 1.0,
        "cutoff_spread_hz": 0,
    }
    result = assess_file(
        {"codec": "flac", "lossless": True, "claimed_kbps": 900},
        measurements,
    )

    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None


def test_non_mp3_lossy_codec_does_not_use_mp3_bitrate_mapping():
    measurements = {
        "cutoff_hz": 16_000,
        "cutoff_stable": True,
        "valid_segment_ratio": 1.0,
        "cutoff_spread_hz": 0,
    }
    result = assess_file(
        {"codec": "aac", "lossless": False, "claimed_kbps": 256},
        measurements,
    )

    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None



def test_mp3_cutoff_below_calibrated_range_is_inconclusive():
    measurements = {
        "cutoff_hz": 15_200,
        "cutoff_stable": True,
        "valid_segment_ratio": 1.0,
        "cutoff_spread_hz": 0,
    }
    result = assess_file(
        {"codec": "mp3", "lossless": False, "claimed_kbps": 320},
        measurements,
    )

    assert result["status"] == "inconclusive"
    assert result["estimated_kbps"] is None
    assert any(item["key"] == "calibration_range" for item in result["findings"])
