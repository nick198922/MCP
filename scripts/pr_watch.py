"""Watch of the open agent/*, claude/* and chat/* pull requests every 15 minutes: finishes the automatic merge when GitHub
did not, and tells the owner's Telegram when a PR is stuck.

The owner wants every merge automatic (2026-10-22), so before telling anything the watch
- re-runs the failed jobs once per PR head commit (a flaky test), and
- merges a ready PR whose checks all passed on its head by the rules of scripts/automerge.py (the merge workflow
  never fires when GitHub leaves a finished CI run "in progress"), and
- brings a fresh main into a ready PR that conflicts with it when every conflict is in the documentation (docs/,
  top-level *.md) and both sides only added lines at the same place (two new rows of a table, two new BACKLOG items):
  the merge keeps main's lines, then the branch's, and is pushed to the branch in its own clone (~/tradedesk-prfix,
  never the live or the agents' clone; never while an agents' run works on that branch); CI then runs and the merge
  follows. Any other conflict is told once.
- gives the branch's item of the standing card the next free number when it took the same number as an item main
  got meanwhile (two parallel steps both wrote «326.»; tests/test_idea_cards.py then keeps the PR red for good): on
  every merge of main above, and for a ready red PR whose card has such a repeat (PR #1015, 11–12.11, idled the agents).
- merges main into a ready PR on whose head CI never ran for STALE_HOURS, so that it starts (PR #1735, 02–04.12), and
- hands an agent/* branch whose CI failed again after the re-run back to the agents (hand_back: parked due now, the
  failure in the launcher's refusal note), at most HANDBACK_MAX times per PR (PR #1077, 13.11: red on Python 3.11
  only, it held its card and idled the agents).
Stuck means: CI failed again after the re-run, or the PR has not moved for STALE_HOURS. Each finding is told once
per PR head commit. No Claude tokens are spent here; fixing is left to the agents, the doctor or a Claude session. Runs as a user
timer (deploy/user-units/tradedesk-pr-watch.*), reads the GitHub token like scripts/gh_pr.py and remembers what it
did in $LOG_DIR/pr_watch.json. Every failed check it sees is appended once per PR, check and head commit to
$LOG_DIR/pr_watch_ci_failures.jsonl (the audit and the doctor have no GitHub access, so they count red CI runs there);
``--ci-failures`` prints the weekly counts by author class without any network.

    python3 scripts/pr_watch.py [--repo owner/name] [--dry-run]
    python3 scripts/pr_watch.py --ci-failures [--since DAYS]
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from automerge import BRANCH_PREFIXES, classify, pr_files  # noqa: E402
from automerge import run as merge  # noqa: E402
from gh_pr import READY_MARK, TOKEN_FILE, Call, caller  # noqa: E402
from tg_send import load_env, send  # noqa: E402

STALE_HOURS = 2.0
RERUN_EVERY_HOURS = 2.0  # further re-runs when the CI set-up itself failed (a 504 installing uv), at most RERUN_MAX in all
RERUN_MAX = 6
SETUP_STEPS = ("setup-uv", "checkout", "uv sync", "set up job")  # a failure here says nothing about the code
FAILED = {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}
LOG_DIR = Path(os.environ.get("TRADEDESK_AGENTS_LOG_DIR") or Path.home() / ".local/state/tradedesk-agents")
REPO_DIR = Path(__file__).resolve().parent.parent
FIX_DIR = Path(os.environ.get("TRADEDESK_PRFIX_DIR") or Path.home() / "tradedesk-prfix")
Fixer = Callable[[str], tuple[str, list[str]]]  # branch -> ("fixed" | "blocked", conflicted paths or reasons)


def parse_time(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def failed_checks(check_runs: list[dict]) -> list[str]:
    """Names of the completed check runs that did not pass."""
    return sorted({c.get("name", "?") for c in check_runs if c.get("status") == "completed" and c.get("conclusion") in FAILED})


def all_passed(check_runs: list[dict]) -> bool:
    return bool(check_runs) and all(
        c.get("status") == "completed" and c.get("conclusion") in ("success", "skipped", "neutral") for c in check_runs
    )


def failed_run_ids(check_runs: list[dict]) -> list[int]:
    """Actions run ids of the failed check runs (from their details_url .../actions/runs/<id>/job/<job>)."""
    ids = set()
    for c in check_runs:
        if c.get("status") == "completed" and c.get("conclusion") in FAILED:
            m = re.search(r"/actions/runs/(\d+)", c.get("details_url") or "")
            if m:
                ids.add(int(m.group(1)))
    return sorted(ids)


def rerun_due(told: dict, now: datetime) -> bool:
    """A failed CI was re-run once already: is another try allowed by now? (A state from before ``rerun_at`` counts as due.)"""
    if int(told.get("reruns", 0)) >= RERUN_MAX:
        return False
    at = told.get("rerun_at")
    return not at or (now - datetime.fromisoformat(at)).total_seconds() >= RERUN_EVERY_HOURS * 3600


def infra_failure(call: Call, repo: str, run_id: int) -> bool:
    """Did a job of this run fail in a CI set-up step rather than in lint or the tests?"""
    status, data = call("GET", f"/repos/{repo}/actions/runs/{run_id}/jobs", None)
    if status != 200:
        return False
    steps = [st for j in data.get("jobs", []) for st in j.get("steps", []) if st.get("conclusion") == "failure"]
    return any(any(k in st.get("name", "").lower() for k in SETUP_STEPS) for st in steps)


def findings(pr: dict, check_runs: list[dict], now: datetime) -> list[tuple[str, str]]:
    """(kind, detail) for one open PR: ("red", failed check names) and/or ("stale", hours without movement)."""
    out: list[tuple[str, str]] = []
    bad = failed_checks(check_runs)
    if bad:
        out.append(("red", ", ".join(bad)))
    hours = (now - parse_time(pr["updated_at"])).total_seconds() / 3600
    if hours > STALE_HOURS and not pr.get("draft"):
        out.append(("stale", f"{hours:.0f}"))
    return out


KEEP_BOTH_NEVER = ("docs/adr/",)  # a contract: two versions of a limit side by side would be read as either


def is_docs(path: str) -> bool:
    return path.startswith("docs/") or ("/" not in path and path.endswith(".md"))


def merge_hunk(ours: list[str], base: list[str], theirs: list[str]) -> list[str]:
    """An edit conflict kept both ways: main's lines, then the branch's lines main lacks. A line main left as it was
    (it is in ``base``) but the branch changed gives way to the branch's lines, in its place: the branch ticked «[ ] 358»
    while main added «359» under it, and keeping main's unticked line beside the branch's ticked one reopened the done
    item, which the renumbering then kept as a duplicate «360» (PR #1077, 13.11)."""
    new = [x for x in ours if x not in theirs]
    stale = {x for x in theirs if x in base and x not in ours}
    if not stale:
        return theirs + new
    out: list[str] = []
    for x in theirs:
        if x in stale:
            out += new
            new = []
        else:
            out.append(x)
    return out


def union_resolve(text: str, keep_both: bool = False) -> str | None:
    """The file with every conflict hunk (diff3 style) replaced by main's lines, then the branch's; None when a hunk
    changed lines both sides started from (a real edit conflict) or the file has no hunk at all. ``keep_both``: an edit
    conflict too keeps main's version of the lines, then the branch's lines main does not have (owner 30.10: an agent
    PR stuck overnight on a HANDOFF line both sides edited idled the agents; a doubled note beats a stalled pipeline)."""
    out: list[str] = []
    hunks = 0
    part, ours, base, theirs = "", [], [], []
    for line in text.splitlines(keepends=True):
        if line.startswith("<<<<<<< ") and not part:
            part, ours, base, theirs = "ours", [], [], []
        elif line.startswith("||||||| ") and part == "ours":
            part = "base"
        elif line.rstrip("\r\n") == "=======" and part == "base":
            part = "theirs"
        elif line.startswith(">>>>>>> ") and part == "theirs":
            if base and not keep_both:
                return None
            out += merge_hunk(ours, base, theirs) if base else theirs + ours  # theirs = origin/main, ours = the PR
            hunks += 1
            part = ""
        elif part == "ours":
            ours.append(line)
        elif part == "base":
            base.append(line)
        elif part == "theirs":
            theirs.append(line)
        else:
            out.append(line)
    if part or not hunks:
        return None
    return "".join(out)


STANDING_CARD = "docs/ideas/IDEA-20261102-standing-improvements.md"
ITEM_RE = re.compile(r"- \[.\] (\d+)([a-z]?)\.")  # an item of «## Прогрес», as tests/test_idea_cards.py reads it


def renumber_duplicates(text: str, main_text: str) -> str | None:
    """The standing card with every «## Прогрес» item that repeats another item's number given the next free number;
    the item main already has keeps its number (references in main point to it). None when no number repeats."""
    lines = text.splitlines(keepends=True)
    on_main = set(main_text.splitlines())
    seen: dict[str, list[int]] = {}
    top, inside = 0, False
    for i, s in enumerate(lines):
        if s.startswith("## "):
            inside = s.strip() == "## Прогрес"
            continue
        m = ITEM_RE.match(s) if inside else None
        if m:
            seen.setdefault(m.group(1) + m.group(2), []).append(i)
            top = max(top, int(m.group(1)))
    repeats = [idx for idx in seen.values() if len(idx) > 1]
    if not repeats:
        return None
    for idx in repeats:
        keep = next((i for i in idx if lines[i].rstrip("\r\n") in on_main), idx[0])
        for i in idx:
            if i != keep:
                top += 1
                m = ITEM_RE.match(lines[i])
                lines[i] = lines[i][: m.start(1)] + str(top) + lines[i][m.end(2) :]
    return "".join(lines)


def card_has_repeats(call: Call, repo: str, sha: str) -> bool:
    """Does the standing card at this commit repeat an item number? (False when it cannot be read.)"""
    status, data = call("GET", f"/repos/{repo}/contents/{STANDING_CARD}?ref={sha}", None)
    if status != 200 or not isinstance(data, dict) or data.get("encoding") != "base64":
        return False
    text = base64.b64decode(data.get("content") or "").decode("utf-8", "replace")
    return renumber_duplicates(text, "") is not None


def git(*args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd or FIX_DIR, capture_output=True, text=True, check=check)


def in_use(ref: str) -> bool:
    """Is an agents' run under way on this branch right now (run.active, and work.state names it)?"""
    if not (LOG_DIR / "run.active").exists():
        return False
    try:
        words = (LOG_DIR / "work.state").read_text(encoding="utf-8").split()
    except OSError:
        return False
    return bool(words) and words[0] == ref


def merge_main(ref: str) -> tuple[str, list[str]]:
    """Merge origin/main into the PR branch in FIX_DIR; push it when it merges cleanly or every conflict is an
    additive docs one (union_resolve). Never forces: a branch that moved meanwhile is left for the next run. A branch
    an agents' run works on is left alone ("busy"): on 28.12 this push landed mid-run on the savage-p13 branch and
    the run's own push of its CI fix was rejected (fetch first), so the run ended in error and its commit stayed local."""
    if in_use(ref):
        return "busy", ["прогін агентів працює на гілці"]
    if not (FIX_DIR / ".git").exists():
        url = git("remote", "get-url", "origin", cwd=REPO_DIR).stdout.strip()
        subprocess.run(["git", "clone", "-q", url, str(FIX_DIR)], check=True)
        git("config", "user.name", "tradedesk pr watch")
        git("config", "user.email", "tradedesk-pr-watch@users.noreply.github.com")
    git("fetch", "-q", "origin", "main", f"+refs/heads/{ref}:refs/remotes/origin/{ref}")
    git("checkout", "-q", "-f", "-B", "prfix", f"origin/{ref}")
    git("clean", "-fdxq")
    merged = git("-c", "merge.conflictStyle=diff3", "merge", "--no-edit", "-q", "origin/main", check=False)
    conflicted: list[str] = []
    if merged.returncode != 0:
        conflicted = git("diff", "--name-only", "--diff-filter=U").stdout.split()
        if not conflicted:
            git("merge", "--abort", check=False)
            return "blocked", [f"git merge: {(merged.stderr or merged.stdout).strip()[:200]}"]
        not_docs = [f for f in conflicted if not is_docs(f)]
        if not_docs:
            git("merge", "--abort", check=False)
            return "blocked", [f"не документація: {', '.join(not_docs[:5])}"]
        both: list[str] = []
        for f in conflicted:
            path = FIX_DIR / f
            text = path.read_text(encoding="utf-8") if path.is_file() else None
            resolved = None if text is None else union_resolve(text)
            if resolved is None and text is not None and not f.startswith(KEEP_BOTH_NEVER):
                resolved = union_resolve(text, keep_both=True)
                both += [f] if resolved is not None else []
            if resolved is None:
                git("merge", "--abort", check=False)
                return "blocked", [f"{f}: обидві сторони змінили ті самі рядки"]
            path.write_text(resolved, encoding="utf-8")
            git("add", "--", f)
        git("commit", "-q", "--no-edit")
        conflicted = [f"{f} (обидві версії рядків)" if f in both else f for f in conflicted]
    card = FIX_DIR / STANDING_CARD
    if card.is_file():
        main_card = git("show", f"origin/main:{STANDING_CARD}", check=False).stdout
        renumbered = renumber_duplicates(card.read_text(encoding="utf-8"), main_card)
        if renumbered is not None:
            card.write_text(renumbered, encoding="utf-8")
            git("commit", "-q", "-m", "Постійна картка: вільний номер пункту гілки (той самий номер уже в main)", "--", STANDING_CARD)
            conflicted.append(f"{STANDING_CARD} (номер пункту)")
    git("push", "-q", "origin", f"HEAD:refs/heads/{ref}")
    return "fixed", conflicted


KICK_MAX = 2  # merges of main into one PR to start a CI that never ran (across its commits)
HANDBACK_MAX = 2  # hand-backs of one PR to the agents (across its commits): a fix that fails twice goes to the owner
GiveBack = Callable[[dict, str, datetime], bool]  # (pr, failed check names, now) -> handed back


def hand_back(pr: dict, failed: str, now: datetime) -> bool:
    """Give a red agent branch back to the agents: park it due now (scripts/nightly_agents.sh resumes a due parked branch
    in CONTINUE mode) with the failure in refusal.txt, which that run gets in its prompt. Without this a red PR held its
    card until a person fixed it: the coordinator skips cards an open branch changes (PR #1077 red on Python 3.11 only,
    13.11, idled the agents). False, to try again on a later watch, while a run or other work is under way or a note
    waits; a branch already parked is left to its own time."""
    ref = pr["head"]["ref"]
    if any((LOG_DIR / f).exists() for f in ("run.active", "work.state", "refusal.txt")):
        return False
    parked = LOG_DIR / "parked.state"
    lines = [x for x in (parked.read_text().splitlines() if parked.exists() else []) if x.strip()]
    if any(x.split()[0] == ref for x in lines):
        return False
    versions = sorted(set(re.findall(r"\b3\.\d+\b", failed)))
    how = (
        "Reproduce it on the failing Python version(s) first: `make test` runs only the server's Python, CI runs 3.11, 3.12 and "
        "3.13 — "
        + "; ".join(
            f"`uv run --isolated --python {v} --extra dev pytest -q -p no:cacheprovider <test files>`" for v in versions or ["3.11"]
        )
    )
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    (LOG_DIR / "refusal.txt").write_text(
        f"CI on GitHub failed for PR #{pr['number']} of this branch (`{ref}`): {failed}, again after a re-run, so it is not "
        f"a flaky set-up. {how}. Fix the cause on this branch (the code or the test, never by skipping it), run `make lint` "
        "and `make test`, and deliver it again with the same delivery as before.\n",
        encoding="utf-8",
    )
    parked.write_text("".join(x + "\n" for x in [*lines, f"{ref} {int(now.timestamp())} 1 {now.strftime('%Y-%m-%d_%H%M%S')}"]))
    return True


def why_stale(ready: bool, check_runs: list[dict], merge_note: str) -> str:
    """What keeps a PR from the automatic merge, as far as the watch can see: told with the stale message and kept in
    pr_watch.json, which the doctor can read (it has no GitHub access: PR #1735, 02–03.12, could not be explained)."""
    if not ready:
        return "немає позначки «ready»"
    if not check_runs:
        return "CI не запускався на останньому коміті"
    bad = failed_checks(check_runs)
    if bad:
        return f"CI червоний: {', '.join(bad)}"
    if not all_passed(check_runs):
        waiting = sorted({c.get("name", "?") for c in check_runs if c.get("status") != "completed"})
        return f"CI не завершився: {', '.join(waiting) or '?'}"
    return f"злиття не вдалося: {merge_note or '?'}"


CI_FAILURES = "pr_watch_ci_failures.jsonl"


def author_class(ref: str) -> str:
    """Who made the branch, by its prefix: agent (the agents' launcher), claude (Claude's sessions), chat (the Telegram
    chat) or other."""
    return next((p.rstrip("/") for p in BRANCH_PREFIXES if ref.startswith(p)), "other")


def record_ci_failures(path: Path, pr: dict, check_runs: list[dict], now: datetime) -> int:
    """Append one JSON line per failed check of this PR's head commit not written before (same PR, check and sha);
    returns how many were written. A cancelled check (a newer push or concurrency stopped it) is not a red CI and
    is left out of the journal, though the watcher still treats it as failed for its notices and re-runs."""
    sha, ref = pr["head"]["sha"], pr["head"]["ref"]
    bad = failed_checks([c for c in check_runs if c.get("conclusion") != "cancelled"])
    if not bad:
        return 0
    seen = {(r.get("pr"), r.get("check"), r.get("sha")) for r in read_ci_failures(path)}
    new = [c for c in bad if (pr["number"], c, sha) not in seen]
    if new:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            for c in new:
                row = {
                    "ts": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "pr": pr["number"],
                    "branch": ref,
                    "author": author_class(ref),
                    "sha": sha,
                    "check": c,
                }
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return len(new)


def read_ci_failures(path: Path) -> list[dict]:
    """The records of the failures file; a missing file or a broken line reads as nothing. Undecodable bytes are
    replaced (not raised as UnicodeDecodeError), so one damaged line cannot stop the watcher run."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def ci_failure_summary(rows: list[dict], now: datetime, since_days: float) -> list[str]:
    """Lines «<ISO week> <author class>: <failed checks> (<distinct PRs> PR)» for the records of the last ``since_days``."""
    start = now - timedelta(days=since_days)
    weeks: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        try:
            ts = parse_time(str(r["ts"]))
        except (KeyError, ValueError):
            continue
        if ts < start:
            continue
        year, week, _ = ts.isocalendar()
        weeks.setdefault((f"{year}-W{week:02d}", str(r.get("author", "other"))), []).append(r)
    return [f"{w} {a}: {len(rs)} ({len({r.get('pr') for r in rs})} PR)" for (w, a), rs in sorted(weeks.items())]


def message(pr: dict, kind: str, detail: str, held: bool = False, why: str = "") -> str:
    title = f"#{pr['number']} {pr.get('title', '')}".strip()
    if kind == "conflict":
        return f"⚔️ <b>Конфлікт з main у PR</b> {title}: {detail}. Сам не розвʼязав, потрібен Claude або агенти."
    if kind == "red":
        return f"🔴 <b>CI впав у PR</b> {title}: {detail} (і після перезапуску). Автозлиття не буде, доки не виправлять."
    if held:
        return f"⏳ <b>PR чекає рев'ю Claude</b> {detail} год (код демо-трейдера або правила злиття): {title}."
    reason = f" Причина: {why}." if why else ""
    return f"⏳ <b>PR застряг</b> {detail} год без руху, хоча мав злитись сам: {title}.{reason}"


class GitHubDown(RuntimeError):
    """GitHub did not answer or answered 5xx; ``main`` skips quietly until it lasts DOWN_MAX runs in a row."""


DOWN_MAX = 4  # consecutive runs (the timer fires every 15 min): a failed unit and the doctor only after ~1 h
DOWN_FILE = "pr_watch.down"


def watch(
    call: Call,
    repo: str,
    state: dict,
    now: datetime,
    fix: Fixer | None = merge_main,
    give_back: GiveBack | None = hand_back,
    ci_log: Path | None = None,
) -> tuple[list[tuple[str, str]], dict]:
    """Messages to send (text, PR url) and the new state; a finding is told once per head commit. Merges, re-runs,
    docs conflict fixes and hand-backs of red agent branches on the way (printed, not sent); a dry run passes
    ``fix=None`` and ``give_back=None`` and only tells. With ``ci_log`` every failed check is recorded there
    (record_ci_failures), before any re-run, so a flaky failure counts too."""
    status, prs = call("GET", f"/repos/{repo}/pulls?state=open&per_page=100", None)
    if status != 200 or not isinstance(prs, list):
        if status == 0 or status >= 500:  # no answer or GitHub's own failure: likely gone by the next run
            raise GitHubDown(f"GitHub pulls: HTTP {status}")
        raise RuntimeError(f"GitHub pulls: HTTP {status}")
    new_state: dict = {}
    out: list[tuple[str, str]] = []
    for pr in prs:
        ref, sha = pr["head"]["ref"], pr["head"]["sha"]
        if not ref.startswith(BRANCH_PREFIXES):
            continue
        status, runs = call("GET", f"/repos/{repo}/commits/{sha}/check-runs?per_page=100", None)
        check_runs = runs.get("check_runs", []) if status == 200 and isinstance(runs, dict) else []
        no_ci = status == 200 and not check_runs  # read now: ``status`` is reused below
        if ci_log is not None:
            try:
                record_ci_failures(ci_log, pr, check_runs, now)
            except OSError as e:  # a full disk must not stop the merges
                print(f"PR #{pr['number']}: CI failures not recorded: {e}", file=sys.stderr)
        told = state.get(str(pr["number"]), {})
        handbacks = int(told.get("handbacks", 0))  # counted across the PR's commits
        kicks = int(told.get("kicks", 0))
        counted = {k: v for k, v in (("handbacks", handbacks), ("kicks", kicks)) if v}
        told = told if told.get("sha") == sha else {"sha": sha, "kinds": [], **counted}
        ready = READY_MARK in (pr.get("body") or "")
        if ready:
            status, detail = call("GET", f"/repos/{repo}/pulls/{pr['number']}", None)
            if status == 200 and isinstance(detail, dict) and detail.get("mergeable_state") == "dirty":
                verdict, paths = ("blocked", ["dry run"]) if fix is None else ("", [])
                if fix is not None:
                    try:
                        verdict, paths = fix(ref)
                    except (subprocess.CalledProcessError, OSError) as e:
                        verdict, paths = "error", [str(e)[:200]]
                print(f"PR #{pr['number']}: conflict with main: {verdict} {', '.join(paths)}")
                if verdict == "fixed":
                    new_state[str(pr["number"])] = told
                    continue
                if verdict == "blocked" and "conflict" not in told["kinds"]:
                    out.append((message(pr, "conflict", "; ".join(paths)), pr["html_url"]))
                    told["kinds"].append("conflict")
        if (
            ready
            and fix is not None
            and failed_checks(check_runs)
            and "renumber" not in told["kinds"]
            and card_has_repeats(call, repo, sha)
        ):
            told["kinds"].append("renumber")  # once per head commit: a fix that did not help is not retried
            try:
                verdict, paths = fix(ref)
            except (subprocess.CalledProcessError, OSError) as e:
                verdict, paths = "error", [str(e)[:200]]
            print(f"PR #{pr['number']}: repeated item number in the standing card: {verdict} {', '.join(paths)}")
            if verdict == "busy":
                told["kinds"].remove("renumber")  # not tried yet: the next watch tries again
            if verdict == "fixed":
                new_state[str(pr["number"])] = told
                continue
        merge_note = ""
        if ready and all_passed(check_runs):
            try:
                result = merge(call, repo, pr["number"], sha)  # a 'claude:' hold waits for scripts/trader_review.py
                merge_note = result
                print(result)
                if result.startswith(f"PR #{pr['number']} merged"):
                    continue
            except RuntimeError as e:  # e.g. merged meanwhile by the workflow, or a conflict: the stale check tells
                merge_note = str(e)[:200]
                print(e, file=sys.stderr)
        rerun = failed_run_ids(check_runs) if ready and not told.get("rerun") else []
        if ready and told.get("rerun") and rerun_due(told, now):
            # A second failure of the CI set-up is GitHub's, not the code's: two such PRs stopped the agents for 33 hours.
            rerun = [i for i in failed_run_ids(check_runs) if infra_failure(call, repo, i)]
        for run_id in rerun:
            status, _ = call("POST", f"/repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs", {})
            print(f"PR #{pr['number']}: re-run of the failed jobs of run {run_id}: HTTP {status}")
        if rerun:
            told["rerun"] = True
            told["reruns"] = int(told.get("reruns", 0)) + 1
            told["rerun_at"] = now.isoformat()
            new_state[str(pr["number"])] = told
            continue
        idle = (now - parse_time(pr["updated_at"])).total_seconds() / 3600
        if ready and fix is not None and no_ci and idle >= STALE_HOURS and kicks < KICK_MAX:
            # CI never ran on this head: a fresh main gives the branch a new commit, which starts it (no-op when up to date).
            try:
                verdict, paths = fix(ref)
            except (subprocess.CalledProcessError, OSError) as e:
                verdict, paths = "error", [str(e)[:200]]
            if verdict != "busy":
                told["kicks"] = kicks + 1
            print(f"PR #{pr['number']}: no CI run, main merged in: {verdict} {', '.join(paths)}")
        for kind, detail in findings(pr, check_runs, now):
            why = why_stale(ready, check_runs, merge_note) if kind == "stale" else ""
            if why:
                told["why"] = why  # refreshed on every pass, also after the message went out
                print(f"PR #{pr['number']} ({ref}) stale: {why}")
            if kind in told["kinds"]:
                continue
            hold = kind == "stale" and classify(pr_files(call, repo, pr["number"])).startswith("claude:")
            out.append((message(pr, kind, detail, hold, why), pr["html_url"]))
            told["kinds"].append(kind)
        failed = failed_checks(check_runs)
        if (
            ready
            and give_back is not None
            and failed
            and "red" in told["kinds"]
            and "handback" not in told["kinds"]
            and handbacks < HANDBACK_MAX
            and ref.startswith("agent/")
            and "-fix-" not in ref  # the doctor's own fixes are not the agents' work
            and give_back(pr, ", ".join(failed), now)
        ):
            told["kinds"].append("handback")
            told["handbacks"] = handbacks + 1
            print(f"PR #{pr['number']}: red CI handed back to the agents ({ref})")
            note = "↩️ Повернув агентам: наступний прогін виправить."
            if out and out[-1][1] == pr["html_url"] and "CI впав" in out[-1][0]:  # told just now: one message
                out[-1] = (out[-1][0].replace(" Автозлиття не буде, доки не виправлять.", "") + " " + note, pr["html_url"])
            else:
                out.append((f"PR #{pr['number']}: CI червоний ({', '.join(failed)}). {note}", pr["html_url"]))
        new_state[str(pr["number"])] = told
    return out, new_state


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", default="nick198922/MCP")
    ap.add_argument("--dry-run", action="store_true", help="print instead of sending; keep the state unchanged")
    ap.add_argument("--ci-failures", action="store_true", help="print the recorded failed CI checks by week and author; no network")
    ap.add_argument("--since", type=float, default=28.0, help="with --ci-failures: the last DAYS days (default 28)")
    args = ap.parse_args(argv)
    if args.ci_failures:
        lines = ci_failure_summary(read_ci_failures(LOG_DIR / CI_FAILURES), datetime.now(UTC), args.since)
        print("\n".join(lines) if lines else f"no failed CI checks recorded in the last {args.since:g} days")
        return 0
    token = load_env(TOKEN_FILE).get("GITHUB_TOKEN")
    if not token:
        print(f"no GITHUB_TOKEN in {TOKEN_FILE}", file=sys.stderr)
        return 1
    state_file = LOG_DIR / "pr_watch.json"
    try:
        state = json.loads(state_file.read_text())
    except (OSError, ValueError):
        state = {}
    down_file = LOG_DIR / DOWN_FILE
    try:
        msgs, new_state = watch(
            caller(token),
            args.repo,
            state,
            datetime.now(UTC),
            fix=None if args.dry_run else merge_main,
            give_back=None if args.dry_run else hand_back,
            ci_log=None if args.dry_run else LOG_DIR / CI_FAILURES,
        )
    except GitHubDown as e:  # a GitHub blip (20.12: one 503) must not fail the unit and wake the doctor
        try:
            runs = int(down_file.read_text()) + 1
        except (OSError, ValueError):
            runs = 1
        if not args.dry_run:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            down_file.write_text(str(runs))
        print(f"{e} ({runs} run(s) in a row)", file=sys.stderr)
        return 1 if runs >= DOWN_MAX else 0
    if not args.dry_run:
        down_file.unlink(missing_ok=True)
    for text, url in msgs:
        if args.dry_run:
            print(text, url)
        else:
            send(text, buttons=[("🔀 Відкрити PR", url)], topic="agents")
    if not args.dry_run:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(new_state))
    print(f"{len(msgs)} message(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
