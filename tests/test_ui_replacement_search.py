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
        r"(function replacementSearchUrl\(values\)\{.*?function replacementAlbumSearchLink\(item\)\{.*?\n\})\nconst kHz=",
        source,
        re.S,
    )
    assert match, "Replacement search helpers must remain grouped and testable"
    program = "const esc=s=>String(s??'').replace(/[&<>\"']/g,c=>c);\n"
    program += "let replacementSearchTemplate=null;\n"
    program += match.group(1)
    program += """
const cases = {
  standardTrack: replacementTrackSearchValues('Artist/Album/01 - Track.mp3'),
  discTrack: replacementTrackSearchValues('Music/Artist/Album/CD1/01 Track.mp3'),
  discAlbum: replacementAlbumSearchValues({name:'CD1',path:'Music/Artist/Album/CD1'}),
  legitimateDiscNamedAlbum: replacementTrackSearchValues('Artist/CD1/01 Track.mp3'),
  legitimateDiscNamedAlbumCard: replacementAlbumSearchValues({name:'CD1',path:'Artist/CD1'}),
  unsafeAbsolute: replacementTrackSearchValues('/music/Artist/Album/Track.mp3'),
  unsafeTraversal: replacementTrackSearchValues('Artist/../Album/Track.mp3')
};
replacementSearchTemplate='https://monochrome.tf/search?artist={artist}&album={album}&track={track}&query={query}';
cases.encodedUrl=replacementSearchUrl(cases.discTrack);
cases.specialUrl=replacementSearchUrl(replacementTrackSearchValues('Artist &?/Album #?/CD1/01 &?#.mp3'));
cases.safeTrackLink=replacementTrackSearchLink({path:'Artist/Album/01 - Track.mp3'});
cases.safeAlbumLink=replacementAlbumSearchLink({name:'Album',path:'Artist/Album'});
cases.unsafeLink=replacementTrackSearchLink({path:'/music/Artist/Album/Track.mp3'});
cases.unsafeTraversalTrackLink=replacementTrackSearchLink({path:'Artist/../Album/Track.mp3'});
cases.unsafeAlbumLink=replacementAlbumSearchLink({name:'Track',path:'Artist/../Album'});
replacementSearchTemplate='';
cases.disabledUrl=replacementSearchUrl(cases.discTrack);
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
    assert " hidden" in result["unsafeLink"]
    assert " hidden" in result["unsafeTraversalTrackLink"]
    assert result["unsafeAlbumLink"] == ""


def test_disc_folder_heuristic_preserves_album_named_cd1():
    result = _run_search_helpers()
    assert result["legitimateDiscNamedAlbum"] == {
        "artist": "Artist",
        "album": "CD1",
        "track": "01 Track",
        "query": "Artist CD1 01 Track",
    }
    assert result["legitimateDiscNamedAlbumCard"] == {
        "artist": "Artist",
        "album": "CD1",
        "track": "",
        "query": "Artist CD1",
    }


def test_search_terms_encode_reserved_characters_and_empty_template_disables_search():
    result = _run_search_helpers()
    assert result["encodedUrl"] == (
        "https://monochrome.tf/search?artist=Artist&album=Album"
        "&track=01%20Track&query=Artist%20Album%2001%20Track"
    )
    for encoded in ("%26", "%3F", "%23"):
        assert encoded in result["specialUrl"]
    assert result["disabledUrl"] is None


def test_safe_album_and_track_links_are_rendered_with_secure_attributes():
    result = _run_search_helpers()
    for key in ("safeTrackLink", "safeAlbumLink"):
        link = result[key]
        assert link.startswith('<a class="lib-replacement-search" href="https://monochrome.tf/')
        assert 'target="_blank"' in link
        assert 'rel="noopener noreferrer"' in link
    assert "Artist%20Album%2001%20-%20Track" in result["safeTrackLink"]
    assert "Artist%20Album" in result["safeAlbumLink"]


def test_settings_save_refreshes_search_links_and_library_bootstrap_is_independent():
    source = HTML.read_text(encoding="utf-8")
    assert "let replacementSearchTemplate=null;" in source
    assert "const initialSettingsPromise=settingsLoad()" in source
    assert "initialSettingsPromise.then(()=>{libRenderAlbumQueue();return libLoadFiles(libIncludeReviewQueue)})" in source
    assert "libRefresh().then(async()=>{try{const scan=await libRequest('/api/library/scan');" in source
    assert "initialSettingsPromise.then(async()=>{await libRefresh();" not in source
    assert "replacementAlbumSearchLink(x)" in source
    assert "replacementTrackSearchLink(x)" in source


def test_search_template_placeholders_cannot_control_provider_hostname():
    from app.settings import valid_search_url_template

    assert not valid_search_url_template("https://{artist}.example/search/{query}")
    assert not valid_search_url_template("https://example.test:{track}/search/{query}")
    assert valid_search_url_template("https://example.test/search/{artist}/{album}/{track}?q={query}")


def test_settings_form_does_not_overwrite_an_unchanged_stale_provider():
    source = HTML.read_text(encoding="utf-8")
    assert "if(requestedTemplate!==settingsLoadedSearchTemplate)body.replacement_search_url=requestedTemplate" in source
    assert "const requestVersion=++settingsRequestVersion" in source
    assert "if(requestVersion!==settingsRequestVersion)return" in source


def test_policy_refresh_updates_track_links_without_a_files_request():
    source = HTML.read_text(encoding="utf-8")
    assert "function settingsUpdateRenderedLinks()" in source
    assert "link.href=url||'#';link.hidden=!url" in source
    assert "await settingsRefreshReplacementSearchPolicy();await libLoadOverview()" in source
    assert "data-replacement-track-path=" in source
    assert "$('settings-replacement-search-url').value=replacementSearchTemplate" in source
