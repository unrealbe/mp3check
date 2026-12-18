import base64
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.staticfiles import StaticFiles

from app.analysis import analyze_segments, assess_file
from app.library import build_library
from app.library.api import make_router as make_library_router

app = FastAPI(title="MP3Check")

MAX_SECONDS = 120
LOSSLESS = {"flac", "alac", "ape", "wavpack", "tta", "tak"}
N_FFT, HOP = 4096, 2048


def mp3_is_vbr(path):
    """Return True for Xing/VBR, False for Info/CBR, or None when unknown.

    The marker is checked at its MPEG Layer III frame position rather than
    searching arbitrary frame bytes. VBRI and unrecognized layouts remain
    unknown and therefore cannot receive a CBR-calibrated verdict.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(10)
            skip = 0
            if head[:3] == b"ID3" and len(head) == 10:
                size_bytes = head[6:10]
                if any(value & 0x80 for value in size_bytes):
                    return None
                tag_size = (
                    (size_bytes[0] << 21) | (size_bytes[1] << 14)
                    | (size_bytes[2] << 7) | size_bytes[3]
                )
                skip = 10 + tag_size + (10 if head[5] & 0x10 else 0)
            f.seek(skip)
            data = f.read(8192)
    except OSError:
        return None

    for i in range(max(0, len(data) - 3)):
        header = data[i:i + 4]
        if header[0] != 0xFF or (header[1] & 0xE0) != 0xE0:
            continue
        version = (header[1] >> 3) & 0x03
        layer = (header[1] >> 1) & 0x03
        protection_absent = header[1] & 0x01
        bitrate_index = (header[2] >> 4) & 0x0F
        sample_index = (header[2] >> 2) & 0x03
        channel_mode = (header[3] >> 6) & 0x03
        if version == 0x01 or layer != 0x01 or bitrate_index in (0, 15) or sample_index == 3:
            continue

        mono = channel_mode == 0x03
        side_info = (17 if mono else 32) if version == 0x03 else (9 if mono else 17)
        marker_offset = i + 4 + (0 if protection_absent else 2) + side_info
        marker = data[marker_offset:marker_offset + 4]
        if marker == b"Xing":
            return True
        if marker == b"Info":
            return False
        return None
    return None



def mp3_audio_bytes(path):
    """Return MP3 payload bytes excluding ID3v2, ID3v1 and trailing APEv2 tags."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(10)
            start = 0
            if head[:3] == b"ID3":
                if len(head) != 10 or any(value & 0x80 for value in head[6:10]):
                    return None
                tag_size = ((head[6] << 21) | (head[7] << 14)
                            | (head[8] << 7) | head[9])
                start = 10 + tag_size + (10 if head[5] & 0x10 else 0)
            end = size
            # ID3v2.4 may also be appended after the MPEG frames. Its footer
            # mirrors the header and starts with "3DI".
            if end - start >= 10:
                f.seek(end - 10)
                footer = f.read(10)
                if footer[:3] == b"3DI":
                    size_bytes = footer[6:10]
                    if any(value & 0x80 for value in size_bytes):
                        return None
                    tag_size = ((size_bytes[0] << 21) | (size_bytes[1] << 14)
                                | (size_bytes[2] << 7) | size_bytes[3])
                    total_tag = 20 + tag_size
                    if total_tag <= end - start:
                        end -= total_tag
            if end >= 128:
                f.seek(end - 128)
                if f.read(3) == b"TAG":
                    end -= 128
            if end - start >= 32:
                f.seek(end - 32)
                footer = f.read(32)
                if footer[:8] == b"APETAGEX":
                    tag_size = int.from_bytes(footer[12:16], "little")
                    flags = int.from_bytes(footer[20:24], "little")
                    # Reject implausible footer sizes rather than trimming audio.
                    extra_header = 32 if flags & (1 << 31) else 0
                    if tag_size >= 32 and tag_size + extra_header <= end - start:
                        end -= tag_size + extra_header
    except OSError:
        return None
    return end - start if end > start else None


def _tool_failure(tool, result):
    """Build a concise, useful decoder error without storing unbounded stderr."""
    stderr = result.stderr or ""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    detail = " ".join(str(stderr).strip().split())
    if len(detail) > 1_500:
        detail = "…" + detail[-1_500:]
    message = f"{tool} failed (exit code {result.returncode})"
    return f"{message}: {detail}" if detail else message


