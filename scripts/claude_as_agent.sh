#!/bin/bash
# The Claude CLI for the agents' pipeline step, run as the agents' own OS user (TRADEDESK_AGENTS_USER, step 32:
# scripts/server/32-agents-own-user.sh). That user is not in the group tradedesk, so the server's secrets
# (~/.config/tradedesk, /etc/tradedesk-*.env, ~/.ssh, the Claude login) stay closed to it at the OS level, whatever
# script an agent runs. The only credential it gets is the Claude token for this run (the backup token from
# `claude setup-token`, scripts/server/claude-token.sh). sudo may run exactly /usr/local/sbin/tdagent-claude as that
# user and keeps only the variables step 32 lists; exec keeps the pid, the signals (the run's alarm) and the output.
set -euo pipefail
AGENT_USER="${TRADEDESK_AGENTS_USER:?TRADEDESK_AGENTS_USER is not set}"
TOKEN_FILE="${TRADEDESK_CLAUDE_TOKEN_FILE:-$HOME/.config/tradedesk/claude-token}"
[[ -s "$TOKEN_FILE" ]] || { echo "claude_as_agent: no token in $TOKEN_FILE (scripts/server/claude-token.sh)" >&2; exit 5; }
CLAUDE_CODE_OAUTH_TOKEN="$(head -1 "$TOKEN_FILE" | tr -d '[:space:]')"
export CLAUDE_CODE_OAUTH_TOKEN
exec sudo -n -u "$AGENT_USER" /usr/local/sbin/tdagent-claude "$@"
