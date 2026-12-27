import json
import shutil
import subprocess
from pathlib import Path

import pytest

HTML = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"


def _pick(cases):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise the dashboard helpers")
    lines = [l.strip() for l in HTML.read_text(encoding="utf-8").splitlines()
             if l.strip().startswith("const libPickReviewFolder=")]
    assert len(lines) == 1
    program = lines[0] + "\nconst cases=" + json.dumps(cases) + ";\n"
    program += ("console.log(JSON.stringify(cases.map(c=>{const r=libPickReviewFolder("
                "c.old.map(p=>({path:p})),c.new.map(p=>({path:p})),c.anchor,new Set(c.skipped));"
                "return {folder:r.folder&&r.folder.path,wrapped:r.wrapped,allSkipped:r.allSkipped}})));")
    out = subprocess.run([node, "-e", program], capture_output=True, text=True, check=False)
    assert out.returncode == 0, f"Node helper failed (exit {out.returncode}):\\n{out.stderr}"
    return json.loads(out.stdout)


def test_next_folder_follows_the_decided_one_not_the_first():
    old = ["A", "B", "C", "D"]
    res = _pick([
        # B was decided and left the queue: continue with C, not A.
        {"old": old, "new": ["A", "C", "D"], "anchor": "B", "skipped": []},
        # Last folder decided: wrap around to the start.
        {"old": old, "new": ["A", "B", "C"], "anchor": "D", "skipped": []},
        # Skipping B keeps it in the queue but moves to C.
        {"old": old, "new": old, "anchor": "B", "skipped": ["B"]},
        # Skipped folders are not offered again until nothing else is left.
        {"old": old, "new": old, "anchor": "B", "skipped": ["B", "C"]},
        {"old": old, "new": old, "anchor": "D", "skipped": ["A", "B", "C", "D"]},
        # Folder not in the queue (opened by hand): start at the beginning.
        {"old": old, "new": old, "anchor": "Z", "skipped": []},
        # Parent folder decided; its children are skipped over, next album follows.
        {"old": ["A/CD1", "A/CD2", "B"], "new": ["B"], "anchor": "A", "skipped": []},
        {"old": [], "new": [], "anchor": "A", "skipped": []},
    ])
    assert [r["folder"] for r in res] == ["C", "A", "C", "D", None, "A", "B", None]
    assert res[1]["wrapped"] is True and res[0]["wrapped"] is False
    assert res[4]["allSkipped"] is True and res[7]["allSkipped"] is False


def test_next_folder_button_uses_forward_navigation_label():
    html = HTML.read_text(encoding="utf-8")
    assert 'id="lib-next-review-folder-nav" type="button" hidden>Next folder ▶</button>' in html
    assert "Skip folder" not in html


def test_review_navigation_controls_are_independent_of_folder_selection():
    html = HTML.read_text(encoding="utf-8")
    actions = html.split('<div id="lib-folder-actions"', 1)[1].split("</div>", 1)[0]
    navigation = html.split('<div id="lib-review-navigation-controls"', 1)[1].split("</div>", 1)[0]
    queue = html.split('<div class="lib-review-queue-controls">', 1)[1].split("</div>", 1)[0]
    for control_id in ("lib-prev-review-folder-nav", "lib-next-review-folder-nav", "lib-undo-review-decision"):
        assert f'id="{control_id}"' not in actions
        assert f'id="{control_id}"' in navigation
        assert f'id="{control_id}"' not in queue
    assert 'id="lib-auto-advance"' in queue
    assert "$('lib-review-navigation-controls').hidden=" in html


def test_hidden_folder_bars_stay_hidden_despite_flex_layout():
    html = HTML.read_text(encoding="utf-8")
    assert "#lib-folder-actions[hidden],#lib-review-navigation-controls[hidden]{display:none!important}" in html


