"""The stuck pull request watch in scripts/pr_watch.py (a fake GitHub, no network)."""

import base64
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import pr_watch as pw  # noqa: E402

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def log_dir(tmp_path, monkeypatch):
    """hand_back writes the launcher's state: never the real one from a test."""
    d = tmp_path / "state"
    monkeypatch.setattr(pw, "LOG_DIR", d)
    return d


@pytest.fixture(autouse=True)
def no_real_clone(tmp_path, monkeypatch):
    """``watch`` defaults to the real merge_main, which would fetch from GitHub in (or clone to) ~/tradedesk-prfix.
    Neither directory here exists, so git fails before any network; the merge_main tests set their own local ones."""
    monkeypatch.setattr(pw, "FIX_DIR", tmp_path / "no-fix-clone")
    monkeypatch.setattr(pw, "REPO_DIR", tmp_path / "no-repo")


def test_merge_main_cannot_reach_the_real_clone_from_a_test(monkeypatch):
    real_run, ran = subprocess.run, []
    monkeypatch.setattr(pw.subprocess, "run", lambda args, **kw: ran.append(args) or real_run(args, **kw))
    with pytest.raises(FileNotFoundError):
        pw.merge_main("agent/2026-10-20-x")
    assert ran == [["git", "remote", "get-url", "origin"]]  # no clone, fetch or push


def test_merge_main_leaves_a_branch_alone_while_a_run_works_on_it(log_dir, monkeypatch):
    """The watch once pushed a merge of main mid-run, and the run's own push was rejected (fetch first)."""
    ran = []
    monkeypatch.setattr(pw.subprocess, "run", lambda args, **kw: ran.append(args))
    log_dir.mkdir()
    (log_dir / "run.active").write_text("2026-10-20_172102\n")
    (log_dir / "work.state").write_text("agent/2026-10-20-x 2 2026-10-20_120000 0\n")
    assert pw.merge_main("agent/2026-10-20-x")[0] == "busy"
    assert ran == []
    # another branch, or no run under way: merged as before (here it reaches git)
    for other, active in (("agent/2026-10-20-y", True), ("agent/2026-10-20-x", False)):
        if not active:
            (log_dir / "run.active").unlink()
        assert pw.in_use(other) is False


def test_busy_branch_is_tried_again_and_not_counted(monkeypatch):
    seen = []
    busy = lambda ref: seen.append(ref) or ("busy", ["прогін агентів працює на гілці"])  # noqa: E731
    msgs, state = pw.watch(fake([pr(ready=True, updated="2026-10-20T08:00:00Z")], {"abc": []}), "o/r", {}, NOW, fix=busy)
    assert seen and state["1"].get("kicks", 0) == 0
    assert not any("Конфлікт" in m for m, _ in msgs)


def pr(number=1, ref="agent/2026-10-20-x", sha="abc", updated="2026-10-20T11:30:00Z", ready=False):
    return {
        "number": number,
        "body": "s\n\n" + pw.READY_MARK if ready else "s",
        "title": "t",
        "draft": False,
        "updated_at": updated,
        "html_url": f"https://github.com/o/r/pull/{number}",
        "head": {"ref": ref, "sha": sha},
    }


def fake(prs, runs=None, files=("docs/x.md",), calls=None, merge_status=200):
    def call(method, path, body):
        if calls is not None:
            calls.append((method, path))
        if method == "PUT" and path.endswith("/merge"):
            return merge_status, {"merged": merge_status == 200}
        if method in ("POST", "DELETE"):
            return 201, {}
        if "/pulls/" in path and "/files" not in path:
            n = int(path.rsplit("/", 1)[1])
            p = next(x for x in prs if x["number"] == n)
            return 200, {
                **p,
                "state": "open",
                "merged": False,
                "base": {"ref": "main", "repo": {"full_name": "o/r"}},
                "head": {**p["head"], "repo": {"full_name": "o/r"}},
            }
        if "/pulls?" in path:
            return 200, prs
        if "/check-runs" in path:
            return 200, {"check_runs": (runs or {}).get(path.split("/commits/")[1].split("/")[0], [])}
        if "/files" in path:
            return 200, [{"filename": f} for f in files]
        return 404, {}

    return call


