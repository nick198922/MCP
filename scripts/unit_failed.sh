#!/bin/bash
# OnFailure= handler (BACKLOG «З розбору IndyDevDan»: the on-call agent): a tradedesk service failed. Tells the owner in
# the agents' Telegram topic what the unit does and the one line that names the error (the whole log stays in the
# journal, where the doctor reads it), at most once per unit every 6 hours, and queues the failure for the doctor, which the agents loop (scripts/agents_loop.sh, unit_failures) calls with its own daily caps.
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
# The last line that names an error, else the last line of the unit's own output; systemd's lines only as a last resort.
reason_of() {
  local all own
  all="$(cat)"
  own="$(grep -vE "^(${UNIT//./\\.}: |Starting |Started |Finished |Stopping |Stopped |Failed to start )" <<<"$all" | grep -v '^[[:space:]]*$')"
  { grep -E '^[A-Za-z_.]*(Error|Exception|Exit|Interrupt|Expired)\b|[Ee]rror:|ERROR|fatal:|❌' <<<"$own" | tail -1 | grep . ||
    tail -1 <<<"$own" | grep . || grep -E "Failed with result|status=" <<<"$all" | tail -1; } | cut -c1-200
}
# shellcheck disable=SC2086
reason="$(journalctl $SCOPE -u "$UNIT" -n 40 --no-pager -o cat 2>/dev/null | reason_of)"
# shellcheck disable=SC2086
about="$(systemctl $SCOPE show -p Description --value "$UNIT" 2>/dev/null | sed 's/^tradedesk: //' | cut -c1-160)"
printf "%s\t%s\t%s\n" "$now" "$UNIT" "${SCOPE:+user}${SCOPE:-system}" >>"$STATE/queue.tsv"

last="$(cat "$STATE/$UNIT.ts" 2>/dev/null || echo 0)"
if ((now - last < QUIET)); then
  echo "unit_failed: $UNIT failed again, alert sent less than $((QUIET / 3600)) h ago"
  exit 0
fi
echo "$now" >"$STATE/$UNIT.ts"
esc() { sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
notify "⚠️ <b>Збій служби:</b> $(printf '%s' "${UNIT%.service}" | esc)${about:+
Що це: $(printf '%s' "$about" | esc)}
Причина: <code>$(printf '%s' "${reason:-журнал порожній}" | esc)</code>
Вам нічого робити не треба: лікар візьме це в найближчому циклі агентів." --html
