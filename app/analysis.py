"""Evidence-oriented spectral analysis helpers.

These functions report observable spectral patterns. They do not prove an
audio file's provenance or recover its original encoding bitrate.
"""
from __future__ import annotations

import numpy as np

# Typical low-pass points for common MP3/LAME settings. This is an indicative
# lookup, not a universal mapping and not suitable for AAC/Opus estimates.
# Conservative profile boundaries based on the current 44.1 kHz LAME calibration.
# Values are heuristic equivalents, not recovered source bitrates. Below 16 kHz
# the current calibration is insufficient, so no estimate is returned.
MP3_TIERS = (
    (18_300, 128),
    (19_600, 192),
    (20_200, 256),
)
MIN_CALIBRATED_CUTOFF_HZ = 16_000
MIN_REFERENCE_HZ = 6_000
SEARCH_START_HZ = 12_000
SUSTAINED_DROP_HZ = 1_000
DROP_DB = 25.0


def _smooth(values: np.ndarray, width: int = 9) -> np.ndarray:
    """Smooth a one-dimensional spectrum with an odd-width moving average."""
    width = max(1, int(width))
    if width % 2 == 0:
        width += 1
    if width == 1:
        return values
    kernel = np.ones(width, dtype=np.float64) / width
    pad = width // 2
    return np.convolve(np.pad(values, pad, mode="edge"), kernel, mode="valid")


def _segment_cutoff(segment: np.ndarray, sample_rate: int, n_fft: int) -> float | None:
    """Find a sustained spectral drop relative to the segment's mid/high band."""
    if segment.size == 0:
        return None
    profile = np.percentile(segment, 95, axis=0)
    profile = _smooth(profile, 9)
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sample_rate)
    reference = (freqs >= MIN_REFERENCE_HZ) & (freqs <= 14_000)
    if not np.any(reference):
        return None
    reference_level = float(np.max(profile[reference]))
    threshold = reference_level - DROP_DB
    candidates = np.where((freqs >= SEARCH_START_HZ) & (profile <= threshold))[0]
    bins_for_sustain = max(1, int(round(SUSTAINED_DROP_HZ / (sample_rate / n_fft))))
    for index in candidates:
        end = min(len(profile), index + bins_for_sustain)
        if end - index >= bins_for_sustain and np.all(profile[index:end] <= threshold):
            return float(freqs[index])
    return None


def analyze_segments(
    spectrum_db: np.ndarray,
    sample_rate: int,
    hop_length: int,
    n_fft: int,
    segment_seconds: float = 10.0,
) -> dict:
    """Measure spectral-drop locations in time segments and summarize stability."""
    if spectrum_db.ndim != 2 or spectrum_db.shape[0] == 0:
        raise ValueError("spectrum_db must be a non-empty frames-by-frequencies array")
    if sample_rate <= 0 or hop_length <= 0 or n_fft <= 0 or segment_seconds <= 0:
        raise ValueError("sample_rate, hop_length, n_fft and segment_seconds must be positive")

    frames_per_segment = max(1, int(round(segment_seconds * sample_rate / hop_length)))
    cutoffs = []
    for start in range(0, spectrum_db.shape[0], frames_per_segment):
        segment = spectrum_db[start : start + frames_per_segment]
        cutoff = _segment_cutoff(segment, sample_rate, n_fft)
        cutoffs.append(None if cutoff is None else round(cutoff))

    valid = [float(value) for value in cutoffs if value is not None]
    if not valid:
        return {
            "segment_cutoffs_hz": cutoffs,
            "cutoff_hz": None,
            "valid_segment_ratio": 0.0,
            "cutoff_spread_hz": None,
            "cutoff_stable": False,
        }

    median = float(np.median(valid))
    spread = float(np.percentile(valid, 75) - np.percentile(valid, 25))
    valid_ratio = len(valid) / len(cutoffs)
    return {
        "segment_cutoffs_hz": cutoffs,
        "cutoff_hz": round(median),
        "valid_segment_ratio": round(valid_ratio, 3),
        "cutoff_spread_hz": round(spread),
        "cutoff_stable": valid_ratio >= 0.6 and spread <= 1_200,
    }


def estimate_mp3_bitrate(cutoff_hz: float | None) -> int | None:
    """Return a rough MP3/LAME-equivalent tier, never an exact source bitrate."""
    if cutoff_hz is None or cutoff_hz < MIN_CALIBRATED_CUTOFF_HZ:
        return None
    for limit, kbps in MP3_TIERS:
        if cutoff_hz < limit:
            return kbps
    return 320


