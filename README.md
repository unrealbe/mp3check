# MP3Check

**Find out whether your “320 kbps” MP3s really look like 320 kbps.**

MP3Check is a free, open-source, self-hosted tool for investigating suspicious audio files and checking an entire music library. It looks for spectral evidence that a file may have been transcoded from a lower-quality lossy source—for example, an old 128 or 192 kbps MP3 re-encoded as 320 kbps.

It combines file metadata, segmented spectral analysis and a cautious assessment in a browser-based interface. You can upload individual files or scan a mounted music collection, including on a Synology NAS.

> **MP3Check is an investigation tool, not a forensic guarantee.** A spectral cutoff can be evidence of a lossy transcode, but it cannot prove a file's history or recover its original bitrate. When the evidence is insufficient, MP3Check reports **Inconclusive** rather than guessing.

## Why MP3Check?

A file can report **320 kbps** and still have been created by re-encoding a much lower-bitrate source. The reported bitrate describes the current file—not necessarily the quality of the source it came from.

MP3Check helps answer a more useful question:

**Does the audio spectrum look consistent with the quality the file claims to have?**

Unlike a simple bitrate checker, MP3Check examines the decoded audio and looks for a steep, sustained high-frequency cutoff that may indicate an earlier lossy encode. It analyses multiple time segments so that a single unusual section does not automatically determine the result. For MP3s without an Xing/Info marker, encoding-mode detection also samples frame headers at bounded positions across the file.

## Security and network exposure

MP3Check is designed primarily for local, self-hosted use on trusted home networks and private servers.

- Do not expose the web interface or API directly to the public internet.
- Restrict network access using your firewall and trusted-network rules.
- A reverse proxy does not provide application authentication by itself; configure access controls and HTTPS separately.
- Application-level login is not available yet. Until it is implemented, anyone who can reach the instance can use its API and dashboard.

Public availability of this source code on GitHub does not mean that a deployed MP3Check instance should be publicly accessible.

## Features

- **Individual file analysis** — upload an audio file in your browser and inspect its metadata, spectrum, spectrogram and assessment.
- **Whole-library scanning** — scan a mounted music collection from the browser dashboard.
- **Read-only by design** — music files are never modified, converted, renamed, moved or deleted. Regular library scans and queued reanalysis use no-follow descriptors when invoking the production analyzer.
- **Incremental rescans** — unchanged files are skipped; changed files and new analyzer versions are re-analysed.
- **Manual outdated reanalysis** — see how many indexed entries have an outdated or unknown analyzer version, then reanalyse one file, the selected folder or all outdated files. Legacy results explicitly backfilled by the narrow 320 kbps compatibility rule retain their original analyzer version and remain eligible for reanalysis. Start it only when no regular scan is running, paused or interrupted. The separate queue can be paused or stopped; paused runs require manual resume, while interrupted runs resume automatically after a container restart when the music mount is available and non-empty. A change to MP3 encoding-mode detection increments the analyzer revision, so existing entries become outdated and can be refreshed through this queue.
- **Pause and resume** — scanning progress is checkpointed in SQLite. Scans interrupted by a container restart resume automatically when the music mount is available and non-empty at startup; otherwise they remain interrupted until the mount returns and you resume them manually. Scans you deliberately paused stay paused until you resume them.
- **Folder-based overview** — browse your library with status indicators and review tracks in their folder context.
- **Manual review decisions** — mark a suspected file or folder as a confirmed transcode or a false positive without changing the automatic assessment.
- **Focused review queue** — unsupported VBR MP3s remain visible with their reported average bitrate, but are excluded from manual review because no calibrated VBR profile is available. Existing manual decisions remain intact.
- **Bulk folder review** — apply review decisions to unreviewed likely-transcoded or inconclusive tracks in a folder and its subfolders; existing review decisions for unchanged files are protected from overwrite.
- **Verified transcodes** — keep a separate, folder-grouped overview of manually confirmed transcodes.
- **Lossless workflow** — run a separate analysis pass for FLAC, WAV and other supported lossless formats. This is a separate workflow, not proof of lossy-source provenance.
- **Scan diagnostics and progress** — inspect file-level errors and decoder diagnostics, plus scan throughput and ETA.
- **Bounded parallel analysis** — optionally analyse up to four files concurrently; the default remains one worker. The scan coordinator alone updates SQLite and scan checkpoints.
- **EAC log support** — inspect available Exact Audio Copy log verification information alongside folder contents.
- **On-demand spectrograms** — inspect a file's spectral characteristics when reviewing its assessment.
- **Search, filter, sort and export** — explore results and export CSV or JSON.
- **Self-hosted** — run it with Docker Compose or Synology Container Manager. Your music library and analysis database stay on your own system.

