#!/bin/bash
# Run on the owner's Mac (a home IP; YouTube blocks the server). The whole stream-archive fetch in one line, for the
# ids Claude left in ~/private/yt-inbox/queue.txt on the server: subtitles (yt_subs.sh), then sound for the videos that
# got no subtitles (yt_audio.sh; the server recognises the speech), then the picture for frames (yt_videos.sh; the
# server needs video-queue.txt with the same ids). Each step skips what the server already has, so a rerun after a
# YouTube limit or a sleeping Mac goes on where it stopped.
#   ssh tradedesk@169.58.169.184 cat tradedesk-mcp/scripts/mac/yt_archive.sh | caffeinate -i bash
set -uo pipefail
SERVER="${TRADEDESK_SERVER:-169.58.169.184}"
srv() { ssh -n "tradedesk@$SERVER" "$@"; }
# -n everywhere: this script itself arrives on stdin, and a nested ssh must not eat the rest of it.
step() { echo "=== $1"; srv "cat tradedesk-mcp/scripts/mac/$1" | bash || echo "  $1 stopped with an error; run this line again later"; }
step yt_subs.sh
srv 'cd ~/private/yt-inbox && while read -r id; do [[ -n "$id" ]] || continue; ls ./"$id".*.vtt >/dev/null 2>&1 || echo "$id"; done < queue.txt > audio-queue.txt; echo "without subtitles: $(wc -l < audio-queue.txt)"'
step yt_audio.sh
step yt_videos.sh
echo "done: the server makes transcripts and frames by itself"
