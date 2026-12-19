#!/usr/bin/env python3
"""Synthetic validation of the 256/320 transition zone and the 320 exception.

Usage: python scripts/validate_320_profile.py [--sources N] [--duration S] [--keep DIR]

Builds music-like synthetic sources (tonal notes plus broadband bursts, some
with a brickwall "CD mastering" filter), encodes them with the LAME CLI and with
ffmpeg-libmp3lame at 44.1 kHz, creates 192/224/256 -> 320 transcodes and runs the
current engine on everything. Requires `lame` and `ffmpeg` on PATH.

Named cases (exit status 1 if a hard check fails):
  A  256 kbps with the normal LAME lowpass -> 320: must be likely_transcoded
     (same for 192 and 224).
  B  256 kbps with --lowpass 20.0 / 20.3 kHz -> 320: KNOWN LIMITATION. The cutoff
     must equal that of a genuine 320 within 50 Hz (this is what makes it
     undetectable from the cutoff). The verdict is reported but not asserted;
     if it ever becomes likely_transcoded a NOTICE asks to update README/tests.
  C  genuine CBR 192/224/256/320: never likely_transcoded; 320 and 256/192 are
     consistent (a genuine 224 is inconclusive because its tier is 256).

Runtime is roughly one minute for 4 sources of 45 s.

LIMITS: synthetic sources, LAME only, 44.1 kHz. This checks the engine against
known construction; it does not replace validation on real music.
"""
import argparse
import inspect
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import main  # noqa: E402
from app.analysis import analyze_segments, assess_file  # noqa: E402

SR = 44100


def run(cmd):
    subprocess.run(cmd, check=True, stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


def write_wav(path, x):
    pcm = (np.clip(x / (np.max(np.abs(x)) + 1e-9), -1, 1) * 32767 * 0.8).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(np.stack([pcm, pcm], 1).tobytes())


def brickwall(x, fc):
    spec = np.fft.rfft(x)
    spec[np.fft.rfftfreq(len(x), 1 / SR) > fc] = 0
    return np.fft.irfft(spec, len(x))


def source(seed, bright, tilt, duration):
    r = np.random.default_rng(seed)
    n = SR * duration
    t = np.arange(n) / SR
    x = np.zeros(n)
    for _ in range(max(10, duration)):
        t0 = r.uniform(0, duration - 1)
        d = r.uniform(0.3, 1.5)
        f0 = r.choice([110, 147, 196, 262, 330, 440, 587])
        idx = (t >= t0) & (t < t0 + d)
        tt = t[idx] - t0
        env = np.exp(-3 * tt / d)
        for h in range(1, 25):
            x[idx] += env * np.sin(2 * np.pi * f0 * h * tt + r.uniform(0, 6)) * (h ** -tilt) * 0.15
    for _ in range(duration * 6):
        t0 = int(r.integers(0, n - 8000))
        length = int(r.integers(1500, 8000))
        x[t0:t0 + length] += r.standard_normal(length) * np.exp(-np.arange(length) / (length / 4)) * bright * 0.3
    return x / (np.max(np.abs(x)) + 1e-9)


def decode_audio(path, info):
    """Call main.decode with whichever signature this checkout has.

    Newer code (distributed sampling) needs the track duration; older code does
    not. Probing the signature keeps this script usable on both.
    """
    if "duration" in inspect.signature(main.decode).parameters:
        return main.decode(str(path), info["sample_rate"], info.get("duration"))
    return main.decode(str(path), info["sample_rate"])


def measure(path):
    info = main.probe(str(path))
    spectrum = main.stft_db(decode_audio(path, info))
    m = analyze_segments(spectrum, info["sample_rate"], main.HOP, main.N_FFT)
    return info, m, assess_file(info, m)


def encode(wav, out, kbps, encoder, lowpass=None):
    if encoder == "ffmpeg":
        run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(wav), "-c:a", "libmp3lame", "-b:a", f"{kbps}k", str(out)])
    else:
        cmd = ["lame", "--quiet", "-q", "2" if encoder == "lame" else "7", "-b", str(kbps)]
        if lowpass:
            cmd += ["--lowpass", str(lowpass)]
        run(cmd + [str(wav), str(out)])


