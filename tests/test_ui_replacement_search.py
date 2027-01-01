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
        pytest.fail("Node.js is required to exercise replacement-search helpers")
    source = HTML.read_text(encoding="utf-8")
    match = re.search(
        r"(function replacementSearchUrl\(values\)\{.*?function replacementAlbumSearchLink\(item\)\{.*?\n\})\nconst kHz=",
        source,
        re.S,
    )
    assert match, "Replacement search helpers must remain grouped and testable"
    program = "const esc=s=>String(s??'').replace(/[&<>\"']/g,c=>c);\n"
    program += "const window={addEventListener(){}};const document={addEventListener(){}};const setInterval=()=>0;\n"
    program += "let replacementSearchTemplate=null;\n"
    program += match.group(1)
    program += """
const cases = {
  standardTrack: replacementTrackSearchValues('Artist/Album/01 - Track.mp3'),
  discTrack: replacementTrackSearchValues('Music/Artist/Album/CD1/01 Track.mp3'),
  dashDiscTrack: replacementTrackSearchValues('Artist/Album/CD-2/t.mp3'),
  underscoredDiscTrack: replacementTrackSearchValues('Artist/Album/CD_2/t.mp3'),
  dottedDiscTrack: replacementTrackSearchValues('Artist/Album/Disc.2/t.mp3'),
  albumOnlyDiscTrack: replacementTrackSearchValues('Album/CD1/t.mp3'),
  genreAlbumNamedCD1: replacementTrackSearchValues('Genre/Artist/CD1/t.mp3'),
  genreDiscTrack: replacementTrackSearchValues('Genre/Artist/Album/CD1/t.mp3'),
  genreDiscAlbum: replacementAlbumSearchValues({name:'CD1',path:'Genre/Artist/Album/CD1'}),
  colonArtistTrack: replacementTrackSearchValues('A: Side/Album/t.mp3'),
  backslashInPosixName: replacementTrackSearchValues('Artist/AC\\\\DC Live/t.mp3'),
  discAlbum: replacementAlbumSearchValues({name:'CD1',path:'Music/Artist/Album/CD1'}),
  legitimateDiscNamedAlbum: replacementTrackSearchValues('Artist/CD1/01 Track.mp3'),
  legitimateDiscNamedAlbumCard: replacementAlbumSearchValues({name:'CD1',path:'Artist/CD1'}),
  unsafeAbsolute: replacementTrackSearchValues('/music/Artist/Album/Track.mp3'),
  unsafeTraversal: replacementTrackSearchValues('Artist/../Album/Track.mp3'),
  unsafeWindowsAbsolute: replacementTrackSearchValues('C:\\\\Music\\\\Artist\\\\Album\\\\t.mp3'),
  unsafeUnc: replacementTrackSearchValues('\\\\\\\\server\\\\share\\\\t.mp3')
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
    assert ">Search Album</a>" in result["safeAlbumLink"]


def test_search_template_placeholders_cannot_control_provider_hostname():
    from app.settings import valid_search_url_template

    assert not valid_search_url_template("https://{artist}.example/search/{query}")
    assert not valid_search_url_template("https://example.test:{track}/search/{query}")
    assert valid_search_url_template("https://example.test/search/{artist}/{album}/{track}?q={query}")




def test_disc_folder_names_and_ambiguous_path_examples():
    result = _run_search_helpers()
    assert result["dashDiscTrack"] == {
        "artist": "Artist", "album": "Album", "track": "t",
        "query": "Artist Album t",
    }
    assert result["underscoredDiscTrack"]["album"] == "Album"
    assert result["dottedDiscTrack"]["album"] == "Album"
    assert result["albumOnlyDiscTrack"] == {
        "artist": "", "album": "Album", "track": "t", "query": "Album t",
    }
    assert result["genreAlbumNamedCD1"] == {
        "artist": "Artist", "album": "CD1", "track": "t", "query": "Artist CD1 t",
    }
    assert result["genreDiscTrack"] == {
        "artist": "Artist", "album": "Album", "track": "t", "query": "Artist Album t",
    }
    assert result["genreDiscAlbum"] == {
        "artist": "Artist", "album": "Album", "track": "", "query": "Artist Album",
    }
    assert result["colonArtistTrack"] == {
        "artist": "A: Side", "album": "Album", "track": "t", "query": "A: Side Album t",
    }
    assert result["backslashInPosixName"]["artist"] == "Artist"
    assert result["backslashInPosixName"]["album"] == "AC\\DC Live"
    assert result["unsafeWindowsAbsolute"] is None
    assert result["unsafeUnc"] is None


def test_settings_load_response_started_before_save_cannot_reenable_disabled_search():
    source = HTML.read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        pytest.fail("Node.js is required to exercise settings races; CI must install it")
    load_match = re.search(r"async function settingsLoad\(\)\{.*?\n\}", source, re.S)
    save_match = re.search(r"\$\('settings-save'\)\.addEventListener\('click',async\(\)=>\{(.*?)\n\}\);", source, re.S)
    refresh_match = re.search(r"async function settingsRefreshReplacementSearchPolicy\(\)\{.*?\n\}", source, re.S)
    updater_match = re.search(r"function settingsUpdateRenderedLinks\(\)\{.*?\n\}", source, re.S)
    assert load_match and save_match and refresh_match and updater_match
    program = r"""
