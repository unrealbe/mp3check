"""Evidence-oriented spectral analysis helpers.

These functions report observable spectral patterns. They do not prove an
audio file's provenance or recover its original encoding bitrate.
"""
from __future__ import annotations

import numpy as np

# Indicative lookup from the detected low-pass cliff to the nearest common
# MP3/LAME CBR setting (44.1 kHz). Boundaries are midpoints between cliff
# frequencies measured with this detector on LAME encodes of three different
# test signals (flat, natural roll-off, CD brick-wall; results agreed within
# ~50 Hz): 96/112k = 15.3 kHz, 128k = 16.7, 160k = 17.4, 192k = 18.75,
# 224/256k = 19.4, 320k = 20.1. 96k and 112k (and 224k and 256k) are not
# separable. Heuristic only; not for AAC/Opus; other encoders differ.
MP3_TIERS = (
    (16_000, 112),
    (17_030, 128),
    (18_060, 160),
    (19_090, 192),
    (19_780, 256),
)
MIN_CALIBRATED_CUTOFF_HZ = 14_500
# The 256/320 calibration boundary is not precise enough for a hard verdict.
# Treat a 300 Hz band around its midpoint as inconclusive for a claimed 320 kbps.
HIGH_BITRATE_BOUNDARY_HZ = MP3_TIERS[-1][0]
HIGH_BITRATE_BOUNDARY_MARGIN_HZ = 300
# Narrow compatibility threshold for unknown-mode, claimed 320 kbps MP3s.
UNKNOWN_MODE_320_MIN_CUTOFF_HZ = 19_900
SEARCH_START_HZ = 12_000
# An encoder low-pass is a cliff: tens of dB lost within a few hundred Hz.
# A natural high-frequency roll-off loses a few dB per 500 Hz.
CLIFF_WINDOW_HZ = 500
CLIFF_DB = 30.0
# Check up to this much spectrum after the cliff for a sustained low level.
# Only MIN_SUSTAIN_HZ must be available and remain low; cliffs close to
# Nyquist have less room above them.
SUSTAIN_CHECK_HZ = 1_000
MIN_SUSTAIN_HZ = 300
# The tier lookup was measured on 44.1 kHz LAME CBR encodes only.
CALIBRATED_SAMPLE_RATES = (44_100,)
# Cliffs at or above this are anti-alias filters / Nyquist, not MP3 low-passes.
MAX_CLIFF_HZ = 21_000
# Require at least four confirming segments, or all segments when fewer than four are available.
# The 60% minimum ratio still applies.
MIN_VALID_SEGMENTS = 4
DEFAULT_SEGMENT_SECONDS = 20.0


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
    """Find a steep encoder-style spectral cliff, not gradual natural roll-off.

    Returns the frequency halfway down a qualifying cliff, or None when no
    steep, sustained cliff is found or the cliff is at/above MAX_CLIFF_HZ.
    """
    if segment.size == 0:
        return None
    profile = _smooth(np.percentile(segment, 95, axis=0), 9)
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sample_rate)
    bin_hz = sample_rate / n_fft
    window = max(1, int(round(CLIFF_WINDOW_HZ / bin_hz)))
    sustain = max(1, int(round(SUSTAIN_CHECK_HZ / bin_hz)))
    min_sustain = max(1, int(round(MIN_SUSTAIN_HZ / bin_hz)))
    for i in np.where((freqs >= SEARCH_START_HZ) & (freqs < MAX_CLIFF_HZ))[0]:
        if i + window >= len(profile):
            break
        if profile[i] - profile[i + window] < CLIFF_DB:
            continue
        tail = profile[i + window : i + window + sustain]
        if len(tail) < min_sustain or np.any(tail > profile[i] - 0.8 * CLIFF_DB):
            continue
        midpoint = (profile[i] + profile[i + window]) / 2
        j = i + int(np.argmax(profile[i : i + window + 1] <= midpoint))
        return float(freqs[j]) if freqs[j] < MAX_CLIFF_HZ else None
    return None