def main_cli():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", type=int, default=6)
    ap.add_argument("--duration", type=int, default=60, help="seconds per source, at most main.MAX_SECONDS")
    ap.add_argument("--keep", help="keep generated files in this directory")
    args = ap.parse_args()
    if not 20 <= args.duration <= main.MAX_SECONDS:
        print(f"--duration must be between 20 and {main.MAX_SECONDS}", file=sys.stderr)
        return 2
    for tool in ("lame", "ffmpeg"):
        if not shutil.which(tool):
            print(f"{tool} not found on PATH", file=sys.stderr)
            return 2
    work = Path(args.keep) if args.keep else Path(tempfile.mkdtemp(prefix="mp3check_val_"))
    work.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(7)
    filters = [None, None, 20000, 20300, 19900, 21000]
    fails, rows, info_rows = [], [], []
    print(f"{'file':38}{'claim':>6}{'cutoff':>8}{'spr':>5}{'est':>5}  status")
    for i in range(args.sources):
        bright, tilt = float(rng.uniform(0.1, 1.2)), float(rng.uniform(0.4, 1.8))
        fc = filters[i % len(filters)]
        x = source(100 + i, bright, tilt, args.duration)
        if fc:
            x = brickwall(x, fc)
        wav = work / f"s{i}.wav"
        write_wav(wav, x)
        for encoder in ("lame", "lame7", "ffmpeg"):
            if encoder != "lame" and i % 2:   # keep runtime reasonable
                continue
            for kbps in (192, 224, 256, 320):
                mp3 = work / f"s{i}_{encoder}_{kbps}.mp3"
                encode(wav, mp3, kbps, encoder)
                _, m, a = measure(mp3)
                label = f"s{i}(lp{fc or 'none'})_{encoder}_real{kbps}"
                print(f"{label:38}{kbps:>6}{str(m['cutoff_hz']):>8}{str(m['cutoff_spread_hz']):>5}{str(a['estimated_kbps']):>5}  {a['status']}")
                if a["status"] == "likely_transcoded":
                    fails.append(f"{label}: genuine file flagged")
                if kbps != 224 and a["status"] != "consistent":
                    fails.append(f"{label}: genuine {kbps} is {a['status']}")
                if kbps in (192, 224, 256) and encoder == "lame":
                    # transcode this lower-bitrate file to 320
                    dec = work / "t.wav"
                    run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(mp3), str(dec)])
                    fake = work / f"s{i}_{encoder}_fake{kbps}_320.mp3"
                    encode(dec, fake, 320, "lame")
                    _, m, a = measure(fake)
                    label = f"s{i}(lp{fc or 'none'})_{encoder}_fake{kbps}to320"
                    print(f"{label:38}{320:>6}{str(m['cutoff_hz']):>8}{str(m['cutoff_spread_hz']):>5}{str(a['estimated_kbps']):>5}  {a['status']}")
                    if a["status"] != "likely_transcoded":
                        fails.append(f"{label}: transcode is {a['status']}")
    # Case B: 256 kbps source with a high lowpass, transcoded to 320.
    print("\ncase B (known limitation): 256 kbps source with --lowpass, transcoded to 320")
    wav = work / "s0.wav"
    _, genuine, _ = measure(work / "s0_lame_320.mp3")
    for lp in ("20.0", "20.3"):
        src = work / f"lp{lp}_256.mp3"
        encode(wav, src, 256, "lame", lowpass=lp)
        dec = work / "t.wav"
        run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(src), str(dec)])
        fake = work / f"lp{lp}_fake_320.mp3"
        encode(dec, fake, 320, "lame")
        _, m, a = measure(fake)
        delta = abs((m["cutoff_hz"] or 0) - (genuine["cutoff_hz"] or 0))
        print(f"  lowpass {lp}: cutoff {m['cutoff_hz']} vs genuine 320 {genuine['cutoff_hz']} "
              f"(delta {delta} Hz) -> {a['status']} (est {a['estimated_kbps']})")
        if delta > 50:
            fails.append(f"case B lowpass {lp}: cutoff differs {delta} Hz from a genuine 320; "
                         "the 'undetectable from the cutoff' statement no longer holds")
        if a["status"] == "likely_transcoded":
            print("  NOTICE: this limitation is now detected; update README and tests.")
    print()
    if fails:
        print(f"{len(fails)} check(s) failed:")
        for f in fails:
            print("  -", f)
        return 1
    print("all hard checks passed")
    if not args.keep:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main_cli())