let settingsPolicyGeneration=0,settingsLoadPending=0,settingsSavePending=false,settingsPolicyRefreshInFlight=null,settingsSaveInFlight=null,replacementSearchTemplate='https://monochrome.tf/search/{query}',settingsLoadedSearchTemplate='https://monochrome.tf/search/{query}';
const trackLinks=[{dataset:{replacementTrackPath:'Artist/Album/Track.mp3'},href:'https://old.example/',hidden:false}];
const document={querySelectorAll:selector=>selector==='[data-replacement-track-path]'?trackLinks:[]};
const replacementTrackSearchValues=()=>({artist:'Artist',album:'Album',track:'Track',query:'Artist Album Track'});
const replacementSearchUrl=()=>replacementSearchTemplate?'https://monochrome.tf/search/Artist%20Album%20Track':null;
const els={};
for(const id of ['settings-theme','settings-advanced','settings-workers','settings-replacement-search-url','settings-advanced-info','settings-save','settings-dialog']) els[id]={value:'',checked:false,hidden:false,disabled:false,open:true,close(){}};
els['settings-replacement-search-url'].value='';
const $=id=>els[id]||(els[id]={value:'',checked:false,hidden:false,disabled:false,open:false,close(){}});
const pending=[];
global.fetch=(url,opts={})=>new Promise(resolve=>pending.push({url,opts,resolve}));
const settingsApplyTheme=()=>{},libRenderAlbumQueue=()=>{},libLoadFiles=async()=>{},libShowError=()=>{},toast=()=>{},libIncludeReviewQueue=false;
"""
    program += updater_match.group(0) + "\n";
    program += load_match.group(0) + "\n";
    program += refresh_match.group(0) + "\n";
    program += "const runSave=async()=>{" + save_match.group(1) + "};\n";
    program += r"""
(async()=>{
 const oldLoad=settingsLoad();
 await Promise.resolve();
 await settingsRefreshReplacementSearchPolicy();
 if(pending.length!==1)throw new Error('startup policy refresh duplicated an in-flight settings load');
 $('settings-replacement-search-url').value='http://example.test/search/{query}';
 await runSave();
 if(pending.length!==1)throw new Error('browser accepted a non-HTTPS provider URL');
 $('settings-replacement-search-url').value='';
 const saving=runSave();
 await Promise.resolve();
 if(pending.length!==2)throw new Error('expected initial GET and save PUT');
 const reopenedSettings=settingsLoad();
 await Promise.resolve();
 if(pending.length!==2)throw new Error('Settings-open GET was not held behind the pending save');
 pending[1].resolve({ok:true,json:async()=>({theme:'system',advanced_mode:false,max_workers:1,replacement_search_url:''})});
 await saving;
 await Promise.resolve();
 if(pending.length!==3)throw new Error('Settings-open GET did not resume after the save');
 pending[2].resolve({ok:true,json:async()=>({theme:'system',advanced_mode:false,max_workers:1,replacement_search_url:''})});
 await reopenedSettings;
 pending[0].resolve({ok:true,json:async()=>({theme:'system',advanced_mode:false,max_workers:1,replacement_search_url:'https://monochrome.tf/search/{query}'})});
 await oldLoad;
 if(replacementSearchTemplate!==''||$('settings-replacement-search-url').value!==''||!trackLinks[0].hidden||trackLinks[0].href!=='#')throw new Error('stale GET or stale track link re-enabled search');
 console.log('ok');
})().catch(e=>{console.error(e);process.exit(1)});
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'ok', 'Node test exited without completing its assertions'


