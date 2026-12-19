#!/bin/bash
# Speech recognition for the stream archive videos that have no subtitles: for every listed id whose
# <id>.audio.* the owner's Mac sent (scripts/mac/yt_audio.sh) and that has no transcript yet, faster-whisper
# large-v3-turbo on the CPU (scripts/yt_asr.py, about real time) writes DEST/<id>/transcript.md; the audio is deleted
# after. One run at a time, low priority and 3 threads, so the agents and the collector keep their share.
# Run every 15 min by tradedesk-stream-asr.timer.
#   bash scripts/yt_stream_asr.sh [LIST] [DEST]
set -euo pipefail
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin" # systemd user units do not have ~/.local/bin (uv)
REPO="$(cd "$(dirname "$0")/.." && pwd)"
DEST="${2:-$HOME/.cache/tradedesk-agents/savage/streams}"
LIST="${1:-$DEST/ids.txt}"
IN="$HOME/private/yt-inbox"
[[ -f "$LIST" ]] || { echo "no list $LIST"; exit 0; }
exec 9>"$IN/.stream-asr.lock"
flock -n 9 || { echo "another run is working"; exit 0; }
cd "$REPO"
export OMP_NUM_THREADS=3 HF_HOME="$HOME/.cache/huggingface"
n=0
while read -r id; do
  [[ -n "$id" ]] || continue
  audio="$(ls "$IN/$id".audio.* 2>/dev/null | head -1 || true)"
  [[ -n "$audio" && ! -s "$DEST/$id/transcript.md" ]] || continue
  mkdir -p "$DEST/$id"
  [[ -f "$IN/$id.title" ]] && cp "$IN/$id.title" "$DEST/$id/title.txt"
  echo "$(date '+%F %T') recognising $id"
  if nice -n 15 ionice -c 3 uv run --no-project --with faster-whisper --with imageio-ffmpeg --with numpy \
    python -I scripts/yt_asr.py "https://www.youtube.com/watch?v=$id" --cache "$IN" --out "$DEST/$id/transcript.md" </dev/null; then
    rm -f "$IN/$id".audio.* "$IN/$id".m4a
    n=$((n + 1))
    echo "$(date '+%F %T') done $id"
  else
    echo "$(date '+%F %T') recognition failed for $id; the audio stays for the next run"
  fi
done <"$LIST"
echo "transcripts recognised this run: $n"