## Assessment results

MP3Check uses three main assessment categories:

| Result | Meaning |
|---|---|
| **Likely transcoded** | The available spectral evidence and supported calibration indicate that the file may have been encoded from a lower-bitrate lossy source. |
| **Inconclusive** | The evidence is insufficient for a responsible classification. This is expected for unsupported encoding modes and ambiguous spectra. |
| **Consistent** | The analysed spectrum is consistent with the supported quality profile; this does not prove the file's provenance or guarantee lossless quality. |

For folder summaries, a red status means at least one likely-transcoded file was found. Orange means the folder still contains inconclusive, failed or not-yet-checked files, or the scan has not fully covered it. Green is shown only when the folder has been fully checked and all indexed files are consistent. Grey indicates that no files have been indexed there yet.

## How the analysis works

1. **Read the file metadata.** FFprobe extracts codec, reported bitrate, sample rate, channel count and duration.
2. **Decode audio for analysis.** Tracks up to 120 seconds are decoded in full. Longer tracks are sampled using six 20-second windows distributed evenly from the beginning to the end; FFmpeg seeks to each window, keeping the total decoded audio bounded at 120 seconds.
3. **Measure the spectrum.** NumPy computes a short-time Fourier transform (STFT).
4. **Inspect multiple segments.** MP3Check looks for a steep, sustained high-frequency cliff across time windows, rather than treating every gradual high-frequency roll-off as an encoder cutoff.
5. **Evaluate the evidence.** The measured cutoff and its consistency are recorded as structured findings.
6. **Apply supported calibration.** Eligible 44.1 kHz constant-bitrate MP3s can be compared with the current LAME CBR calibration profile.
7. **Explain the result.** The dashboard and API expose the assessment, measurements and a plain-language explanation.

### What does “estimated source bitrate” mean?

For supported MP3 files, MP3Check can compare a measured cutoff with a limited LAME CBR calibration profile. This produces a **calibrated indication**, not a recovered or guaranteed original bitrate. For example, the evidence may be more consistent with a lower-bitrate LAME CBR encode than with a genuine 320 kbps encode.

The estimate is deliberately limited to encoding conditions for which the project has calibration data. MP3Check does not invent a bitrate estimate when those conditions are not met.

## Initial controlled validation

The project includes a small labelled comparison set to check that the current supported classifications behave as expected. In one recorded run:

| Test group | Result |
|---|---:|
| Total files processed | 56 |
| Label checks passed | 56 / 56 |
| Fake 128 kbps → 320 kbps CBR transcodes detected | 4 / 4 |
| Fake 192 kbps → 320 kbps CBR transcodes detected | 4 / 4 |
| Genuine CBR 320 kbps files classified as consistent | 4 / 4 |
| Processing errors | 0 |

These are encouraging **controlled-test results**, not a statistically representative benchmark. The sample is small and does not establish accuracy across all encoders, music genres, source material, VBR settings or real-world libraries. In particular, passing this test set must not be interpreted as a universal false-positive or false-negative rate.

The test tooling is available in the repository so that contributors can reproduce and extend the evaluation. Broader labelled test collections—including genuine files and known transcodes from different encoders—are a priority for future work.

## Accuracy, calibration and limitations

The current bitrate indication is based on measured cutoffs from **LAME constant-bitrate (CBR) MP3 encodes at 44.1 kHz**. It is not a universal encoder detector.