def test_album_queue_shows_loading_until_album_request_completes():
    source = HTML.read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        pytest.fail("Node.js is required to exercise album queue rendering")
    match = re.search(r"function libRenderAlbumQueue\(\)\{.*?\n\}", source, re.S)
    assert match
    program = r"""
const els={'lib-album-list':{innerHTML:''},'lib-album-filter':{value:'all'},'lib-album-search':{value:''},'lib-album-sort':{value:'name'},'lib-album-visible-count':{textContent:''}};
const $=id=>els[id];const libAlbumItems=[];let libAlbumsLoaded=false;
const libFilterAlbumQueue=()=>[];const esc=s=>String(s??'');const replacementAlbumSearchLink=()=> '';
"""
    program += match.group(0) + r"""
libRenderAlbumQueue();const before=els['lib-album-list'].innerHTML;
libAlbumsLoaded=true;libRenderAlbumQueue();const after=els['lib-album-list'].innerHTML;
if(!before.includes('Loading album candidates')||!after.includes('No albums currently'))throw new Error(JSON.stringify({before,after}));
console.log('ok');
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'ok', 'Node test exited without completing its assertions'


def test_settings_open_does_not_reload_library_files():
    source = HTML.read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        pytest.fail("Node.js is required to exercise settings dialog behavior")
    match = re.search(r"\$\('settings-open'\)\.addEventListener\('click',async\(\)=>\{.*?\n", source)
    assert match
    handler = match.group(0).split("addEventListener('click',", 1)[1].rsplit(");", 1)[0]
    program = r"""
let filesLoads=0,renderCalls=0,opened=false;
const els={'settings-dialog':{showModal(){opened=true}}};
const $=id=>els[id];const settingsLoad=async()=>{};const libRenderAlbumQueue=()=>renderCalls++;
const libLoadFiles=async()=>{filesLoads++};const libIncludeReviewQueue=false;const libShowError=()=>{},toast=()=>{};
"""
    program += "const handler=" + handler + ";\nhandler().then(()=>{if(filesLoads!==0||renderCalls!==1||!opened)throw new Error('settings open caused a files reload');console.log('ok')}).catch(e=>{console.error(e);process.exit(1)});"
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'ok', 'Node test exited without completing its assertions'


def test_policy_refresh_runs_when_tab_returns_to_focus_or_visibility():
    source = HTML.read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        pytest.fail("Node.js is required to exercise focus refresh behavior")
    refresh = re.search(r"async function settingsRefreshReplacementSearchPolicy\(\)\{.*?\n\}", source, re.S)
    events = re.search(r"window\.addEventListener\('focus'.*?\nfunction replacementAlbumSearchLink", source, re.S)
    assert refresh and events
    event_code = events.group(0).split("function replacementAlbumSearchLink", 1)[0]
    program = r"""
let settingsPolicyGeneration=0,settingsLoadPending=0,settingsSavePending=false,settingsPolicyRefreshInFlight=null,replacementSearchTemplate='https://old.example/search/{query}',settingsLoadedSearchTemplate=replacementSearchTemplate,fetchCount=0,linkUpdates=0;
const windowHandlers={},documentHandlers={};const window={addEventListener:(n,f)=>windowHandlers[n]=f};
const document={hidden:false,addEventListener:(n,f)=>documentHandlers[n]=f};const setInterval=()=>0;
const els={'settings-dialog':{open:false},'settings-replacement-search-url':{value:''}};const $=id=>els[id];
const settingsUpdateRenderedLinks=()=>linkUpdates++;
global.fetch=async()=>({ok:true,json:async()=>({replacement_search_url:'https://new.example/search/{query}'})});
"""
    program += refresh.group(0) + "\n" + event_code + r"""
(async()=>{
 await windowHandlers.focus();
 if(replacementSearchTemplate!=='https://new.example/search/{query}'||linkUpdates!==1)throw new Error('focus did not refresh policy');
 global.fetch=async()=>({ok:true,json:async()=>({replacement_search_url:'https://newer.example/search/{query}'})});
 await documentHandlers.visibilitychange();
 if(replacementSearchTemplate!=='https://newer.example/search/{query}'||linkUpdates!==2)throw new Error('visibility change did not refresh policy');
 console.log('ok');
})().catch(e=>{console.error(e);process.exit(1)});
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'ok', 'Node test exited without completing its assertions'