def test_bulk_review_disables_navigation_controls_while_request_is_running():
    html = HTML.read_text(encoding="utf-8")
    assert "libSetReviewActionBusy(true);" in html
    assert "for(const id of ['lib-prev-review-folder-nav','lib-next-review-folder-nav','lib-undo-review-decision'])$(id).disabled=busy;" in html
    assert "for(const id of ['lib-bulk-transcodes','lib-bulk-false-positives'])$(id).disabled=busy||!libFolderPath;" in html
    assert "finally{libSetReviewActionBusy(false)}" in html



def test_review_actions_are_serialized_to_prevent_concurrent_undo():
    html = HTML.read_text(encoding="utf-8")
    assert "libReviewActionBusy=false" in html
    assert "function libSetReviewActionBusy(busy)" in html
    assert "if(!last||libReviewActionBusy)return;" in html
    assert "if(libReviewActionBusy)return;" in html
    assert "finally{libSetReviewActionBusy(false);libUpdateReviewNav()}" in html
    assert "libSetReviewActionBusy(true);" in html


def test_track_review_preserves_pre_decision_queue_for_auto_advance():
    html = HTML.read_text(encoding="utf-8")
    handler = html.split("$('lib-rows').addEventListener('click',async e=>{", 1)[1].split("const reanalyse=", 1)[0]
    snapshot_pos = handler.index("queueBefore=libReviewQueue.slice()")
    request_pos = handler.index("await libRequest(")
    refresh_pos = handler.index("await libRefresh()")
    assert snapshot_pos < request_pos < refresh_pos
    assert "await libRefresh();if($('lib-auto-advance').checked)await libAdvanceReviewQueue(false,libFolderPath,queueBefore)" in handler


def test_album_bulk_review_uses_lightweight_parallel_refresh():
    html = HTML.read_text(encoding="utf-8")
    refresh = html.split("async function libRefreshAfterAlbumReview(){", 1)[1].split("\n}", 1)[0]
    assert "Promise.allSettled([" in refresh
    assert "return refreshes[1].status==='fulfilled'" in refresh
    assert "for(const result of refreshes)if(result.status==='rejected')libShowError(result.reason)" in refresh
    assert "libLoadOverview()" in refresh
    assert "libLoadAlbums()" in refresh
    assert "libLoadFolders()" in refresh
    assert "libLoadFiles" not in refresh
    handler = html.split("$('lib-album-list').addEventListener('click',async e=>{", 1)[1].split("$('lib-verified').addEventListener", 1)[0]
    assert "await libRefreshAfterAlbumReview()" in handler
    assert "await libRefresh()" not in handler


def test_album_auto_advance_reuses_the_refreshed_queue():
    html = HTML.read_text(encoding="utf-8")
    advance = html.split("async function libAdvanceReviewQueue(", 1)[1].split("async function libPreviousReviewFolder", 1)[0]
    assert "queueAlreadyRefreshed=false" in advance
    assert "queueAlreadyRefreshed?libReviewQueue:" in advance
    handler = html.split("$('lib-album-list').addEventListener('click',async e=>{", 1)[1].split("$('lib-verified').addEventListener", 1)[0]
    assert "libAdvanceReviewQueue(false,path,queueBefore,albumQueueRefreshed)" in handler
    assert "const albumQueueRefreshed=await libRefreshAfterAlbumReview()" in handler



def test_album_refresh_failure_does_not_skip_auto_advance_queue_fetch():
    html = HTML.read_text(encoding="utf-8")
    refresh = html.split("async function libRefreshAfterAlbumReview(){", 1)[1].split("\\n}", 1)[0]
    assert "Promise.allSettled([" in refresh
    assert "return refreshes[1].status==='fulfilled'" in refresh
    advance = html.split("async function libAdvanceReviewQueue(", 1)[1].split("async function libPreviousReviewFolder", 1)[0]
    assert "queueAlreadyRefreshed?libReviewQueue:" in advance
    assert "if(!queueAlreadyRefreshed)libReviewQueue=queue" in advance
    handler = html.split("$('lib-album-list').addEventListener('click',async e=>{", 1)[1].split("$('lib-verified').addEventListener", 1)[0]
    assert "libAdvanceReviewQueue(false,path,queueBefore,albumQueueRefreshed)" in handler