def test_red_ci_is_told_once_per_commit():
    runs = {"abc": [{"name": "test (3.12)", "status": "completed", "conclusion": "failure"}]}
    msgs, state = pw.watch(fake([pr()], runs), "o/r", {}, NOW)
    assert len(msgs) == 1 and "CI впав" in msgs[0][0] and "test (3.12)" in msgs[0][0]
    again, state = pw.watch(fake([pr()], runs), "o/r", state, NOW)
    assert again == []
    runs["new"] = runs["abc"]
    later, _ = pw.watch(fake([pr(sha="new")], runs), "o/r", state, NOW)
    assert len(later) == 1


def test_stale_pr_is_told():
    old = pr(updated="2026-10-20T08:00:00Z")
    ((msg, url),) = pw.watch(fake([old]), "o/r", {}, NOW)[0]
    assert "мав злитись сам" in msg and url.endswith("/pull/1")


GREEN = [{"name": "test", "status": "completed", "conclusion": "success"}]
RED = [
    {"name": "test (3.12)", "status": "completed", "conclusion": "failure", "details_url": "https://github.com/o/r/actions/runs/555/job/9"}
]


def test_a_ready_green_pr_is_merged_even_without_the_workflow():
    calls = []
    old = pr(updated="2026-10-20T08:00:00Z", ready=True)
    msgs, state = pw.watch(fake([old], {"abc": GREEN}, files=("scripts/agents_loop.sh",), calls=calls), "o/r", {}, NOW)
    assert msgs == [] and "1" not in state
    assert ("PUT", "/repos/o/r/pulls/1/merge") in calls


def test_a_held_pr_is_not_merged_and_its_stale_note_names_claude():
    calls = []
    old = pr(updated="2026-10-20T08:00:00Z", ready=True)
    msgs, _ = pw.watch(fake([old], {"abc": GREEN}, files=("src/tradedesk/execution/guard.py",), calls=calls), "o/r", {}, NOW)
    assert not any(m == "PUT" for m, _ in calls)
    assert len(msgs) == 1 and "рев'ю Claude" in msgs[0][0]


def test_a_failed_merge_falls_back_to_the_stale_message():
    old = pr(updated="2026-10-20T08:00:00Z", ready=True)
    ((msg, _),) = pw.watch(fake([old], {"abc": GREEN}, merge_status=405), "o/r", {}, NOW)[0]
    assert "мав злитись сам" in msg


@pytest.mark.parametrize(
    ("ready", "runs", "why"),
    [
        (False, GREEN, "немає позначки «ready»"),
        (True, [], "CI не запускався"),
        (True, [{"name": "test", "status": "in_progress"}], "CI не завершився: test"),
        (True, GREEN, "злиття не вдалося: GitHub did not merge PR #1: HTTP 405"),
    ],
)
def test_a_stale_pr_names_what_holds_it_and_keeps_it_in_the_state(ready, runs, why):
    call = fake([pr(updated="2026-10-20T08:00:00Z", ready=ready)], {"abc": runs}, merge_status=405)
    ((msg, _),), state = pw.watch(call, "o/r", {}, NOW, fix=None)
    assert why in msg and why in state["1"]["why"]
    again, state = pw.watch(call, "o/r", state, NOW, fix=None)
    assert again == [] and why in state["1"]["why"]


def test_a_ready_pr_without_any_ci_run_gets_main_merged_in_at_most_twice():
    seen, state = [], {}

    def fix(ref):
        seen.append(ref)
        return "fixed", []

    old = "2026-10-20T08:00:00Z"
    for sha in ("a", "b", "c"):
        _, state = pw.watch(fake([pr(sha=sha, updated=old, ready=True)]), "o/r", state, NOW, fix=fix)
    assert len(seen) == pw.KICK_MAX == state["1"]["kicks"]


def test_a_failed_ci_kick_is_counted_and_the_pr_is_still_told():
    def fix(ref):
        raise subprocess.CalledProcessError(128, ["git", "fetch"])

    ((msg, _),), state = pw.watch(fake([pr(updated="2026-10-20T08:00:00Z", ready=True)]), "o/r", {}, NOW, fix=fix)
    assert "CI не запускався" in msg and state["1"]["kicks"] == 1


