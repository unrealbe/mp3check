import base64
from contextlib import asynccontextmanager
import io
import json
import math
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
from typing import NamedTuple, Optional

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.staticfiles import StaticFiles

from app.analysis import analyze_segments, assess_file
from app.library import build_library
from app.library.api import make_router as make_library_router
from app.settings import make_router as make_settings_router


# The total decoded sample remains bounded; long tracks are sampled at
# evenly distributed positions rather than only at the beginning.
MAX_SECONDS = 120
SAMPLE_WINDOW_SECONDS = 20.0
SAMPLE_WINDOW_COUNT = 6


def _positive_timeout(name, default):
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return float(default)
    return value if math.isfinite(value) and value > 0 else float(default)


FFPROBE_TIMEOUT_SECONDS = _positive_timeout("MP3CHECK_FFPROBE_TIMEOUT_SECONDS", 30)
FFMPEG_TIMEOUT_SECONDS = _positive_timeout("MP3CHECK_FFMPEG_TIMEOUT_SECONDS", 180)
LOSSLESS = {"flac", "alac", "ape", "wavpack", "tta", "tak"}
N_FFT, HOP = 4096, 2048


@asynccontextmanager
async def lifespan(app):
    # The callback runs after module import, so get_library and the scan
    # recovery function are defined by the time startup begins.
    _resume_interrupted_scan()
    yield


app = FastAPI(title="MP3Check", lifespan=lifespan)


def _mp3_frame_header(header):
    """Parse a four-byte MPEG audio header and return frame parameters."""
    if len(header) != 4 or header[0] != 0xFF or (header[1] & 0xE0) != 0xE0:
        return None
    version_bits = (header[1] >> 3) & 0x03
    layer_bits = (header[1] >> 1) & 0x03
    bitrate_index = (header[2] >> 4) & 0x0F
    sample_index = (header[2] >> 2) & 0x03
    if version_bits == 0x01 or layer_bits != 0x01 or bitrate_index in (0, 15) or sample_index == 3:
        return None

    version = {0x03: 1, 0x02: 2, 0x00: 2.5}[version_bits]
    sample_rate = (44_100, 48_000, 32_000)[sample_index]
    if version == 2:
        sample_rate //= 2
    elif version == 2.5:
        sample_rate //= 4

    mpeg1_layer3 = (
        0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0
    )
    mpeg2_layer3 = (
        0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0
    )
    bitrate = (mpeg1_layer3 if version == 1 else mpeg2_layer3)[bitrate_index]
    padding = (header[2] >> 1) & 1
    frame_length = int((144 if version == 1 else 72) * bitrate * 1000 / sample_rate) + padding
    return {
        "version": version,
        "sample_rate": sample_rate,
        "bitrate_index": bitrate_index,
        "frame_length": frame_length,
    }


