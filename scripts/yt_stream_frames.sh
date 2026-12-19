#!/bin/bash
# Frames of a batch of long videos (the Savage stream archive), as the owner's Mac sends them one by one
# (scripts/mac/yt_videos.sh). For every listed id whose <id>.mp4 has arrived in ~/private/yt-inbox: the transcript from
# its subtitles if missing, a frame every 5 s with near-repeats dropped (threshold 3: small changes of numbers on CoinGlass count; the video is deleted after, so it cannot be sampled again), contact sheets and an index next to the transcript
# (scripts/yt_frames.py), all into DEST/<id>/; then the video is deleted and the id marked done, so the disk holds one
# or two videos at a time. One run at a time (lock), at low priority. Run every 10 min by tradedesk-stream-frames.timer.
#   bash scripts/yt_stream_frames.sh [LIST] [DEST]
set -euo pipefail
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"  # systemd user units do not have ~/.local/bin (uv)
REPO="$(cd "$(dirname "$0")/.." && pwd)"
DEST="${2:-$HOME/.cache/tradedesk-agents/savage/streams}"
LIST="${1:-$DEST/ids.txt}"
IN="$HOME/private/yt-inbox"
DONE="$IN/frames-done"
mkdir -p "$DONE"
[[ -f "$LIST" ]] || { echo "no list $LIST"; exit 0; }
exec 9>"$IN/.stream-frames.lock"
flock -n 9 || { echo "another run is working"; exit 0; }
cd "$REPO"
n=0
while read -r id; do
  [[ -n "$id" && -f "$IN/$id.mp4" && ! -e "$DONE/$id" ]] || continue
  out="$DEST/$id"
  mkdir -p "$out"
  url="https://www.youtube.com/watch?v=$id"
  [[ -f "$IN/$id.title" ]] && cp "$IN/$id.title" "$out/title.txt"
  [[ -f "$IN/$id.description" ]] && cp "$IN/$id.description" "$out/description.txt"
  if [[ ! -s "$out/transcript.md" ]]; then
    vtt="$(ls "$IN/$id".*.vtt 2>/dev/null | head -1 || true)"
    [[ -n "$vtt" ]] && uv run --no-project python -I scripts/yt_transcript.py "$url" --vtt "$vtt" --out "$out/transcript.md" </dev/null || true
  fi
  rm -rf "$out/frames"
  args=(--cache "$IN" --every 5 --max 1500 --threshold 3 --out "$out/frames")
  [[ -s "$out/transcript.md" ]] && args+=(--transcript "$out/transcript.md")
  echo "$(date '+%F %T') frames $id"
  if nice -n 15 ionice -c 3 uv run --no-project --with 'yt-dlp[default]' --with imageio-ffmpeg --with pillow \
    python -I scripts/yt_frames.py "$url" "${args[@]}" </dev/null; then
    touch "$DONE/$id"
    rm -f "$IN/$id.mp4"
    n=$((n + 1))
    echo "$(date '+%F %T') done $id: $(ls "$out/frames"/t*.jpg 2>/dev/null | wc -l) frames"
  else
    echo "$(date '+%F %T') frames failed for $id; the video stays for the next run"
  fi
done <"$LIST"
echo "videos done this run: $n; all done: $(ls "$DONE" | wc -l)"