def probe(path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", path],
        capture_output=True, text=True)
    if r.returncode:
        raise HTTPException(400, _tool_failure("FFprobe", r))
    j = json.loads(r.stdout)
    s = next((s for s in j["streams"] if s["codec_type"] == "audio"), None)
    if not s:
        raise HTTPException(400, "No audio stream found")
    br = j["format"].get("bit_rate") or s.get("bit_rate")
    codec = s["codec_name"]
    duration = float(j["format"].get("duration") or 0)
    claimed = round(int(br) / 1000) if br else None
    if codec == "mp3" and duration > 0:
        audio_bytes = mp3_audio_bytes(path)
        if audio_bytes:
            claimed = round(audio_bytes * 8 / duration / 1000)
    return {
        "codec": codec,
        "vbr": mp3_is_vbr(path) if codec == "mp3" else None,
        "lossless": codec in LOSSLESS or codec.startswith("pcm_"),
        "sample_rate": int(s["sample_rate"]),
        "channels": s.get("channels"),
        "duration": duration,
        "claimed_kbps": claimed,
    }


def decode(path, sr):
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-t", str(MAX_SECONDS), "-i", path,
         "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
        capture_output=True)
    if r.returncode:
        raise HTTPException(400, _tool_failure("FFmpeg decode", r))
    x = np.frombuffer(r.stdout, dtype=np.float32)
    if len(x) < N_FFT * 4:
        raise HTTPException(400, "Audio too short to analyse")
    return x


def stft_db(x):
    win = np.hanning(N_FFT).astype(np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(x, N_FFT)[::HOP]
    out = np.empty((len(frames), N_FFT // 2 + 1), dtype=np.float32)
    for i in range(0, len(frames), 256):
        spec = np.abs(np.fft.rfft(frames[i:i + 256] * win, axis=1)) ** 2
        out[i:i + 256] = 10 * np.log10(spec + 1e-12)
    return out


def render(S, sr, cutoff):
    nyq = sr / 2000
    fig, ax = plt.subplots(figsize=(10, 4), dpi=100)
    vmax = float(np.percentile(S, 99.9))
    ax.imshow(S.T, origin="lower", aspect="auto", cmap="magma",
              vmin=vmax - 110, vmax=vmax,
              extent=[0, S.shape[0] * HOP / sr, 0, nyq])
    if cutoff is not None:
        ax.axhline(cutoff / 1000, color="cyan", ls="--", lw=1)
    ax.set_xlabel("seconds")
    ax.set_ylabel("kHz")
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return base64.b64encode(buf.getvalue()).decode()


def _analyze_core(path):
    info = probe(path)
    S = stft_db(decode(path, info["sample_rate"]))
    measurements = analyze_segments(S, info["sample_rate"], HOP, N_FFT)
    return info, S, measurements, assess_file(info, measurements)


def analyze_path(path):
    """Analyse one file on disk without generating a spectrogram."""
    info, _, measurements, assessment = _analyze_core(path)
    return {**info, "filename": os.path.basename(path), **measurements, **assessment,
            "message": assessment["explanation"]}


def spectrogram_png(path):
    info, S, measurements, _ = _analyze_core(path)
    return base64.b64decode(render(S, info["sample_rate"], measurements["cutoff_hz"]))


@app.post("/api/analyze")
def analyze(file: UploadFile = File(...)):
    suffix = os.path.splitext(file.filename or "")[1]
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as t:
        shutil.copyfileobj(file.file, t)
        path = t.name
    try:
        info, S, measurements, assessment = _analyze_core(path)
        return {
            **info,
            "filename": file.filename,
            **measurements,
            **assessment,
            "message": assessment["explanation"],
            "spectrogram_png": render(S, info["sample_rate"], measurements["cutoff_hz"]),
        }
    finally:
        os.unlink(path)


_library_instance = None
_library_lock = threading.Lock()


def get_library():
    """Open one shared library instance, even under concurrent first requests."""
    global _library_instance
    if _library_instance is None:
        with _library_lock:
            if _library_instance is None:
                _library_instance = build_library(
                    os.environ.get("MP3CHECK_LIBRARY", "/music"),
                    os.environ.get("MP3CHECK_DB", "/data/mp3check.db"),
                    analyze_path, spectrogram_png,
                )
    return _library_instance


app.include_router(make_library_router(get_library))
app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static"), html=True))