def test_scan_polling_refreshes_shared_replacement_policy():
    source = HTML.read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        pytest.fail("Node.js is required to exercise scan polling behavior")
    match = re.search(r"function libWatchScan\(\)\{.*?\n\}", source, re.S)
    assert match
    program = r"""
let libScanTimer=null,refreshes=0,intervalCallback=null;
const libStopWatch=()=>{};
const setInterval=callback=>{intervalCallback=callback;return 1};
const libRequest=async()=>({state:'running'});
const libRenderScan=()=>{};
const settingsRefreshReplacementSearchPolicy=async()=>{refreshes++};
const libLoadOverview=async()=>{},libLoadAlbums=async()=>{},libLoadFolders=async()=>{},libLoadFiles=async()=>{},libShowError=()=>{};
"""
    program += match.group(0) + r"""
(async()=>{
 libWatchScan();
 await intervalCallback();await intervalCallback();await intervalCallback();
 if(refreshes!==1)throw new Error('scan polling did not refresh shared policy');
 console.log('ok');
})().catch(e=>{console.error(e);process.exit(1)});
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'ok', 'Node test exited without completing its assertions'



def test_library_refresh_and_scan_start_do_not_wait_for_policy_refresh():
    source = HTML.read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        pytest.fail("Node.js is required to exercise library refresh behavior")
    refresh_match = re.search(r"async function libRefresh\(\)\{.*?\n\}", source, re.S)
    start_match = re.search(r"async function libStartScan\(\)\{.*?\n\}", source, re.S)
    assert refresh_match and start_match
    program = r"""
let libOffset=0,watchStarted=false;
const pendingPolicy=new Promise(()=>{});
const settingsRefreshReplacementSearchPolicy=()=>pendingPolicy;
const libLoadOverview=async()=>{};
const libLoadAlbums=async()=>{};
const libLoadFolders=async()=>{};
const libLoadFiles=async()=>{};
const libLoadVerifiedTranscodes=async()=>{};
const libShowError=error=>{throw error};
const libRequest=async()=>({});
const libWatchScan=()=>{watchStarted=true};
const $=()=>({open:false});
"""
    program += refresh_match.group(0) + "\n" + start_match.group(0) + r"""
(async()=>{
 const refreshed=await Promise.race([
  libRefresh().then(()=>true),
  new Promise(resolve=>setTimeout(()=>resolve(false),50))
 ]);
 if(!refreshed)throw new Error('library refresh waited for an unresolved policy request');
 await libStartScan();
 if(!watchStarted)throw new Error('scan watcher did not start while policy request remained pending');
 console.log('ok');
})().catch(error=>{console.error(error);process.exit(1)});
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=False, timeout=15)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'ok', 'Node test exited without completing its assertions'
    assert "ok" in result.stdout, "Node test exited without reaching its completion assertion"



def test_settings_validation_errors_display_pydantic_messages():
    source = HTML.read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        pytest.fail("Node.js is required to exercise browser validation messages")
    match = re.search(r"function settingsErrorMessage\(data\)\{.*?\n", source)
    assert match
    program = match.group(0) + r"""
const arrayMessage=settingsErrorMessage({detail:[{type:'value_error',loc:['body','replacement_search_url'],msg:'Replacement search URL must be HTTPS.'}]});
const stringMessage=settingsErrorMessage({detail:'Provider rejected the URL'});
const fallback=settingsErrorMessage({});
if(arrayMessage!=='Replacement search URL must be HTTPS.'||stringMessage!=='Provider rejected the URL'||fallback!=='Could not save settings')throw new Error(JSON.stringify({arrayMessage,stringMessage,fallback}));
console.log('ok');
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'ok', 'Node test exited without completing its assertions'


def test_active_dashboard_periodically_refreshes_shared_policy():
    source = HTML.read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        pytest.fail("Node.js is required to exercise periodic policy refresh")
    refresh = re.search(r"async function settingsRefreshReplacementSearchPolicy\(\)\{.*?\n\}", source, re.S)
    timer = re.search(r"const settingsPolicyRefreshTimer=setInterval\(\(\)=>settingsRefreshReplacementSearchPolicy\(\),30000\);", source)
    assert refresh and timer
    program = r"""
let settingsPolicyGeneration=0,settingsLoadPending=0,settingsSavePending=false,settingsPolicyRefreshInFlight=null;
let replacementSearchTemplate='https://old.example/search/{query}',settingsLoadedSearchTemplate=replacementSearchTemplate;
let callback=null,intervalMs=null,linkUpdates=0;
const els={'settings-dialog':{open:false},'settings-replacement-search-url':{value:replacementSearchTemplate}};
const $=id=>els[id];
const settingsUpdateRenderedLinks=()=>linkUpdates++;
const libRenderAlbumQueue=()=>{};
const setInterval=(fn,ms)=>{callback=fn;intervalMs=ms;return 1};
global.fetch=async()=>({ok:true,json:async()=>({replacement_search_url:'https://new.example/search/{query}'})});
"""
    program += refresh.group(0) + "\n" + timer.group(0) + r"""