@pytest.mark.parametrize(("ready", "updated"), [(False, "2026-10-20T08:00:00Z"), (True, "2026-10-20T11:30:00Z")])
def test_no_ci_kick_for_an_unready_or_fresh_pr(ready, updated):
    fix = lambda ref: pytest.fail("no kick expected")  # noqa: E731
    pw.watch(fake([pr(updated=updated, ready=ready)]), "o/r", {}, NOW, fix=fix)


def test_a_green_pr_not_marked_ready_is_not_merged():
    calls = []
    pw.watch(fake([pr()], {"abc": GREEN}, calls=calls), "o/r", {}, NOW)
    assert not any(m == "PUT" for m, _ in calls)


def test_red_ci_of_a_ready_pr_is_rerun_once_then_told():
    calls = []
    msgs, state = pw.watch(fake([pr(ready=True)], {"abc": RED}, calls=calls), "o/r", {}, NOW)
    assert msgs == [] and ("POST", "/repos/o/r/actions/runs/555/rerun-failed-jobs") in calls
    calls.clear()
    msgs, _ = pw.watch(fake([pr(ready=True)], {"abc": RED}, calls=calls), "o/r", state, NOW, give_back=None)
    assert len(msgs) == 1 and "після перезапуску" in msgs[0][0] and not any(m == "POST" for m, _ in calls)


def _with_jobs(call, failed_step):
    def wrapped(method, path, body):
        if path.endswith("/jobs"):
            return 200, {"jobs": [{"steps": [{"name": failed_step, "conclusion": "failure"}]}]}
        return call(method, path, body)

    return wrapped


def _posts(calls):
    return [p for m, p in calls if m == "POST"]


def test_a_failed_ci_setup_is_rerun_again_later_but_a_failed_test_is_not():
    later = NOW + timedelta(hours=3)
    for step, expected in (("Run astral-sh/setup-uv@v5", 1), ("Run uv run pytest -q -n auto", 0)):
        calls = []
        _, state = pw.watch(fake([pr(ready=True)], {"abc": RED}), "o/r", {}, NOW)
        state["1"]["rerun_at"] = NOW.isoformat()
        call = _with_jobs(fake([pr(ready=True)], {"abc": RED}, calls=calls), step)
        pw.watch(call, "o/r", state, NOW + timedelta(minutes=15))  # too soon
        assert _posts(calls) == []
        calls.clear()
        state["1"]["rerun"] = True
        pw.watch(call, "o/r", state, later)
        assert len(_posts(calls)) == expected


def test_reruns_of_a_failed_setup_stop_at_the_limit():
    told = {"rerun": True, "reruns": pw.RERUN_MAX, "rerun_at": NOW.isoformat()}
    assert not pw.rerun_due(told, NOW + timedelta(days=2))
    assert pw.rerun_due({"rerun": True}, NOW)


def test_fresh_green_and_foreign_prs_are_quiet():
    runs = {"abc": [{"name": "test", "status": "completed", "conclusion": "success"}, {"name": "lint", "status": "in_progress"}]}
    prs = [pr(), pr(number=2, ref="dependabot/x", updated="2026-10-01T00:00:00Z")]
    msgs, state = pw.watch(fake(prs, runs), "o/r", {}, NOW)
    assert msgs == [] and list(state) == ["1"]


def hunk(ours, base, theirs):
    return f"<<<<<<< HEAD\n{ours}||||||| base\n{base}=======\n{theirs}>>>>>>> origin/main\n"


def test_union_resolve_keeps_mains_rows_then_the_branchs():
    text = "| a |\n" + hunk("| branch |\n", "", "| main |\n") + "end\n"
    assert pw.union_resolve(text) == "| a |\n| main |\n| branch |\nend\n"


def test_union_resolve_refuses_edits_of_the_same_lines_and_files_without_hunks():
    assert pw.union_resolve("x\n" + hunk("new A\n", "old\n", "new B\n")) is None
    assert pw.union_resolve("no conflict\n") is None
    assert pw.union_resolve("<<<<<<< HEAD\nhalf\n") is None


