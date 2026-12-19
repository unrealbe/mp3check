import json
import shutil
import subprocess
from pathlib import Path

import pytest


HTML = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"


def test_review_queue_is_excluded_only_from_library_wide_file_list():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise the dashboard helper")

    lines = [
        line.strip()
        for line in HTML.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("const libExcludesReviewQueue=")
    ]
    assert len(lines) == 1

    cases = [
        {"include": False, "folder": ""},
        {"include": False, "folder": "Hardcore Punk/Roach Motel"},
        {"include": True, "folder": ""},
        {"include": True, "folder": "A"},
    ]
    program = lines[0] + "\n"
    program += "const cases=" + json.dumps(cases) + ";\n"
    program += (
        "console.log(JSON.stringify(cases.map(c=>"
        "libExcludesReviewQueue(c.include,c.folder))));"
    )
    result = subprocess.run(
        [node, "-e", program],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout) == [True, False, False, False]