(async()=>{
 if(intervalMs!==30000||typeof callback!=='function')throw new Error('periodic refresh timer was not registered');
 await callback();
 if(replacementSearchTemplate!=='https://new.example/search/{query}'||linkUpdates!==1)throw new Error('active dashboard did not adopt the shared policy');
 console.log('ok');
})().catch(error=>{console.error(error);process.exit(1)});
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'ok', 'Node test exited without completing its assertions'



def test_open_settings_dialog_tracks_shared_policy_without_overwriting_user_edits():
    source = HTML.read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        pytest.fail("Node.js is required to exercise shared Settings policy updates")
    refresh = re.search(r"async function settingsRefreshReplacementSearchPolicy\(\)\{.*?\n\}", source, re.S)
    assert refresh
    program = r"""
let settingsPolicyGeneration=0,settingsLoadPending=0,settingsSavePending=false,settingsPolicyRefreshInFlight=null;
let replacementSearchTemplate='https://old.example/search/{query}';
let settingsLoadedSearchTemplate=replacementSearchTemplate;
let nextResponse='https://new.example/search/{query}';
const input={value:replacementSearchTemplate};
const dialog={open:true};
const $=id=>id==='settings-dialog'?dialog:input;
let rendered=0,requestOptions=null;
const settingsUpdateRenderedLinks=()=>rendered++;
global.fetch=async(url,options)=>{requestOptions=options;return {ok:true,json:async()=>({replacement_search_url:nextResponse})}};
"""
    program += refresh.group(0) + r"""
(async()=>{
 await settingsRefreshReplacementSearchPolicy();
 if(input.value!==nextResponse||settingsLoadedSearchTemplate!==nextResponse)throw new Error('open untouched Settings dialog did not adopt shared policy');
 if(requestOptions.cache!=='no-store')throw new Error('policy refresh did not bypass HTTP cache');
 const userEdit='https://my-edit.example/search/{query}';
 input.value=userEdit;
 nextResponse='https://third.example/search/{query}';
 await settingsRefreshReplacementSearchPolicy();
 if(input.value!==userEdit)throw new Error('background refresh overwrote an unsaved user edit');
 if(settingsLoadedSearchTemplate!=='https://new.example/search/{query}')throw new Error('background refresh changed the baseline for an unsaved edit');
 if(replacementSearchTemplate!==nextResponse)throw new Error('rendered policy did not follow the shared provider');
 let resolveStale;
 global.fetch=async()=>new Promise(resolve=>{resolveStale=resolve});
 const stale=settingsRefreshReplacementSearchPolicy();
 await Promise.resolve();
 settingsPolicyGeneration++;
 resolveStale({ok:true,json:async()=>({replacement_search_url:'https://stale.example/search/{query}'})});
 await stale;
 if(replacementSearchTemplate!==nextResponse)throw new Error('stale policy response overwrote newer state');
 const before=rendered;
 settingsLoadPending++;
 await settingsRefreshReplacementSearchPolicy();
 settingsLoadPending--;
 if(rendered!==before)throw new Error('policy refresh ran during a full Settings load');
 console.log('ok');
})().catch(error=>{console.error(error);process.exit(1)});
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'ok', 'Node test exited without completing its assertions'


def test_legacy_backend_missing_policy_fails_closed_and_refreshes_are_deduplicated():
    source = HTML.read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        pytest.fail("Node.js is required to exercise legacy policy compatibility")
    load_match = re.search(r"async function settingsLoad\(\)\{.*?\n\}", source, re.S)
    refresh_match = re.search(r"async function settingsRefreshReplacementSearchPolicy\(\)\{.*?\n\}", source, re.S)
    assert load_match and refresh_match
    program = r"""
let settingsPolicyGeneration=0,settingsLoadPending=0,settingsSavePending=false,settingsSaveInFlight=null,settingsPolicyRefreshInFlight=null;
let replacementSearchTemplate='https://monochrome.tf/search/{query}',settingsLoadedSearchTemplate=replacementSearchTemplate;
const elements={};
for(const id of ['settings-theme','settings-advanced','settings-workers','settings-replacement-search-url','settings-advanced-info','settings-dialog'])elements[id]={value:replacementSearchTemplate,checked:false,hidden:false,open:false};
const $=id=>elements[id];
const settingsApplyTheme=()=>{},settingsUpdateRenderedLinks=()=>{};
"""
    program += load_match.group(0) + "\n" + refresh_match.group(0) + r"""
