#!/bin/bash
# One pipeline step by the project agents, in a separate clone of the repo; the result is an agent/* branch.
# Usage: scripts/nightly_agents.sh [--dry-run]
# Work the agents have not finished stays theirs: it is pushed to a work branch (on a delivery the coordinator marks
# "continue", or saved by this script when a run ends without one), and the next run checks that branch out and
# carries on. The owner gets a pull request only when the coordinator hands the step over ("owner": the critic
# approved, the card ended, or a question waits) or after TRADEDESK_AGENTS_MAX_RUNS runs on the same work.
# Every outcome goes to Telegram (scripts/agents_notify.sh) and to $LOG_DIR/history.tsv.
# Exit codes for scripts/agents_loop.sh: 0 handed to the owner (or dry run), 3 nothing to do,
# 4 the work continues in the next run, 5 claude or saving failed.
set -euo pipefail

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
# Subagents run in the background. By default `claude -p` stops background work 10 minutes after the coordinator's
# last reply, which killed a quant in the middle of a long fetch; wait for it instead (the run's alarm still applies).
export CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0
REPO="$(cd "$(dirname "$0")/.." && pwd)"
WT="${TRADEDESK_AGENTS_WORKTREE:-$(dirname "$REPO")/tradedesk-agents}"
if [[ "$(uname)" == "Darwin" ]]; then
  LOG_DIR="${TRADEDESK_AGENTS_LOG_DIR:-$HOME/Library/Logs/tradedesk-agents}"
else
  LOG_DIR="${TRADEDESK_AGENTS_LOG_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/tradedesk-agents}"
fi
. "$REPO/scripts/agents_notify.sh"
. "$REPO/scripts/agents_deliver.sh"
. "$REPO/scripts/agents_usage.sh"
MAX_RUNS="${TRADEDESK_AGENTS_MAX_RUNS:-5}"
BRANCH_RE='^agent/[0-9]{4}-[0-9]{2}-[0-9]{2}-[a-z0-9][a-z0-9-]*$'
STAMP="$(date +%Y-%m-%d_%H%M%S)"
DRY=0
[[ "${1:-}" == "--dry-run" ]] && DRY=1

mkdir -p "$LOG_DIR"
exec >>"$LOG_DIR/$STAMP.log" 2>&1
# The lock holds the owner's pid, so a lock left by a killed run or a reboot does not block every later run.
LOCK="$LOG_DIR/.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  pid="$(cat "$LOCK/pid" 2>/dev/null || true)"
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    echo "another run ($pid) holds $LOCK; exiting"
    exit 0
  fi
  echo "removing a stale lock (pid ${pid:-unknown} is gone)"
  rm -f "$LOCK/pid"
  rmdir "$LOCK"
  mkdir "$LOCK"
fi
echo $$ >"$LOCK/pid"
trap 'rm -f "$LOCK/pid"; rmdir "$LOCK"' EXIT

# Nothing of the agents' user outlives a step (tests and scripts run in the foreground or are awaited inside it). 17.12:
# the alarm killed a step, its four background spot_book_fold.py (6.4 GB) lived on as tdagent for 2 days, held the
# loop's service over MemoryHigh and every later step failed on a throttled git (128, 141). tradedesk cannot signal
# tdagent; step 34 (scripts/server/34-tdagent-cleanup.sh) lets it run /usr/local/sbin/tdagent-cleanup as tdagent.
# Called here (a crashed previous run) and after claude.
agents_cleanup() {
  [[ -n "${TRADEDESK_AGENTS_USER:-}" && -x /usr/local/sbin/tdagent-cleanup ]] || return 0
  sudo -n -u "$TRADEDESK_AGENTS_USER" /usr/local/sbin/tdagent-cleanup || echo "tdagent-cleanup failed"
}
agents_cleanup

