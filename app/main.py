import base64
import io
import json
import os
import shutil
import subprocess
import tempfile

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.staticfiles import StaticFiles

app = FastAPI(title="MP3Check")

MAX_SECONDS = 120
N_FFT, HOP = 4096, 2048
LOSSLESS = {"flac", "alac", "wavpack", "ape"}
# (cutoff Hz upper bound, likely original kbps) - typical LAME lowpass points
TIERS = [(15500, 112), (16700, 128), (18200, 160), (19300, 192), (20300, 256)]
FULL_BAND_HZ = 20500


def probe(path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", path],
        capture_output=True, text=True)
    if r.returncode:
        raise HTTPException(400, "Could not read file (ffprobe failed)")
    j = json.loads(r.stdout)
    s = next((s for s in j["streams"] if s["codec_type"] == "audio"), None)
    if not s:
        raise HTTPException(400, "No audio stream found")
    br = s.get("bit_rate") or j["format"].get("bit_rate")
    codec = s["codec_name"]
    return {
        "codec": codec,
        "lossless": codec in LOSSLESS or codec.startswith("pcm_"),
        "sample_rate": int(s["sample_rate"]),
        "channels": s.get("channels"),
        "duration": float(j["format"].get("duration") or 0),
        "claimed_kbps": round(int(br) / 1000) if br else None,
    }


def decode(path, sr):
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-t", str(MAX_SECONDS), "-i", path,
         "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
        capture_output=True)
    if r.returncode:
        raise HTTPException(400, "Could not decode audio with FFmpeg")
    x = np.frombuffer(r.stdout, dtype=np.float32)
    if len(x) < N_FFT * 4:
        raise HTTPException(400, "Audio too short to analyse")
    return x


def stft_db(x):
    win = np.hanning(N_FFT).astype(np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(x, N_FFT)[::HOP]
    out = np.empty((len(frames), N_FFT // 2 + 1), dtype=np.float32)
    for i in range(0, len(frames), 256):  # chunked to keep RAM low
        spec = np.abs(np.fft.rfft(frames[i:i + 256] * win, axis=1)) ** 2
        out[i:i + 256] = 10 * np.log10(spec + 1e-12)
    return out


def find_cutoff(S, sr):
    freqs = np.fft.rfftfreq(N_FFT, 1 / sr)
    level = np.percentile(S, 95, axis=0)
    level = np.convolve(np.pad(level, 4, mode="edge"), np.ones(9) / 9, mode="valid")
    floor = np.median(level[int(len(level) * 0.97):])
    above = np.where(level > floor + 10)[0]
    return float(freqs[above[-1]]) if len(above) else 0.0


def tier_for(cutoff):
    for limit, kbps in TIERS:
        if cutoff < limit:
            return kbps
    return 320


def verdict(info, cutoff):
    nyq = info["sample_rate"] / 2
    full = cutoff >= FULL_BAND_HZ or cutoff >= 0.93 * nyq
    est = None if full else tier_for(cutoff)
    claimed = info["claimed_kbps"]
    if info["lossless"]:
        if info["sample_rate"] > 48000 and cutoff < 23000:
            return "fake", est, f"Hi-res file but nothing above {cutoff/1000:.1f} kHz - likely upsampled."
        if not full:
            return "fake", est, f"Lossless container but hard lowpass at {cutoff/1000:.1f} kHz - looks like a ~{est} kbps lossy transcode."
        return "ok", None, "Full-band spectrum, consistent with genuine lossless."
    if full:
        return "ok", None, "Full-band spectrum, no lowpass found."
    if claimed and est and claimed >= est * 1.25:
        return "fake", est, f"Claims {claimed} kbps but spectrum cuts off at {cutoff/1000:.1f} kHz (typical of ~{est} kbps)."
    return "ok", est, f"Cutoff at {cutoff/1000:.1f} kHz is consistent with ~{est} kbps."


def render(S, sr, cutoff):
    nyq = sr / 2000
    fig, ax = plt.subplots(figsize=(10, 4), dpi=100)
    vmax = float(np.percentile(S, 99.9))
    ax.imshow(S.T, origin="lower", aspect="auto", cmap="magma",
              vmin=vmax - 110, vmax=vmax,
              extent=[0, S.shape[0] * HOP / sr, 0, nyq])
    ax.axhline(cutoff / 1000, color="cyan", ls="--", lw=1)
    ax.set_xlabel("seconds")
    ax.set_ylabel("kHz")
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return base64.b64encode(buf.getvalue()).decode()


@app.post("/api/analyze")
def analyze(file: UploadFile = File(...)):
    suffix = os.path.splitext(file.filename or "")[1]
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as t:
        shutil.copyfileobj(file.file, t)
        path = t.name
    try:
        info = probe(path)
        S = stft_db(decode(path, info["sample_rate"]))
        cutoff = find_cutoff(S, info["sample_rate"])
        status, est, msg = verdict(info, cutoff)
        return {**info, "filename": file.filename, "cutoff_hz": round(cutoff),
                "estimated_kbps": est, "status": status, "message": msg,
                "spectrogram_png": render(S, info["sample_rate"], cutoff)}
    finally:
        os.unlink(path)


app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static"), html=True))