(async()=>{
 global.fetch=async()=>({ok:true,json:async()=>({theme:'system',advanced_mode:false,max_workers:1})});
 await settingsLoad();
 if(replacementSearchTemplate!==''||$('settings-replacement-search-url').value!=='')throw new Error('legacy settings load re-enabled external search');

 replacementSearchTemplate='https://monochrome.tf/search/{query}';
 settingsLoadedSearchTemplate=replacementSearchTemplate;
 $('settings-replacement-search-url').value=replacementSearchTemplate;
 global.fetch=async()=>({ok:true,json:async()=>({theme:'system',advanced_mode:false,max_workers:1})});
 await settingsRefreshReplacementSearchPolicy();
 if(replacementSearchTemplate!==''||$('settings-replacement-search-url').value!=='')throw new Error('legacy background refresh re-enabled external search');

 replacementSearchTemplate='https://monochrome.tf/search/{query}';
 settingsLoadedSearchTemplate=replacementSearchTemplate;
 let resolveFetch,fetchCount=0;
 global.fetch=()=>{fetchCount++;return new Promise(resolve=>{resolveFetch=resolve})};
 const first=settingsRefreshReplacementSearchPolicy();
 const second=settingsRefreshReplacementSearchPolicy();
 await Promise.resolve();
 if(fetchCount!==1)throw new Error('overlapping policy refreshes were not deduplicated');
 resolveFetch({ok:true,json:async()=>({replacement_search_url:'https://new.example/search/{query}'})});
 await Promise.all([first,second]);
 if(replacementSearchTemplate!=='https://new.example/search/{query}')throw new Error('shared refresh result was not applied');

 const nativeSetTimeout=global.setTimeout,nativeClearTimeout=global.clearTimeout;
 global.setTimeout=callback=>{callback();return 1};
 global.clearTimeout=()=>{};
 global.fetch=()=>new Promise(()=>{});
 await settingsRefreshReplacementSearchPolicy();
 if(settingsPolicyRefreshInFlight!==null)throw new Error('timed-out refresh kept the in-flight lock');
 global.setTimeout=nativeSetTimeout;
 global.clearTimeout=nativeClearTimeout;
 console.log('ok');
})().catch(error=>{console.error(error);process.exit(1)});
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=False, timeout=15)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'ok', 'Node test exited without completing its assertions'
    assert "ok" in result.stdout, "Node test exited without reaching its completion assertion"


def test_legacy_backend_save_response_without_policy_stays_fail_closed():
    source = HTML.read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        pytest.fail("Node.js is required to exercise legacy policy save behavior")
    save_match = re.search(
        r"\$\('settings-save'\)\.addEventListener\('click',async\(\)=>\{(.*?)\n\}\);",
        source, re.S,
    )
    assert save_match
    program = r"""
let settingsPolicyGeneration=0,settingsSavePending=false,settingsSaveInFlight=null;
let replacementSearchTemplate='https://monochrome.tf/search/{query}',settingsLoadedSearchTemplate=replacementSearchTemplate;
const elements={
 'settings-error':{hidden:false},'settings-error-message':{textContent:'stale error'},
 'settings-theme':{value:'dark'},'settings-advanced':{checked:false},
 'settings-workers':{value:'1'},'settings-replacement-search-url':{value:replacementSearchTemplate},
 'settings-save':{disabled:false},'settings-advanced-info':{hidden:false},
 'settings-dialog':{close(){}}
};
const $=id=>elements[id];
let sentBody=null;
global.fetch=async(url,options)=>{
 sentBody=JSON.parse(options.body);
 return {ok:true,json:async()=>({theme:'dark',advanced_mode:false,max_workers:1})};
};
const settingsApplyTheme=()=>{},settingsUpdateRenderedLinks=()=>{},libRenderAlbumQueue=()=>{};
const libLoadFiles=async()=>{},libShowError=()=>{},toast=()=>{},libIncludeReviewQueue=false;
"""
    program += "const runSave=async()=>{" + save_match.group(1) + r""" 
};
(async()=>{
 await runSave();
 if(Object.prototype.hasOwnProperty.call(sentBody,'replacement_search_url'))throw new Error('untouched policy was unexpectedly submitted');
 if(replacementSearchTemplate!==''||$('settings-replacement-search-url').value!=='')throw new Error('legacy PUT response re-enabled the default provider');
 if(!$('settings-error').hidden||$('settings-error-message').textContent!=='')throw new Error('successful legacy save did not clear the stale Settings warning');
 console.log('ok');
})().catch(error=>{console.error(error);process.exit(1)});
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=False, timeout=15)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok", "Node test exited without completing its assertions"


def test_policy_refresh_timeout_covers_stalled_response_body_and_releases_lock():
    source = HTML.read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        pytest.fail("Node.js is required to exercise policy refresh timeout behavior")
    refresh = re.search(
        r"async function settingsRefreshReplacementSearchPolicy\(\)\{.*?\n\}",
        source, re.S,
    )
    assert refresh
    program = r"""
