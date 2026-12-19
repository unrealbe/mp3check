import json
from pathlib import Path

import pytest

from app.analysis import assess_file


CORPUS = json.loads(
    (Path(__file__).parent / "fixtures" / "nas_observations.json").read_text()
)


@pytest.mark.parametrize("case", CORPUS["cases"], ids=lambda case: case["id"])
def test_original_nas_measurement_regression_corpus(case):
    info = {
        "codec": case["codec"],
        "lossless": False,
        "claimed_kbps": case["claimed_kbps"],
        "vbr": case["vbr"],
        "sample_rate": case["sample_rate"],
    }
    measurements = {
        key: case[key]
        for key in (
            "cutoff_hz",
            "valid_segment_count",
            "total_segment_count",
            "valid_segment_ratio",
            "cutoff_spread_hz",
            "cutoff_stable",
        )
    }

    result = assess_file(info, measurements)

    assert result["status"] == case["expected_status"], case["source"]
    assert result["estimated_kbps"] == case["expected_estimated_kbps"], case["source"]
