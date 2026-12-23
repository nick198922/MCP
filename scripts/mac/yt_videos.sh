#!/bin/bash
# Run on the owner's Mac (a home IP; YouTube blocks the server). Many videos for frame analysis, one after another:
# each is downloaded (picture only, no sound), copied to the server and deleted here before the next one starts. The
# server (tradedesk-stream-frames timer, scripts/yt_stream_frames.sh) turns each into frames and contact sheets and
# deletes the video, so neither disk fills up. Reads the ids Claude left in ~/private/yt-inbox/video-queue.txt.
# Videos already done or already on the server are skipped, so a rerun after a break goes on where it stopped.
#   ssh tradedesk@169.58.169.184 cat tradedesk-mcp/scripts/mac/yt_videos.sh | bash
#   ... | bash -s 1080      # picture height (720 by default; 1080 for small text)
set -euo pipefail
HEIGHT="${1:-720}"
[[ "$HEIGHT" =~ ^[0-9]+$ ]] || { echo "HEIGHT must be a number, got: $HEIGHT" >&2; exit 1; }
SERVER="${TRADEDESK_SERVER:-169.58.169.184}"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
if ! command -v uvx >/dev/null; then
  echo "installing uv (once)…"
  curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
  export PATH="$HOME/.local/bin:$PATH"
fi
srv() { ssh -n "tradedesk@$SERVER" "$@"; }
list=()
while IFS= read -r line; do
  [[ -n "${line// /}" ]] && list+=("$line")
done < <(srv 'cat ~/private/yt-inbox/video-queue.txt 2>/dev/null' || true)
[[ ${#list[@]} -gt 0 ]] || { echo "nothing to fetch: the queue is empty"; exit 0; }
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
# --throttled-rate: below 100 KB/s YouTube is throttling this link; yt-dlp fetches a fresh one instead of crawling.
ytdlp() { uvx --quiet --with deno --from 'yt-dlp[default]' yt-dlp --no-playlist --no-warnings --throttled-rate 100K "$@"; }
ok=0
i=0
for id in "${list[@]}"; do
  i=$((i + 1))
  state="$(srv "cd ~/private/yt-inbox && { [ -e frames-done/$id ] && echo done; [ -e $id.mp4 ] && echo there; df -k --output=avail ~ | tail -1; }" || true)"
  if [[ "$state" == *done* || "$state" == *there* ]]; then echo "[$i/${#list[@]}] have $id"; continue; fi
  # Keep 15 GB free on the server: wait while it works through what it already has.
  while [[ "$(echo "$state" | tail -1 | tr -d ' ')" -lt 15000000 ]]; do
    echo "  server disk is busy, waiting 5 min…"; sleep 300
    state="$(srv 'df -k --output=avail ~ | tail -1' || echo 0)"
  done
  echo "[$i/${#list[@]}] $id"
  ytdlp --print title "https://www.youtube.com/watch?v=$id" >"$id.title" 2>/dev/null || true
  ytdlp --skip-download --write-description -o "$id.%(ext)s" "https://www.youtube.com/watch?v=$id" >/dev/null 2>&1 || true
  if ! ytdlp -f "bv*[height<=$HEIGHT][ext=mp4]/bv*[height<=$HEIGHT]" -o "$id.part.mp4" "https://www.youtube.com/watch?v=$id"; then
    echo "  failed: $id (YouTube limit? run the same line again later)"; rm -f ./"$id".*; sleep 30; continue
  fi
  # Copied under a temporary name and renamed at the end, so the server never takes a half-copied video.
  scp -q ./"$id".title ./"$id".description "tradedesk@$SERVER:private/yt-inbox/" </dev/null 2>/dev/null || true
  # A dropped connection must not lose a download that took hours: retry the copy for about 30 minutes.
  sent=0
  for try in 1 2 3 4 5 6; do
    if scp -q ./"$id".part.mp4 "tradedesk@$SERVER:private/yt-inbox/$id.part.mp4" </dev/null &&
      srv "mv ~/private/yt-inbox/$id.part.mp4 ~/private/yt-inbox/$id.mp4"; then sent=1; break; fi
    echo "  copy to the server failed (try $try of 6), retrying in 5 min…"; sleep 300
  done
  [[ $sent == 1 ]] || { echo "  failed: $id (no connection to the server; run the same line again later)"; rm -f ./"$id".*; continue; }
  rm -f ./"$id".*
  ok=$((ok + 1))
  sleep 5
done
echo "ok: $ok нових відео на сервері; кадри він робить сам. Якщо були «failed» — запустіть цей самий рядок ще раз."
