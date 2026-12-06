#!/bin/bash
# Run on the owner's Mac (a home IP; YouTube blocks the server). Subtitles only, for many videos at once: enough for a
# review of a talk, no video or audio. Takes video links or ids as arguments; with none, reads the queue Claude left in
# ~/private/yt-inbox/queue.txt on the server (one id or link per line). Copies <id>.title and <id>.*.vtt to the server.
#   ssh tradedesk@169.58.169.184 cat tradedesk-mcp/scripts/mac/yt_subs.sh | bash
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
for v in "${list[@]}"; do
  [[ "$v" == http* ]] && url="$v" || url="https://www.youtube.com/watch?v=$v"
  if id="$(ytdlp --print id "$url")" && ytdlp --print title "$url" >"$id.title" \
    && ytdlp --skip-download --write-subs --write-auto-subs --sub-langs 'en,ru,uk,en-orig,ru-orig,uk-orig' \
      --sub-format vtt -o "$id.%(ext)s" "$url" >/dev/null; then
    ok=$((ok + 1)); echo "  $ok/${#list[@]} $id $(cat "$id.title")"
  else
    echo "  failed: $v"
  fi
done
ssh -n "tradedesk@$SERVER" 'mkdir -p ~/private/yt-inbox'
scp -q ./* "tradedesk@$SERVER:private/yt-inbox/" </dev/null
echo "ok: субтитри $ok з ${#list[@]} відео на сервері. Скажіть Claude: «субтитри на сервері»."
