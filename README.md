# MP3Check

**A self-hosted, open-source audio authenticity checker.**

MP3Check helps you investigate whether an audio file's spectrum is consistent with its claimed or expected quality. Upload a file, inspect its metadata and spectrogram, and review a heuristic estimate of its likely source bitrate.

> **Important:** Spectral analysis cannot prove an audio file's provenance or determine its original bitrate exactly. MP3Check reports clues and estimates, not forensic certainty. Its bitrate mapping is currently tuned for MP3/LAME and should be treated as indicative for other lossy codecs.

## Features

- Upload audio files through a browser (MP3, FLAC, M4A, WAV, OGG, Opus, and formats supported by FFmpeg).
- Read codec, sample rate, channel count, duration and reported bitrate using FFprobe.
- Decode up to 120 seconds for analysis.
- Generate a spectrogram and detect a likely high-frequency cutoff.
- Compare the detected spectrum with a heuristic estimate of likely source bitrate.
- Run locally using Docker Compose or Synology Container Manager; no application account or cloud service required.

## Quick start

```bash
git clone https://github.com/unrealbe/mp3check.git
cd mp3check
docker compose up -d
```

Open [http://localhost:8081](http://localhost:8080).

## How the analysis works

1. **Metadata:** FFprobe reads the codec, reported bitrate, sample rate, channels and duration.
2. **Decode:** FFmpeg decodes up to 120 seconds to mono PCM.
3. **Spectrum:** NumPy computes a short-time Fourier transform (STFT).
4. **Segment analysis:** The spectrum is split into time windows. Each window is checked for a sustained high-frequency drop, then the median cutoff, valid-window ratio and interquartile spread are calculated.
5. **Evidence:** MP3Check records the measured cutoff, how consistently it appears across windows, and whether a codec-specific interpretation is available.
6. **Assessment:** For MP3 only, a stable cutoff is compared with typical MP3/LAME low-pass profiles. The reported bitrate is compared with this rough equivalent. Other codecs and restricted-spectrum lossless files are treated cautiously.
7. **Explanation:** The API returns a structured list of findings and a plain-language explanation. The UI exposes both alongside the spectrogram.

A low-pass cutoff can be evidence of a lossy transcode, but it is not conclusive on its own. Source material, encoder settings, genre, mastering, resampling and other codecs can all affect the spectrum.

## Current limitations

- The analysis uses only the first 120 seconds.
- The bitrate lookup is a heuristic based on typical MP3/LAME encoder behaviour.
- AAC, Opus and other lossy codec estimates are indicative, not calibrated.
- A full-band spectrum does not prove a file is lossless.
- The current implementation is a single-file analysis workflow; library scanning and persistent history are not implemented yet.

## Roadmap

- [x] Add segmented spectral measurements and structured evidence-based assessments.
- [x] Add initial automated tests and GitHub Actions CI.
- [ ] Validate detection against a labelled corpus of known encodes and transcodes.
- [ ] Calibrate codec-specific analysis and improve uncertainty reporting.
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
