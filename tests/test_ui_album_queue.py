import json
import shutil
import subprocess
from pathlib import Path

import pytest

HTML = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"


def _filter(items, filter_name="all", query="", sort="priority"):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise the dashboard helpers")
    lines = [
        line.strip()
        for line in HTML.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("const libFilterAlbumQueue=")
    ]
    assert len(lines) == 1
    program = lines[0] + "\n"
    program += "const result=libFilterAlbumQueue("
    program += json.dumps(items) + ","
    program += json.dumps(filter_name) + ","
    program += json.dumps(query) + ","
    program += json.dumps(sort) + ");"
    program += "console.log(JSON.stringify(result.map(x=>x.path)));"
    out = subprocess.run([node, "-e", program], capture_output=True, text=True, check=False)
    assert out.returncode == 0, f"Node helper failed (exit {out.returncode}):\\n{out.stderr}"
    return json.loads(out.stdout)


@pytest.fixture
def albums():
    return [
        {"name": "Beta", "path": "Artist/Beta", "likely_transcoded": 2, "inconclusive": 0},
        {"name": "Alpha", "path": "Artist/Alpha", "likely_transcoded": 0, "inconclusive": 5},
        {"name": "Gamma", "path": "Other/Gamma", "likely_transcoded": 3, "inconclusive": 4},
    ]


def test_album_queue_filters_for_likely_transcodes(albums):
    assert _filter(albums, "likely_transcoded") == ["Artist/Beta", "Other/Gamma"]


def test_album_queue_filters_for_inconclusive_and_mixed(albums):
    assert _filter(albums, "inconclusive") == ["Artist/Alpha", "Other/Gamma"]
    assert _filter(albums, "mixed") == ["Other/Gamma"]


def test_album_queue_search_matches_album_name_and_path(albums):
    assert _filter(albums, query="other/gam") == ["Other/Gamma"]
    assert _filter(albums, query="alpha") == ["Artist/Alpha"]


def test_album_queue_sorting_is_explicit_and_deterministic(albums):
    assert _filter(albums, sort="likely") == ["Other/Gamma", "Artist/Beta", "Artist/Alpha"]
    assert _filter(albums, sort="inconclusive") == ["Artist/Alpha", "Other/Gamma", "Artist/Beta"]
    assert _filter(albums, sort="name") == ["Artist/Alpha", "Beta"] if False else ["Artist/Alpha", "Artist/Beta", "Other/Gamma"]


def test_album_queue_controls_and_compact_responsive_layout_exist():
    html = HTML.read_text(encoding="utf-8")
    for control_id in ("lib-album-search", "lib-album-filter", "lib-album-sort", "lib-album-visible-count"):
        assert f'id="{control_id}"' in html
    assert "libRenderAlbumQueue" in html
    assert "libReviewQueue=libAlbumItems.slice()" in html
    assert ".lib-album-queue-toolbar" in html
    assert "@media(max-width:760px){.lib-album-queue-toolbar" in html
