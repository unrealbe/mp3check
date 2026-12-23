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

    assert "if(libExcludesReviewQueue(includeReviewQueue,libFolderPath,$('lib-review-filter').value)&&$('lib-status').value!=='transcodes')q.set('exclude_review_queue','true');" in source


def test_scan_error_retry_is_reported_in_library_progress_bar():
    source = HTML.read_text(encoding="utf-8")
    assert "libRetryTask=null" in source
    assert "function libRenderRetryProgress()" in source
    assert "progress.classList.add('show')" in source
    assert "libRetryTask={label:'Retrying '+filename,done:0,total:1}" in source
    assert "libRetryTask={label:'Retrying failed files',done:0,total}" in source
    assert "libRetryTask.done=attempted;libRenderRetryProgress()" in source
    assert "progress.classList.toggle('retry-active',!!libRetryTask)" in source
    assert "@keyframes lib-retry-indeterminate" in source



def test_transcodes_only_filter_is_exposed_and_sent_to_the_api():
    source = HTML.read_text(encoding="utf-8")
    assert '<option value="transcodes">Transcodes · suspected + confirmed</option>' in source
    assert "if($('lib-status').value==='transcodes')q.set('transcodes_only','true');" in source
    assert "else if($('lib-status').value)q.set('status',$('lib-status').value);" in source