let settingsPolicyGeneration=0,settingsLoadPending=0,settingsSavePending=false;
let settingsPolicyRefreshInFlight=null,replacementSearchTemplate='https://old.example/search/{query}';
let settingsLoadedSearchTemplate=replacementSearchTemplate,fetchCount=0,abortCount=0,bodyStarted=false;
const input={value:replacementSearchTemplate},dialog={open:false};
const $=id=>id==='settings-dialog'?dialog:input;
const settingsUpdateRenderedLinks=()=>{};
global.AbortController=class {
 constructor(){this.signal={};}
 abort(){abortCount++;}
};
global.fetch=async(url,options)=>{
 fetchCount++;
 if(!options.signal)throw new Error('AbortSignal was not passed to fetch');
 return {ok:true,json:()=>{bodyStarted=true;return new Promise(()=>{})}}; // Headers arrive; body never completes.
};
const nativeSetTimeout=global.setTimeout.bind(global);
let nextTimerId=1;
const pendingTimers=new Map();
const setTimeout=(callback,delay)=>{const id=nextTimerId++;pendingTimers.set(id,callback);return id};
const clearTimeout=id=>pendingTimers.delete(id);
"""
    program += refresh.group(0) + r"""
async function runStalledBodyTimeout(expectedFetchCount){
 const pending=settingsRefreshReplacementSearchPolicy();
 await new Promise(resolve=>nativeSetTimeout(resolve,0));
 if(!bodyStarted)throw new Error('timeout fired before response.json() started');
 const timer=pendingTimers.entries().next().value;
 if(!timer)throw new Error('refresh timeout was not scheduled');
 pendingTimers.delete(timer[0]);
 timer[1]();
 await pending;
 if(fetchCount!==expectedFetchCount||abortCount!==expectedFetchCount)throw new Error(JSON.stringify({fetchCount,abortCount}));
 if(settingsPolicyRefreshInFlight!==null)throw new Error('timed-out body kept the in-flight lock');
 bodyStarted=false;
}
(async()=>{
 await runStalledBodyTimeout(1);
 await runStalledBodyTimeout(2);
 console.log('ok');
})().catch(error=>{console.error(error);process.exit(1)});
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=False, timeout=15)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok", "Node test exited without completing its assertions"


