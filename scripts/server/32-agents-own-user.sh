#!/bin/bash
# Step 32: the agents (the pipeline's `claude -p`) run as their own OS user tdagent, which cannot read the server's
# secrets. Their allowlist has python3 / uv run / make (any code), so a Read deny on ~/.config/tradedesk was only a
# Claude rule: a script could still read the restic, GitHub, Telegram and Bybit keys. tdagent is not in the group
# tradedesk and gets exactly: its clone ~/tradedesk-agents and the research cache (read and write), the course and
# data folders of ~/private (read), the live database (read: its files are 0644), its own copies of the research
# keys (onchain, twitterapi) and, per run, the Claude token. The loop, git, Telegram and the PRs stay with tradedesk.
# The step tests itself before switching the loop over and stops at the first failure, changing nothing for the loop.
# Run through nick:
#   ssh nick@SERVER 'sudo bash -s' < scripts/server/32-agents-own-user.sh
# Undo (agents back to tradedesk; the user and the ACLs may stay):
#   sudo rm /etc/systemd/system/tradedesk-agents-loop.service.d/agent-user.conf && sudo systemctl daemon-reload
#   then restart the loop while idle (the end of this script shows how).
set -euo pipefail
SVC=tradedesk
AG=tdagent
H=/home/$SVC
AH=/home/$AG
WT=$H/tradedesk-agents
CACHE=$H/.cache/tradedesk-agents
PROJ=-home-tradedesk-tradedesk-agents
DB_DIR=/var/lib/tradedesk-mcp
UNIT=tradedesk-agents-loop.service
fail() { echo "FAIL: $*" >&2; exit 1; }

test -d "$WT/.git" || fail "no agents clone at $WT"
test -s "$H/.config/tradedesk/claude-token" || fail "no Claude backup token: run scripts/server/claude-token.sh first"
command -v setfacl >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -qq acl >/dev/null

echo "1/7 user $AG (no password, no sudo, not in the group $SVC)"
id "$AG" &>/dev/null || useradd --create-home --shell /bin/bash --user-group "$AG"
id -nG "$AG" | tr ' ' '\n' | grep -qx "$SVC" && fail "$AG is in the group $SVC"
passwd -l "$AG" >/dev/null 2>&1 || true
chmod 750 "$AH"

echo "2/7 close everything else in $H to other users (the home itself was 750, so nobody loses access)"
# tdagent gets passage (x) through $H, ~/.cache, ~/private and ~/private/library; every other entry there is closed
# first. Links are skipped: chmod would change their targets.
find "$H" -mindepth 1 -maxdepth 1 ! -type l ! -name tradedesk-agents -exec chmod o-rwx {} +
find "$H/.cache" -mindepth 1 -maxdepth 1 ! -type l ! -name tradedesk-agents -exec chmod o-rwx {} +
find "$H/private" -mindepth 1 -maxdepth 1 ! -type l ! -name library ! -name data -exec chmod o-rwx {} +
[[ -d "$H/private/library" ]] && find "$H/private/library" -mindepth 1 -maxdepth 1 ! -type l ! -name courses -exec chmod o-rwx {} +
find "$DB_DIR" -mindepth 1 -maxdepth 1 ! -type l ! -name 'tradedesk.sqlite*' -exec chmod o-rwx {} +

echo "3/7 access lists"
mkdir -p "$CACHE"
chown "$SVC:$SVC" "$CACHE"
setfacl -m "u:$AG:x" "$H" "$H/.cache" "$H/private" "$DB_DIR"
[[ -d "$H/private/library" ]] && setfacl -m "u:$AG:x" "$H/private/library"
for d in "$WT" "$CACHE"; do
  chmod -R g+rwX "$d"
  setfacl -R -m "u:$AG:rwX,u:$SVC:rwX" "$d"
  find "$d" -type d -exec setfacl -d -m "u:$AG:rwX,u:$SVC:rwX,g::rwX" {} +
done
for d in "$H/private/library/courses" "$H/private/data"; do
  [[ -d "$d" ]] || continue
  setfacl -R -m "u:$AG:rX" "$d"
  find "$d" -type d -exec setfacl -d -m "u:$AG:rX" {} +
done