def analyze_segments(
    spectrum_db: np.ndarray,
    sample_rate: int,
    hop_length: int,
    n_fft: int,
    segment_seconds: float = DEFAULT_SEGMENT_SECONDS,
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
    valid_count = len(valid)
    total_count = len(cutoffs)
    valid_ratio = valid_count / total_count
    required_valid = min(MIN_VALID_SEGMENTS, total_count)
    if not valid:
        return {
            "segment_cutoffs_hz": cutoffs,
            "cutoff_hz": None,
            "valid_segment_count": 0,
            "total_segment_count": total_count,
            "valid_segment_ratio": 0.0,
            "cutoff_spread_hz": None,
            "cutoff_stable": False,
        }

    median = float(np.median(valid))
    spread = float(np.percentile(valid, 75) - np.percentile(valid, 25))
    return {
        "segment_cutoffs_hz": cutoffs,
        "cutoff_hz": round(median),
        "valid_segment_count": valid_count,
        "total_segment_count": total_count,
        "valid_segment_ratio": round(valid_ratio, 3),
        "cutoff_spread_hz": round(spread),
        "cutoff_stable": (
            valid_count >= required_valid
            and valid_ratio >= 0.6
            and spread <= 1_200
        ),
    }


def estimate_mp3_bitrate(cutoff_hz: float | None) -> int | None:
    """Return a LAME CBR-calibrated tier indication, never a source bitrate."""
    if cutoff_hz is None or cutoff_hz < MIN_CALIBRATED_CUTOFF_HZ:
        return None
    for limit, kbps in MP3_TIERS:
        if cutoff_hz < limit:
            return kbps
    return 320


def is_high_320_compatible(info: dict, measurements: dict) -> bool:
    """Match the narrow, exceptionally stable 320 kbps compatibility rule."""
    cutoff = measurements.get("cutoff_hz")
    spread = measurements.get("cutoff_spread_hz")
    try:
        sample_rate = int(info.get("sample_rate") or 0)
    except (TypeError, ValueError):
        sample_rate = 0
    return bool(
        str(info.get("codec", "")).lower() == "mp3"
        and not info.get("lossless", False)
        and info.get("vbr") is False
        and sample_rate in CALIBRATED_SAMPLE_RATES
        and info.get("claimed_kbps") == 320
        and cutoff is not None
        and cutoff >= 19_850
        and measurements.get("cutoff_stable") is True
        and not measurements.get("coverage_unknown", False)
        and measurements.get("valid_segment_ratio", 0) >= 0.9
        and spread is not None
        and spread <= 100
    )


def _assess_file(info: dict, measurements: dict) -> dict:
    """Turn measurements into a cautious assessment with explicit evidence."""
    codec = str(info.get("codec", "")).lower()
    cutoff = measurements.get("cutoff_hz")
    stable = bool(measurements.get("cutoff_stable"))
    claimed = info.get("claimed_kbps")
    findings = []
    sampled_windows = measurements.get("sampled_windows") or []
    if sampled_windows:
        positions = ", ".join(
            f"{window['start_seconds']:.1f}–{window['end_seconds']:.1f}s"
            for window in sampled_windows
        )
        findings.append({
            "key": "sampling_coverage",
            "label": "Distributed samples across the full track",
            "level": "neutral",
            "detail": (
                f"To keep processing bounded, MP3Check analysed "
                f"{len(sampled_windows)} windows distributed across the track: {positions}. "
                "The spectrogram timeline concatenates these windows; it is not continuous track time."
            ),
        })

    skipped_windows = measurements.get("skipped_windows") or []
    if skipped_windows:
        positions = ", ".join(
            f"{window['start_seconds']:.1f}–{window['end_seconds']:.1f}s"
            for window in skipped_windows
        )
        findings.append({
            "key": "windows_skipped",
            "label": "Some sample windows could not be decoded",
            "level": "neutral",
            "detail": (
                f"{len(skipped_windows)} of {len(skipped_windows) + len(sampled_windows)} planned windows "
                f"could not be decoded and were left out ({positions}). The analysis covers only "
                "the successfully decoded windows; the file may be partly damaged."
            ),
        })
    decoded_seconds = measurements.get("decoded_duration_seconds")
    header_seconds = info.get("duration")
    if decoded_seconds is not None and header_seconds and decoded_seconds < float(header_seconds) - 1:
        findings.append({
            "key": "header_duration_mismatch",
            "label": "Header duration is longer than the decodable audio",
            "level": "neutral",
            "detail": (
                f"The file header reports {float(header_seconds):.0f} s, but FFmpeg reached the end "
                f"after {float(decoded_seconds):.0f} s of audio. The file may be truncated."
            ),
        })
    stopped_at = measurements.get("decode_stopped_at_seconds")
    if stopped_at is not None or measurements.get("decode_interrupted"):
        detail = (
            f"FFmpeg stopped decoding near {float(stopped_at):.0f} s. This is not necessarily "
            "the end of the audio; MP3Check also attempted the planned sample windows separately."
            if stopped_at is not None else
            "FFmpeg reported decode errors, but MP3Check recovered usable audio. The analysis may not cover the entire file."
        )
        findings.append({
            "key": "decode_interrupted",
            "label": "Decoding stopped at a damaged or unreadable section",
            "level": "neutral",
            "detail": detail,
        })

    if cutoff is None:
        # Practical library policy: accept a fully sampled 320 kbps CBR file
        # with no detectable lower-bitrate signature. This is compatibility,
        # not proof of provenance; a gently filtered lower-bitrate source
        # cannot be ruled out.
        sampled_windows = measurements.get("sampled_windows") or []
        skipped_windows = measurements.get("skipped_windows") or []
        complete_320_no_cliff = bool(
            codec == "mp3"
            and not info.get("lossless", False)
            and info.get("vbr") is False
            and claimed == 320
            and int(info.get("sample_rate") or 0) == 44_100
            and int(measurements.get("total_segment_count") or 0) >= 4
            and int(measurements.get("valid_segment_count") or 0) == 0
            and len(sampled_windows) >= 4
            and not skipped_windows
            and not measurements.get("coverage_unknown", False)
            and not measurements.get("decode_interrupted")
            and measurements.get("decode_stopped_at_seconds") is None
        )
        if complete_320_no_cliff:
            findings.append({
                "key": "high_bitrate_no_cliff_compatibility",
                "label": "320 kbps compatible — no lower-bitrate signature detected",
                "level": "neutral",
                "detail": (
                    "The file reports 320 kbps CBR at 44.1 kHz. At least four "
                    "distributed sample windows were decoded successfully and no "
                    "encoder-style high-frequency cliff was detected. MP3Check "
                    "treats this as compatible with a 320 kbps profile for practical "
                    "library review. A lower-bitrate source with gentle filtering "
                    "cannot be ruled out; this is not proof of original encoding."
                ),
            })
            return {
                "status": "consistent",
                "estimated_kbps": None,
                "findings": findings,
                "explanation": (
                    "The file reports 320 kbps CBR and the complete sampled analysis "
                    "found no obvious lower-bitrate spectral signature. It is accepted "
                    "as 320 kbps profile-compatible for practical library review; "
                    "this does not prove that it was originally encoded at 320 kbps."
                ),
            }
        if info.get("lossless"):
            findings.append({
                "key": "lossless_interpretation",
                "label": "Lossless file — source history unknown",
                "level": "neutral",
                "detail": "No encoder-style high-frequency cliff was detected. This cannot establish whether the file is a secure CD rip or whether it was previously encoded from lossy audio.",
            })
            explanation = (
                "This lossless file has no detected encoder-style spectral cliff, but spectral analysis cannot establish its rip quality or encoding history. "
                "An Exact Audio Copy log and AccurateRip result, if available, are more relevant evidence for a CD rip."
            )
        else:
            findings.append({
                "key": "spectral_cutoff",
                "label": "No encoder-style high-frequency cliff detected",
                "level": "neutral",
                "detail": "The sampled spectrum did not contain a steep, sustained drop matching the detector's criteria. This does not prove lossless or original-quality audio.",
            })
            explanation = "No clear encoder-style spectral cliff was detected. There is not enough evidence to infer the source bitrate."
        return {
            "status": "inconclusive",
            "estimated_kbps": None,
            "findings": findings,
            "explanation": explanation,
        }

    findings.append({
        "key": "spectral_cutoff",
        "label": f"Steep spectral cliff detected near {cutoff / 1000:.1f} kHz",
        "level": "warning",
        "detail": "This is a measured spectral feature, not a direct measurement of the encoder bitrate.",
    })
    findings.append({
        "key": "cutoff_stability",
        "label": (
            f"Cliff confirmed in {measurements.get('valid_segment_count', 0)}/"
            f"{measurements.get('total_segment_count', 0)} sampled segments"
        ),
        "level": "supporting" if stable else "uncertain",
        "detail": (
            f"{measurements.get('valid_segment_count', 0)} of "
            f"{measurements.get('total_segment_count', 0)} segments had a detectable cliff "
            f"({measurements.get('valid_segment_ratio', 0) * 100:.0f}%); "
            f"interquartile spread: {measurements.get('cutoff_spread_hz') if measurements.get('cutoff_spread_hz') is not None else 'n/a'} Hz. "
            f"At least {min(MIN_VALID_SEGMENTS, measurements.get('total_segment_count', 0))} "
            "segments must confirm the cliff."
        ),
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
            "detail": "The LAME CBR cutoff lookup is not applied to this codec.",
        })
        return {
            "status": "inconclusive",
            "estimated_kbps": None,
            "findings": findings,
            "explanation": f"A spectral cliff was detected, but MP3Check does not currently have a calibrated bitrate mapping for {codec or 'this codec'}.",
        }

    # Only an explicitly identified CBR stream may use this CBR calibration.
    # True means VBR; None means the encoding mode could not be established.
    if info.get("vbr") is not False:
        is_vbr = info.get("vbr") is True
        findings.append({
            "key": "vbr_not_calibrated" if is_vbr else "encoding_mode_unknown",
            "label": "Variable-bitrate (VBR) MP3" if is_vbr else "MP3 encoding mode unknown",
            "level": "uncertain",
            "detail": (
                "The cutoff lookup was measured on constant-bitrate (CBR) LAME encodes. "
                "VBR presets have their own low-pass points and a reported average bitrate."
                if is_vbr else
                "No recognized Xing/Info marker or sufficiently complete frame sample established "
                "CBR encoding. A stable cutoff may be compared with LAME CBR reference profiles "
                "for context, but that comparison is not used as a bitrate estimate or verdict."
            ),
        })
        # A stable cliff near 20 kHz is strong compatibility evidence for a
        # high-bitrate 320 kbps file, even when Xing/Info metadata is absent.
        # This is deliberately a narrow compatibility pass: it does not infer
        # CBR/VBR mode or claim a recovered source bitrate.
        if (
            not is_vbr
            and stable
            and claimed == 320
            and int(info.get("sample_rate") or 0) == 44_100
            and cutoff >= UNKNOWN_MODE_320_MIN_CUTOFF_HZ
            and not measurements.get("coverage_unknown", False)
            and not measurements.get("skipped_windows")
            and not measurements.get("decode_interrupted", False)
            and measurements.get("decode_stopped_at_seconds") is None
        ):
            findings.append({
                "key": "high_bitrate_spectral_compatibility",
                "label": "Stable high-frequency cutoff is compatible with 320 kbps",
                "level": "supporting",
                "detail": (
                    "The stable cliff is near 20 kHz, consistent with high-bitrate MP3 "
                    "encoding. Because the encoding mode is unknown, no CBR calibration "
                    "or exact bitrate estimate is claimed."
                ),
            })
            return {
                "status": "consistent",
                "estimated_kbps": None,
                "findings": findings,
                "explanation": (
                    f"The file reports 320 kbps and has a stable spectral cliff near "
                    f"{cutoff / 1000:.1f} kHz. This high-frequency profile is compatible "
                    "with a 320 kbps MP3, although the encoding mode is unknown and the "
                    "measurement does not prove the file's encoding history."
                ),
            }
        # Unknown-mode 320 kbps files can still provide strong transcode
        # review evidence when the detected cliffs are coherent, even if they
        # do not meet the high-confidence profile threshold below. This mirrors
        # the conservative partial-coverage path used for explicit CBR files.
        # It is a review signal only: no recovered source bitrate is claimed.
        partial_profile = estimate_mp3_bitrate(cutoff) if not is_vbr else None
        partial_ratio = float(measurements.get("valid_segment_ratio") or 0.0)
        partial_spread = measurements.get("cutoff_spread_hz")
        partial_valid = int(measurements.get("valid_segment_count") or 0)
        partial_total = int(measurements.get("total_segment_count") or 0)
        high_confidence_profile = (
            stable
            and partial_valid >= MIN_VALID_SEGMENTS
            and partial_total >= MIN_VALID_SEGMENTS
            and partial_ratio >= 0.9
            and partial_spread is not None
            and partial_spread <= 300
            and cutoff < HIGH_BITRATE_BOUNDARY_HZ - HIGH_BITRATE_BOUNDARY_MARGIN_HZ
        )
        partial_coverage_ok = (
            not measurements.get("coverage_unknown", False)
            and not measurements.get("skipped_windows")
            and not measurements.get("decode_interrupted", False)
            and measurements.get("decode_stopped_at_seconds") is None
        )
        if (
            not is_vbr
            and claimed == 320
            and int(info.get("sample_rate") or 0) == 44_100
            and partial_profile is not None
            and partial_profile <= 192
            and partial_valid >= 3
            and partial_total >= 3
            and partial_ratio >= 0.5
            and partial_spread is not None
            and partial_spread <= 1_200
            and partial_coverage_ok
            and measurements.get("coverage_unknown") is False
        ):
            findings.append({
                "key": "strong_spectral_profile_mismatch",
                "label": "Coherent lower-bitrate spectral signature in a reported 320 kbps MP3",
                "level": "warning",
                "detail": (
                    f"The file reports 320 kbps, while {partial_valid}/{partial_total} "
                    f"segments show a coherent cutoff closest to the {partial_profile} kbps "
                    f"LAME CBR reference (spread {partial_spread} Hz). Encoding mode is "
                    "unknown, so this is a review signal—not a recovered source bitrate or "
                    "proof of a transcode. Naturally band-limited masters and other encoders "
                    "can produce similar profiles."
                ),
            })
            return {
                "status": "likely_transcoded",
                "estimated_kbps": None,
                # Preserve the existing bulk-confirm policy for profiles that
                # already satisfy the stable high-confidence fallback. Only
                # newly admitted lower-confidence profiles remain review-only.
                "bulk_confirmation_eligible": high_confidence_profile,
                "spectral_profile_kbps": partial_profile,
                "findings": findings,
                "explanation": (
                    f"The file reports 320 kbps, but its coherent spectral signature "
                    f"resembles the {partial_profile} kbps LAME CBR reference. The encoding "
                    "mode is unknown; this is a likely-transcode review candidate, not a "
                    "recovered source bitrate or proof of provenance."
                ),
            }

        # When mode is unknown, a stable cliff can still be compared with the
        # LAME CBR calibration as a reference profile. This is deliberately
        # not treated as a source-bitrate estimate or transcode verdict.
        if not is_vbr:
            sample_rate = int(info.get("sample_rate") or 0)
            spread = measurements.get("cutoff_spread_hz")
            ratio = float(measurements.get("valid_segment_ratio") or 0.0)
            profile = (
                estimate_mp3_bitrate(cutoff)
                if sample_rate in CALIBRATED_SAMPLE_RATES
                and stable
                and ratio >= 0.9
                and spread is not None
                and spread <= 300
                else None
            )
            if profile is not None:
                # Unknown-mode files still lack a calibrated CBR verdict, but a
                # reported 320 kbps file with a clearly lower, repeatable profile
                # is useful review evidence. Keep the 256/320 transition band
                # excluded because those profiles are not reliably separable.
                strong_320_mismatch = (
                    claimed == 320
                    and profile <= 256
                    and cutoff < HIGH_BITRATE_BOUNDARY_HZ - HIGH_BITRATE_BOUNDARY_MARGIN_HZ
                    and int(measurements.get("valid_segment_count") or 0) >= MIN_VALID_SEGMENTS
                    and int(measurements.get("total_segment_count") or 0) >= MIN_VALID_SEGMENTS
                    and not measurements.get("coverage_unknown", False)
                    and not measurements.get("skipped_windows")
                    and not measurements.get("decode_interrupted", False)
                    and measurements.get("decode_stopped_at_seconds") is None
                )
                findings.append({
                    "key": "unknown_mode_spectral_profile",
                    "label": f"Closest LAME CBR reference profile: {profile} kbps",
                    "level": "warning" if strong_320_mismatch else "neutral",
                    "detail": (
                        f"The stable {cutoff / 1000:.1f} kHz cliff is closest to the "
                        f"{profile} kbps LAME CBR calibration profile. The encoding mode "
                        "is unknown, so this is a reference comparison only—not a recovered "
                        "source bitrate. Other encoders or a naturally band-limited master "
                        "can produce a similar spectral profile."
                    ),
                })
                if strong_320_mismatch:
                    findings.append({
                        "key": "strong_spectral_profile_mismatch",
                        "label": "Strong spectral mismatch with the reported 320 kbps",
                        "level": "warning",
                        "detail": (
                            f"The file reports 320 kbps, but its stable spectrum is closest "
                            f"to the {profile} kbps LAME CBR reference profile. This is a "
                            "strong reason to review the file as a likely transcode. The "
                            "encoding mode is unknown and the profile is not a recovered "
                            "source bitrate; other encoders or a band-limited original master "
                            "can produce a similar result. This is not confirmation."
                        ),
                    })
                    return {
                        "status": "likely_transcoded",
                        "estimated_kbps": None,
                        "spectral_profile_kbps": profile,
                        "findings": findings,
                        "explanation": (
                            f"The file reports 320 kbps, but its stable spectral profile "
                            f"strongly resembles the {profile} kbps LAME CBR reference. "
                            "Encoding mode is unknown, so this is a strong spectral mismatch "
                            "for review—not a recovered source bitrate or proof of a transcode. "
                            "Other encoders and naturally band-limited masters can produce "
                            "similar profiles."
                        ),
                    }
                return {
                    "status": "inconclusive",
                    "estimated_kbps": None,
                    "spectral_profile_kbps": profile,
                    "findings": findings,
                    "explanation": (
                        f"A stable spectral cliff near {cutoff / 1000:.1f} kHz matches most "
                        f"closely with the {profile} kbps LAME CBR reference profile. Because "
                        "the MP3 encoding mode is unknown, this is only a spectral profile "
                        "indication; it is not a source-bitrate estimate or a transcode verdict."
                    ),
                }
        return {
            "status": "inconclusive",
            "estimated_kbps": None,
            "findings": findings,
            "explanation": (
                f"This is a VBR MP3 with a spectral cliff near {cutoff / 1000:.1f} kHz "
                f"(reported average {claimed or 'unknown'} kbps). MP3Check has no calibrated "
                "VBR profile, so it makes no bitrate estimate or transcode verdict."
                if is_vbr else
                f"A spectral cliff near {cutoff / 1000:.1f} kHz was detected, but the MP3 "
                "encoding mode could not be established, so MP3Check cannot provide a reliable "
                "LAME CBR reference comparison for this sample rate, cutoff range or spectral "
                "stability."
            ),
        }

    sample_rate = int(info.get("sample_rate") or 0)
    if sample_rate not in CALIBRATED_SAMPLE_RATES:
        findings.append({
            "key": "sample_rate_not_calibrated",
            "label": f"No calibrated profile for {sample_rate} Hz",
            "level": "uncertain",
            "detail": "The cutoff lookup was measured on 44.1 kHz LAME CBR encodes only.",
        })
        return {
            "status": "inconclusive",
            "estimated_kbps": None,
            "findings": findings,
            "explanation": f"A spectral cliff near {cutoff / 1000:.1f} kHz was detected, but MP3Check only has a calibrated bitrate profile for 44.1 kHz files.",
        }

    estimated = estimate_mp3_bitrate(cutoff)
    # Apply the confidence guard before both stable and low-confidence paths.
    # Otherwise an unstable segment set could still expose a tier estimate.
    spread = measurements.get("cutoff_spread_hz")
    if claimed is not None and estimated is not None and claimed < estimated and spread is not None and spread > 300:
        findings.append({
            "key": "spectral_profile_unstable",
            "label": "Cutoff varies too much for a reliable bitrate indication",
            "level": "uncertain",
            "detail": (
                f"The interquartile spread is {spread} Hz, above the "
                "300 Hz confidence limit used for this profile comparison. "
                "The median cutoff alone is not enough to assign a reliable tier."
            ),
        })
        return {
            "status": "inconclusive",
            "estimated_kbps": None,
            "findings": findings,
            "explanation": (
                f"The file reports {claimed} kbps and the median cutoff is near "
                f"{cutoff / 1000:.1f} kHz, but the cutoff varies too much between "
                f"segments ({spread} Hz spread) to assign a reliable LAME CBR "
                "profile. This opposite-direction difference is not evidence "
                "of a transcode."
            ),
        }
    if not stable:
        # A low overall detection ratio need not invalidate a transcode signal
        # when the detected cliffs themselves agree closely across segments.
        # Keep the source-bitrate estimate explicitly low-confidence.
        ratio = float(measurements.get("valid_segment_ratio") or 0.0)
        spread = measurements.get("cutoff_spread_hz")
        strong_mismatch = bool(claimed and estimated and claimed >= estimated * 1.5)
        coherent_cliff = ratio >= 0.5 and spread is not None and spread <= 1_200
        if strong_mismatch and coherent_cliff:
            findings.append({
                "key": "transcode_indicator",
                "label": "Consistent lower-bitrate spectral signature in detected segments",
                "level": "warning",
                "detail": (
                    f"The cliff was detected in {ratio * 100:.0f}% of sampled segments and "
                    f"the detected cutoffs agree within an interquartile spread of {spread} Hz. "
                    "This supports a transcode assessment, but not a precise source-bitrate claim."
                ),
            })
            findings.append({
                "key": "source_bitrate_confidence",
                "label": f"Estimated source bitrate: approximately {estimated} kbps (low confidence)",
                "level": "uncertain",
                "detail": "The spectral tier is indicative only; segment coverage was insufficient for a reliable exact bitrate comparison.",
            })
            return {
                "status": "likely_transcoded",
                "estimated_kbps": estimated,
                "estimate_confidence": "low",
                "findings": findings,
                "explanation": (
                    "The detected spectral cliffs are coherent and substantially below the reported bitrate, "
                    "which is strong evidence of a lossy transcode. However, the cliff was not present in enough "
                    "segments to assign the source bitrate reliably; the displayed bitrate is only an approximate, "
                    "low-confidence indication."
                ),
            }
        return {
            "status": "inconclusive",
            "estimated_kbps": estimated,
            "estimate_confidence": "low" if estimated is not None else None,
            "findings": findings,
            "explanation": "A spectral cliff was detected, but the available segments do not provide enough coherent evidence for a reliable transcode verdict or bitrate comparison.",
        }

    # The 256/320 calibration boundary is a heuristic midpoint, not a
    # reliably separable encoder cutoff. For a claimed 320 kbps, a cliff
    # within this uncertainty band is not sufficient evidence of a transcode.
    # The upper part of the transition band can be materially closer to
    # the 320 kbps calibration sample than to 256 kbps. Accept this only when
    # the cliff is exceptionally repeatable across the sampled audio. This
    # is compatibility evidence, not proof of encoding history.
    high_320_compatibility = is_high_320_compatible(info, measurements)
    if high_320_compatibility:
        findings.append({
            "key": "high_bitrate_spectral_compatibility",
            "label": "Stable spectral cliff is compatible with 320 kbps",
            "level": "supporting",
            "detail": (
                "The cutoff is in the upper transition band, close to the calibrated 320 kbps profile, and "
                "is highly consistent across sampled segments. This supports "
                "compatibility with 320 kbps, but does not prove the file's "
                "encoding history."
            ),
        })
        findings.append({
            "key": "bitrate_comparison",
            "label": "Reported 320 kbps is spectrally compatible",
            "level": "supporting",
            "detail": "The stable high-frequency cliff is in the upper transition band and exceptionally stable across sampled segments.",
        })
        return {
            "status": "consistent",
            "estimated_kbps": 320,
            "findings": findings,
            "explanation": (
                "The file reports 320 kbps and has a highly stable spectral "
                "cliff close to MP3Check's calibrated 320 kbps profile. The "
                "measurements are compatible with 320 kbps; this is not proof "
                "that the file is an original encode."
            ),
        }

    if (
        claimed == 320
        and abs(cutoff - HIGH_BITRATE_BOUNDARY_HZ) <= HIGH_BITRATE_BOUNDARY_MARGIN_HZ
    ):
        findings.append({
            "key": "high_bitrate_boundary",
            "label": "Cutoff is in the ambiguous 256–320 kbps transition zone",
            "level": "uncertain",
            "detail": (
                "The measured cliff is too close to the LAME 256/320 calibration "
                "boundary to distinguish those profiles reliably. This is not "
                "sufficient evidence that the 320 kbps file was transcoded."
            ),
        })
        findings.append({
            "key": "bitrate_comparison",
            "label": "No reliable evidence of a lower-bitrate source",
            "level": "supporting",
            "detail": "The reported 320 kbps is not contradicted by the spectral measurement, but the available evidence is not strong enough for a consistent verdict.",
        })
        return {
            "status": "inconclusive",
            "estimated_kbps": estimated,
            "findings": findings,
            "explanation": (
                "The file reports 320 kbps, but its spectral cliff remains "
                "inside the ambiguous 256–320 kbps transition zone and does "
                "not meet the stricter stability criteria for a compatibility pass."
            ),
        }

    if estimated is None:
        findings.append({
            "key": "calibration_range",
            "label": "Cliff is below the calibrated MP3 range",
            "level": "uncertain",
            "detail": "The detector found a stable cliff, but MP3Check does not have a sufficiently reliable bitrate profile for this low-frequency range.",
        })
        return {
            "status": "inconclusive",
            "estimated_kbps": None,
            "findings": findings,
            "explanation": "A stable spectral cliff was detected below the currently calibrated MP3 range. No source-bitrate estimate or transcode verdict is made.",
        }

    findings.append({
        "key": "mp3_equivalent",
        "label": f"LAME CBR-calibrated indication: cutoff resembles about {estimated} kbps",
        "level": "supporting",
        "detail": "Heuristic comparison with LAME CBR cutoffs measured at 44.1 kHz. Other encoders, earlier filtering or processing can shift the cutoff. This is not a recovered source bitrate.",
    })
    # A spectral tier is a coarse indication, not an exact source-bitrate
    # measurement. For a stable, calibrated CBR profile, any downward mismatch
    # is a useful transcode-review signal. This is deliberately a review status,
    # not proof of provenance or a recovered source bitrate. The ambiguous
    # 256/320 transition band is handled separately above.
    if claimed is None or claimed <= 0:
        findings.append({
            "key": "reported_bitrate_unavailable",
            "label": "Reported bitrate is unavailable",
            "level": "uncertain",
            "detail": "A spectral indication cannot be compared with a valid reported bitrate.",
        })
        return {
            "status": "inconclusive",
            "estimated_kbps": estimated,
            "findings": findings,
            "explanation": "A stable spectral cliff was detected, but there is no valid reported bitrate for comparison. No transcode verdict is made.",
        }

    if claimed < estimated:
        findings.append({
            "key": "bitrate_direction_mismatch",
            "label": f"Reported {claimed} kbps is lower than the spectral indication near {estimated} kbps",
            "level": "uncertain",
            "detail": "A higher spectral cutoff does not prove that the file is an original encode. The reported average bitrate and LAME CBR spectral indication are not directly interchangeable.",
        })
        return {
            "status": "inconclusive",
            "estimated_kbps": estimated,
            "findings": findings,
            "explanation": f"The file reports {claimed} kbps, while its stable spectral cliff resembles a LAME CBR profile near {estimated} kbps. This opposite-direction difference is not evidence of a transcode, but the measurements do not agree closely enough for a consistent verdict.",
        }

    # A one-tier mismatch is a smaller signal than a multi-tier gap. Require
    # exceptionally repeatable measurements before promoting that case to the
    # manual review queue; larger mismatches retain the existing stable-cutoff
    # requirement above.
    if claimed > estimated and claimed < estimated * 1.25:
        ratio = float(measurements.get("valid_segment_ratio") or 0.0)
        spread = measurements.get("cutoff_spread_hz")
        if ratio < 0.9 or spread is None or spread > 300:
            findings.append({
                "key": "bitrate_mismatch_uncertain",
                "label": f"Reported {claimed} kbps is above the spectral indication near {estimated} kbps",
                "level": "uncertain",
                "detail": (
                    "The difference is only one nearby calibration tier, and the "
                    "measurement does not meet the stricter repeatability requirement "
                    "(at least 90% segment coverage and no more than 300 Hz spread)."
                ),
            })
            return {
                "status": "inconclusive",
                "estimated_kbps": estimated,
                "findings": findings,
                "explanation": (
                    f"The file reports {claimed} kbps, while its stable spectral cliff "
                    f"resembles a LAME CBR profile near {estimated} kbps. Because this is "
                    "only a one-tier difference and the measurements are not exceptionally "
                    "repeatable, MP3Check leaves it inconclusive rather than adding a "
                    "potential false positive to the review queue."
                ),
            }

    if claimed > estimated:
        findings.append({
            "key": "bitrate_mismatch",
            "label": f"Reported {claimed} kbps is above the stable spectral profile near {estimated} kbps",
            "level": "warning",
            "detail": "A file re-encoded at a higher bitrate can retain the spectral limitations of a lower-bitrate source. This is a review signal, not proof of that history.",
        })
        return {
            "status": "likely_transcoded",
            "estimated_kbps": estimated,
            "findings": findings,
            "explanation": f"The file reports {claimed} kbps, while its stable spectral cliff resembles a common LAME CBR profile near {estimated} kbps. This mismatch is consistent with a lower-bitrate source being re-encoded at a higher bitrate, but does not prove that history.",
        }

    findings.append({
        "key": "bitrate_comparison",
        "label": "Reported bitrate agrees with the spectral indication",
        "level": "supporting",
        "detail": "The reported bitrate is compatible with this approximate LAME CBR spectral indication.",
    })
    return {
        "status": "consistent",
        "estimated_kbps": estimated,
        "findings": findings,
        "explanation": f"The observed cliff is stable and broadly compatible with a common LAME CBR profile near {estimated} kbps. This is not proof that the file is an original encode.",
    }



def assess_file(info: dict, measurements: dict) -> dict:
    """Assess a file and expose a qualified MP3 spectral tier when measurable.

    The spectral profile is a CBR-equivalent reference indication, not a
    recovered source bitrate. It remains separate from estimated_kbps, which
    is still governed by the existing stricter assessment and verdict rules.
    """
    result = _assess_file(info, measurements)
    if str(info.get("codec", "")).lower() != "mp3":
        return result

    sample_rate = int(info.get("sample_rate") or 0)
    cutoff = measurements.get("cutoff_hz")
    if sample_rate not in CALIBRATED_SAMPLE_RATES or cutoff is None:
        result.setdefault("spectral_profile_kbps", None)
        result.setdefault("spectral_profile_confidence", None)
        return result

    profile = estimate_mp3_bitrate(cutoff)
    if profile is None:
        result.setdefault("spectral_profile_kbps", None)
        result.setdefault("spectral_profile_confidence", None)
        return result

    stable = bool(measurements.get("cutoff_stable"))
    valid_segments = int(measurements.get("valid_segment_count") or 0)
    total_segments = int(measurements.get("total_segment_count") or 0)
    ratio = float(measurements.get("valid_segment_ratio") or 0.0)
    spread = measurements.get("cutoff_spread_hz")
    if (
        stable
        and valid_segments >= 4
        and total_segments >= 4
        and ratio >= 0.9
        and spread is not None
        and spread <= 300
    ):
        confidence = "high"
    elif stable and spread is not None and spread <= 300:
        confidence = "medium"
    else:
        confidence = "low"

    result["spectral_profile_kbps"] = profile
    result["spectral_profile_confidence"] = confidence
    result.setdefault("findings", [])
    mode = info.get("vbr")
    if mode is True:
        detail = (
            f"The measured {cutoff / 1000:.1f} kHz cutoff is closest to the "
            f"{profile} kbps LAME CBR reference. This is a CBR-equivalent "
            "spectral indication only; VBR preset bitrate cannot be inferred."
        )
    elif mode is None:
        detail = (
            f"The measured {cutoff / 1000:.1f} kHz cutoff is closest to the "
            f"{profile} kbps LAME CBR reference. Encoding mode is unknown; "
            "this is a reference indication, not a recovered source bitrate and not proof of a transcode."
        )
    else:
        detail = (
            f"The measured {cutoff / 1000:.1f} kHz cutoff is closest to the "
            f"{profile} kbps LAME CBR reference. This is an approximate "
            "spectral indication, not proof of the original encoder setting."
        )

    # The conservative inner assessment may already have emitted a profile
    # finding for stable unknown-mode MP3s. Enrich that finding rather than
    # displaying the same spectral tier twice.
    existing_profile = next(
        (
            item for item in result["findings"]
            if item.get("key") in ("spectral_profile_indication", "unknown_mode_spectral_profile")
        ),
        None,
    )
    level = (
        "neutral" if mode is not False
        else "supporting" if confidence == "high"
        else "uncertain"
    )
    label = f"MP3Check spectral indication: approximately {profile} kbps ({confidence} confidence)"
    if existing_profile is not None:
        existing_profile.update({"label": label, "level": level, "detail": detail})
    else:
        result["findings"].append({
            "key": "spectral_profile_indication",
            "label": label,
            "level": level,
            "detail": detail,
        })
    return result
