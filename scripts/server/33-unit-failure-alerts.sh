#!/bin/bash
# Step 33: the system services of tradedesk report their own failures (the on-call agent, BACKLOG «З розбору
# IndyDevDan»). The user timers got OnFailure= in git (deploy/user-units/, no root needed); this step adds the same to
# the system services: a template tradedesk-failed-system@.service that runs scripts/unit_failed.sh as tradedesk
# (root runs no repository code), and a drop-in OnFailure= on each tradedesk-* system service. The handler tells the
# owner in Telegram with the tail of the journal (once per service in 6 h) and queues the failure for the doctor.
# A service with Restart= reaches "failed" only after its restart limit, so a single crash that restarts is not news.
# Undo: rm /etc/systemd/system/tradedesk-failed-system@.service /etc/systemd/system/tradedesk-*.service.d/on-failure.conf
#       && systemctl daemon-reload
# Run through nick:
#   ssh -t nick@SERVER sudo bash /home/tradedesk/tradedesk-mcp/scripts/server/33-unit-failure-alerts.sh
set -euo pipefail
SVC=tradedesk
REPO="/home/$SVC/tradedesk-mcp"
test -x "$REPO/scripts/unit_failed.sh" || { echo "FAIL: no $REPO/scripts/unit_failed.sh (pull main first)" >&2; exit 1; }

cat >/etc/systemd/system/tradedesk-failed-system@.service <<UNIT
[Unit]
Description=tradedesk: alert and queue for the doctor that %i failed

[Service]
Type=oneshot
User=$SVC
Group=$SVC
WorkingDirectory=$REPO
ExecStart=/bin/bash $REPO/scripts/unit_failed.sh %i --system
TimeoutStartSec=2min
NoNewPrivileges=true
UNIT

n=0
for path in /etc/systemd/system/tradedesk-*.service; do
  name="$(basename "$path")"
  if [[ "$name" == tradedesk-failed-system@.service ]]; then
    continue
  fi
  mkdir -p "/etc/systemd/system/$name.d"
  printf '[Unit]\nOnFailure=tradedesk-failed-system@%%n.service\n' >"/etc/systemd/system/$name.d/on-failure.conf"
  echo "  $name"
  n=$((n + 1))
done
systemctl daemon-reload

# Self-test: the handler runs as tradedesk through the template, without a Telegram message (dry run).
mkdir -p /run/systemd/system/tradedesk-failed-system@.service.d
printf '[Service]\nEnvironment=TRADEDESK_AGENTS_NO_NOTIFY=1 TRADEDESK_AGENTS_LOG_DIR=/tmp/tradedesk-step33\n' \
  >/run/systemd/system/tradedesk-failed-system@.service.d/test.conf
systemctl daemon-reload
if ! systemctl start tradedesk-failed-system@tradedesk-step33-test.service; then
  rm -rf /run/systemd/system/tradedesk-failed-system@.service.d
  systemctl daemon-reload
  echo "FAIL: the handler did not run; journalctl -u tradedesk-failed-system@tradedesk-step33-test" >&2
  exit 1
fi
grep -q tradedesk-step33-test /tmp/tradedesk-step33/unit-failures/queue.tsv || { echo "FAIL: no queue entry" >&2; exit 1; }
rm -rf /run/systemd/system/tradedesk-failed-system@.service.d /tmp/tradedesk-step33
systemctl daemon-reload
echo "ok: $n system services report failures (Telegram, agents topic; then the doctor)"