def test_union_resolve_keep_both_takes_mains_edit_then_the_branchs_new_lines():
    """Owner 30.10 (no idle): an edit conflict in docs keeps main's lines, then the branch's lines main lacks."""
    text = "x\n" + hunk("old note\nbranch line\n", "old note\n", "main edit\n") + "y\n"
    assert pw.union_resolve(text, keep_both=True) == "x\nmain edit\nold note\nbranch line\ny\n"
    same = "x\n" + hunk("same\n", "old\n", "same\n")
    assert pw.union_resolve(same, keep_both=True) == "x\nsame\n"


def test_union_resolve_keep_both_lets_the_branchs_edit_replace_a_line_main_left_alone():
    """PR #1077 (13.11): the branch ticked item 358, main added 359 under it; keeping main's unticked 358 beside the
    branch's ticked one reopened the done item (and the renumbering made the ticked one a duplicate 360)."""
    text = "a\n" + hunk("- [x] 358. done\n", "- [ ] 358. todo\n", "- [ ] 358. todo\n- [x] 359. other\n") + "b\n"
    resolved = pw.union_resolve(text, keep_both=True)
    assert resolved == "a\n- [x] 358. done\n- [x] 359. other\nb\n"
    assert pw.renumber_duplicates(resolved, "") is None


def red_on(version):
    return [
        {
            "name": f"test ({version})",
            "status": "completed",
            "conclusion": "failure",
            "details_url": "https://github.com/o/r/actions/runs/555/job/9",
        }
    ]


def test_a_red_agent_pr_is_handed_back_to_the_agents_once_per_commit(log_dir):
    told = {"1": {"sha": "abc", "kinds": [], "rerun": True}}  # re-run once already: this failure is told
    msgs, state = pw.watch(fake([pr(ready=True)], {"abc": red_on("3.11")}), "o/r", told, NOW)
    ((msg, _),) = msgs
    assert "після перезапуску" in msg and "Повернув агентам" in msg and "Автозлиття не буде" not in msg
    assert (log_dir / "parked.state").read_text() == f"agent/2026-10-20-x {int(NOW.timestamp())} 1 2026-10-20_120000\n"
    note = (log_dir / "refusal.txt").read_text()
    assert "PR #1" in note and "test (3.11)" in note and "--python 3.11" in note
    assert state["1"]["handbacks"] == 1 and "handback" in state["1"]["kinds"]
    again, _ = pw.watch(fake([pr(ready=True)], {"abc": red_on("3.11")}), "o/r", state, NOW, give_back=lambda *a: pytest.fail("once"))
    assert again == []


def test_hand_backs_stop_at_the_limit_across_commits():
    state = {"1": {"sha": "old", "kinds": ["red", "handback"], "handbacks": pw.HANDBACK_MAX}}
    _, state = pw.watch(fake([pr(ready=True, sha="new")], {"new": RED}), "o/r", state, NOW)  # re-run of the new commit
    assert state["1"]["handbacks"] == pw.HANDBACK_MAX
    msgs, _ = pw.watch(fake([pr(ready=True, sha="new")], {"new": RED}), "o/r", state, NOW, give_back=lambda *a: pytest.fail("limit"))
    assert len(msgs) == 1 and "CI впав" in msgs[0][0]


def test_no_hand_back_for_doctor_fixes_unready_prs_or_while_work_is_under_way(log_dir):
    for p in (pr(ready=True, ref="agent/2026-10-20-fix-x"), pr(ready=True, ref="claude/x"), pr()):
        told = {"1": {"sha": "abc", "kinds": [], "rerun": True}}
        msgs, _ = pw.watch(fake([p], {"abc": RED}), "o/r", told, NOW, give_back=lambda *a: pytest.fail("no hand-back"))
        assert len(msgs) == 1 and "CI впав" in msgs[0][0]
    log_dir.mkdir()
    for f in ("run.active", "work.state", "refusal.txt"):
        (log_dir / f).write_text("x")
        assert not pw.hand_back(pr(ready=True), "test (3.11)", NOW)
        (log_dir / f).unlink()
    (log_dir / "parked.state").write_text("agent/2026-10-20-x 1 1 s\n")
    assert not pw.hand_back(pr(ready=True), "test (3.11)", NOW) and not (log_dir / "refusal.txt").exists()
    assert pw.hand_back(pr(ready=True, ref="agent/2026-10-20-y"), "test (3.13)", NOW)
    assert (log_dir / "parked.state").read_text().splitlines()[0] == "agent/2026-10-20-x 1 1 s"
    assert "--python 3.13" in (log_dir / "refusal.txt").read_text()


