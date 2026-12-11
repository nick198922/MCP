#!/bin/bash
# Verdicts the owner asked to hear about: for each card id in the watch list, once the card in the main clone (pulled
# every hour) reaches a verdict, Claude reads the card, its report and the critic's review and writes the owner a short
# message of its own, which goes to the Telegram topic «💬 Claude» (not the agents' delivery notice). A card is told
# once, then leaves the list. Run hourly by tradedesk-verdict-watch.timer; an empty list costs nothing.
#   scripts/verdict_watch.sh add IDEA-YYYYMMDD-slug    # watch a card (Claude does this when the owner asks)
#   scripts/verdict_watch.sh list
#   scripts/verdict_watch.sh                           # the hourly check
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
STATE="${TRADEDESK_VERDICT_WATCH_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/tradedesk-agents/verdict-watch}"
LIST="$STATE/cards.txt"
mkdir -p "$STATE"
touch "$LIST"

case "${1:-}" in
add)
  [[ "${2:-}" =~ ^IDEA-[0-9]{8}-[a-z0-9-]+$ ]] || { echo "usage: $0 add IDEA-YYYYMMDD-slug" >&2; exit 2; }
  grep -qxF "$2" "$LIST" || echo "$2" >>"$LIST"
  cat "$LIST"
  exit 0
  ;;
list) cat "$LIST"; exit 0 ;;
esac

has_verdict() { grep -qE '^Статус: *(confirmed|rejected|inconclusive|built)' "$1"; }

tell() {
  local id="$1" out="$STATE/$1.msg" rc
  local prompt="The owner asked to be told, in your own words, the verdict of the card docs/ideas/$id.md as soon as it lands.
Read the card, the verification report and the critic's review it links (Read, Grep, Glob, git log/show only; change nothing).
Write ONE Telegram message to the owner in Ukrainian, following the CLAUDE.md style: the first sentence is the verdict
(✓ / ✗ / ◯ / ≈) with the key numbers (metric values with intervals, n, period, thresholds of the pre-registration);
then in 2-4 short lines what it means for his trading and what happens next (which card item runs, what goes into the
brief, or why the line stops). Name the caveats that change his actions. At most 1200 characters, Telegram markdown
(**bold**, \`code\`), no headings, no tables. Output only the message text."
  set +e
  (cd "$REPO" && perl -e 'alarm shift; exec @ARGV' 1200 "${TRADEDESK_CLAUDE_BIN:-$REPO/scripts/claude_run.sh}" -p "$prompt" \
    --permission-mode dontAsk --allowedTools Read Grep Glob "Bash(git log:*)" "Bash(git show:*)" \
    --disallowedTools "Bash(git push:*)" "Read(~/.claude/.credentials.json)" "Read(~/.ssh/**)" "Read(~/.config/tradedesk/**)" </dev/null) >"$out"
  rc=$?
  set -e
  if ((rc != 0)) || [[ ! -s "$out" ]]; then
    echo "$id: claude exit $rc or empty message; the next hour tries again"
    return 0
  fi
  if [[ -n "${TRADEDESK_VERDICT_DRY:-}" ]]; then cat "$out"; return 0; fi # a test: print, send nothing, keep the card
  python3 "$REPO/scripts/tg_send.py" --topic chat <"$out"
  grep -vxF "$id" "$LIST" >"$LIST.tmp" || true
  mv "$LIST.tmp" "$LIST"
  echo "$id: told"
}

while read -r id; do
  [[ -n "$id" ]] || continue
  card="$REPO/docs/ideas/$id.md"
  if [[ -f "$card" ]] && has_verdict "$card"; then tell "$id"; else echo "$id: no verdict yet"; fi
done < <(cat "$LIST")