echo "4/7 $AG's home: the Claude CLI, uv, settings, git, research keys, the cache link"
install -d -o "$AG" -g "$AG" -m 755 "$AH/.local/bin" "$AH/.cache" "$AH/.claude"
install -d -o "$AG" -g "$AG" -m 700 "$AH/.config" "$AH/.config/tradedesk"
real="$(readlink -f "$H/.local/bin/claude")"
install -D -o "$AG" -g "$AG" -m 755 "$real" "$AH/.local/share/claude/versions/$(basename "$real")"
chown -R "$AG:$AG" "$AH/.local/share"
ln -sfn "$AH/.local/share/claude/versions/$(basename "$real")" "$AH/.local/bin/claude"
for b in uv uvx; do [[ -x "$H/.local/bin/$b" ]] && install -o "$AG" -g "$AG" -m 755 "$H/.local/bin/$b" "$AH/.local/bin/$b"; done
chown -h "$AG:$AG" "$AH/.local/bin/claude"
ln -sfn "$CACHE" "$AH/.cache/tradedesk-agents"
chown -h "$AG:$AG" "$AH/.cache/tradedesk-agents"
# The model settings of tradedesk's sessions without its terminal-only keys (status line, theme).
python3 -I - "$H/.claude/settings.json" "$AH/.claude/settings.json" <<'PY'
import json, sys
src = json.load(open(sys.argv[1])) if __import__("os").path.exists(sys.argv[1]) else {}
keep = {k: v for k, v in src.items() if k in ("model", "modelSettings", "autoCompactWindow", "cleanupPeriodDays", "env")}
json.dump(keep, open(sys.argv[2], "w"), indent=2)
PY
chown "$AG:$AG" "$AH/.claude/settings.json"
for f in onchain.env twitterapi.env; do
  [[ -s "$H/.config/tradedesk/$f" ]] && install -o "$AG" -g "$AG" -m 600 "$H/.config/tradedesk/$f" "$AH/.config/tradedesk/$f"
done
runuser -u "$AG" -- env HOME="$AH" git config --global --replace-all safe.directory "$WT"
# The agents' sessions: tradedesk (the doctor, the dashboard, the audit) reads them through its old path, which becomes
# a link at the switch in 7/7 (not now: a step that is running still writes there).
install -d -o "$AG" -g "$AG" -m 755 "$AH/.claude/projects"
install -d -o "$AG" -g "$AG" -m 750 "$AH/.claude/projects/$PROJ"
setfacl -m "u:$SVC:x" "$AH" "$AH/.claude" "$AH/.claude/projects"
setfacl -m "u:$SVC:rx" "$AH/.claude/projects/$PROJ"
setfacl -d -m "u:$SVC:rX" "$AH/.claude/projects/$PROJ"
# Our MCP server for the agents' clone, as tradedesk has it.
runuser -u "$AG" -- bash -c "cd '$WT' && HOME='$AH' '$AH/.local/bin/claude' mcp remove tradedesk -s local >/dev/null 2>&1; HOME='$AH' '$AH/.local/bin/claude' mcp add --transport http tradedesk http://127.0.0.1:8000/mcp >/dev/null"

echo "5/7 the CLI wrapper and the one sudo rule (tradedesk -> $AG, this command only)"
cat >/usr/local/sbin/tdagent-claude <<'EOF'
#!/bin/bash
# The Claude CLI as the agents' user (step 32), started by scripts/claude_as_agent.sh through sudo.
set -euo pipefail
[[ "$(id -un)" == tdagent ]] || { echo "tdagent-claude: run as tdagent" >&2; exit 2; }
[[ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]] || { echo "tdagent-claude: no CLAUDE_CODE_OAUTH_TOKEN" >&2; exit 2; }
umask 002
export HOME=/home/tdagent USER=tdagent LOGNAME=tdagent SHELL=/bin/bash
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
# The CLI makes ~/.claude/projects 0700 and its session files 0600, which zeroes the access-list mask; open them to the
# group bits again so tradedesk's access list applies (the doctor and the dashboard read the running session). The
# group tdagent has nobody else in it. Stops shortly after the CLI exits.
P="$HOME/.claude/projects"
open_sessions() {
  find "$P" -type d ! -perm -g=rx -exec chmod g+rx {} + 2>/dev/null || true
  find "$P" -type f ! -perm -g=r -exec chmod g+r {} + 2>/dev/null || true
}
me=$$
(
  sleep 3
  open_sessions
  while kill -0 "$me" 2>/dev/null; do
    sleep 20
    open_sessions
  done
  open_sessions
) </dev/null >/dev/null 2>&1 &
exec "$HOME/.local/bin/claude" "$@"
EOF
chmod 755 /usr/local/sbin/tdagent-claude
chown root:root /usr/local/sbin/tdagent-claude
tmp="$(mktemp)"
cat >"$tmp" <<EOF
Defaults!/usr/local/sbin/tdagent-claude env_keep += "CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"
$SVC ALL=($AG) NOPASSWD: /usr/local/sbin/tdagent-claude
EOF
visudo -cf "$tmp" >/dev/null
install -m 0440 -o root -g root "$tmp" /etc/sudoers.d/tradedesk-agent-user
rm -f "$tmp"

