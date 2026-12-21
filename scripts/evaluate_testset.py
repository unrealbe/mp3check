#!/usr/bin/env python3
"""Measure a labelled test set and check only explicit filename expectations.

Usage: python scripts/evaluate_testset.py [dir ...]  (default: testset)

Recognized names:
  t_<kbps>.mp3               CBR encode; estimate = nearest calibrated tier.
                             Expected consistent, except when the tier is above the
                             reported bitrate (96 -> 112, 224 -> 256): the engine
                             deliberately answers inconclusive there.
  t_V0.mp3 / t_V2.mp3        VBR; inconclusive, no estimate
  fake_<A>_naar_<B>.mp3      transcode; estimate = tier of A, likely_transcoded
  fake_lossless_*.flac       lossless transcode; always inconclusive
  bron*.flac                 source file; status inconclusive, but no fixed cutoff
Other files are measured but not checked. An arbitrary FLAC is never assumed
to have no spectral cliff. Exit status 1 if any explicit check fails.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import main  # noqa: E402
from app.analysis import analyze_segments, assess_file  # noqa: E402

TIER = {96: 112, 112: 112, 128: 128, 160: 160, 192: 192, 224: 256, 256: 256, 320: 320}


def expectation(name):
    n = name.lower()
    if re.fullmatch(r"t_(\d+)\.mp3", n):
        source = int(re.fullmatch(r"t_(\d+)\.mp3", n)[1])
        tier = TIER.get(source)
        # Reported < estimated is never enough for a consistent verdict
        # (96/112 and 224/256 share a cutoff), so the engine says inconclusive.
        status = "inconclusive" if tier and tier > source else "consistent"
        return {"status": status, "est": tier}
    if re.fullmatch(r"t_v\d\.mp3", n):
        return {"status": "inconclusive", "est": None}
    m = re.fullmatch(r"fake_(\d+)_(?:naar|to)_\d+\.mp3", n)
    if m:
        return {"status": "likely_transcoded", "est": TIER.get(int(m[1]))}
    if n.startswith("fake_lossless") or re.fullmatch(r"bron.*\.flac", n):
        # A lossless file is never classified as a likely transcode. Do not
        # assume its source spectrum has no cliff: mastering may create one.
        return {"status": "inconclusive"}
    return None


def main_cli(dirs):
    roots = [Path(d) for d in dirs]
    paths = sorted(
        p for root in roots for p in root.rglob("*")
        if p.is_file() and p.suffix.lower() in {".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus"}
    )
    if not paths:
        print("no audio files found in", ", ".join(dirs))
        return 1
    print(f"{'file':34}{'claimed':>8}{'cutoff':>8}{'spread':>7}{'est':>5}  {'status':18}check")
    failures = 0
    errors = 0
    for p in paths:
        try:
            info = main.probe(str(p))
            windows = main.sample_windows(info.get("duration"))
            spectrum = main.stft_db(
                main.decode(str(p), info["sample_rate"], info.get("duration"))
            )
            measurements = analyze_segments(spectrum, info["sample_rate"], main.HOP, main.N_FFT)
            if windows:
                measurements["sampled_windows"] = [
                    {"start_seconds": round(start, 3), "end_seconds": round(end, 3)}
                    for start, end in windows
                ]
            assessment = assess_file(info, measurements)
            expected = expectation(p.name)
            problems = []
            if expected:
                if assessment["status"] != expected["status"]:
                    problems.append(f"status {assessment['status']} != {expected['status']}")
                if "est" in expected and assessment["estimated_kbps"] != expected["est"]:
                    problems.append(f"est {assessment['estimated_kbps']} != {expected['est']}")
            verdict = "-" if expected is None else ("PASS" if not problems else "FAIL: " + "; ".join(problems))
            failures += bool(problems)
            print(
                f"{p.name:34}{str(info['claimed_kbps']):>8}"
                f"{str(measurements['cutoff_hz']):>8}"
                f"{str(measurements['cutoff_spread_hz']):>7}"
                f"{str(assessment['estimated_kbps']):>5}  "
                f"{assessment['status']:18}{verdict}"
            )
        except Exception as exc:
            # One malformed/unprobeable file must not abort the remaining corpus.
            errors += 1
            message = " ".join(str(exc).split()) or type(exc).__name__
            print(
                f"{p.name:34}{'—':>8}{'—':>8}{'—':>7}{'—':>5}  "
                f"{'ERROR':18}{message[:160]}"
            )
    if failures or errors:
        print(f"\n{failures} check(s) failed; {errors} file(s) errored")
    else:
        print("\nall checks passed")
    return 1 if failures or errors else 0


if __name__ == "__main__":
    sys.exit(main_cli(sys.argv[1:] or ["testset"]))
