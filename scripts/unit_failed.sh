#!/bin/bash
# OnFailure= handler (BACKLOG «З розбору IndyDevDan»: the on-call agent): a tradedesk service failed. Tells the owner in
# the agents' Telegram topic with the tail of its journal, at most once per unit every 6 hours, and queues the failure
# for the doctor, which the agents loop (scripts/agents_loop.sh, unit_failures) calls with its own daily caps.
# Started by deploy/user-units/tradedesk-failed@.service (user units) and, after scripts/server/33-unit-failure-alerts.sh,
# by the system template tradedesk-failed-system@.service (the MCP service, the agents loop, updates, backups).
#   scripts/unit_failed.sh <unit> [--system]
set -uo pipefail
UNIT="${1:?unit}"
SCOPE="--user"
[[ "${2:-}" == --system ]] && SCOPE=""
REPO="$(cd "$(dirname "$0")/.." && pwd)"
LOG_DIR="${TRADEDESK_AGENTS_LOG_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/tradedesk-agents}"
STATE="$LOG_DIR/unit-failures"
QUIET="${TRADEDESK_UNIT_ALERT_GAP:-21600}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
. "$REPO/scripts/agents_notify.sh"
mkdir -p "$STATE"

now="$(date +%s)"
# shellcheck disable=SC2086
tail_lines="$(journalctl $SCOPE -u "$UNIT" -n 12 --no-pager -o cat 2>/dev/null | cut -c1-200 | tail -12)"
printf "%s\t%s\t%s\n" "$now" "$UNIT" "${SCOPE:+user}${SCOPE:-system}" >>"$STATE/queue.tsv"

last="$(cat "$STATE/$UNIT.ts" 2>/dev/null || echo 0)"
if ((now - last < QUIET)); then
  echo "unit_failed: $UNIT failed again, alert sent less than $((QUIET / 3600)) h ago"
  exit 0
fi
echo "$now" >"$STATE/$UNIT.ts"
kind="таймер"
[[ -z "$SCOPE" ]] && kind="системна служба"
esc() { sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
notify "🚨 <b>Збій: $(printf '%s' "${UNIT%.service}" | esc)</b> ($kind)
Лікар візьме його в найближчому циклі агентів. Наступне повідомлення про цю службу — не раніше ніж за $((QUIET / 3600)) год.
<pre>$(printf '%s' "${tail_lines:-журнал порожній}" | esc)</pre>" --html