- VBR MP3s (such as LAME V0/V2) are reported as inconclusive and are not placed in the manual review queue because the current CBR-only calibration cannot support a useful manual bitrate verdict. When the encoding mode is unknown, a stable cliff detected in at least 90% of sampled segments, with no more than 300 Hz interquartile spread may show the closest LAME CBR reference profile as a **spectral indication only**; the assessment remains inconclusive and this is not a source-bitrate estimate or transcode verdict. A separate narrow exception allows a stable cutoff near 20 kHz on a reported 320 kbps file to be marked consistent without a bitrate estimate.
- Sample rates other than 44.1 kHz are not assigned a LAME CBR bitrate indication.
- Other encoders, mastering choices, earlier filtering, resampling and source material can affect the spectrum.
- For a stable, calibrated 44.1 kHz CBR MP3 profile, a reported bitrate above the indicated spectral tier is flagged as **likely transcoded** for review. A one-tier difference is promoted only with exceptionally repeatable measurements (at least 90% segment coverage and no more than 300 Hz spread); otherwise it remains inconclusive. This is a review signal—not proof of provenance or a recovered source bitrate. The ambiguous 256/320 transition band remains inconclusive, and 96/112 kbps and 224/256 kbps remain difficult to distinguish. Unknown-mode MP3s remain more conservative; only a reported 320 kbps file with a repeatable profile clearly below the 256/320 transition band is flagged.
- AAC, Opus and lossless files are not assigned an MP3 source-bitrate estimate.
- A full-band spectrum does not prove that a file is lossless. For opposite-direction comparisons (reported bitrate below the CBR spectral indication), a wide interquartile cutoff spread above 300 Hz suppresses the profile estimate rather than presenting an unstable tier.
- Analysis uses at most 120 seconds of decoded audio. Tracks up to 120 seconds are analysed in full; longer tracks use six 20-second windows distributed across the full duration, rather than only sampling the opening. A stable cutoff requires at least four confirming 20-second segments, or all available segments when fewer than four exist. For example, a five-segment sample can pass with four confirming segments. Distributed sampling improves temporal coverage but does not replace validation against a broad labelled corpus.

The project includes controlled test tooling, but its calibration has not yet been validated against a sufficiently broad real-world corpus. Treat results as useful leads for review—not as definitive proof. False accusations of transcoding are worse than an inconclusive result, so the tool is intentionally conservative. Regression tests also encode selected measurements from the original NAS library (including Hellhammer, Behexen, Ulver and a VBR compilation); those tests validate the recorded measurements, not fresh analysis of the original audio files.

## Run with Docker Compose

Docker is the easiest way to try MP3Check. The default Compose file starts the web application and keeps its database in a persistent `./data` folder.

```bash
git clone https://github.com/unrealbe/mp3check.git
cd mp3check
mkdir -p data
docker compose up -d
```

