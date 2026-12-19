#!/bin/bash
# Run on the owner's Mac (a home IP; YouTube blocks the server). Sound only, for videos without subtitles: each is
# downloaded, copied to the server and deleted here before the next one; the server (tradedesk-stream-asr timer,
# scripts/yt_stream_asr.sh) recognises the speech. Reads the ids Claude left in ~/private/yt-inbox/audio-queue.txt;
# what the server already has is skipped, so a rerun after a break goes on where it stopped.
#   ssh tradedesk@169.58.169.184 cat tradedesk-mcp/scripts/mac/yt_audio.sh | caffeinate -i bash
set -euo pipefail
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
done < <(srv 'cat ~/private/yt-inbox/audio-queue.txt 2>/dev/null' || true)
[[ ${#list[@]} -gt 0 ]] || { echo "nothing to fetch: the queue is empty"; exit 0; }
have="$(srv 'cd ~/private/yt-inbox 2>/dev/null && ls -- *.audio.* 2>/dev/null' || true)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
ytdlp() { uvx --quiet --with deno --from 'yt-dlp[default]' yt-dlp --no-playlist --no-warnings "$@"; }
ok=0
i=0
for id in "${list[@]}"; do
  i=$((i + 1))
  [[ $'\n'"$have" == *$'\n'"$id".audio.* ]] && { echo "[$i/${#list[@]}] have $id"; continue; }
  echo "[$i/${#list[@]}] $id"
  if ! ytdlp -f 'bestaudio[ext=m4a]/bestaudio' -o "$id.audio.%(ext)s" "https://www.youtube.com/watch?v=$id"; then
    echo "  failed: $id (YouTube limit? run the same line again later)"; rm -f ./"$id".*; sleep 30; continue
  fi
  f="$(ls ./"$id".audio.* | head -1)"
  # A temporary name on the server until the copy is whole.
  scp -q "$f" "tradedesk@$SERVER:private/yt-inbox/$id.part" </dev/null
  srv "mv ~/private/yt-inbox/$id.part ~/private/yt-inbox/${f#./}"
  rm -f ./"$id".*
  ok=$((ok + 1))
  sleep 5
done
echo "ok: звук $ok відео на сервері; мову він розпізнає сам. Якщо були «failed» — запустіть цей самий рядок ще раз."
