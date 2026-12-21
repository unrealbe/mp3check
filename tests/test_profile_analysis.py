from scripts.profile_analysis import format_summary


def test_human_summary_includes_claimed_bitrate_and_vbr():
    summary = format_summary({
        "codec": "mp3",
        "sample_rate_hz": 44_100,
        "duration_seconds": 123.456,
        "file_size_bytes": 1_234_567,
        "claimed_bitrate_kbps": 192,
        "vbr": True,
    })

    assert "claimed 192 kbps" in summary
    assert "VBR True" in summary


def test_human_summary_marks_unknown_mp3_metadata():
    summary = format_summary({
        "codec": "flac",
        "sample_rate_hz": 96_000,
        "duration_seconds": 12.0,
        "file_size_bytes": 123,
        "claimed_bitrate_kbps": None,
        "vbr": None,
    })

    assert "claimed unknown kbps" in summary
    assert "VBR unknown" in summary