def assess_file(info: dict, measurements: dict) -> dict:
    """Turn measurements into a cautious assessment with explicit evidence."""
    codec = str(info.get("codec", "")).lower()
    cutoff = measurements.get("cutoff_hz")
    stable = bool(measurements.get("cutoff_stable"))
    estimated = estimate_mp3_bitrate(cutoff) if codec == "mp3" else None
    claimed = info.get("claimed_kbps")
    findings = []

    if cutoff is None:
        findings.append({
            "key": "spectral_cutoff",
            "label": "No sustained high-frequency cutoff detected",
            "level": "neutral",
            "detail": "The sampled spectrum did not contain a sustained drop matching the detector's criteria. This does not prove lossless or original-quality audio.",
        })
        return {
            "status": "inconclusive",
            "estimated_kbps": None,
            "findings": findings,
            "explanation": "No clear spectral cutoff was detected. There is not enough evidence to infer the source bitrate.",
        }

    findings.append({
        "key": "spectral_cutoff",
        "label": f"Spectral drop detected near {cutoff / 1000:.1f} kHz",
        "level": "warning",
        "detail": "This is a measured spectral feature, not a direct measurement of the encoder bitrate.",
    })
    findings.append({
        "key": "cutoff_stability",
        "label": "Cutoff is stable across sampled segments" if stable else "Cutoff is not sufficiently stable across sampled segments",
        "level": "supporting" if stable else "uncertain",
        "detail": f"{measurements.get('valid_segment_ratio', 0) * 100:.0f}% of segments had a detectable drop; interquartile spread: {measurements.get('cutoff_spread_hz') if measurements.get('cutoff_spread_hz') is not None else 'n/a'} Hz.",
    })

    if info.get("lossless"):
        findings.append({
            "key": "lossless_interpretation",
            "label": "Lossless container with a restricted spectrum",
            "level": "warning" if stable else "uncertain",
            "detail": "This can be consistent with a lossy transcode, but the original recording or mastering may itself have limited high-frequency content.",
        })
        return {
            "status": "inconclusive",
            "estimated_kbps": None,
            "findings": findings,
            "explanation": "A restricted spectrum was observed in a lossless file, but spectral content alone cannot distinguish a lossy transcode from the characteristics of the original recording.",
        }

    if codec != "mp3":
        findings.append({
            "key": "codec_mapping",
            "label": f"No calibrated bitrate mapping for {codec or 'unknown codec'}",
            "level": "uncertain",
            "detail": "The MP3/LAME cutoff lookup is not applied to this codec.",
        })
        return {
            "status": "inconclusive",
            "estimated_kbps": None,
            "findings": findings,
            "explanation": f"A spectral drop was detected, but MP3Check does not currently have a calibrated bitrate mapping for {codec or 'this codec'}.",
        }

    if not stable:
        return {
            "status": "inconclusive",
            "estimated_kbps": estimated,
            "findings": findings,
            "explanation": "A spectral drop was detected, but it varies too much between time segments for a reliable bitrate comparison.",
        }

    if estimated is None:
        findings.append({
            "key": "calibration_range",
            "label": "Cutoff is below the calibrated MP3 range",
            "level": "uncertain",
            "detail": "The detector found a stable cutoff, but MP3Check does not have a sufficiently reliable bitrate profile for this low-frequency range.",
        })
        return {
            "status": "inconclusive",
            "estimated_kbps": None,
            "findings": findings,
            "explanation": "A stable spectral cutoff was detected below the currently calibrated MP3 range. No source-bitrate estimate or transcode verdict is made.",
        }

    findings.append({
        "key": "mp3_equivalent",
        "label": f"Cutoff resembles a common MP3/LAME setting near {estimated} kbps",
        "level": "supporting",
        "detail": "This is a heuristic encoder-profile comparison, not a recovered source bitrate.",
    })
    if claimed and estimated and claimed >= estimated * 1.25:
        findings.append({
            "key": "bitrate_mismatch",
            "label": f"Reported {claimed} kbps is substantially higher than the spectral estimate",
            "level": "warning",
            "detail": "A higher-bitrate re-encode can retain the spectral limitations of a lower-bitrate source.",
        })
        return {
            "status": "likely_transcoded",
            "estimated_kbps": estimated,
            "findings": findings,
            "explanation": f"The file reports {claimed} kbps, while its stable spectral cutoff resembles a common MP3/LAME setting near {estimated} kbps. This mismatch is consistent with a lower-bitrate source being re-encoded at a higher bitrate, but does not prove that history.",
        }

    findings.append({
        "key": "bitrate_comparison",
        "label": "No substantial reported-versus-estimated bitrate mismatch",
        "level": "supporting",
        "detail": "The reported bitrate is broadly compatible with this rough MP3/LAME spectral estimate.",
    })
    return {
        "status": "consistent",
        "estimated_kbps": estimated,
        "findings": findings,
        "explanation": f"The observed cutoff is stable and broadly compatible with a common MP3/LAME profile near {estimated} kbps. This is not proof that the file is an original encode.",
    }