Open **[http://localhost:8081](http://localhost:8081)**.

To scan a music library, edit `docker-compose.yml` and add a read-only mount under `volumes`. For example:

```yaml
services:
  mp3check:
    image: ghcr.io/unrealbe/mp3check:latest
    pull_policy: always
    ports:
      - "8081:8000"
    volumes:
      - ./data:/data
      - /path/to/your/music:/music:ro
    restart: unless-stopped
```

Optional media-tool timeouts can be configured in the `environment` section:

- `MP3CHECK_FFPROBE_TIMEOUT_SECONDS` — FFprobe timeout in seconds (default: `30`).
- `MP3CHECK_FFMPEG_TIMEOUT_SECONDS` — FFmpeg decode timeout in seconds (default: `180`).

If either tool exceeds its timeout, MP3Check records a clear analysis error rather than allowing a scan worker to wait indefinitely.

Replace `/path/to/your/music` with the actual path to your music folder on the host. The `:ro` suffix mounts it read-only.

## Synology NAS (Container Manager)

MP3Check can run as a Container Manager Project on a Synology NAS. Use this Compose configuration and adjust the music path to match your NAS:

```yaml
services:
  mp3check:
    image: ghcr.io/unrealbe/mp3check:latest
    pull_policy: always
    ports:
      - "8081:8000"
    environment:
      - MP3CHECK_LIBRARY=/music
      - MP3CHECK_DB=/data/mp3check.db
    volumes:
      - ./data:/data
      - /volume1/music:/music:ro
    restart: unless-stopped
```

**Important:**
- Change `/volume1/music` to the real folder containing your music.
- Keep `./data` persistent. It stores the SQLite database and scan checkpoints.
- The music mount is read-only. MP3Check does not change your audio files.
- The container uses the prebuilt image from GitHub Container Registry; you do not need to build the application on the NAS.
- The GHCR package must be public for unauthenticated image pulls.

After starting the Project, open `http://<your-nas-ip>:8081`, check that the library is visible, and start a scan from the dashboard.

## One-time legacy 320 kbps profile-compatibility backfill

The one-time script can mark some older results as **legacy 320 profile-compatible · not verified** so they no longer occupy the manual review queue. It reuses the current `assess_file()` verdict on stored measurements, but it does **not** change the stored status, estimated bitrate, evidence JSON, or analyzer version/revision. The marker is triage metadata only; it is not a `not_a_transcode` decision and is not proof of an original 320 kbps encode.

There is an important limitation: a 256 kbps source with a sufficiently high low-pass (for example, around 20.1 kHz) can be indistinguishable from a genuine 320 kbps file using this cutoff measurement alone. The marker therefore says only that the stored spectrum is compatible with the 320 profile. It must not be interpreted as evidence of provenance or as a confirmed false-positive decision.

To avoid applying weaker historical sampling to long tracks, the script only accepts tracks up to 120 seconds (which were analysed in full) or longer tracks whose stored metadata proves the six evenly distributed 20-second windows introduced in PR #37. Older long-track results without that coverage are skipped.

Marked rows remain **outdated and eligible for manual reanalysis**. This is intentional: the marker removes them from the manual *review* queue, not from the fresh-analysis queue. A successful fresh analysis clears the marker automatically. `ANALYZER_REVISION` is now 15; files with earlier analyzer results are eligible for refresh through the normal reanalysis mechanism.

After updating the container to an image containing this script, open a terminal in the container (or replace the placeholder below with its actual Docker container name) and first run a dry-run:

```bash
docker exec -it <mp3check-container-name> python /srv/scripts/backfill_legacy_320.py --db /data/mp3check.db
```

Review the count, sample paths, and interpretation. To apply, run:

```bash
docker exec -it <mp3check-container-name> python /srv/scripts/backfill_legacy_320.py --db /data/mp3check.db --apply
```

The script creates a SQLite-consistent backup before writing. It is idempotent and only sets the separate compatibility marker on stale, unreviewed, explicitly CBR 44.1 kHz MP3 results that pass the current compatibility assessment and sampling-coverage requirements. VBR, unknown-mode, manually reviewed, incomplete, unsafe long-track samples, and non-MP3 results are left untouched. The database is the only thing modified; audio files are never opened or changed. The backup is retained alongside the database.

## One-time strong 320 kbps mismatch backfill

A separate maintenance script is available for existing **Inconclusive** results that meet a narrow, high-confidence mismatch rule: MP3, reported 320 kbps, 44.1 kHz, unknown encoding mode, and a stored spectral profile of 192 kbps or lower. The script re-runs the assessment using the measurements already saved in the database and promotes qualifying rows to **Likely transcoded**.

This is a stronger warning for manual investigation—not proof that a file was transcoded and not a recovered source-bitrate estimate. Unknown encoding mode means the file cannot be matched confidently to the calibrated LAME CBR profile. Other encoders, mastering choices and naturally band-limited source material can produce similar spectra. Review the resulting files before making a manual decision.

The backfill:
- Only considers existing inconclusive MP3 results with high-confidence spectral profiles and complete, usable stored measurements.
- Skips VBR, manually reviewed files, compatibility-overridden files, incomplete/interrupted measurements and files with pending reanalysis.
- Does not open or decode audio files, change the analyzer revision, or trigger a new audio analysis.
- Defaults to a read-only dry-run. Applying changes creates a SQLite-consistent database backup first and refuses to run while a scan or reanalysis is running, paused or interrupted.

Run it only after the library scan and any reanalysis have fully completed. Open a terminal in the MP3Check container and first generate a dry-run report:

```bash
python /srv/scripts/backfill_strong_unknown_320.py \
  --db /data/mp3check.db \
  --output /data/strong-unknown-320-dry-run.json
```

Inspect the candidate count, skipped rows and sample paths in the JSON report. The dry-run opens the database read-only and makes no classification changes.

Only after reviewing the report, apply the backfill:

```bash
python /srv/scripts/backfill_strong_unknown_320.py \
  --db /data/mp3check.db \
  --apply
```

The script creates a timestamped backup beside the database before updating qualifying rows in a transaction. The resulting **Likely transcoded** entries remain candidates for human review; they are not automatically marked as confirmed transcodes. This maintenance operation is intentionally separate from normal scanning and application startup.


## Assessment-only reassessment of stored measurements

The maintenance script `scripts/reassess_stored_measurements.py` reapplies the current assessment rules to results that already contain complete spectral measurements. It is intended for assessment-policy updates that do not require new audio decoding.

- It reads only `result_json` and the indexed metadata in SQLite; it never opens audio bytes or invokes FFmpeg.
- It verifies each indexed path, size and modification time against the configured library mount before including the row.
- It skips files with a current manual review decision, compatibility overrides, corrupt JSON or incomplete measurements.
- It preserves analyzer version/revision and all original measurement fields. `ANALYZER_REVISION` is not changed.
- Dry-run is the default. Apply refuses to run while a scan or reanalysis is running, paused or interrupted, and creates a SQLite-consistent backup before committing changes.

Run a dry-run first:

```bash
docker exec -it <mp3check-container-name> python /srv/scripts/reassess_stored_measurements.py \
  --db /data/mp3check.db \
  --library-root /music
```

Only after reviewing the counts, run with `--apply`. This applies the assessment rules currently in `app/analysis.py`. The current assessment revision is 5: stable calibrated CBR profile mismatches are flagged for review even when the indicated profile is only one tier below the reported bitrate, while the ambiguous 256/320 transition band remains inconclusive. Reported 320 kbps unknown-mode MP3s with a coherent lower spectral profile can also be flagged as review-only candidates when the saved analysis explicitly confirms known coverage; these candidates are never eligible for automatic bulk confirmation. Live analysis stores that coverage evidence so reassessment can reproduce the same decision. Legacy records without explicit clean-coverage evidence are not promoted into the new lower-confidence cohort; existing `likely_transcoded` and `consistent` verdicts are preserved when stricter coverage checks cannot be evaluated from old measurements. A later real reanalysis can supply the missing evidence.

**Rollback warning:** The review-only bulk-confirmation restriction is enforced by the `confirm_likely_transcodes.py` version shipped with this assessment revision. Older images do not read the `bulk_confirmation_eligible` marker. If you roll back the container while keeping this database, do not run `confirm_likely_transcodes.py --apply`, and do not use folder-level bulk review or album-card bulk confirm/validate actions from the older image; those endpoints can apply decisions to review-only candidates. Restore the current compatible image before using any bulk-review or bulk-confirm action. The normal per-file review flow remains available. In the compatible image, folder-level and album-card bulk actions exclude records marked `bulk_confirmation_eligible: false`; those candidates require an explicit per-file decision.


## Library scanning and data safety

The scanner is designed for large collections:

- Audio paths are discovered incrementally instead of loading the entire library into memory.
- A scan can be paused and resumed from its saved per-file checkpoints.
- Unchanged files are skipped on later scans, based on file size, modification time and analyzer version.
- A completed scan can remove database entries for files that no longer exist. This only affects MP3Check's index—not the music files.
- Missing-file cleanup is not performed after a paused, cancelled or failed scan.
- Hidden folders and common Synology system folders such as `@eaDir` and `#recycle` are ignored.
- File symlinks are skipped to prevent scanning outside the configured library root.

The SQLite database should be stored on a local filesystem volume rather than an NFS/SMB network share, where SQLite locking may be unreliable.

### Scan performance

The Settings dialog lets you choose 1–4 parallel analysis workers for the next library scan. The default is **1 (sequential)**. Start with 2 workers and increase only if the host has spare CPU and memory. Each worker analyses a file independently; the scan coordinator remains the sole owner of progress, pause/resume/stop state, durable checkpoints and SQLite writes. Changing this setting does not affect a scan already in progress. Parallelism is bounded to four workers to avoid unbounded resource use. For deployments managed through environment variables, `MP3CHECK_SCAN_WORKERS` can override the Settings value (valid range: 1–4; invalid values fall back to 1).

### Settings save recovery

Settings requests use a client-side timeout. If a save times out, the browser aborts the browser-side request, but this does not guarantee that the server stopped processing it. The server may still acquire its settings lock and commit the update after the timeout or after a first settings check; the result is therefore **unknown**, not necessarily failed. Do not retry immediately. Wait for the server to finish processing, reopen Settings or refresh the page and check the persisted values, then check again after a short interval before retrying. A single immediate GET is not proof that the timed-out save can no longer commit. The error remains visible inside the Settings dialog until dismissed or a subsequent save succeeds; a successful save clears the stale warning before closing the dialog. If the dialog was closed before a failure arrived, a toast also reports the error.

If the API reports that rollback was incomplete, one or more new settings may still be active. When original backup files exist, they are retained in the persistent settings directory for manual recovery; do not remove them until the active settings and recovery copies have been checked. If rollback cannot be completed and no backup copies from that save remain on the persistent data volume, the error says so explicitly. In either case, check the active settings before retrying.

## API

The application exposes a FastAPI backend. Interactive API documentation is available at **`/docs`**.

Examples:

```bash
# Library overview
curl http://localhost:8081/api/library

# Start a full library scan
curl -X POST http://localhost:8081/api/library/scan

# Start a scan of a subfolder
curl -X POST http://localhost:8081/api/library/scan \
  -H 'content-type: application/json' \
  -d '{"path":"Artist/Album"}'

# List likely-transcoded files
curl 'http://localhost:8081/api/library/files?status=likely_transcoded&sort=suspicion&limit=50'

# Export likely-transcoded results
curl -OJ 'http://localhost:8081/api/library/export.csv?status=likely_transcoded'
```

The API also supports scan status, pause, resume and cancellation; a separate lossless scan; folder summaries and bulk review decisions; file-level review decisions; scan-error diagnostics; file details; on-demand spectrograms; filtering, search, sorting, pagination; and CSV/JSON exports.

## Roadmap

### Completed

- [x] Segmented spectral measurements and structured evidence-based assessments
- [x] Automated Python tests and GitHub Actions CI
- [x] Automated JavaScript syntax validation for the dashboard
- [x] Read-only library scanner with incremental scans and SQLite persistence
- [x] Pause/resume with durable scan checkpoints and restart recovery
- [x] Browser dashboard with folder navigation, scan controls, filtering, sorting and file details
- [x] CSV and JSON exports
- [x] Manual review decisions for confirmed transcodes and false positives
- [x] Bulk folder review and a folder-grouped verified-transcodes view
- [x] Separate lossless-file analysis workflow
- [x] Scan progress metrics, ETA and file-level error diagnostics
- [x] EAC log parsing and on-demand spectrogram inspection

### Next priorities

- [ ] Expand the labelled validation corpus with genuine encodes and known transcodes from multiple encoders, bitrates and source types
- [ ] Measure false-positive and false-negative behaviour on a broader, independently labelled test set
- [ ] Extend calibration only where repeatable test data supports it, including additional encoders, VBR profiles and sample rates
- [ ] Investigate whether lossless files can be assessed for signs of lossy-source ancestry, with conservative classifications and clearly stated limitations
- [ ] Improve album identification by combining folder structure with available audio tags
- [ ] Improve diagnostic explanations and reporting where real-world testing identifies gaps

Duplicate detection is a possible future enhancement, but is not a current priority.

## Contributing and feedback

MP3Check is an open-source project and feedback is welcome. If you test it, please share:
- The type of files and encoders you tested.
- Whether you believe a result is correct or incorrect.
- Relevant metadata and analysis findings (avoid sharing copyrighted audio files).
- Reproducible bugs, feature requests or ideas for improving calibration.

Please remember that real-world test cases are especially valuable for improving confidence and identifying false positives.

## Development

The application uses FastAPI, a static browser interface, FFmpeg/FFprobe and Python dependencies listed in `requirements.txt`.

Run the test suite with Python dependencies from `requirements-dev.txt` and Node.js 22 or newer (required by the browser-side replacement-search tests):

```bash
pip install -r requirements-dev.txt
node --version  # Node.js 22+
pytest -q
```

Controlled test tooling is available in `scripts/`. For example:

```bash
bash scripts/make_testset.sh [source.flac] [outdir]
python scripts/evaluate_testset.py [outdir]
```

The evaluator checks only file types with explicit expectations; an arbitrary source FLAC is not assumed to have no spectral cutoff.

`scripts/validate_320_profile.py` (needs `lame` and `ffmpeg`) rebuilds synthetic sources, encodes genuine 192/224/256/320 files and 192/224/256 → 320 transcodes, and checks the current engine, including the 320 compatibility exception. It uses synthetic LAME-only material at 44.1 kHz, so it guards against regressions but is not validation on real music. In the tested cases, a 256 kbps source made with a lowpass of 20.0 or 20.3 kHz matched the genuine 320 kbps cutoff within 50 Hz; this limitation cannot be detected from the cutoff alone.

## License

MIT. See [LICENSE](LICENSE).
