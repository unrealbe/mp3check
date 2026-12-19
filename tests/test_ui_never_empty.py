import json
import shutil
import subprocess
from pathlib import Path

import pytest


HTML = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"
HELPERS = (
    "kHz", "libKbps", "LOSSLESS_CODEC", "libNoProfile",
    "mmss", "segmentCutoffText", "libSourceEstimate", "libEncoding",
)


def _run_ui_helpers(payload):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise the dashboard helpers")
    lines = HTML.read_text(encoding="utf-8").splitlines()
    helpers = [
        line.strip()
        for line in lines
        if any(line.strip().startswith(f"const {name}=") for name in HELPERS)
    ]
    assert len(helpers) == len(HELPERS)
    program = "\n".join(helpers)
    program += "\nconst input=" + json.dumps(payload) + ";"
    program += "\nconsole.log(JSON.stringify({"
    program += "codec:libEncoding(input.noProfile),"
    program += "noProfile:libSourceEstimate(input.noProfile),"
    program += "noCliff:libSourceEstimate(input.noCliff),"
    program += "lossless:libSourceEstimate(input.lossless),"
    program += "error:libSourceEstimate(input.error),"
    program += "estimate:libSourceEstimate(input.estimate),"
    program += "vbr:libSourceEstimate(input.vbr),"
    program += "cbr:libSourceEstimate(input.cbr),"
    program += "cbrProfile:libSourceEstimate(input.cbrProfile),"
    program += "legacyProfile:libSourceEstimate(input.legacyProfile),"
    program += "cbrCutoff:libSourceEstimate(input.cbrCutoff),"
    program += "sampled:segmentCutoffText(input.sampled),"
    program += "fallback:segmentCutoffText(input.fallback),"
    program += "partial:segmentCutoffText(input.partial),"
    program += "wavpack:libSourceEstimate(input.wavpack),"
    program += "reference:libSourceEstimate(input.reference)"
    program += "}));"
    result = subprocess.run([node, "-e", program], check=True, capture_output=True, text=True)
    return json.loads(result.stdout)


def test_library_source_indication_never_has_empty_fallback_and_shows_segment_positions():
    payload = {
        "noProfile": {"codec": "mp3", "vbr": None, "reported_bitrate_kbps": 224, "cutoff_hz": 16000},
        "wavpack": {"codec": "wv", "cutoff_hz": None},
        "reference": {"codec": "mp3", "spectral_profile_kbps": 256},
        "noCliff": {"codec": "mp3", "vbr": None, "cutoff_hz": None},
        "lossless": {"codec": "flac", "cutoff_hz": 16000},
        "error": {"codec": "mp3", "error": "FFprobe failed"},
        "estimate": {"codec": "mp3", "estimated_source_bitrate_kbps": 192},
        "vbr": {"codec": "mp3", "vbr": True, "reported_bitrate_kbps": 204, "spectral_profile_kbps": 192, "spectral_profile_confidence": "high"},
        "cbr": {"codec": "mp3", "vbr": False, "reported_bitrate_kbps": 320},
        "cbrProfile": {"codec": "mp3", "vbr": False, "spectral_profile_kbps": 320, "spectral_profile_confidence": "high"},
        "legacyProfile": {"codec": "mp3", "vbr": None, "spectral_profile_kbps": 256, "spectral_profile_confidence": "unknown", "outdated": True},
        "cbrCutoff": {"codec": "mp3", "vbr": False, "reported_bitrate_kbps": 320, "cutoff_hz": 16000},
        "sampled": {
            "segment_cutoffs_hz": [16000, None],
            "sampled_windows": [
                {"start_seconds": 0.0, "end_seconds": 20.0},
                {"start_seconds": 76.466, "end_seconds": 96.466},
            ],
        },
        "fallback": {"segment_cutoffs_hz": [16000, None]},
        "partial": {"segment_cutoffs_hz": [16000, None], "sampled_windows": [{"start_seconds": 100.0, "end_seconds": 120.0}]},
    }
    result = _run_ui_helpers(payload)
    assert result == {
        "codec": "MP3",
        "noProfile": "No bitrate estimate · cutoff 16.0 kHz",
        "noCliff": "No clear cutoff · no obvious low-bitrate signature",
        "lossless": "lossless · cutoff 16.0 kHz · source history unknown",
        "error": "not analysed",
        "estimate": "~192 kbps estimate",
        "vbr": "~192 kbps CBR-equivalent spectral indication · high confidence",
        "cbr": "No clear cutoff · no obvious low-bitrate signature",
        "cbrProfile": "~320 kbps LAME CBR-equivalent spectral indication · high confidence",
        "legacyProfile": "~256 kbps CBR-equivalent spectral indication · confidence unknown · reanalysis needed",
        "cbrCutoff": "No bitrate estimate · cutoff 16.0 kHz",
        "sampled": "0:00 — 16.0 kHz · 1:16 — no cliff",
        "fallback": "0:00 — 16.0 kHz · 0:20 — no cliff",
        "partial": "1:40 — 16.0 kHz · position unknown — no cliff",
        "wavpack": "lossless · source history unknown",
        "reference": "~256 kbps CBR-equivalent spectral indication · confidence unknown",
    }
