#!/bin/bash
# Step 34: the agents' launcher may stop what the agents' user (tdagent, step 32) left running after a step.
# 17.12 the alarm killed a step; its four background spot_book_fold.py (6.4 GB) lived on as tdagent for two days, held
# the loop's service over MemoryHigh, and every later step failed on a throttled git. tradedesk cannot signal tdagent,
# so this installs /usr/local/sbin/tdagent-cleanup (stops every tdagent process, nothing else) and one sudoers line
# letting tradedesk run exactly it as tdagent. scripts/nightly_agents.sh calls it before and after each step.
# Then it runs the cleanup once, which frees the memory now. Run on the server as nick:
#   sudo bash ~tradedesk/tradedesk-mcp/scripts/server/34-tdagent-cleanup.sh
# Undo: sudo rm /usr/local/sbin/tdagent-cleanup /etc/sudoers.d/tradedesk-tdagent-cleanup
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
AG=tdagent
BIN=/usr/local/sbin/tdagent-cleanup
SUDOERS=/etc/sudoers.d/tradedesk-tdagent-cleanup
id "$AG" >/dev/null 2>&1 || { echo "no user $AG (step 32 first)" >&2; exit 1; }

cat >"$BIN" <<'EOF'
#!/bin/bash
# Stops every process of the agents' user (step 34). Run as tdagent by scripts/nightly_agents.sh between steps.
[[ "$(id -un)" == tdagent ]] || { echo "tdagent-cleanup: run as tdagent" >&2; exit 2; }
# This script runs as tdagent too: never list itself. No pipes or $(...) here, their subshells would be tdagent's.
collect() { pids=(); local p; while read -r p; do [[ "$p" == "$$" ]] || pids+=("$p"); done < <(pgrep -u tdagent); }
collect
((${#pids[@]})) || exit 0
echo "tdagent-cleanup: stopping ${#pids[@]} leftover processes"
kill -TERM "${pids[@]}" 2>/dev/null
for _ in 1 2 3 4 5 6 7 8 9 10; do collect; ((${#pids[@]})) || exit 0; sleep 1; done
kill -KILL "${pids[@]}" 2>/dev/null
exit 0
EOF
chmod 755 "$BIN"
chown root:root "$BIN"

tmp="$(mktemp)"
echo "tradedesk ALL=($AG) NOPASSWD: $BIN" >"$tmp"
visudo -cf "$tmp" >/dev/null
install -m 0440 -o root -g root "$tmp" "$SUDOERS"
rm -f "$tmp"

echo "memory of the agents' service before: $(($(cat /sys/fs/cgroup/system.slice/tradedesk-agents-loop.service/memory.current) / 1048576)) MB"
sudo -u tradedesk sudo -n -u "$AG" "$BIN"
sleep 2
echo "after: $(($(cat /sys/fs/cgroup/system.slice/tradedesk-agents-loop.service/memory.current) / 1048576)) MB"
echo "step 34 done: the agents' launcher now clears tdagent leftovers before and after each step"