def test_is_docs():
    assert pw.is_docs("docs/library/README.md") and pw.is_docs("CHANGELOG.md")
    assert not pw.is_docs("scripts/x.py") and not pw.is_docs("src/tradedesk/README.md")


def dirty(prs):
    base = fake(prs)

    def call(method, path, body):
        status, data = base(method, path, body)
        if method == "GET" and "/pulls/" in path and "/files" not in path:
            data = {**data, "mergeable_state": "dirty"}
        return status, data

    return call


def test_a_ready_dirty_pr_gets_main_merged_in_and_waits_for_ci():
    seen = []
    msgs, state = pw.watch(dirty([pr(ready=True)]), "o/r", {}, NOW, fix=lambda ref: seen.append(ref) or ("fixed", ["docs/a.md"]))
    assert seen == ["agent/2026-10-20-x"] and msgs == []


def test_a_conflict_outside_docs_is_told_once():
    def fix(ref):
        return "blocked", ["не документація: scripts/x.py"]

    msgs, state = pw.watch(dirty([pr(ready=True)]), "o/r", {}, NOW, fix=fix)
    assert len(msgs) == 1 and "Конфлікт з main" in msgs[0][0] and "scripts/x.py" in msgs[0][0]
    again, _ = pw.watch(dirty([pr(ready=True)]), "o/r", state, NOW, fix=fix)
    assert again == []


def test_a_dirty_pr_not_marked_ready_is_left_to_its_author():
    msgs, _ = pw.watch(dirty([pr()]), "o/r", {}, NOW, fix=lambda ref: pytest.fail("not ready: no fix"))
    assert msgs == []


CARD_MAIN = "# C\n\n## Прогрес\n- [x] 326. main item\n- [x] 325. old\n- [ ] 8a. open\n\n## Як поповнювати\n- [x] 326. not an item\n"
CARD_BRANCH = CARD_MAIN.replace("- [x] 325.", "- [x] 326. branch item\n- [x] 325.")


def test_renumber_gives_the_branchs_item_the_next_free_number_and_keeps_mains():
    out = pw.renumber_duplicates(CARD_BRANCH, CARD_MAIN)
    assert "- [x] 326. main item\n- [x] 327. branch item\n" in out
    assert out.endswith("- [x] 326. not an item\n")  # outside «## Прогрес»: left alone
    assert pw.renumber_duplicates(CARD_MAIN, CARD_MAIN) is None
    # main's item comes second in the file: it still keeps the number
    flipped = CARD_MAIN.replace("- [x] 326. main item\n", "- [x] 326. branch item\n- [x] 326. main item\n")
    assert "- [x] 327. branch item\n- [x] 326. main item\n" in pw.renumber_duplicates(flipped, CARD_MAIN)
    # unknown to main (a check on the PR alone): the later one moves
    assert "- [x] 327. branch item" in pw.renumber_duplicates(CARD_BRANCH, "")


def with_card(call, text):
    def wrapped(method, path, body):
        if "/contents/" in path:
            return 200, {"encoding": "base64", "content": base64.b64encode(text.encode()).decode()}
        return call(method, path, body)

    return wrapped


