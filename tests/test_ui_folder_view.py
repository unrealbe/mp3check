import json
import shutil
import subprocess
from pathlib import Path

import pytest

HTML = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"


def test_folder_view_never_hides_review_queue_files():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise the dashboard helpers")
    lines = [
        line.strip()
        for line in HTML.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("const libExcludesReviewQueue=")
    ]
    assert len(lines) == 1
    program = lines[0] + (
        "\nconsole.log(JSON.stringify(["
        "libExcludesReviewQueue(false,''),"
        "libExcludesReviewQueue(false,'Hardcore Punk/Roach Motel'),"
        "libExcludesReviewQueue(true,''),"
        "libExcludesReviewQueue(true,'A'),"
        "libExcludesReviewQueue(false,'','indeed_transcode')]));"
    )
    out = subprocess.run(
        [node, "-e", program], capture_output=True, text=True, check=True
    )
    # Only the library-wide list (no folder, queue not requested) hides the queue.
    assert json.loads(out.stdout) == [True, False, False, False, False]
    source = HTML.read_text(encoding="utf-8")
    # Verify the helper is wired to the query parameter inside libLoadFiles.
    import re

    assert re.search(
        r"if\s*\(\s*libExcludesReviewQueue\(includeReviewQueue,\s*libFolderPath,\s*\$\('lib-review-filter'\)\.value\)\s*\)\s*"
        r"q\.set\('exclude_review_queue',\s*'true'\)",
        source,
    )
