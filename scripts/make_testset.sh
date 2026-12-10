#!/usr/bin/env bash
# Generate a reproducible MP3 calibration/regression set.
# Usage: scripts/make_testset.sh [source.flac] [outdir]
set -euo pipefail

SRC="${1:-}"
OUT="${2:-testset}"

# Resolve paths before changing directory so relative source paths keep working.
OUT="$(mkdir -p "$OUT" && cd "$OUT" && pwd)"
if [ -n "$SRC" ]; then
  if [ ! -f "$SRC" ]; then
    echo "Source file not found: $SRC" >&2
    exit 1
  fi
  SRC="$(cd "$(dirname "$SRC")" && pwd)/$(basename "$SRC")"
fi

cd "$OUT"
if [ -z "$SRC" ]; then
  ffmpeg -v error -y \
    -f lavfi -i "sine=f=220:d=30:r=44100" \
    -f lavfi -i "sine=f=277:d=30:r=44100" \
    -f lavfi -i "sine=f=330:d=30:r=44100" \
    -f lavfi -i "anoisesrc=d=30:c=pink:a=0.15:r=44100" \
    -f lavfi -i "anoisesrc=d=30:c=white:a=0.2:r=44100" \
    -filter_complex "[4]highpass=f=9000,tremolo=f=6:d=0.9[hh];[0][1][2]amix=inputs=3,volume=0.5,tremolo=f=2:d=0.5[ch];[ch][3][hh]amix=inputs=3:normalize=0,aformat=channel_layouts=stereo[o]" \
    -map "[o]" -c:a flac bron.flac
  SRC="$OUT/bron.flac"
fi

for b in 128 192 256 320; do
  ffmpeg -v error -y -i "$SRC" -c:a libmp3lame -b:a "${b}k" "t_${b}.mp3"
done
ffmpeg -v error -y -i "$SRC" -c:a libmp3lame -q:a 0 t_V0.mp3
ffmpeg -v error -y -i "$SRC" -c:a libmp3lame -q:a 2 t_V2.mp3
ffmpeg -v error -y -i t_128.mp3 -c:a libmp3lame -b:a 320k fake_128_naar_320.mp3
ffmpeg -v error -y -i t_192.mp3 -c:a libmp3lame -b:a 320k fake_192_naar_320.mp3
ffmpeg -v error -y -i t_128.mp3 -c:a flac fake_lossless_van_128.flac

echo "Done: $OUT"