def _mp3_frame_bitrates(path, start_offset=0, max_frames=256):
    """Sample valid Layer III frame headers across the file, not just its start.

    Each sample window must contain two correctly positioned frames before
    sync is trusted. Read each bounded sample region once, then walk frame
    headers in memory instead of issuing a seek/read pair for every frame.
    """
    try:
        with open(path, "rb") as f:
            file_size = os.fstat(f.fileno()).st_size
            if start_offset >= file_size:
                return []

            windows = min(8, max(1, max_frames // 32))
            frames_per_window = max(1, max_frames // windows)
            anchors = [
                start_offset + int((file_size - start_offset) * i / windows)
                for i in range(windows)
            ]
            bitrates = []
            seen_positions = set()
            expected_version = None
            expected_rate = None

            # 64 KiB is the sync-search area. The extra bounded tail contains
            # enough bytes for every frame header we may collect after sync.
            sample_size = 65_536 + frames_per_window * 1_441 + 4

            for anchor in anchors:
                f.seek(anchor)
                data = f.read(min(sample_size, file_size - anchor))
                first = None
                first_offset = None
                search_limit = min(65_536, max(0, len(data) - 4))
                for offset in range(search_limit):
                    candidate = _mp3_frame_header(data[offset:offset + 4])
                    if candidate is None:
                        continue
                    second_offset = offset + candidate["frame_length"]
                    # Preserve the original sync-validation boundary: the
                    # second frame must also begin inside the 64 KiB search area.
                    if second_offset + 4 > min(len(data), 65_536):
                        continue
                    second = _mp3_frame_header(data[second_offset:second_offset + 4])
                    if second and (
                        second["version"] == candidate["version"]
                        and second["sample_rate"] == candidate["sample_rate"]
                    ):
                        first, first_offset = candidate, offset
                        break
                if first is None:
                    continue
                if expected_version is None:
                    expected_version = first["version"]
                    expected_rate = first["sample_rate"]
                if first["version"] != expected_version or first["sample_rate"] != expected_rate:
                    continue

                offset = first_offset
                collected = 0
                while collected < frames_per_window and offset + 4 <= len(data):
                    header = _mp3_frame_header(data[offset:offset + 4])
                    position = anchor + offset
                    if (
                        header is None
                        or header["version"] != expected_version
                        or header["sample_rate"] != expected_rate
                        or position + header["frame_length"] > file_size
                    ):
                        break
                    if position not in seen_positions:
                        seen_positions.add(position)
                        bitrates.append(header["bitrate_index"])
                        collected += 1
                    offset += header["frame_length"]
            return bitrates
    except OSError:
        return []
def _mp3_first_frame(data):
    """Find the first valid frame header in data.

    Returns (offset, parsed_header, marker) where marker is b"Xing" or
    b"Info" when that frame is the encoder's metadata frame, else None.
    Returns None when no valid header is present.
    """
    for i in range(max(0, len(data) - 3)):
        header = data[i:i + 4]
        parsed = _mp3_frame_header(header)
        if parsed is None:
            continue
        protection_absent = header[1] & 0x01
        channel_mode = (header[3] >> 6) & 0x03
        mono = channel_mode == 0x03
        side_info = (17 if mono else 32) if parsed["version"] == 1 else (9 if mono else 17)
        marker_offset = i + 4 + (0 if protection_absent else 2) + side_info
        candidate = data[marker_offset:marker_offset + 4]
        return i, parsed, (candidate if candidate in (b"Xing", b"Info") else None)
    return None


def mp3_is_vbr(path):
    """Return True for VBR, False for CBR, or None when frame evidence is insufficient.

    Xing/Info markers are authoritative when present. Without them, inspect a
    bounded run of consecutive MPEG Layer III frame headers. This also handles
    valid CBR files whose encoder omitted the optional Info/Xing marker.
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

    first = _mp3_first_frame(data)
    marker = first[2] if first else None

    if marker == b"Xing":
        return True
    if marker == b"Info":
        return False

    bitrates = _mp3_frame_bitrates(path, skip)
    # Variation in any verified frame sample is positive VBR evidence. A
    # uniform sparse sample cannot prove CBR: unsampled regions may change.
    if len(bitrates) < 32:
        return None
    if len(set(bitrates)) > 1:
        return True
    try:
        payload_size = os.path.getsize(path) - skip
    except OSError:
        return None
    # 1,441 bytes is the maximum MPEG-1 Layer III frame size. Only claim CBR
    # when the entire payload could contain no more than max_frames frames;
    # longer markerless files remain unknown unless VBR was positively found.
    if payload_size > 1_441 * 256:
        return None
    return False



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
            # The Xing/Info frame is encoder metadata, not audio. Counting it
            # inflates the reported bitrate by about one frame per file, which
            # is 0.5 kbps on a 15 s 320 kbps file and made it read as 321.
            if end > start:
                f.seek(start)
                first = _mp3_first_frame(f.read(min(8192, end - start)))
                if first and first[2]:
                    skipped = first[0] + first[1]["frame_length"]
                    if start + skipped < end:
                        start += skipped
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
        detail = "…" + detail[-1_499:]
    message = f"{tool} failed (exit code {result.returncode})"
    return f"{message}: {detail}" if detail else message


def probe(path):
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path],
            capture_output=True, text=True, timeout=FFPROBE_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(
            504, f"FFprobe timed out after {FFPROBE_TIMEOUT_SECONDS:g} seconds"
        ) from exc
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


def sample_windows(duration):
    """Return bounded, evenly distributed 20-second windows for long tracks."""
    if duration is None or not np.isfinite(duration) or duration <= 0:
        raise HTTPException(
            422,
            "Cannot analyse sampling coverage because FFprobe did not report a valid track duration.",
        )
    if duration <= MAX_SECONDS:
        return []
    count = min(SAMPLE_WINDOW_COUNT, max(1, int(MAX_SECONDS // SAMPLE_WINDOW_SECONDS)))
    window = min(SAMPLE_WINDOW_SECONDS, float(duration))
    last_start = max(0.0, float(duration) - window)
    if count == 1:
        starts = [0.0]
    else:
        starts = [last_start * index / (count - 1) for index in range(count)]
    return [(start, min(float(duration), start + window)) for start in starts]


def decode(path, sr, duration):
    windows = sample_windows(duration)
    if windows:
        # Use separate seekable FFmpeg inputs so a long track is not decoded
        # from the beginning merely to reach its later sample windows.
        command = ["ffmpeg", "-v", "error"]
        filters = []
        labels = []
        for index, (start, end) in enumerate(windows):
            command.extend(["-ss", f"{start:.3f}", "-i", path])
            label = f"sample{index}"
            filters.append(
                f"[{index}:a:0]atrim=duration={end - start:.3f},"
                f"asetpts=PTS-STARTPTS[{label}]"
            )
            labels.append(f"[{label}]")
        filters.append(
            "".join(labels) + f"concat=n={len(windows)}:v=0:a=1[out]"
        )
        command.extend([
            "-filter_complex", ";".join(filters), "-map", "[out]",
            "-ac", "1", "-ar", str(sr), "-f", "f32le", "-",
        ])
    else:
        command = [
            "ffmpeg", "-v", "error", "-t", str(MAX_SECONDS), "-i", path,
            "-ac", "1", "-ar", str(sr), "-f", "f32le", "-",
        ]
    try:
        r = subprocess.run(
            command, capture_output=True, timeout=FFMPEG_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(
            504, f"FFmpeg decode timed out after {FFMPEG_TIMEOUT_SECONDS:g} seconds"
        ) from exc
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


def render(S, sr, cutoff, sampled_windows=None):
    nyq = sr / 2000
    fig, ax = plt.subplots(figsize=(10, 4), dpi=100)
    vmax = float(np.percentile(S, 99.9))
    ax.imshow(S.T, origin="lower", aspect="auto", cmap="magma",
              vmin=vmax - 110, vmax=vmax,
              extent=[0, S.shape[0] * HOP / sr, 0, nyq])
    if cutoff is not None:
        ax.axhline(cutoff / 1000, color="cyan", ls="--", lw=1)
    ax.set_xlabel(
        "sampled audio (windows concatenated)" if sampled_windows else "seconds"
    )
    ax.set_ylabel("kHz")
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return base64.b64encode(buf.getvalue()).decode()



MIN_USABLE_WINDOWS = 4
MIN_FALLBACK_SECONDS = MIN_USABLE_WINDOWS * SAMPLE_WINDOW_SECONDS
FFMPEG_EXIT_ERROR_RATE = 69


class DurationMeasurement(NamedTuple):
    seconds: float
    complete: bool


class Decoded(NamedTuple):
    samples: np.ndarray
    windows: list
    decoded_seconds: Optional[float] = None
    skipped_windows: tuple = ()
    stopped_at_seconds: Optional[float] = None
    decode_interrupted: bool = False


def decoded_duration(path):
    """Measure FFmpeg's last decoded position and whether it reached EOF cleanly."""
    try:
        r = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-stats", "-i", path, "-f", "null", "-"],
            capture_output=True, timeout=FFMPEG_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(
            504, f"FFmpeg duration probe timed out after {FFMPEG_TIMEOUT_SECONDS:g} seconds"
        ) from exc
    complete = r.returncode == 0
    if r.returncode and not (
        r.returncode == FFMPEG_EXIT_ERROR_RATE and b"Decode error rate" in r.stderr
    ):
        return None
    times = re.findall(rb"time=(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr.replace(b"\r", b"\n"))
    if not times:
        return None
    hours, minutes, seconds = times[-1]
    measured = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    return DurationMeasurement(measured, complete) if measured > 0 else None


def _decode_window(path, sr, start, seconds):
    try:
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{seconds:.3f}", "-i", path,
             "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
            capture_output=True, timeout=FFMPEG_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(
            504, f"FFmpeg sample-window decode timed out after {FFMPEG_TIMEOUT_SECONDS:g} seconds"
        ) from exc
    if r.returncode:
        return None
    return np.frombuffer(r.stdout, dtype=np.float32)


def _decode_windows_individually(path, sr, windows, stopped_at=None):
    parts, used, skipped = [], [], []
    for start, end in windows:
        seconds = end - start
        x = _decode_window(path, sr, start, seconds)
        if x is not None and len(x) >= 0.9 * seconds * sr:
            parts.append(x)
            used.append((start, end))
        else:
            skipped.append((start, end))
    if len(used) < MIN_USABLE_WINDOWS:
        return None
    return Decoded(np.concatenate(parts), used, None, tuple(skipped), stopped_at)


def _decode_prefix_tolerantly(path, sr):
    """Recover a useful short prefix while tolerating damaged frames.

    This deliberately does not claim that the measured stopping position is EOF.
    It only accepts at least 80 seconds of actual decoded samples.
    """
    try:
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-max_error_rate", "1", "-t", str(MAX_SECONDS),
             "-i", path, "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
            capture_output=True, timeout=FFMPEG_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(
            504, f"FFmpeg tolerant decode timed out after {FFMPEG_TIMEOUT_SECONDS:g} seconds"
        ) from exc
    if r.returncode:
        return None
    x = np.frombuffer(r.stdout, dtype=np.float32)
    if len(x) < MIN_FALLBACK_SECONDS * sr or len(x) < N_FFT * 4:
        return None
    return Decoded(x, [], None)


def _decode_for_analysis(path, info):
    sr = info["sample_rate"]
    duration = info.get("duration")
    windows = sample_windows(duration)
    failure = None
    x = None
    try:
        x = decode(path, sr, duration)
    except HTTPException as exc:
        if exc.status_code == 504:
            raise
        failure = exc
    if not windows:
        if failure is not None:
            # For short files, a tolerant prefix can survive isolated damaged frames.
            fallback = _decode_prefix_tolerantly(path, sr) if duration and duration >= MIN_FALLBACK_SECONDS else None
            if fallback is not None:
                return fallback._replace(decode_interrupted=True)
            raise failure
        # A zero exit code is not sufficient evidence that FFmpeg decoded the
        # complete short track: damaged inputs can yield a truncated prefix
        # while still exiting successfully. Require at least 90% of the
        # duration reported by ffprobe before treating coverage as complete.
        expected = min(float(duration), MAX_SECONDS) * sr
        minimum = max(N_FFT * 4, 0.9 * expected)
        if len(x) < minimum:
            return Decoded(x, windows, decode_interrupted=True)
        return Decoded(x, windows)

    requested = sum(end - start for start, end in windows) * sr
    if x is not None and len(x) >= 0.9 * requested:
        return Decoded(x, windows)

    measured = decoded_duration(path)
    if measured is None:
        measured_seconds, complete = None, False
    else:
        measured_seconds, complete = measured
    # Reposition only when FFmpeg reached EOF successfully. A timestamp from
    # exit 69 is merely where decoding stopped, not the actual end of the track.
    if complete and measured_seconds < float(duration) - 1.0:
        corrected = sample_windows(measured_seconds)
        if corrected:
            try:
                retry = decode(path, sr, measured_seconds)
                corrected_requested = sum(end - start for start, end in corrected) * sr
                if len(retry) >= 0.9 * corrected_requested:
                    return Decoded(retry, corrected, measured_seconds)
            except HTTPException as exc:
                if exc.status_code == 504:
                    raise
                failure = failure or exc
            result = _decode_windows_individually(path, sr, corrected)
            if result is not None:
                return result._replace(decoded_seconds=measured_seconds)
        else:
            # The confirmed decodable duration is now a short track. Decode
            # that complete prefix normally; the 80-second damaged-prefix
            # fallback is not appropriate for a clean, shorter EOF.
            expected = min(float(measured_seconds), MAX_SECONDS) * sr
            try:
                retry = decode(path, sr, measured_seconds)
            except HTTPException as exc:
                if exc.status_code == 504:
                    raise
                failure = failure or exc
            else:
                if len(retry) >= max(N_FFT * 4, 0.9 * expected):
                    return Decoded(retry, [], measured_seconds)
            fallback = _decode_prefix_tolerantly(path, sr)
            if fallback is not None:
                fallback_covers_duration = len(fallback.samples) >= max(
                    N_FFT * 4, 0.9 * expected
                )
                return fallback._replace(
                    decoded_seconds=measured_seconds,
                    decode_interrupted=not fallback_covers_duration,
                )

    # Incomplete decode: preserve the original full-track sample positions.
    # This allows windows after a damaged stretch to be inspected as well.
    result = _decode_windows_individually(
        path, sr, windows, stopped_at=measured_seconds if measured and not complete else None
    )
    if result is not None:
        # If the initial full decode failed and FFmpeg could not establish a
        # decoded duration, successful window recovery does not prove complete
        # coverage. A confirmed clean EOF recovery above remains eligible.
        return result._replace(
            decode_interrupted=result.decode_interrupted or measured is None
        )

    # Short, damaged tracks may not have four 20-second windows. Decode a
    # bounded prefix while tolerating errors, without claiming it is the full file.
    if measured_seconds is not None and measured_seconds < MAX_SECONDS:
        fallback = _decode_prefix_tolerantly(path, sr)
        if fallback is not None:
            return fallback._replace(
                stopped_at_seconds=measured_seconds if not complete else None,
                decode_interrupted=not complete,
            )

    if failure is not None:
        raise failure
    got = len(x) if x is not None else 0
    raise HTTPException(400, f"The sample windows returned too little audio ({got / requested:.0%}) and could not be repaired")

def _analyze_core(path):
    info = probe(path)
    decoded = _decode_for_analysis(path, info)
    windows = decoded.windows
    S = stft_db(decoded.samples)
    measurements = analyze_segments(S, info["sample_rate"], HOP, N_FFT)
    # Persist explicit coverage knowledge so stored-measurement reassessment can
    # distinguish a clean decode from legacy rows with missing decoder metadata.
    measurements["coverage_unknown"] = bool(
        decoded.skipped_windows or decoded.decode_interrupted
        or decoded.stopped_at_seconds is not None
    )
    if decoded.decoded_seconds is not None:
        measurements["decoded_duration_seconds"] = round(decoded.decoded_seconds, 1)
    if decoded.stopped_at_seconds is not None:
        measurements["decode_stopped_at_seconds"] = round(decoded.stopped_at_seconds, 1)
    if decoded.decode_interrupted:
        measurements["decode_interrupted"] = True
    if decoded.skipped_windows:
        measurements["skipped_windows"] = [
            {"start_seconds": round(start, 3), "end_seconds": round(end, 3)}
            for start, end in decoded.skipped_windows
        ]
    if windows:
        measurements["sampled_windows"] = [
            {"start_seconds": round(start, 3), "end_seconds": round(end, 3)}
            for start, end in windows
        ]
    return info, S, measurements, assess_file(info, measurements)


def analyze_path(path):
    """Analyse one file on disk without generating a spectrogram."""
    info, _, measurements, assessment = _analyze_core(path)
    filename = os.path.basename(path)
    if path.startswith("/proc/") and "/fd/" in path:
        try:
            filename = os.path.basename(os.readlink(path))
        except OSError:
            pass
    return {**info, "filename": filename, **measurements, **assessment,
            "message": assessment["explanation"]}


# The library scanner uses an O_NOFOLLOW descriptor and passes its stable
# /proc/<pid>/fd/<n> path to the production analyzer.
analyze_path.supports_open_fd = True


def spectrogram_png(path):
    info, S, measurements, _ = _analyze_core(path)
    return base64.b64decode(render(S, info["sample_rate"], measurements["cutoff_hz"], measurements.get("sampled_windows")))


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
            "spectrogram_png": render(
                S, info["sample_rate"], measurements["cutoff_hz"],
                measurements.get("sampled_windows"),
            ),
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


def _resume_interrupted_scan():
    """Recover an active scan after an unclean process/container shutdown."""
    try:
        library = get_library()
        if library.manager.auto_resume_interrupted():
            logging.getLogger("uvicorn.error").info("Automatically resumed interrupted library scan")
        elif library.reanalysis.auto_resume():
            logging.getLogger("uvicorn.error").info("Automatically resumed interrupted manual reanalysis queue")
    except Exception:
        # Keep the application available if the library bind mount is temporarily
        # unavailable or the saved scan target no longer exists.
        logging.getLogger("uvicorn.error").exception("Could not automatically recover interrupted library work")


app.include_router(make_library_router(get_library))
app.include_router(make_settings_router())
app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static"), html=True))
