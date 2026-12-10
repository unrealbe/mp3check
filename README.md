# MP3Check

**A self-hosted, open-source audio authenticity checker.**

MP3Check helps you investigate whether an audio file's spectrum is consistent with its claimed or expected quality. Upload a file, inspect its metadata and spectrogram, and review a cautious assessment of its spectral characteristics.

> **Important:** Spectral analysis cannot prove an audio file's provenance or determine its original bitrate exactly. MP3Check reports clues and estimates, not forensic certainty.

## Features

- Upload audio files through a browser (MP3, FLAC, M4A, WAV, OGG, Opus, and formats supported by FFmpeg).
- Read codec, sample rate, channel count, duration and reported bitrate using FFprobe.
- Decode up to 120 seconds for analysis.
- Generate a spectrogram and detect a steep, sustained high-frequency cliff rather than ordinary gradual spectral roll-off.
- Compare eligible MP3 files with a limited LAME CBR calibration profile.
- Run locally using Docker Compose or Synology Container Manager; no application account or cloud service required.

## Quick start

```bash
git clone https://github.com/unrealbe/mp3check.git
cd mp3check
docker compose up -d
```

Open [http://localhost:8081](http://localhost:8081).

## How the analysis works

1. **Metadata:** FFprobe reads the codec, reported bitrate, sample rate, channels and duration.
2. **Decode:** FFmpeg decodes up to 120 seconds to mono PCM.
3. **Spectrum:** NumPy computes a short-time Fourier transform (STFT).
4. **Segment analysis:** The spectrum is split into time windows. Each window is checked for a steep, sustained high-frequency cliff. A gradual natural roll-off is not by itself treated as an encoder low-pass.
5. **Evidence:** MP3Check records the measured cliff, how consistently it appears across windows, and whether a codec-specific interpretation is available.
6. **Assessment:** Only recognized 44.1 kHz CBR MP3s are compared with the current LAME CBR calibration. VBR, unknown encoding modes, other sample rates, other codecs and restricted-spectrum lossless files remain inconclusive.
7. **Explanation:** The API returns structured findings and a plain-language explanation alongside the spectrogram.

A steep spectral cliff can be evidence of a lossy transcode, but it is not conclusive. Source material, encoder settings, genre, mastering, resampling and earlier filtering can all affect the spectrum.

## Calibration and limitations

MP3Check detects an encoder-style low-pass as a steep spectral cliff and compares its frequency with cutoffs measured on **LAME constant-bitrate (CBR) encodes at 44.1 kHz**. The resulting bitrate is a *LAME CBR-calibrated indication*, never a recovered source bitrate.

- VBR MP3s (e.g. LAME V0/V2) and MP3s whose encoding mode cannot be identified are reported as inconclusive.
- Sample rates other than 44.1 kHz are not assigned a bitrate estimate.
- Other encoders (FhG, iTunes, etc.), earlier filtering or processing can move the cutoff.
- 96k/112k and 224k/256k produce similar cutoffs in the current calibration and cannot reliably be distinguished.
- AAC/Opus and lossless files are never given an MP3 bitrate estimate.
- The current calibration is based on controlled test signals. It must be validated against a broader corpus of real music before its tier boundaries are treated as robust.

Generate a controlled test set with `bash scripts/make_testset.sh [source.flac] [outdir]`, then evaluate it with `python scripts/evaluate_testset.py [outdir]`. The evaluator checks only file types with explicit expectations; an arbitrary source FLAC is not assumed to have no spectral cliff.

## Current limitations

- The analysis uses only the first 120 seconds.
- The bitrate lookup is a heuristic based on a limited LAME CBR calibration.
- A full-band spectrum does not prove a file is lossless.
- The current implementation is a single-file analysis workflow; library scanning and persistent history are not implemented yet.

## Roadmap

- [x] Add segmented spectral measurements and structured evidence-based assessments.
- [x] Add initial automated tests and GitHub Actions CI.
- [ ] Validate detection against a labelled corpus of known real-music encodes and transcodes.
- [ ] Calibrate additional encoders, VBR profiles and sample rates.
- [ ] Add a library scanner with read-only music-folder mounting and SQLite.
- [ ] Add collection dashboard, filtering and suspicious-file reports.
- [ ] Add duplicate detection and richer audio-quality diagnostics.
- [ ] Explore MusicBrainz integration and user-controlled replacement/ripping workflows.

## Synology Container Manager

Create a Project and use the following Compose configuration (or upload `docker-compose.yml`):

```yaml
services:
  mp3check:
    image: ghcr.io/unrealbe/mp3check:latest
    pull_policy: always
    ports:
      - "8081:8000"
    restart: unless-stopped
```

The NAS pulls the prebuilt image; it does not need the source code or a local Docker build toolchain. GitHub Actions publishes the image after the test suite passes on `main`. The GHCR package must be public for unauthenticated pulls from Synology.

## Development

The application consists of a FastAPI backend and a small static browser UI. FFmpeg/FFprobe are installed in the container; Python dependencies are listed in `requirements.txt`.

## License

MIT. See [LICENSE](LICENSE).