WORK="$LOG_DIR/work.state" # "<work branch> <runs on it> <stamp of its first run> [<killed runs in a row>]"
ACTIVE="$LOG_DIR/run.active" # exists while a run is under way; left behind, it marks a run killed before it reported
PARKED="$LOG_DIR/parked.state" # one line per branch "<branch> <not-before epoch> <runs> <first>": work set aside until a time (".agent/next park")
SUMMARY="$LOG_DIR/$STAMP.summary.md"
: >"$SUMMARY"
dirty() { [[ -n "$(git -C "$WT" status --porcelain 2>/dev/null)" ]]; }
# head_utf8 <bytes> <file>: the first bytes of a file without a character cut in half (`head -c` alone left a broken
# UTF-8 byte in history.tsv on 10.11, and every status message after it failed).
head_utf8() { head -c "$1" "$2" 2>/dev/null | iconv -c -f UTF-8 -t UTF-8 2>/dev/null || true; }
# True when everything this work changed against main (commits on the work branch plus the working tree, throwaway
# scripts/_* aside) is run notes (docs/agents/runs/) and their changelog entries (docs/changes/), and something did
# change.
only_run_notes() {
  local files
  files="$( (git -C "$WT" diff --name-only origin/main...HEAD 2>/dev/null; git -C "$WT" status --porcelain --untracked-files=all -- . ':!scripts/_*' 2>/dev/null | cut -c4-) | sort -u)"
  [[ -n "$files" ]] || return 1
  local f
  while IFS= read -r f; do
    [[ "$f" == docs/agents/runs/* || "$f" == docs/changes/* ]] || return 1
  done <<<"$files"
}

# Report one outcome: history line (with what the step cost), Telegram message, exit code.
# Arguments after the text go to notify (--silent, --button "Label|url").
COST=""
AUTO_DELIVERY=""
routine() {
  [[ "${TRADEDESK_AGENTS_LOUD:-}" == 1 ]] && return 1
  case "$1" in
    idle | continues | parked | unfinished) return 0 ;;
    delivered) [[ -n "$AUTO_DELIVERY" ]] ;;
    *) return 1 ;;
  esac
}
finish() {
  local code="$1" status="$2" text="$3" last rest
  shift 3
  rm -f "$ACTIVE"
  last="$(tail -1 "$LOG_DIR/history.tsv" 2>/dev/null | cut -f2 || true)"
  printf '%s\t%s\t%s\t%s\n' "$STAMP" "$status" "$(head -1 <<<"$text")" "$COST" >>"$LOG_DIR/history.tsv"
  if [[ -n "$COST" ]]; then
    rest="$(tail -n +2 <<<"$text")"
    text="$(head -1 <<<"$text")
$COST${rest:+
$rest}"
  fi
  echo "== $(date) done: $status"
  # A repeated "nothing to do" or failure is reported once; the loop tells the owner when failures pile up.
  # Routine outcomes (owner 2026-11-04: «дуже багато нотифок що вже все працює») go only into history.tsv and the
  # 2-hourly status (scripts/agents_status.py lists the delivered steps); TRADEDESK_AGENTS_LOUD=1 sends them again.
  if routine "$status"; then
    echo "routine outcome, not sent to Telegram"
  elif [[ "$status" != "$last" || ("$status" != "idle" && "$status" != "error") ]]; then
    notify "$text" "$@"
  fi
  exit "$code"
}

echo "== $(date) start (dry=$DRY)"
git -C "$REPO" fetch --quiet --prune --no-write-fetch-head origin
# The agents work in a separate clone, not a git worktree: Claude Code applies the main checkout's project
# settings (the owner's broad permissions in .claude/settings.local.json) to its worktrees as well.
# Unfinished work in an old worktree is carried over to the clone, on the commit it was based on.
if [[ -e "$WT/.git" && ! -d "$WT/.git" ]]; then
  carry=""
  if dirty; then
    git -C "$WT" add -A
    git -C "$WT" -c user.name=agents -c user.email=agents@localhost commit -q -m "agents leftover $STAMP"
    carry="refs/agents/leftover-$STAMP"
    git -C "$REPO" update-ref "$carry" "$(git -C "$WT" rev-parse HEAD)"
  fi
  git -C "$REPO" worktree remove --force "$WT"
  git clone --quiet "$(git -C "$REPO" remote get-url origin)" "$WT"
  if [[ -n "$carry" ]]; then
    git -C "$WT" fetch --quiet "$REPO" "$carry"
    git -C "$WT" checkout --quiet --detach FETCH_HEAD
    git -C "$WT" reset --quiet --soft HEAD~1
    git -C "$WT" reset --quiet
  fi
fi
if [[ ! -d "$WT/.git" ]]; then
  git clone --quiet "$(git -C "$REPO" remote get-url origin)" "$WT"
fi
cd "$WT"
ensure_git_identity
git fetch --quiet --prune origin
rm -f .agent/branch .agent/commit-msg.txt .agent/next .agent/not_before "$LOG_DIR/resume.state"

# The work in progress, unless the owner has merged or deleted its branch meanwhile.
WORK_BR="" RUNS=0 FIRST="$STAMP" KILLS=0
read -r WORK_BR RUNS FIRST KILLS 2>/dev/null <"$WORK" || true
RUNS="${RUNS:-0}" FIRST="${FIRST:-$STAMP}" KILLS="${KILLS:-0}"
if [[ -n "$WORK_BR" ]]; then
  if ! git rev-parse -q --verify "refs/remotes/origin/$WORK_BR" >/dev/null || git merge-base --is-ancestor "origin/$WORK_BR" origin/main; then
    echo "work branch $WORK_BR was merged or deleted; starting afresh"
    if dirty; then git stash push -q --include-untracked -m "agents-leftover-$STAMP" || true; fi
    WORK_BR="" RUNS=0 FIRST="$STAMP" KILLS=0
    rm -f "$WORK" "$LOG_DIR/refusal.txt"
  fi
fi

# Parked work (it waits for a time, e.g. the next pass of a forward observation) resumes once that time has come and no
# other work is in progress; until then the runs take other steps. Several branches can be parked (one line each); the
# earliest due one resumes first. A merged or deleted parked branch is forgotten.
park_add() { # park_add <branch> <not-before epoch> <runs> <first>: park a branch, replacing its earlier line
  { grep -v -- "^$1 " "$PARKED" 2>/dev/null || true; echo "$*"; } >"$PARKED.tmp"
  mv "$PARKED.tmp" "$PARKED"
}
# Unfinished work that lost its record (an older launcher kept one parked branch and overwrote it) is parked again, due
# now: its last outcome in history.tsv says it was set aside, not handed to the owner.
while read -r b; do
  [[ -z "$b" || "$b" == *-fix-* || "$b" == "$WORK_BR" ]] && continue
  grep -q -- "^$b " "$PARKED" 2>/dev/null && continue
  last="$(grep -F "\`$b\`" "$LOG_DIR/history.tsv" 2>/dev/null | tail -1 || true)"
  case "$(cut -f2 <<<"$last")" in
  parked | continues | unfinished)
    runs="$(grep -o 'прогін [0-9]*' <<<"$last" | grep -o '[0-9]*' | tail -1 || true)"
    echo "re-parking orphaned work $b"
    park_add "$b" "$(date +%s)" "${runs:-1}" "$STAMP"
    ;;
  stuck)
    # Work handed over "stuck" waited for the owner while the agents idled (18-23.11: btc_charlie's registration,
    # approved by the critic, held the x-traders card for 5 days and 150+ idle runs). Once the last run found nothing
    # to do, it gets one last run (never `continue`): delivered, its PR is marked ready (gh_pr.py); stuck again, it waits.
    if [[ "$(tail -1 "$LOG_DIR/history.tsv" 2>/dev/null | cut -f2)" == idle ]] &&
      (($(grep -F "\`$b\`" "$LOG_DIR/history.tsv" | cut -f2 | grep -cx stuck || true) == 1)); then
      echo "reviving stuck work $b for one last run (the agents are idle)"
      park_add "$b" "$(date +%s)" "$((MAX_RUNS - 1))" "$STAMP"
    fi
    ;;
  esac
done < <(git branch -r --no-merged origin/main --list 'origin/agent/*' | sed 's#^ *origin/##')
PARKED_NOTE=""
if [[ -s "$PARKED" ]]; then
  keep="" due=""
  while read -r P_BR P_AT P_RUNS P_FIRST; do
    [[ -z "${P_BR:-}" ]] && continue
    if ! git rev-parse -q --verify "refs/remotes/origin/$P_BR" >/dev/null || git merge-base --is-ancestor "origin/$P_BR" origin/main; then
      echo "parked branch $P_BR was merged or deleted; forgetting it"
      continue
    fi
    if [[ -z "$WORK_BR" && -z "$due" ]] && (($(date +%s) >= ${P_AT:-0})); then
      due="$P_BR ${P_RUNS:-1} ${P_FIRST:-$STAMP}"
      continue
    fi
    keep+="$P_BR $P_AT $P_RUNS $P_FIRST"$'\n'
  done < <(sort -k2,2n "$PARKED")
  printf '%s' "$keep" >"$PARKED"
  if [[ -n "$due" ]]; then
    read -r P_BR P_RUNS P_FIRST <<<"$due"
    echo "resuming parked work $P_BR"
    WORK_BR="$P_BR" RUNS="$P_RUNS" FIRST="$P_FIRST" KILLS=0
  fi
  PARKED_NOTE="$(cut -d' ' -f1 "$PARKED" | paste -sd' ' - || true)"
  [[ -s "$PARKED" ]] || rm -f "$PARKED"
fi
# Waiting branches whose last commit is older than STALE_OPEN seconds no longer hold a slot in the loop
# (scripts/agents_loop.sh, open_branches; owner 2026-11-27), so the coordinator must not count them either: on
# 03.12 two PRs stuck for 8 h made the loop start runs that the coordinator's own limit stopped at once (idle doctor).
STALE_OPEN="${TRADEDESK_AGENTS_STALE_OPEN_SECONDS:-21600}"
stale_branches() {
  local b now
  now="$(date +%s)"
  while read -r b; do
    [[ -z "$b" || "$b" == *-fix-* || "$b" == "${WORK_BR:-}" ]] && continue
    if (($(git log -1 --format=%ct "origin/$b" 2>/dev/null || echo "$now") < now - STALE_OPEN)); then
      printf '%s\n' "$b"
    fi
  done < <(git branch -r --no-merged origin/main --list 'origin/agent/*' | sed 's#^ *origin/##')
}
STALE_NOTE="$(stale_branches | paste -sd' ' - || true)"

MODE=fresh
if [[ $DRY -eq 1 ]]; then
  if [[ -n "$WORK_BR" ]] || dirty; then
    echo "work in progress; dry run skipped"
    exit 0
  fi
  git checkout --quiet --detach origin/main
elif [[ -n "$WORK_BR" ]]; then
  MODE=continue
  # Keep the local tree only when it is a killed run's work on top of the saved work branch. Anything else (a clone
  # left at main with a stray helper file, as on 2026-10-15) is set aside, and the run starts from the saved work.
  if dirty && git merge-base --is-ancestor "origin/$WORK_BR" HEAD 2>/dev/null; then
    echo "continuing a killed run's changes on top of $WORK_BR"
  else
    if dirty; then git stash push -q --include-untracked -m "agents-leftover-$STAMP" || true; fi
    git checkout --quiet -B "$WORK_BR" "origin/$WORK_BR"
    # Keep the work current with main so its PR merges cleanly; a conflict is left for the owner's review.
    git merge --quiet --no-edit origin/main >/dev/null 2>&1 || git merge --abort 2>/dev/null || true
  fi
elif dirty; then
  MODE=continue # a killed run's work that was never saved
else
  rm -f "$LOG_DIR/refusal.txt"
  git checkout --quiet --detach origin/main
fi
# A run killed before it reported (the service restarted after an OOM kill, a reboot) did not move the step forward:
# its number is reused. On 2026-10-16 five such runs used up MAX_RUNS. After MAX_RUNS kills in a row the runs count
# again, so work that gets killed every time still reaches the owner.
if [[ $MODE == continue && -n "$WORK_BR" && -e "$ACTIVE" ]] && ((RUNS > 0 && KILLS < MAX_RUNS)); then
  KILLS=$((KILLS + 1))
  echo "run $RUNS was killed before it reported; it is repeated ($KILLS in a row)"
elif [[ $MODE == continue ]]; then
  RUNS=$((RUNS + 1)) KILLS=0 # the previous run reported: the kills are no longer in a row
else
  RUNS=1 FIRST="$STAMP" KILLS=0
fi
[[ -n "$WORK_BR" ]] && echo "$WORK_BR $RUNS $FIRST $KILLS" >"$WORK"
echo "$STAMP" >"$ACTIVE"
uv sync --quiet --extra dev
echo "agents clone $WT at $(git rev-parse --short HEAD), mode $MODE, run $RUNS${WORK_BR:+ on $WORK_BR}"

# Save the work of a run that did not hand anything over: commit the project paths on the work branch (a new one if
# there is none yet) and push it, so nothing is lost and the next run continues from GitHub. Returns 2 when there is
# nothing to save.
SAVE_FAILED="" SAVE_CHECKS=""
save_work() {
  local br="$WORK_BR" want f
  if [[ -z "$br" ]]; then
    if [[ -z "$(git status --porcelain -- docs src tests scripts)" ]]; then
      if dirty; then git stash push -q --include-untracked -m "agents-leftover-$STAMP" || true; fi
      git checkout --quiet --detach origin/main
      return 2
    fi
    want="$(head -1 .agent/branch 2>/dev/null | tr -d '[:space:]')"
    if [[ "$want" =~ $BRANCH_RE ]] && ! git ls-remote --exit-code --heads origin "$want" >/dev/null 2>&1; then
      br="$want"
    else
      br="agent/$(date +%F)-wip-$(date +%H%M%S)"
    fi
  fi
  if [[ -n "$WORK_BR" ]] && git rev-parse -q --verify "refs/remotes/origin/$br" >/dev/null &&
    ! git merge-base --is-ancestor "origin/$br" HEAD 2>/dev/null; then
    SAVE_FAILED="the clone is not on $br (it does not contain the saved work), nothing pushed"
    return 1
  fi
  SAVE_CHECKS="lint and tests pass"
  python3 "$REPO/scripts/fix_run_links.py" || true
  # With a timeout: on 12.12 `make lint` here hung for 21 h (until the loop was restarted) after the alarm killed a run
  # that had left background folds behind, and the whole pipeline stood still. A hang counts as a failed check.
  timeout -k 30 1200 make lint >"$LOG_DIR/$STAMP.save-lint.log" 2>&1 || SAVE_CHECKS="LINT FAILS"
  timeout -k 30 3000 make test >"$LOG_DIR/$STAMP.save-test.log" 2>&1 || SAVE_CHECKS="$SAVE_CHECKS; TESTS FAIL"
  git switch -q -C "$br" || { SAVE_FAILED="git switch"; return 1; }
  # scripts/_* are the agents' throwaway helpers (.claude/nightly.md), never project files.
  git add -A -- docs src tests scripts ':!scripts/_*' || { SAVE_FAILED="git add"; return 1; }
  while IFS= read -r f; do
    if [[ -f "$f" && $(wc -c <"$f") -gt 2000000 ]]; then
      git reset -q -- "$f"
      echo "left out (over 2 MB): $f"
    fi
  done < <(git diff --cached --name-only)
  # A save that fails lint or tests would only fail CI on GitHub, and every failed run e-mails the owner (2026-11-05:
  # «Знову помилки на пошту приходять»). Such saves skip CI; the delivered step's own commit runs it as usual.
  local skip=""
  [[ "$SAVE_CHECKS" == *FAIL* ]] && skip=" [skip ci]"
  if ! git diff --cached --quiet; then
    git commit -q -F - <<EOF || { SAVE_FAILED="git commit"; return 1; }
Agents' work in progress, run $RUNS ($SAVE_CHECKS)$skip

Saved by the launcher at $STAMP: the run ended without handing the step
over, and the next run continues from here. Not a final result.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
EOF
  fi
  git push -q -u origin "$br" || { SAVE_FAILED="git push"; return 1; }
  # Anything left outside the project paths is set aside so the next run starts clean.
  if dirty; then git stash push -q --include-untracked -m "agents-save-leftover-$STAMP" || true; fi
  WORK_BR="$br"
}

# Hand the work to the owner: a pull request (or a compare link without a GitHub token) and a Telegram message.
# A finished step ("delivered") is marked ready: GitHub (or scripts/pr_watch.py) merges it by itself once CI passes,
# control-plane changes included (the owner's decision 2026-10-22); the demo trader's code waits for Claude's review
# (scripts/trader_review.py); a stuck one is not marked and waits.
handover() {
  local br="$1" status="$2" head="$3" title url ready="" verdict how
  title="$(head -1 .agent/commit-msg.txt 2>/dev/null || true)"
  verdict="$(git diff --name-only "origin/main...$br" | python3 "$REPO/scripts/automerge.py" --classify 2>/dev/null || echo "owner: ?")"
  # A stuck step merges by itself too (owner 2026-11-23: «Щоб такого більше не було!» — a stuck branch nobody merged
  # held the loop at its open-branch limit for days): CI still gates it, and the next run picks the card up from main.
  if [[ ("$status" == delivered || "$status" == stuck) && "$verdict" == auto ]]; then
    ready="--ready"
    AUTO_DELIVERY=1
    how="🤖 Зіллється сам, щойно на GitHub пройдуть тести."
    [[ "$status" == stuck ]] && how="🤖 Незавершене зіллється само після тестів; наступний прогін продовжить картку з main."
  elif [[ "$status" == delivered && "$verdict" == claude:* ]]; then
    ready="--ready"
    how="🔍 Код демо-трейдера або правил злиття: зіллється після рев'ю Claude (scripts/trader_review.py)."
  else
    how="👀 Чекає на ваше злиття (${verdict#owner: })."
  fi
  url="$(open_pr "$br" "${title:-Agents: $br}" "$SUMMARY" $ready)"
  # A compare link means GitHub opened no pull request, so nothing will merge the branch: never a routine outcome
  # (25.11: one HTTP 500, no message, and the delivered branch waited unseen past its deadline).
  if [[ "$url" == */compare/* ]]; then
    AUTO_DELIVERY=""
    how="⚠️ Pull request не створився (причина в логу прогону), тож гілка сама не зіллється: відкрийте PR за кнопкою й злийте після тестів або напишіть Claude."
  fi
  rm -f "$WORK" "$LOG_DIR/refusal.txt"
  finish 0 "$status" "$head
$how
$(head_utf8 3000 "$SUMMARY")" --button "🔀 Відкрити PR|$url"
}

PROMPT="$(cat .claude/nightly.md)"
# 10.12: two runs ended with nothing delivered while the developer "waited" for a background test run.
PROMPT="$PROMPT

TESTS: put this line into every subagent brief that may run tests: «Run make test or a full pytest in the foreground with the Bash timeout 600000, never with run_in_background: a headless run ends while you wait.»"
if [[ $MODE == continue ]]; then
  # The agents may read only inside the clone, so the previous run's transcript is copied into .agent/ (gitignored).
  prev="$(ls -t "$LOG_DIR"/*.transcript.md 2>/dev/null | head -1 || true)"
  hint=""
  if [[ -n "$prev" ]]; then
    mkdir -p .agent
    cp "$prev" .agent/previous-transcript.md
    hint=", and the transcript of the previous run: .agent/previous-transcript.md (read it with the Read tool)"
  fi
  on_branch=""
  [[ -n "$WORK_BR" ]] && on_branch=" Its commits are on this branch, \`$WORK_BR\`, beyond origin/main (git log --oneline origin/main..HEAD, git diff --stat origin/main...HEAD); this branch is not waiting for the owner, so its cards are not skipped."
  refused=""
  if [[ -s "$LOG_DIR/refusal.txt" ]]; then
    refused="

The previous delivery was refused (by the launcher, or by CI on GitHub after it: scripts/pr_watch.py). Fix exactly this before you request delivery again:
$(cat "$LOG_DIR/refusal.txt")"
  fi
  # 18.11: btc_charlie's registration, approved by the critic in run 3, kept growing (label table, then code and
  # data batches) through runs 4-5 and reached MAX_RUNS undelivered.
  limit="

Runs are limited. Once the critic has approved what is on this branch, write \`continue\` only when the rest fits in the runs left; work of several more runs (a label table, code, a stage 0, data batches) becomes the card's next step on a new branch, and this work ends with \`owner\`. Every run that requests delivery, this one too, writes all three: .agent/branch, .agent/commit-msg.txt and .agent/next."
  ((RUNS >= MAX_RUNS)) && limit="$limit This is the last run on this work: never \`continue\`; finish what can be finished, then \`owner\`."
  [[ "$(grep -F "\`$WORK_BR\`" "$LOG_DIR/history.tsv" 2>/dev/null | tail -1 | cut -f2)" == stuck ]] &&
    limit="$limit This work was handed to the owner as stuck and is revived because the agents were idle: if the critic approved what is on the branch, deliver it as it is (lint, tests, \`owner\`); anything left becomes the card's next step on a new branch."
  PROMPT="$PROMPT

CONTINUE (run $RUNS of at most $MAX_RUNS on this work): an earlier run started this step and did not hand it to the owner.$on_branch Uncommitted changes (git status) are its work too. Do not start another step and do not discard that work. Find where it stopped (the card in docs/ideas, docs/reviews, docs/verification, docs/agents/runs$hint) and carry on from there; ignore the 'clean tree at origin/main' and work-in-progress-limit parts of the preflight (this work adds no new branch). Stage every file of the step, including the ones earlier runs changed. Any valid name in .agent/branch will do: the launcher keeps this work on its branch.$limit$refused"
fi
# Late in the weekly window the plan is kept for the owner's cards (step p of .claude/nightly.md), unless the owner's
# boost runs (scripts/agents_boost.sh: an end time in $LOG_DIR/boost-until), which lifts this brake as it lifts the
# loop's pace (owner 24.10: «без лімітів»; the agents idled at 80 % with the boost on). The 97 % pause stays.
OWNER_ONLY_AT="${TRADEDESK_AGENTS_OWNER_ONLY_AT:-80}"
WEEK="$(usage_now | awk '{print $2}')"
BOOST_UNTIL="$(head -c 20 "$LOG_DIR/boost-until" 2>/dev/null | tr -cd '0-9' || true)"
if [[ -n "$BOOST_UNTIL" ]] && ((BOOST_UNTIL > $(date +%s))); then
  WEEK=""
fi
if [[ -n "$WEEK" ]] && awk -v w="$WEEK" -v m="$OWNER_ONLY_AT" 'BEGIN { exit !(w >= m) }'; then
  PROMPT="$PROMPT

BUDGET: the weekly plan usage is ${WEEK}% (>= ${OWNER_ONLY_AT}%). Take only step p, skipping cards with the line «Темп: за графіком», or the CONTINUE work."
# Ahead of the weekly pace the loop runs a step only for the owner's priority cards (scripts/agents_loop.sh, owner
# 27.10), and says so in TRADEDESK_AGENTS_OWNER_ONLY. An `elif`, never a search of the prompt for "BUDGET:":
# .claude/nightly.md itself contains that word, so this note was never added below OWNER_ONLY_AT and the standing card
# spent the reserve (27-28.11: about 18 points of the week).
elif [[ -n "${TRADEDESK_AGENTS_OWNER_ONLY:-}" ]]; then
  PROMPT="$PROMPT

BUDGET: the agents are ${TRADEDESK_AGENTS_OWNER_ONLY}; the owner lets them work on his priority cards anyway, up to the 97 % pause. Take only step p, skipping cards with the line «Темп: за графіком», or the CONTINUE work."
fi
# The owner's cards with open items, listed by a script (12.11: the coordinator's own Grep over ~150 cards was cut off
# and it idled while the owner's profit-search card had work).
OWNER_NOTE="$(python3 "$REPO/scripts/owner_cards.py" docs/ideas 2>/dev/null || true)"
if [[ -n "$OWNER_NOTE" ]]; then
  PROMPT="$PROMPT

$OWNER_NOTE"
fi
if [[ -n "$PARKED_NOTE" ]]; then
  PROMPT="$PROMPT

PARKED: $PARKED_NOTE — work set aside until a set time (a later run resumes it). Do not take their cards or items, and do not count their branches in the work-in-progress limit."
fi
if [[ -n "$STALE_NOTE" ]]; then
  PROMPT="$PROMPT

STALE: $STALE_NOTE — waiting branches whose last commit is older than $((STALE_OPEN / 3600)) h. Do not count them in the work-in-progress limit (the loop does not either; their PRs stay open and scripts/pr_watch.py reports them), but still skip the cards and items they change (step 2)."
fi
# The work queue (branches, open questions, the owner's cards and their open items) computed once from the clone, so
# the coordinator does not rebuild it with dozens of Grep / Read calls over cards of 60-600 KB (25.11-04.12: ~69 turns
# and 56 % of its tokens before the first subagent, and that context was then carried through the whole step).
# Advisory: if the script fails, the block is absent and nightly.md's own reading rules apply.
QUEUE="$(python3 -I "$REPO/scripts/agents_queue.py" --root "$WT" 2>/dev/null || true)"
if [[ -n "$QUEUE" ]]; then
  PROMPT="$PROMPT

$QUEUE"
fi
if [[ $DRY -eq 1 ]]; then
  PROMPT="$PROMPT

DRY RUN: do steps 0-2 only (read and decide). Make no file changes, no commits, no pushes, and do not start subagents. Print the plan you would execute."
fi

ALLOWED=(
  Read Write Edit Glob Grep WebSearch WebFetch Agent
  mcp__tradedesk  # our read-only MCP server (127.0.0.1:8000, registered for this clone with `claude mcp add`; owner 14.11)
  "Bash(uv run:*)" "Bash(uv sync:*)" "Bash(make:*)"
  "Bash(uv lock --offline)" "Bash(uv lock --check --offline)" # uv.lock after a dependency change (10.12: edited by hand)
  "Bash(git status:*)" "Bash(git diff:*)" "Bash(git log:*)" "Bash(git show:*)" "Bash(git branch:*)"
  "Bash(git fetch:*)" "Bash(git rev-parse:*)" "Bash(git ls-tree:*)" "Bash(git ls-files:*)" "Bash(git add:*)"
  "Bash(ls:*)" "Bash(date:*)" "Bash(which:*)" "Bash(head:*)" "Bash(tail:*)" "Bash(wc:*)" "Bash(mkdir -p .agent:*)"
  "Bash(cat:*)" "Bash(sed:*)" "Bash(cut:*)" "Bash(grep:*)" "Bash(sort:*)" "Bash(uniq:*)" "Bash(find:*)"
  "Bash(scripts/agents_wait.sh:*)" "Bash(bash scripts/agents_wait.sh:*)" "Bash($WT/scripts/agents_wait.sh:*)"
  # Inert or read-only commands the agents reach for in compound commands (each part of one is checked on its own);
  # python3 runs code like the allowed `uv run python`. git -C, git checkout, kill and file redirections stay off.
  "Bash(cd:*)" "Bash(mkdir:*)" "Bash(printf:*)" "Bash(echo:*)" "Bash(ps:*)" "Bash(free:*)" "Bash(stat:*)"
  "Bash(awk:*)" "Bash(tr:*)" "Bash(diff:*)" "Bash(jq:*)" "Bash(python3:*)"
  "Bash(scripts/agents_rm.py:*)" "Bash(python3 scripts/agents_rm.py:*)" "Bash(uv run python scripts/agents_rm.py:*)"
  # Read-only git in the agents' clone by absolute path, git diff with the pager off, the dashboard by absolute path.
  "Bash(git -C /home/tradedesk/tradedesk-agents status:*)" "Bash(git -C /home/tradedesk/tradedesk-agents log:*)"
  "Bash(git -c core.pager=cat diff:*)"
  # Same read-only forms the agents keep trying: diff, show and ls-files in the clone, status and log with the pager off.
  "Bash(git -C /home/tradedesk/tradedesk-agents diff:*)" "Bash(git -C /home/tradedesk/tradedesk-agents show:*)"
  "Bash(git -C /home/tradedesk/tradedesk-agents ls-files:*)"
  "Bash(git -c core.pager=cat status:*)" "Bash(git -c core.pager=cat log:*)" "Bash(git -c core.quotepath=off status:*)"
  "Bash(git hash-object:*)" "Bash(git check-ignore:*)"
  "Bash(git -c core.quotepath=off ls-files:*)" "Bash(uv python list:*)"
  "Bash(git -C /home/tradedesk/tradedesk-agents -c core.pager=cat diff:*)"
  # Read-only: show/ls-files with the pager off, grep in the clone, status via --git-dir of the clone.
  "Bash(git -c core.pager=cat show:*)" "Bash(git -c core.pager=cat ls-files:*)"
  "Bash(git -C /home/tradedesk/tradedesk-agents grep:*)"
  "Bash(git -c core.pager=cat --git-dir=/home/tradedesk/tradedesk-agents/.git status:*)"
  "Bash(git -c core.pager=cat --git-dir=/home/tradedesk/tradedesk-agents/.git ls-files:*)"
  "Bash(git -c core.pager=cat --git-dir=/home/tradedesk/tradedesk-agents/.git log:*)"
  "Bash(/usr/bin/python3 -I /home/tradedesk/tradedesk-agents/scripts/dashboard.py:*)"
  # Read-only status with --git-dir plus --work-tree of the clone (pager off or quotepath off).
  "Bash(git -c core.pager=cat --git-dir=/home/tradedesk/tradedesk-agents/.git --work-tree=/home/tradedesk/tradedesk-agents status:*)"
  "Bash(git -c core.quotepath=off --git-dir=/home/tradedesk/tradedesk-agents/.git --work-tree=/home/tradedesk/tradedesk-agents status:*)"
  "Bash(git -c core.pager=cat --git-dir=/home/tradedesk/tradedesk-agents/.git --work-tree=/home/tradedesk/tradedesk-agents diff:*)"
  "Bash(/usr/bin/python3 --version:*)"
  # Read-only: grep with the pager off, remote/containing branch listings in the clone (no -d/-D/-m forms).
  "Bash(git -c core.pager=cat grep:*)"
  "Bash(git -C /home/tradedesk/tradedesk-agents branch -r:*)" "Bash(git -C /home/tradedesk/tradedesk-agents branch -a:*)"
  # Read-only (26.11): diff with the pager off, a dry-run merge that lists conflicts, the clone's tree, the MCP log.
  "Bash(git -P diff:*)" "Bash(git merge-tree --write-tree:*)" "Bash(git -C /home/tradedesk/tradedesk-agents ls-tree:*)"
  # Read-only (31.12): compare HEAD with origin/main in the clone.
  "Bash(git -C /home/tradedesk/tradedesk-agents rev-parse:*)"
  "Bash(journalctl -u tradedesk-mcp:*)"
  # Read-only (27.11): the git version, log and status with the pager off, diff with quotepath off, and which commits
  # of a branch main already has.
  "Bash(git --version)" "Bash(git -P log:*)" "Bash(git -P status:*)" "Bash(git -c core.quotepath=off diff:*)"
  "Bash(git cherry -v:*)"
  # Read-only (20.12): calendar-expression check (refused twice) and log with quotepath off.
  "Bash(systemd-analyze calendar:*)" "Bash(git -c core.quotepath=off log:*)"
  # Read-only (28.11): status with quotepath off in its other spelling, file attributes, the MCP service's state and
  # the update unit's log.
  "Bash(git -c core.quotepath=false status:*)" "Bash(git check-attr:*)" "Bash(systemctl status tradedesk-mcp:*)"
  "Bash(journalctl -u tradedesk-update:*)"
  # Read-only (04.12): the MCP unit by its full name (its log and its properties).
  "Bash(journalctl -u tradedesk-mcp.service:*)" "Bash(systemctl show tradedesk-mcp.service:*)"
)
# The claude.ai DOUBLETOP connector (the owner's account; access is temporary): read-only data tools for parity checks
# and real response samples (docs/AGENTS.md, «MCP DOUBLETOP»). Never a runtime dependency. Its generic fetch and
# CoinGecko code sandbox stay off, and so do the account's other connectors (Drive, Docs).
DT_TOOLS=(
  ccxt__batch-get-tickers ccxt__get-markets ccxt__get-ohlcv ccxt__get-orderbook ccxt__get-ticker ccxt__get-trades
  coinalyze__funding_rate_history coinalyze__liquidation_history coinalyze__long_short_ratio_history
  coinalyze__open_interest_history coingecko__search_docs
  coinstats__coin_chart coinstats__coin_detail coinstats__coins_markets coinstats__market_insights
  defillama__get_chart__by_pool defillama__get_pools defillama__get_protocols defillama__get_stablecoincharts_all
  defillama__get_tvl__by_protocol defillama__get_v2_chains defillama__get_v2_historicalChainTvl__by_chain
  dexscreener__search_blockchain_tokens dexscreener__search_pairs_by_token_addresses
  dt_edu__chain_trend_snapshot dt_edu__pair_discovery dt_edu__provider_readiness dt_edu__risk_hints_address
  dt_edu__risk_hints_token dt_edu__token_card_snapshot
  etherscan__balanceERC20 etherscan__balanceNative etherscan__erc20TxsByAddress etherscan__getContractSourceCode
  etherscan__getTokenInfo etherscan__normalTxsByAddress etherscan__tokenTopHolders etherscan__transaction
  fear_greed__get_fear_greed_index
  graph_polymarket__get_live_prices graph_polymarket__get_market_data graph_polymarket__get_oi_history
  graph_polymarket__get_price_history graph_polymarket__get_top_traders graph_polymarket__get_trader_profile
  graph_polymarket__search_markets
  helius__get_asset helius__get_signatures_for_address helius__get_transaction helius__search_assets
  hyperliquid_info__candle_snapshot hyperliquid_info__funding_history hyperliquid_info__l2_book
  hyperliquid_info__meta_and_asset_ctxs hyperliquid_info__recent_trades
  mempool__block_latest mempool__difficulty_hashrate mempool__fees_recommended mempool__mempool_summary
  pendle__compare_pt_vs_underlying pendle__expiry_calendar pendle__liquidity_depth pendle__pendle_briefing
  pendle__scan_fixed_yields pendle__yield_curve
)
for t in "${DT_TOOLS[@]}"; do ALLOWED+=("mcp__claude_ai_DOUBLETOP__$t"); done
DENIED=(
  "Bash(git push origin main:*)" "Bash(git push --force:*)" "Bash(git push -f:*)" "Bash(git reset --hard:*)"
  "Bash(git config:*)" "Bash(rm -rf:*)" "Bash(sudo:*)"
  "Read(~/.claude/.credentials.json)" "Read(~/.ssh/**)" "Read(~/.config/tradedesk/**)" "Read(//etc/tradedesk-mcp.env)" "Read(//etc/tradedesk-bybit.env)"
  "Bash(cat /etc/tradedesk-bybit.env:*)" "Bash(head /etc/tradedesk-bybit.env:*)" "Bash(tail /etc/tradedesk-bybit.env:*)" "Bash(grep /etc/tradedesk-bybit.env:*)"
  "mcp__claude_ai_DOUBLETOP__fetch__fetch" "mcp__claude_ai_DOUBLETOP__coingecko__execute"
  "mcp__claude_ai_Google_Drive" "mcp__claude_ai_Claude_Docs"
  # Our MCP is read for the agents: the tools that write to the live store (journal, plans, rules, events, paper books)
  # are denied (owner 14.11, Q-20261114-1 «Г1»; the same list as scripts/mcp_call.py WRITE_TOOLS, test_mcp_call checks it).
  "mcp__tradedesk__journal_add" "mcp__tradedesk__journal_close" "mcp__tradedesk__positions_add" "mcp__tradedesk__positions_close"
  "mcp__tradedesk__rules_add" "mcp__tradedesk__rules_disable" "mcp__tradedesk__plan_add" "mcp__tradedesk__plan_link"
  "mcp__tradedesk__events_add" "mcp__tradedesk__events_seed_load" "mcp__tradedesk__rules_presets_load"
  "mcp__tradedesk__carry_paper_open" "mcp__tradedesk__carry_paper_close" "mcp__tradedesk__assistant_paper_open"
)

# The coordinator only routes and stages, so it runs on Sonnet; each subagent keeps the model from its
# .claude/agents/*.md (quant and critic: Opus).
# A run that hangs is killed after TRADEDESK_AGENTS_MAX_SECONDS (5 h: a research step with a long fetch, the
# quant's work and the critic's review took almost 3); its work is saved for the next run.
# Research data that outlives the clone (scripts' --cache-dir) is kept in CACHE_DIR, which the agents may also read.
KEEP_AWAKE=()
command -v caffeinate >/dev/null 2>&1 && KEEP_AWAKE=(caffeinate -i)
CACHE_DIR="${TRADEDESK_AGENTS_CACHE_DIR:-$HOME/.cache/tradedesk-agents}"
mkdir -p "$CACHE_DIR"
# With TRADEDESK_AGENTS_USER (step 32 sets it for the loop's service) the agents run as their own OS user, which cannot
# read the server's secrets; this script, the git work in the clone, Telegram and the PRs stay with tradedesk.
CLAUDE_BIN="$REPO/scripts/claude_run.sh"
[[ -n "${TRADEDESK_AGENTS_USER:-}" ]] && CLAUDE_BIN="$REPO/scripts/claude_as_agent.sh"
T0="$(date +%s)"
U0="$(usage_now)"
set +e
${KEEP_AWAKE[@]+"${KEEP_AWAKE[@]}"} perl -e 'alarm shift; exec @ARGV' "${TRADEDESK_AGENTS_MAX_SECONDS:-18000}" "${TRADEDESK_CLAUDE_BIN:-$CLAUDE_BIN}" -p "$PROMPT" --permission-mode dontAsk \
  --model "${TRADEDESK_AGENTS_COORDINATOR_MODEL:-sonnet}" --add-dir "$CACHE_DIR" \
  --allowedTools "${ALLOWED[@]}" --disallowedTools "${DENIED[@]}" >>"$SUMMARY"
rc=$?
agents_cleanup
set -e
# To a file, not `| tee`: a pipeline also waits for every leftover process that holds claude's stdout (10.12: claude
# was killed by the alarm at 00:16 and the launcher stood until 03:35).
cat "$SUMMARY"
echo "claude exit code $rc"
secs=$(($(date +%s) - T0))
COST="⏱ $((secs / 3600)) год $((secs % 3600 / 60)) хв"
change="$(usage_change "$U0" "$(usage_now)")"
[[ -n "$change" ]] && COST="$COST · ліміт Claude: $change"

NEXT="$(head -1 .agent/next 2>/dev/null | tr -d '[:space:]' || true)"
NOT_BEFORE=""
if [[ "$NEXT" == park ]]; then
  # An ISO time in UTC, at most 24 h ahead; anything else turns the park into an ordinary continue.
  NOT_BEFORE="$(python3 -c 'import sys, time, datetime as d
t = d.datetime.fromisoformat(sys.argv[1].strip().replace("Z", "+00:00"))
t = t if t.tzinfo else t.replace(tzinfo=d.timezone.utc)
e = int(t.timestamp())
print(e if time.time() < e <= time.time() + 86400 else "")' "$(head -1 .agent/not_before 2>/dev/null)" 2>/dev/null || true)"
  [[ -z "$NOT_BEFORE" ]] && NEXT=continue
fi
# On a work branch the name in .agent/branch is ignored (deliver keeps the work branch), yet without the file the
# step counted as "not requested": on 18.11 run 5 of btc_charlie wrote `.agent/next` = owner and staged its summary,
# but no .agent/branch, and approved work went to the owner as "stuck" instead of a ready PR. An explicit
# .agent/next on a work branch is the request; the delivery checks (staged, unstaged, lint, tests) still apply.
if [[ $MODE == continue && -n "$WORK_BR" && -n "$NEXT" && ! -f .agent/branch ]]; then
  echo "$WORK_BR" >.agent/branch
  echo ".agent/next is $NEXT but .agent/branch is missing: delivering on $WORK_BR"
  if [[ ! -f .agent/commit-msg.txt ]]; then
    printf 'Agents: %s\n\nRun %s of %s; .agent/commit-msg.txt was not written, see the run summary.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n' \
      "$WORK_BR" "$RUNS" "$MAX_RUNS" >.agent/commit-msg.txt
  fi
fi
# A delivery that holds nothing but the run's own notes is an idle run, whatever .agent/next says short of more work
# (19-24.11: 236 such pull requests, counted "delivered", so the loop paused 5 minutes instead of 30 and never called
# the idle doctor). The request is dropped here and the block below reports the run as idle.
if [[ $DRY -eq 0 && "$NEXT" != continue && "$NEXT" != park ]] && only_run_notes; then
  rm -f .agent/branch
fi
if [[ $DRY -eq 0 ]]; then
  deliver "$SUMMARY" "$BRANCH_RE" "$WORK_BR" || echo "delivery refused: $NOTE"
fi

PROJECT_DIR="$(printf '%s' "$WT" | sed 's#[^A-Za-z0-9-]#-#g')"
uv run --no-project python "$REPO/scripts/agents_transcript.py" --project="$PROJECT_DIR" --out "$LOG_DIR/$STAMP.transcript.md" || true

# A run that handed nothing over and only wrote its run note did no step. Saving that note as work in progress made
# every next run "continue" an empty branch until MAX_RUNS (2-3.11: four runs in a row at 88 % of the weekly budget).
# Set such a note aside, drop a work branch that holds nothing else, and report the run as idle below.
if [[ $DRY -eq 0 && -z "$DELIVERED" ]] && only_run_notes; then
  echo "only a run note changed${WORK_BR:+ on $WORK_BR}: nothing to save, set aside"
  git stash push -q --include-untracked -m "agents-idle-note-$STAMP" 2>/dev/null || true
  git checkout --quiet --detach origin/main
  if [[ -n "$WORK_BR" ]]; then
    git push -q origin --delete "$WORK_BR" 2>/dev/null || true
    rm -f "$WORK"
    WORK_BR=""
  fi
fi
if [[ $DRY -eq 1 ]]; then
  finish 0 "dry" "🧪 **Агенти: пробний прогін**
$(head_utf8 3000 "$SUMMARY")" --silent
elif [[ -n "$DELIVERED" ]]; then
  rm -f "$LOG_DIR/refusal.txt"
  if [[ "$NEXT" == park ]] && ((RUNS < MAX_RUNS)); then
    park_add "$DELIVERED" "$NOT_BEFORE" "$RUNS" "$FIRST"
    rm -f "$WORK"
    finish 4 "parked" "⏸ **Агенти: крок відкладено** (\`$DELIVERED\`, прогін $RUNS з $MAX_RUNS) до $(TZ=Europe/Kyiv date -d "@$NOT_BEFORE" '+%d.%m %H:%M' 2>/dev/null || echo "$NOT_BEFORE") за Києвом; тим часом агенти беруть інші кроки, потім продовжать його самі.
$(head_utf8 1500 "$SUMMARY")" --silent
  fi
  if [[ "$NEXT" == continue ]] && ((RUNS < MAX_RUNS)); then
    echo "$DELIVERED $RUNS $FIRST" >"$WORK"
    finish 4 "continues" "🔄 **Агенти: проміжний крок збережено** (\`$DELIVERED\`, прогін $RUNS з $MAX_RUNS); наступний прогін продовжить сам, вам нічого робити не треба.
$(head_utf8 1500 "$SUMMARY")" --silent
  fi
  head="✅ **Агенти здали крок:** \`$DELIVERED\`"
  [[ "$NEXT" == continue ]] && head="⚠️ **Агенти: крок ще не завершено, але це вже $RUNS-й прогін;** віддаю вам як є: \`$DELIVERED\`"
  handover "$DELIVERED" "delivered" "$head"
elif dirty || [[ -n "$WORK_BR" ]]; then
  why="${NOTE:-координатор завершився, не здавши крок}"
  if ((rc != 0)); then why="$why; claude завершився з кодом $rc"; fi
  # A park that changed nothing (the run only found that the time has not come) does not count toward MAX_RUNS.
  NOTHING_NEW=0
  if [[ -n "$WORK_BR" ]] && git diff --cached --quiet && [[ -z "$(git status --porcelain -- docs src tests scripts ':!scripts/_*')" ]]; then
    NOTHING_NEW=1
  fi
  set +e
  save_work
  saved=$?
  set -e
  if ((saved == 1)); then
    # A run whose work could not be saved did not move the step forward: it does not count toward MAX_RUNS.
    if [[ $MODE == continue && -n "$WORK_BR" ]] && ((RUNS > 1)); then echo "$WORK_BR $((RUNS - 1)) $FIRST" >"$WORK"; fi
    finish 5 "error" "❌ **Агенти: не вдалося зберегти роботу гілкою** (впало: ${SAVE_FAILED:-?}). Лог: $LOG_DIR/$STAMP.log
$(grep -v '^== ' "$LOG_DIR/$STAMP.log" | tail -5)"
  fi
  if ((saved == 0)) && [[ "$NEXT" == park ]] && ((RUNS < MAX_RUNS)); then
    if ((NOTHING_NEW && RUNS > 1)); then RUNS=$((RUNS - 1)); fi
    park_add "$WORK_BR" "$NOT_BEFORE" "$RUNS" "$FIRST"
    rm -f "$WORK"
    finish 4 "parked" "⏸ **Агенти: крок відкладено** (\`$WORK_BR\`) до $(TZ=Europe/Kyiv date -d "@$NOT_BEFORE" '+%d.%m %H:%M' 2>/dev/null || echo "$NOT_BEFORE") за Києвом; тим часом агенти беруть інші кроки, потім продовжать його самі.
$(head_utf8 1500 "$SUMMARY")" --silent
  fi
  if ((saved == 0)); then
    printf '%s\n%s\n' "$why" "$DETAIL" >"$LOG_DIR/refusal.txt"
    if ((RUNS >= MAX_RUNS)); then
      handover "$WORK_BR" "stuck" "⚠️ **Агенти не завершили крок за $RUNS прогонів** ($why). Віддаю вам як є: \`$WORK_BR\` ($SAVE_CHECKS); лікар шукає причину."
    fi
    echo "$WORK_BR $RUNS $FIRST" >"$WORK"
    finish 4 "unfinished" "⏳ **Агенти: крок не завершено** ($why). Роботу збережено в \`$WORK_BR\`; наступний прогін продовжить її сам (прогін $((RUNS + 1)) з $MAX_RUNS), вам нічого робити не треба." --silent
  fi
fi # nothing worth saving: report as below
if ((rc != 0)); then
  finish 5 "error" "❌ **Агенти: claude завершився з помилкою** (код $rc), змін немає; лікар шукає причину. Кінець виводу:
$(tail -c 800 "$SUMMARY")"
else
  finish 3 "idle" "💤 **Агенти: роботи немає.** $(head_utf8 600 "$SUMMARY")" --silent
fi
