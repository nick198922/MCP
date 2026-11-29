# Sourced by the agents scripts: the Claude plan's usage, the same figures as /usage, read with this user's Claude
# login. The token is passed to curl through stdin; it is never printed or logged. The figures are for the whole
# account (the agents, the doctor, the Telegram chat and the owner's own sessions together).

# The usage JSON, or nothing when it cannot be read. The endpoint rate-limits (HTTP 429 when polled every minute, seen
# 2026-10-17), so the last good answer is kept in $LOG_DIR/usage.json: reused without a call while under 2 minutes old,
# and as the fallback when a call fails, for as long as its weekly window lasts (usage only grows within a window, so the
# old figure is a floor; a 5-hour window that has ended counts as 0 %). So the brakes never fail open: the fallback used
# to end after an hour, the loop sleeps exactly an hour between pace checks, and on 28.11 one failed call at 23:46
# started a step at 85 % with every brake off.
usage_json() {
  local token fresh cache="${LOG_DIR:-$HOME/.local/state/tradedesk-agents}/usage.json" age=999999
  [[ -s "$cache" ]] && age=$(($(date +%s) - $(date -r "$cache" +%s)))
  if ((age < 120)); then
    cat "$cache"
    return 0
  fi
  token="$(jq -r '.claudeAiOauth.accessToken // empty' "$HOME/.claude/.credentials.json" 2>/dev/null || true)"
  if [[ -n "$token" ]]; then
    fresh="$(printf 'header = "Authorization: Bearer %s"\n' "$token" | curl -s -m 15 -K - https://api.anthropic.com/api/oauth/usage \
      -H "anthropic-beta: oauth-2025-04-20" || true)"
    if jq -e '.seven_day.utilization != null and .five_hour.utilization != null' <<<"$fresh" >/dev/null 2>&1; then
      printf '%s\n' "$fresh" >"$cache.tmp" && mv "$cache.tmp" "$cache"
      printf '%s\n' "$fresh"
      return 0
    fi
  fi
  # A caller with a better fallback of its own (the status line) limits the age: USAGE_STALE_MAX seconds.
  [[ -s "$cache" ]] && ((age < ${USAGE_STALE_MAX:-999999999})) && jq -c '
    def ended: (.resets_at // null) as $r
      | $r != null and ($r | sub("\\.[0-9]+"; "") | sub("\\+00:00$"; "Z") | fromdateiso8601) <= now;
    if .seven_day | ended then empty
    elif .five_hour | ended then .five_hour = {utilization: 0, resets_at: null}
    else . end' "$cache" 2>/dev/null
  return 0
}

# "<5-hour %> <7-day %>", or nothing when unknown.
usage_now() {
  usage_json | jq -r 'if (.five_hour.utilization? != null and .seven_day.utilization? != null)
    then "\(.five_hour.utilization) \(.seven_day.utilization)" else empty end' 2>/dev/null || true
}

# usage_change "<before>" "<after>": "5 год +12% → 40%, тиждень +3% → 21%" (a window that reset meanwhile shows its
# new figure only).
usage_change() {
  [[ -z "$1" || -z "$2" ]] && return 0
  awk -v a="$1" -v b="$2" 'BEGIN {
    split(a, x, " "); split(b, y, " ")
    for (i = 1; i <= 2; i++) {
      d = y[i] - x[i]
      s[i] = (d < 0 ? "оновився, " : sprintf("%+.0f%% → ", d)) sprintf("%.0f%%", y[i])
    }
    printf "5 год %s, тиждень %s", s[1], s[2]
  }'
}
