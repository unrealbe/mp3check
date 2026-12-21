"""Regression tests for the 256/320 kbps transition, using cutoffs measured on
LAME 3.100 CBR encodes at 44.1 kHz (see scripts/validate_320_profile.py).

These pin the engine's behaviour on measured profiles. They are not detection
rates: the sources behind the measurements are synthetic or LAME-only.
"""
import pytest

from app.analysis import assess_file

MP3 = {"codec": "mp3", "lossless": False, "vbr": False, "sample_rate": 44_100}


def _measurements(cutoff, spread=5):
    return {
        "cutoff_hz": cutoff,
        "cutoff_stable": True,
        "valid_segment_count": 6,
        "total_segment_count": 6,
        "valid_segment_ratio": 1.0,
        "cutoff_spread_hz": spread,
    }


def _assess(claimed, cutoff, spread=5):
    return assess_file({**MP3, "claimed_kbps": claimed}, _measurements(cutoff, spread))


# Case A: a normal 256 kbps LAME source (cutoff ~19.4 kHz) re-encoded as 320
# must remain detectable. Same for 224 (same tier) and 192 (cutoff ~18.75 kHz).
@pytest.mark.parametrize("cutoff,tier", [(19_434, 256), (18_745, 192)])
def test_lower_bitrate_source_transcoded_to_320_is_likely_transcoded(cutoff, tier):
    result = _assess(320, cutoff)
    assert result["status"] == "likely_transcoded"
    assert result["estimated_kbps"] == tier


# Case C: genuine encodes at the measured cutoffs are not accused.
@pytest.mark.parametrize("claimed,cutoff", [(320, 20_123), (256, 19_434), (192, 18_745)])
def test_genuine_cbr_at_measured_cutoff_is_consistent(claimed, cutoff):
    assert _assess(claimed, cutoff)["status"] == "consistent"


# Case B (known limitation): a 256 kbps source made with a lowpass of 20 kHz or
# higher measures ~20.1 kHz, exactly like a genuine 320, so its 320 transcode
# cannot be told apart from the cutoff alone. If this ever starts returning
# likely_transcoded because a new signal was added, update this test and the
# README limitation on purpose.
def test_256_source_with_20khz_lowpass_transcoded_to_320_is_indistinguishable_from_genuine_320():
    genuine_320 = _assess(320, 20_123, spread=6)
    transcoded_from_256_lp20 = _assess(320, 20_123, spread=0)
    assert genuine_320["status"] == "consistent"
    assert transcoded_from_256_lp20["status"] == genuine_320["status"]
    assert transcoded_from_256_lp20["estimated_kbps"] == genuine_320["estimated_kbps"] == 320
    # The verdict is "compatible with", never a claim that the file is original.
    assert "not proof" in transcoded_from_256_lp20["explanation"] or \
        "does not prove" in transcoded_from_256_lp20["explanation"]


# A genuine 224 shares the 256 tier cutoff; reporting a lower bitrate than the
# spectral tier is inconclusive, never a transcode.
def test_genuine_224_is_inconclusive_not_transcoded():
    result = _assess(224, 19_434)
    assert result["status"] == "inconclusive"

