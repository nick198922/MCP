#!/bin/bash
# Watchdog of the agents' service memory, every 5 minutes (tradedesk-agents-watchdog.timer), no Claude involved.
# 11.12 and 17-19.12 leftovers of a killed step (the doctor's pytest; four tdagent spot_book_fold.py, 6.4 GB) held
# tradedesk-agents-loop.service over MemoryHigh, everything in it crawled and every step failed on git for days.
# Here: while the service is near MemoryHigh and stalled on memory (cgroup memory.pressure "full"), check after check,
#   - 15 min: leftovers with no run that owns them are stopped (the doctor's python when no doctor runs; every tdagent
#     process when no agents step runs, through step 34's tdagent-cleanup);
#   - 30 min with a step running: the step is stalled anyway, so its tdagent processes are stopped too (the launcher
#     then saves the work as unfinished and the loop goes on).
# Each action goes to the agents' Telegram topic with the memory before and after.
#   bash scripts/agents_watchdog.sh            # one check (the timer)
#   bash scripts/agents_watchdog.sh --status   # print the readings, act on nothing
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
CG="${TRADEDESK_WATCHDOG_CGROUP:-/sys/fs/cgroup/system.slice/tradedesk-agents-loop.service}"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/tradedesk-agents"
STREAK_FILE="$STATE_DIR/watchdog.streak"
DOC="${TRADEDESK_DOCTOR_CLONE:-$(dirname "$REPO")/tradedesk-doctor}"
AGENT_USER="${TRADEDESK_AGENTS_USER:-tdagent}"
NEAR="${TRADEDESK_WATCHDOG_NEAR:-0.90}"           # share of MemoryHigh that counts as "near"
STALL="${TRADEDESK_WATCHDOG_STALL_PCT:-10}"       # memory.pressure full avg60, %
IDLE_CHECKS="${TRADEDESK_WATCHDOG_IDLE_CHECKS:-3}" # 3 x 5 min
STEP_CHECKS="${TRADEDESK_WATCHDOG_STEP_CHECKS:-6}" # 6 x 5 min
mkdir -p "$STATE_DIR"
[[ -r "$CG/memory.current" ]] || { echo "no cgroup $CG"; exit 0; }

mb() { echo $(($(cat "$CG/memory.current") / 1048576)); }
cur=$(cat "$CG/memory.current")
high=$(cat "$CG/memory.high")
[[ "$high" == max ]] && high=$(cat "$CG/memory.max")
[[ "$high" == max ]] && { echo "no memory limit on the service"; exit 0; }
full60=$(awk '/^full/ { for (i = 1; i <= NF; i++) if ($i ~ /^avg60=/) { sub("avg60=", "", $i); print $i } }' "$CG/memory.pressure")
stalled=$(awk -v c="$cur" -v h="$high" -v n="$NEAR" -v f="$full60" -v s="$STALL" 'BEGIN { print (c >= n * h && f >= s) ? 1 : 0 }')
step_running=0
pgrep -u "$(id -un)" -f 'scripts/nightly_agents\.sh' >/dev/null && step_running=1
doctor_running=0
pgrep -u "$(id -un)" -f 'scripts/agents_doctor\.sh' >/dev/null && doctor_running=1
streak=$(cat "$STREAK_FILE" 2>/dev/null || echo 0)
((stalled)) && streak=$((streak + 1)) || streak=0

line="memory $((cur / 1048576)) MB of high $((high / 1048576)) MB, full avg60 ${full60}%, stalled checks $streak, step $step_running, doctor $doctor_running"
if [[ "${1:-}" == --status ]]; then echo "$line"; exit 0; fi
echo "$streak" >"$STREAK_FILE"
echo "$line"
((streak >= IDLE_CHECKS)) || exit 0

before=$(mb)
done_what=()
if ((!doctor_running)) && pgrep -u "$(id -un)" -f "^$DOC/\.venv/bin/" >/dev/null; then
  pkill -TERM -u "$(id -un)" -f "^$DOC/\.venv/bin/" || true
  sleep 5
  pkill -KILL -u "$(id -un)" -f "^$DOC/\.venv/bin/" || true
  done_what+=("залишки лікаря")
fi
if pgrep -u "$AGENT_USER" >/dev/null 2>&1 && [[ -x /usr/local/sbin/tdagent-cleanup ]]; then
  if ((!step_running)); then
    sudo -n -u "$AGENT_USER" /usr/local/sbin/tdagent-cleanup && done_what+=("залишки агентів (кроку немає)")
  elif ((streak >= STEP_CHECKS)); then
    sudo -n -u "$AGENT_USER" /usr/local/sbin/tdagent-cleanup && done_what+=("процеси кроку, що стояв $((streak * 5)) хв без пам'яті (роботу збережено як незавершену)")
  fi
fi
((${#done_what[@]})) || exit 0
sleep 3
echo 0 >"$STREAK_FILE"
msg="🐕 **Сторож пам'яті агентів:** сервіс $((streak * 5)) хв стояв біля MemoryHigh (full ${full60}%). Зупинив: $(IFS=';'; echo "${done_what[*]}"). Пам'ять ${before} → $(mb) MB."
echo "$msg"
if [[ -z "${TRADEDESK_AGENTS_NO_NOTIFY:-}" ]]; then
  . "$REPO/scripts/agents_notify.sh"
  notify "$msg"
fi
