#!/bin/bash
# Run on the owner's Mac (a home IP; YouTube blocks the server). Subtitles only, for many videos at once: enough for a
# review of a talk, no video or audio. Takes video links or ids as arguments; with none, reads the queue Claude left in
# ~/private/yt-inbox/queue.txt on the server (one id or link per line). Copies <id>.title and <id>.*.vtt to the server.
#   ssh tradedesk@169.58.169.184 cat tradedesk-mcp/scripts/mac/yt_subs.sh | bash
#   ... | YT_LANGS=ru bash      # Russian-language videos: original subtitles, not an auto-translation
set -euo pipefail
SERVER="${TRADEDESK_SERVER:-169.58.169.184}"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
if ! command -v uvx >/dev/null; then
  echo "installing uv (once)…"
  curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
  export PATH="$HOME/.local/bin:$PATH"
fi
if [[ $# -gt 0 ]]; then
  list=("$@")
else
  # macOS ships bash 3.2: no mapfile. -n: the script itself is on stdin.
  list=()
  while IFS= read -r line; do
    [[ -n "${line// /}" ]] && list+=("$line")
  done < <(ssh -n "tradedesk@$SERVER" 'cat ~/private/yt-inbox/queue.txt 2>/dev/null' || true)
fi
[[ ${#list[@]} -gt 0 ]] || { echo "nothing to fetch: the queue is empty"; exit 0; }
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
ytdlp() { uvx --quiet --with deno --from 'yt-dlp[default]' yt-dlp --no-playlist --no-warnings "$@"; }
ok=0
# Ids whose subtitles are already on the server are skipped, so a rerun after a YouTube limit fetches only the rest.
have="$(ssh -n "tradedesk@$SERVER" 'cd ~/private/yt-inbox 2>/dev/null && ls -- *.vtt 2>/dev/null' || true)"
# One language per request and a pause between videos: every extra language is a separate (auto-translated) request,
# and YouTube answers a burst of them with 429. Success = a .vtt on disk; yt-dlp exits non-zero even after writing one.
for v in "${list[@]}"; do
  [[ "$v" == http* ]] && url="$v" || url="https://www.youtube.com/watch?v=$v"
  [[ "$v" != http* && $'\n'"$have" == *$'\n'"$v".* ]] && { echo "  have $v"; continue; }
  id="$(ytdlp --print id "$url" 2>/dev/null || true)"
  [[ -n "$id" ]] || { echo "  failed: $v"; continue; }
  ytdlp --print title "$url" >"$id.title" 2>/dev/null || true
  for lang in ${YT_LANGS:-en ru uk}; do  # YT_LANGS=ru for Russian talks: otherwise "en" is an auto-translation
    ytdlp --skip-download --write-subs --write-auto-subs --sub-langs "$lang" --sub-format vtt --sleep-subtitles 3 \
      -o "$id.%(ext)s" "$url" >/dev/null 2>&1 || true
    ls "$id".*.vtt >/dev/null 2>&1 && break
  done
  if ls "$id".*.vtt >/dev/null 2>&1; then
    ok=$((ok + 1)); echo "  ok $id $(cat "$id.title")"
  else
    echo "  no subtitles: $id (YouTube limit? run again in a few minutes)"
  fi
  sleep 5
done
ssh -n "tradedesk@$SERVER" 'mkdir -p ~/private/yt-inbox'
scp -q ./* "tradedesk@$SERVER:private/yt-inbox/" </dev/null
echo "ok: субтитри $ok з ${#list[@]} відео на сервері. Скажіть Claude: «субтитри на сервері»."
