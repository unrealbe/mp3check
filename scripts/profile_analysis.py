#!/usr/bin/env python3
"""Profile the MP3Check analysis stages for one explicitly selected audio file.

Run from the repository root:
    python scripts/profile_analysis.py "/path/to/track.mp3"
    python scripts/profile_analysis.py "/path/to/track.flac" --json

This is a developer diagnostic, not a library scanner. It reads the selected
file only and does not write to the library database or modify audio.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path


# Make "python scripts/profile_analysis.py ..." work without installation.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def timed_call(function, *args, **kwargs):
    started = time.perf_counter()
    result = function(*args, **kwargs)
    return result, (time.perf_counter() - started) * 1000.0


def format_summary(result: dict) -> str:
    """Format the file metadata shown in human-readable profile output."""
    claimed = result["claimed_bitrate_kbps"]
    vbr = result["vbr"]
    return (
        f"{result['codec']} · {result['sample_rate_hz']} Hz · "
        f"{result['duration_seconds']} s · "
        f"{result['file_size_bytes']:,} bytes · "
        f"claimed {claimed if claimed is not None else 'unknown'} kbps · "
        f"VBR {vbr if vbr is not None else 'unknown'}"
    )


def profile(path: Path) -> dict:
    from app import main as pipeline

    timings: dict[str, float] = {}
    nested_mp3_timings = {
        "mp3_audio_bytes_ms": 0.0,
        "mp3_is_vbr_ms": 0.0,
        "mp3_frame_sampling_ms": 0.0,
    }
    started_total = time.perf_counter()

    # Time MP3-specific helpers nested inside probe() without changing the
    # production pipeline or running those file reads a second time.
    original_audio_bytes = pipeline.mp3_audio_bytes
    original_is_vbr = pipeline.mp3_is_vbr
    original_frame_bitrates = pipeline._mp3_frame_bitrates

    def timed_audio_bytes(*args, **kwargs):
        result, elapsed = timed_call(original_audio_bytes, *args, **kwargs)
        nested_mp3_timings["mp3_audio_bytes_ms"] += elapsed
        return result

    def timed_is_vbr(*args, **kwargs):
        result, elapsed = timed_call(original_is_vbr, *args, **kwargs)
        nested_mp3_timings["mp3_is_vbr_ms"] += elapsed
        return result

    def timed_frame_bitrates(*args, **kwargs):
        result, elapsed = timed_call(original_frame_bitrates, *args, **kwargs)
        nested_mp3_timings["mp3_frame_sampling_ms"] += elapsed
        return result

    pipeline.mp3_audio_bytes = timed_audio_bytes
    pipeline.mp3_is_vbr = timed_is_vbr
    pipeline._mp3_frame_bitrates = timed_frame_bitrates
    try:
        info, timings["probe_ms"] = timed_call(pipeline.probe, str(path))
    finally:
        pipeline.mp3_audio_bytes = original_audio_bytes
        pipeline.mp3_is_vbr = original_is_vbr
        pipeline._mp3_frame_bitrates = original_frame_bitrates

    timings.update(nested_mp3_timings)
    timings["probe_other_ms"] = max(
        0.0,
        timings["probe_ms"]
        - timings["mp3_audio_bytes_ms"]
        - timings["mp3_is_vbr_ms"],
    )

    windows, timings["sample_window_calculation_ms"] = timed_call(
        pipeline.sample_windows, info.get("duration")
    )
    samples, timings["ffmpeg_decode_ms"] = timed_call(
        pipeline.decode, str(path), info["sample_rate"], info.get("duration")
    )
    spectrum, timings["stft_fft_ms"] = timed_call(pipeline.stft_db, samples)
    measurements, timings["spectral_analysis_ms"] = timed_call(
        pipeline.analyze_segments,
        spectrum,
        info["sample_rate"],
        pipeline.HOP,
        pipeline.N_FFT,
    )
    if windows:
        measurements["sampled_windows"] = [
            {"start_seconds": round(start, 3), "end_seconds": round(end, 3)}
            for start, end in windows
        ]
    assessment, timings["assessment_ms"] = timed_call(
        pipeline.assess_file, info, measurements
    )
    timings["total_ms"] = (time.perf_counter() - started_total) * 1000.0

    return {
        "file": str(path),
        "file_size_bytes": path.stat().st_size,
        "codec": info["codec"],
        "sample_rate_hz": info["sample_rate"],
        "duration_seconds": round(info["duration"], 3),
        "claimed_bitrate_kbps": info["claimed_kbps"],
        "vbr": info["vbr"],
        "sample_windows": len(windows),
        "decoded_samples": int(samples.size),
        "decoded_audio_seconds": round(samples.size / info["sample_rate"], 3),
        "stft_frames": int(spectrum.shape[0]),
        "stft_frequency_bins": int(spectrum.shape[1]),
        "spectrum_memory_mib": round(spectrum.nbytes / (1024 * 1024), 2),
        "assessment_status": assessment["status"],
        "timings_ms": {key: round(value, 3) for key, value in timings.items()},
        "timing_notes": [
            "probe_other_ms is probe() time excluding its nested MP3 helper timings; it includes FFprobe, JSON parsing and other probe overhead.",
            "mp3_audio_bytes_ms and mp3_is_vbr_ms are nested inside probe_ms; do not add them to probe_ms when calculating total time.",
            "mp3_frame_sampling_ms is nested inside mp3_is_vbr_ms and measures the markerless distributed frame-header sampler.",
            "No spectrogram rendering, database writes, directory traversal or library scan work is included.",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Measure MP3Check analysis stages for one audio file."
    )
    parser.add_argument("audio_file", type=Path, help="one existing audio file")
    parser.add_argument(
        "--json", action="store_true", help="print machine-readable JSON"
    )
    args = parser.parse_args()
    path = args.audio_file.expanduser().resolve()
    if not path.is_file():
        parser.error(f"not a regular file: {path}")

    try:
        result = profile(path)
    except Exception as exc:
        print(f"Profiling failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2))
        return 0

    print(f"MP3Check single-file profile: {result['file']}")
    print(format_summary(result))
    print(
        f"Decoded {result['decoded_audio_seconds']} s into "
        f"{result['decoded_samples']:,} samples; "
        f"STFT {result['stft_frames']:,} × "
        f"{result['stft_frequency_bins']:,} "
        f"({result['spectrum_memory_mib']} MiB)"
    )
    print("\nStage timings (ms)")
    for name, value in result["timings_ms"].items():
        print(f"  {name:32s} {value:10.3f}")
    print(f"\nAssessment: {result['assessment_status']}")
    print("\nNotes:")
    for note in result["timing_notes"]:
        print(f"  - {note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