def test_settings_save_timeout_releases_waiting_settings_load_and_cleans_timers():
    source = HTML.read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        pytest.fail("Node.js is required to exercise Settings request timeout behavior")
    load_match = re.search(r"async function settingsLoad\(\)\{.*?\n\}", source, re.S)
    save_match = re.search(
        r"\$\('settings-save'\)\.addEventListener\('click',async\(\)=>\{(.*?)\n\}\);",
        source, re.S,
    )
    dismiss_match = re.search(
        r"\$\('settings-error-dismiss'\)\.addEventListener\('click',\(\)=>\{.*?\}\);",
        source,
    )
    assert load_match and save_match and dismiss_match

    program = r"""
let settingsPolicyGeneration=0,settingsLoadPending=0,settingsSavePending=false;
let settingsSaveInFlight=null,settingsPolicyRefreshInFlight=null;
let replacementSearchTemplate='',settingsLoadedSearchTemplate='';
let abortCount=0,nextTimerId=1,putSignal=null,putMode='hang';
const pendingTimers=new Map(),clearedTimers=[],toastMessages=[],dismissHandlers={};
const elements={
 'settings-error':{hidden:true},
 'settings-error-message':{textContent:''},
 'settings-error-dismiss':{addEventListener(type,handler){dismissHandlers[type]=handler;}},
 'settings-theme':{value:'dark'},
 'settings-advanced':{checked:false},
 'settings-workers':{value:'1'},
 'settings-replacement-search-url':{value:''},
 'settings-save':{disabled:false},
 'settings-advanced-info':{hidden:false},
 'settings-dialog':{open:false,close(){this.open=false}}
};
const $=id=>elements[id];
global.AbortController=class {
 constructor(){this.signal={aborted:false};}
 abort(){this.signal.aborted=true;abortCount++;}
};
global.fetch=async(url,options={})=>{
 if(options.method==='PUT'){putSignal=options.signal;if(putMode==='hang')return new Promise(()=>{});return {ok:true,json:async()=>({theme:'light',advanced_mode:false,max_workers:2,replacement_search_url:''})};}
 return {ok:true,json:async()=>({
  theme:'light',advanced_mode:false,max_workers:2,replacement_search_url:''
 })};
};
const setTimeout=(callback,delay)=>{
 const id=nextTimerId++;
 pendingTimers.set(id,callback);
 return id;
};
const clearTimeout=id=>{
 clearedTimers.push(id);
 pendingTimers.delete(id);
};
const settingsApplyTheme=()=>{},settingsUpdateRenderedLinks=()=>{};
const libRenderAlbumQueue=()=>{},libLoadFiles=async()=>{},libShowError=()=>{};
const toast=message=>toastMessages.push(message);
const libIncludeReviewQueue=false;
"""
    program += dismiss_match.group(0) + "\n";
    program += load_match.group(0) + "\n";
    program += "const runSave=async()=>{" + save_match.group(1) + r"""
};
(async()=>{
 const saving=runSave();
 // The async save handler may yield while constructing its request before the
 // timeout promise is registered. Flush microtasks before inspecting timers.
 for(let i=0;i<10&&pendingTimers.size===0;i++)await Promise.resolve();
 const loading=settingsLoad(); // Waits on the in-flight save barrier.
 if(settingsLoadPending!==0)throw new Error('Settings load did not wait for the pending save');
 const saveTimer=[...pendingTimers.entries()][0];
 if(!saveTimer)throw new Error('save timeout was not scheduled');
 if(!$('settings-save').disabled)throw new Error('Save button was not disabled during save');
 saveTimer[1]();
 await saving;
 await loading;
 if(abortCount!==1)throw new Error('timed-out save did not abort its request');
 if(!putSignal||putSignal.aborted!==true)throw new Error('timed-out PUT request did not receive an aborted signal');
 if(settingsSavePending||settingsSaveInFlight!==null)throw new Error('save barrier was not released');
 if($('settings-save').disabled)throw new Error('Save button remained disabled after timeout');
 if($('settings-error').hidden)throw new Error('save timeout warning was not shown inside Settings');
 if(!$('settings-error-message').textContent.includes('outcome is unknown'))throw new Error('persistent warning did not explain that save outcome is unknown');
 if(!toastMessages.some(message=>String(message).includes('outcome is unknown')))throw new Error('closed Settings dialog did not notify the user about the save failure');
 if(typeof dismissHandlers.click!=='function')throw new Error('persistent warning has no dismiss action');
 dismissHandlers.click();
 if(!$('settings-error').hidden||$('settings-error-message').textContent!=='')throw new Error('dismiss action did not clear the persistent warning');
 if(pendingTimers.size!==0||!clearedTimers.includes(saveTimer[0]))throw new Error('save timeout was not cleaned up');

 // The waiting Settings load must resume after the save timeout and clean up
 // its own timeout after the GET succeeds.
 if($('settings-theme').value!=='light'||$('settings-workers').value!=='2')throw new Error('Settings load did not resume after save timeout');
 if(settingsLoadPending!==0)throw new Error('settings load counter was not released');
 if(pendingTimers.size!==0)throw new Error('successful Settings load left a timeout behind');
 if(clearedTimers.length!==2)throw new Error('save/load timeout timers were not both cleared');

 // A later successful save must clear the stale warning before closing Settings.
 $('settings-dialog').open=true;
 $('settings-error').hidden=false;
 $('settings-error-message').textContent='Previous save outcome is unknown';
 putMode='success';
 const successfulSave=runSave();
 await successfulSave;
 if(!$('settings-error').hidden||$('settings-error-message').textContent!=='')throw new Error('successful save did not clear the stale Settings warning');
 if($('settings-dialog').open!==false)throw new Error('successful save did not close Settings');
 if(!toastMessages.includes('Settings saved'))throw new Error('successful save did not show its confirmation');
 console.log('ok');
})().catch(error=>{console.error(error);process.exit(1)});
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, check=False, timeout=15)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok", "Node Settings timeout regression did not complete"