def test_a_ready_red_pr_with_a_repeated_item_number_gets_fixed_once_per_commit():
    seen = []

    def fix(ref):
        seen.append(ref)
        return "blocked", ["x"]

    call = with_card(fake([pr(ready=True)], {"abc": RED}), CARD_BRANCH)
    _, state = pw.watch(call, "o/r", {}, NOW, fix=fix)
    pw.watch(call, "o/r", state, NOW, fix=fix)
    assert seen == ["agent/2026-10-20-x"] and "renumber" in state["1"]["kinds"]
    fixed, _ = pw.watch(call, "o/r", {}, NOW, fix=lambda ref: ("fixed", []))
    assert fixed == []
    # a clean card, a green PR or a dry run: no fix
    seen.clear()
    pw.watch(with_card(fake([pr(ready=True)], {"abc": RED}), CARD_MAIN), "o/r", {}, NOW, fix=fix)
    pw.watch(with_card(fake([pr(ready=True)], {"abc": GREEN}), CARD_BRANCH), "o/r", {}, NOW, fix=fix)
    pw.watch(call, "o/r", {}, NOW, fix=None)
    assert seen == []


def sh(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_merge_main_renumbers_a_repeated_item_of_the_standing_card(tmp_path, monkeypatch):
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    card = work / pw.STANDING_CARD
    sh("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    sh("clone", "-q", str(origin), str(work), cwd=tmp_path)
    for k, v in (("user.name", "t"), ("user.email", "t@x")):
        sh("config", k, v, cwd=work)
    card.parent.mkdir(parents=True)
    base = CARD_MAIN.replace("- [x] 326. main item\n", "")
    card.write_text(base)
    sh("add", ".", cwd=work)
    sh("commit", "-qm", "base", cwd=work)
    sh("push", "-q", "origin", "main", cwd=work)
    sh("checkout", "-qb", "agent/x", cwd=work)
    card.write_text(base.replace("- [ ] 8a.", "- [x] 326. branch item\n- [ ] 8a."))
    sh("commit", "-qam", "branch item", cwd=work)
    sh("push", "-q", "origin", "agent/x", cwd=work)
    sh("checkout", "-q", "main", cwd=work)
    card.write_text(CARD_MAIN)
    sh("commit", "-qam", "main item", cwd=work)
    sh("push", "-q", "origin", "main", cwd=work)
    monkeypatch.setattr(pw, "REPO_DIR", work)
    monkeypatch.setattr(pw, "FIX_DIR", tmp_path / "fix")
    assert pw.merge_main("agent/x") == ("fixed", [f"{pw.STANDING_CARD} (номер пункту)"])
    shown = subprocess.run(["git", "show", f"agent/x:{pw.STANDING_CARD}"], cwd=origin, capture_output=True, text=True, check=True)
    assert "- [x] 326. main item\n" in shown.stdout and "- [x] 327. branch item\n" in shown.stdout


def test_merge_main_resolves_additive_docs_conflicts_and_pushes(tmp_path, monkeypatch):
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    sh("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    sh("clone", "-q", str(origin), str(work), cwd=tmp_path)
    for k, v in (("user.name", "t"), ("user.email", "t@x")):
        sh("config", k, v, cwd=work)
    (work / "docs").mkdir()
    (work / "docs" / "t.md").write_text("| h |\n")
    (work / "x.py").write_text("a = 1\n")
    sh("add", ".", cwd=work)
    sh("commit", "-qm", "base", cwd=work)
    sh("push", "-q", "origin", "main", cwd=work)
    sh("checkout", "-qb", "agent/x", cwd=work)
    (work / "docs" / "t.md").write_text("| h |\n| branch |\n")
    sh("commit", "-qam", "branch row", cwd=work)
    sh("push", "-q", "origin", "agent/x", cwd=work)
    sh("checkout", "-q", "main", cwd=work)
    (work / "docs" / "t.md").write_text("| h |\n| main |\n")
    sh("commit", "-qam", "main row", cwd=work)
    sh("push", "-q", "origin", "main", cwd=work)
    monkeypatch.setattr(pw, "REPO_DIR", work)
    monkeypatch.setattr(pw, "FIX_DIR", tmp_path / "fix")
    assert pw.merge_main("agent/x") == ("fixed", ["docs/t.md"])
    shown = subprocess.run(["git", "show", "agent/x:docs/t.md"], cwd=origin, capture_output=True, text=True, check=True)
    assert shown.stdout == "| h |\n| main |\n| branch |\n"
    # a code conflict is not touched: the branch on origin stays where it was
    sh("checkout", "-q", "agent/x", cwd=work)
    sh("pull", "-q", "--no-rebase", "origin", "agent/x", cwd=work)
    (work / "x.py").write_text("a = 2\n")
    sh("commit", "-qam", "branch code", cwd=work)
    sh("push", "-q", "origin", "agent/x", cwd=work)
    sh("checkout", "-q", "main", cwd=work)
    (work / "x.py").write_text("a = 3\n")
    sh("commit", "-qam", "main code", cwd=work)
    sh("push", "-q", "origin", "main", cwd=work)
    before = subprocess.run(["git", "rev-parse", "agent/x"], cwd=origin, capture_output=True, text=True).stdout
    assert pw.merge_main("agent/x") == ("blocked", ["не документація: x.py"])
    assert subprocess.run(["git", "rev-parse", "agent/x"], cwd=origin, capture_output=True, text=True).stdout == before


RED2 = [*RED, {"name": "lint", "status": "completed", "conclusion": "failure"}, *GREEN]


def test_failed_checks_are_recorded_once_per_pr_check_and_commit(log_dir):
    log = log_dir / pw.CI_FAILURES
    prs = [pr(ready=True), pr(number=2, ref="claude/y", sha="def")]
    runs = {"abc": RED2, "def": RED}
    _, state = pw.watch(fake(prs, runs), "o/r", {}, NOW, fix=None, give_back=None, ci_log=log)
    rows = pw.read_ci_failures(log)
    assert [(r["pr"], r["author"], r["check"], r["sha"]) for r in rows] == [
        (1, "agent", "lint", "abc"),
        (1, "agent", "test (3.12)", "abc"),
        (2, "claude", "test (3.12)", "def"),
    ]
    assert rows[0] == {**rows[0], "ts": "2026-10-20T12:00:00Z", "branch": "agent/2026-10-20-x"}
    pw.watch(fake(prs, runs), "o/r", state, NOW, fix=None, give_back=None, ci_log=log)  # the re-run failed again
    assert len(pw.read_ci_failures(log)) == 3
    runs["new"] = RED
    pw.watch(fake([pr(sha="new")], runs), "o/r", state, NOW, fix=None, give_back=None, ci_log=log)
    assert [(r["pr"], r["sha"]) for r in pw.read_ci_failures(log)][3:] == [(1, "new")]


def test_green_runs_and_dry_runs_record_nothing(log_dir):
    log = log_dir / pw.CI_FAILURES
    pw.watch(fake([pr()], {"abc": GREEN}), "o/r", {}, NOW, fix=None, give_back=None, ci_log=log)
    pw.watch(fake([pr()], {"abc": RED}), "o/r", {}, NOW, fix=None, give_back=None)
    assert not log.exists()


def test_a_failure_file_that_cannot_be_written_does_not_stop_the_watch(tmp_path):
    (tmp_path / "file").write_text("")
    msgs, _ = pw.watch(fake([pr()], {"abc": RED}), "o/r", {}, NOW, fix=None, give_back=None, ci_log=tmp_path / "file" / "x.jsonl")
    assert len(msgs) == 1 and "CI впав" in msgs[0][0]


@pytest.mark.parametrize(
    ("ref", "who"), [("agent/x", "agent"), ("claude/x", "claude"), ("chat/x", "chat"), ("dependabot/x", "other"), ("agentx", "other")]
)
def test_author_class_by_branch_prefix(ref, who):
    assert pw.author_class(ref) == who


def test_ci_failure_summary_counts_by_week_and_author(log_dir):
    rows = [
        {"ts": "2026-10-01T10:00:00Z", "pr": 9, "author": "agent"},  # older than the window
        {"ts": "2026-10-12T10:00:00Z", "pr": 1, "author": "agent"},
        {"ts": "2026-10-13T10:00:00Z", "pr": 1, "author": "agent"},
        {"ts": "2026-10-14T10:00:00Z", "pr": 2, "author": "agent"},
        {"ts": "2026-10-19T10:00:00Z", "pr": 3, "author": "chat"},
        {"pr": 4, "author": "agent"},  # no time: skipped
    ]
    assert pw.ci_failure_summary(rows, NOW, 14) == ["2026-W42 agent: 3 (2 PR)", "2026-W43 chat: 1 (1 PR)"]
    log = log_dir / pw.CI_FAILURES
    log_dir.mkdir()
    log.write_text("not json\n[1]\n" + "\n".join(json.dumps(r) for r in rows[1:3]) + "\n")
    assert len(pw.read_ci_failures(log)) == 2


def test_a_failures_file_with_bad_utf8_reads_its_good_lines_and_does_not_stop_the_watch(log_dir):
    log = log_dir / pw.CI_FAILURES
    log_dir.mkdir()
    good = json.dumps({"ts": "2026-10-19T10:00:00Z", "pr": 1, "check": "lint", "sha": "abc"})
    log.write_bytes(b'{"ts": "\xff\xfe broken\n' + good.encode() + b"\n")
    assert [r["check"] for r in pw.read_ci_failures(log)] == ["lint"]
    msgs, _ = pw.watch(fake([pr()], {"abc": RED}), "o/r", {}, NOW, fix=None, give_back=None, ci_log=log)
    assert len(msgs) == 1 and "CI впав" in msgs[0][0]
    assert [r["check"] for r in pw.read_ci_failures(log)] == ["lint", "test (3.12)"]


def test_cancelled_checks_are_not_journalled_as_red_ci(log_dir):
    log = log_dir / pw.CI_FAILURES
    cancelled = {"name": "test (3.11)", "status": "completed", "conclusion": "cancelled"}
    timed_out = {"name": "test (3.13)", "status": "completed", "conclusion": "timed_out"}
    pw.watch(fake([pr()], {"abc": [cancelled]}), "o/r", {}, NOW, fix=None, give_back=None, ci_log=log)
    assert not log.exists()
    pw.watch(fake([pr()], {"abc": [*RED, cancelled, timed_out]}), "o/r", {}, NOW, fix=None, give_back=None, ci_log=log)
    assert [r["check"] for r in pw.read_ci_failures(log)] == ["test (3.12)", "test (3.13)"]


def test_ci_failures_mode_reads_the_file_without_a_token(log_dir, monkeypatch, capsys):
    monkeypatch.setattr(pw, "load_env", lambda path: pytest.fail("no token needed"))
    assert pw.main(["--ci-failures", "--since", "7"]) == 0
    assert "no failed CI checks" in capsys.readouterr().out
    log_dir.mkdir()
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    (log_dir / pw.CI_FAILURES).write_text(f'{{"ts": "{ts}", "pr": 5, "author": "chat"}}\n')
    assert pw.main(["--ci-failures"]) == 0
    assert " chat: 1 (1 PR)" in capsys.readouterr().out


@pytest.mark.parametrize("status", [0, 502, 503])
def test_github_down_raises_its_own_error(status):
    with pytest.raises(pw.GitHubDown):
        pw.watch(lambda m, p, b: (status, {}), "o/r", {}, NOW)


def test_other_pulls_failure_stays_a_plain_error():
    with pytest.raises(RuntimeError) as e:
        pw.watch(lambda m, p, b: (401, {}), "o/r", {}, NOW)
    assert not isinstance(e.value, pw.GitHubDown)


def test_main_skips_a_github_blip_and_fails_only_when_it_lasts(log_dir, monkeypatch, capsys):
    """20.12 one 503 failed the unit and woke the doctor; now the unit fails after DOWN_MAX runs in a row."""
    monkeypatch.setattr(pw, "load_env", lambda path: {"GITHUB_TOKEN": "t"})
    down = {"on": True}
    monkeypatch.setattr(pw, "caller", lambda token: lambda m, p, b: (503, {}) if down["on"] else (200, []))
    codes = [pw.main([]) for _ in range(pw.DOWN_MAX)]
    assert codes == [0] * (pw.DOWN_MAX - 1) + [1]
    assert "HTTP 503" in capsys.readouterr().err
    down["on"] = False
    assert pw.main([]) == 0
    assert not (log_dir / pw.DOWN_FILE).exists()  # an answer resets the count
    down["on"] = True
    assert pw.main([]) == 0