echo "6/7 self-test"
as() { runuser -u "$AG" -- env -i HOME="$AH" PATH="$AH/.local/bin:/usr/bin:/bin" "$@"; }
for f in "$H/.config/tradedesk/restic.env" "$H/.config/tradedesk/github.env" "$H/.config/tradedesk/agents.env" \
  "$H/.config/tradedesk/claude-token" "$H/.config/tradedesk/bybit-demo.env" /etc/tradedesk-mcp.env \
  /etc/tradedesk-bybit.env "$H/.claude/.credentials.json" "$H/.claude.json"; do
  [[ -e "$f" ]] || continue
  if as python3 -I -c "open('$f').read(1)" 2>/dev/null; then fail "$AG can read $f"; fi
done
for d in "$H" "$H/private" "$H/.config" "$H/.claude" "$H/tradedesk-chat" "$H/.ssh" "$DB_DIR/backups"; do
  [[ -e "$d" ]] || continue
  if as ls "$d" >/dev/null 2>&1; then fail "$AG can list $d"; fi
done
echo "  closed: keys, logins, the chat, other folders"
as bash -c "cd '$WT' && touch .tdagent-test && rm .tdagent-test && git status --short >/dev/null" || fail "$AG cannot work in $WT"
as bash -c "touch '$CACHE/.tdagent-test' && rm '$CACHE/.tdagent-test'" || fail "$AG cannot write $CACHE"
as python3 -I -c "import sqlite3; c=sqlite3.connect('$DB_DIR/tradedesk.sqlite'); c.execute('select count(*) from sqlite_master').fetchone()" ||
  fail "$AG cannot read the live database"
[[ -d "$H/private/library/courses" ]] && { as ls "$H/private/library/courses/" >/dev/null || fail "$AG cannot read the courses"; }
as "$AH/.local/bin/uv" --version >/dev/null || fail "uv does not run as $AG"
as bash -c "cd '$WT' && timeout 600 uv run python -c 'import tradedesk'" >/dev/null 2>&1 || fail "uv run does not work in $WT as $AG"
echo "  open: the clone, the cache, the database (read), the courses, uv"
tok="$(head -1 "$H/.config/tradedesk/claude-token" | tr -d '[:space:]')"
out="$(cd "$WT" && CLAUDE_CODE_OAUTH_TOKEN="$tok" runuser -u "$SVC" -- sudo -n -u "$AG" /usr/local/sbin/tdagent-claude \
  -p "Reply with the single word: ok" --model haiku 2>&1 | tail -1)"
unset tok
[[ "$out" == *ok* ]] || fail "Claude does not answer as $AG through sudo: $out"
sleep 25
newest="$(ls -t "$AH/.claude/projects/$PROJ/"*.jsonl 2>/dev/null | head -1)"
[[ -n "$newest" ]] && runuser -u "$SVC" -- head -c1 "$newest" >/dev/null ||
  fail "tradedesk cannot read the agents' session file"
echo "  Claude answers as $AG through sudo; tradedesk reads its session"

echo "7/7 switch the loop over (it restarts as soon as no step or doctor run is working)"
mkdir -p "/etc/systemd/system/$UNIT.d"
cat >"/etc/systemd/system/$UNIT.d/agent-user.conf" <<EOF
[Service]
Environment=TRADEDESK_AGENTS_USER=$AG
UMask=0002
EOF
systemctl daemon-reload
nohup bash -c "
  while pgrep -u $SVC -f 'scripts/(nightly_agents|agents_doctor)\.sh' >/dev/null; do sleep 30; done
  systemctl stop $UNIT
  old=$H/.claude/projects/$PROJ
  if [[ -d \$old && ! -L \$old ]]; then
    [[ -d \$old/memory ]] && cp -a \$old/memory $AH/.claude/projects/$PROJ/ && chown -R $AG:$AG $AH/.claude/projects/$PROJ/memory
    mv \$old \$old.before-$AG
  fi
  ln -sfn $AH/.claude/projects/$PROJ \$old && chown -h $SVC:$SVC \$old
  systemctl start $UNIT
  logger -t tradedesk 'agents loop restarted: agents run as $AG (step 32)'
" >/dev/null 2>&1 &
echo "ok: the agents run as $AG from the loop's next restart (after the current step). Check: journalctl -t tradedesk -n 3"
