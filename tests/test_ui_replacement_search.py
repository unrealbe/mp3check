import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HTML = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"


def _run_search_helpers():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise replacement-search helpers")
    source = HTML.read_text(encoding="utf-8")
    match = re.search(
        r"(let replacementSearchTemplate=.*?function replacementTrackSearchLink\(item\)\{.*?\n\})\nconst kHz=",
        source,
        re.S,
    )
    assert match, "Replacement search helpers must remain grouped and testable"
    program = "const esc=s=>String(s??'').replace(/[&<>\"']/g,c=>c);\n"
    program += match.group(1)
    program += """
const cases = {
  standardTrack: replacementTrackSearchValues('Artist/Album/01 - Track.mp3'),
  discTrack: replacementTrackSearchValues('Music/Artist/Album/CD1/01 Track.mp3'),
  discAlbum: replacementAlbumSearchValues({name:'CD1',path:'Music/Artist/Album/CD1'}),
  unsafeAbsolute: replacementTrackSearchValues('/music/Artist/Album/Track.mp3'),
  unsafeTraversal: replacementTrackSearchValues('Artist/../Album/Track.mp3')
};
replacementSearchTemplate='https://monochrome.tf/search?artist={artist}&album={album}&track={track}&query={query}';
cases.encodedUrl=replacementSearchUrl(cases.discTrack);
replacementSearchTemplate='';
cases.disabledUrl=replacementSearchUrl(cases.discTrack);
cases.unsafeLink=replacementTrackSearchLink({path:'/music/Artist/Album/Track.mp3'});
console.log(JSON.stringify(cases));
"""
    result = subprocess.run(
        [node, "-e", program], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, f"Node helper failed: {result.stderr}"
    return json.loads(result.stdout)


def test_track_search_uses_distinct_artist_album_and_track_values():
    result = _run_search_helpers()
    assert result["standardTrack"] == {
        "artist": "Artist",
        "album": "Album",
        "track": "01 - Track",
        "query": "Artist Album 01 - Track",
    }


def test_disc_subfolders_are_not_mistaken_for_artist_or_album():
    result = _run_search_helpers()
    assert result["discTrack"] == {
        "artist": "Artist",
        "album": "Album",
        "track": "01 Track",
        "query": "Artist Album 01 Track",
    }
    assert result["discAlbum"] == {
        "artist": "Artist",
        "album": "Album",
        "track": "",
        "query": "Artist Album",
    }


def test_absolute_or_traversal_paths_never_generate_search_terms_or_links():
    result = _run_search_helpers()
    assert result["unsafeAbsolute"] is None
    assert result["unsafeTraversal"] is None
    assert result["unsafeLink"] == ""


def test_search_terms_are_encoded_and_empty_template_disables_search():
    result = _run_search_helpers()
    assert result["encodedUrl"] == (
        "https://monochrome.tf/search?artist=Artist&album=Album"
        "&track=01%20Track&query=Artist%20Album%2001%20Track"
    )
    assert result["disabledUrl"] is None


def test_settings_save_refreshes_search_links_and_preserves_empty_setting():
    source = HTML.read_text(encoding="utf-8")
    assert "replacementSearchTemplate=data.replacement_search_url??'https://monochrome.tf/search/{query}'" in source
    assert "const initialSettingsPromise=settingsLoad()" in source
    assert "initialSettingsPromise.then(async()=>{await libRefresh();" in source
    assert "$('settings-replacement-search-url').value=settings.replacement_search_url??'https://monochrome.tf/search/{query}'" in source
    assert "replacementSearchUrl(replacementAlbumSearchValues(x))" not in source
    assert "replacementTrackSearchLink(x)" in source
