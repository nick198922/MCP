"""scripts/agents_queue.py: the coordinator's queue block (questions, other workable cards, library, calls; no network)."""

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import agents_queue as aq  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def make_repo(tmp_path: Path) -> Path:
    (tmp_path / "docs/ideas").mkdir(parents=True)
    (tmp_path / "docs/library").mkdir()
    (tmp_path / "docs/calls").mkdir()
    (tmp_path / "docs/QUESTIONS.md").write_text(
        "# Питання\n\n## Q-РРРРММДД-N: формат\nСтатус: open | answered\n\n"
        "## Q-20261203-1: фокус після 30.11?\nСтатус: open\n\n## Q-20261122-1: старе\nСтатус: answered\n",
        encoding="utf-8",
    )
    card = "# IDEA-{n}: t\n\nСтатус: {s} (опис)\n{o}\n## Цінність\nОцінка (score): 4.5\n\n## Прогрес\n- [ ] 1. a\n- [ ] ~~2. b~~\n"
    for n, s, o in (("20261101-a", "accepted", ""), ("20261102-b", "rejected", ""), ("20261103-c", "accepted", "Пріоритет: власник\n")):
        (tmp_path / f"docs/ideas/IDEA-{n}.md").write_text(card.format(n=n, s=s, o=o), encoding="utf-8")
    (tmp_path / "docs/library/LIB-20261201-x.md").write_text("# x\n\nСтатус: new\n", encoding="utf-8")
    (tmp_path / "docs/library/LIB-20261202-y.md").write_text("# y\n\nСтатус: triaged\n", encoding="utf-8")
    (tmp_path / "docs/calls/REPORT.md").write_text("Звіт на 2026-12-01\n", encoding="utf-8")
    (tmp_path / "docs/BACKLOG.md").write_text(
        "# BACKLOG\n" + "- [ ] **Claude в сесії:** чужий\n" * 30 + "- [x] **Агенти (квант):** зроблено\n"
        "- [ ] ~~**Агенти:** закреслено~~\n- [ ] **Агенти (квант, лише замір):** частка постів вотчера\n",
        encoding="utf-8",
    )
    return tmp_path


def test_backlog_agent_items_lists_open_agent_items_past_the_first_25(tmp_path):
    assert aq.backlog_agent_items(make_repo(tmp_path)) == [(34, "**Агенти (квант, лише замір):** частка постів вотчера")]


def test_open_questions_skip_answered_and_the_format_example(tmp_path):
    assert aq.open_questions(make_repo(tmp_path)) == {"Q-20261203-1": "фокус після 30.11?"}


def test_other_cards_are_workable_non_owner_ones_with_score(tmp_path):
    assert aq.other_cards(make_repo(tmp_path)) == [("IDEA-20261101-a", "accepted", 2, "4.5")]


def test_render_has_every_section_and_no_owner_cards(tmp_path):
    text = aq.render(make_repo(tmp_path))  # not a git repo: branches come back empty
    assert text.startswith("QUEUE")
    assert "- Q-20261203-1: фокус після 30.11?" in text and "Q-20261122-1" not in text
    assert "IDEA-20261101-a — accepted, score 4.5" in text and "20261103-c" not in text and "20261102-b" not in text
    assert "Library items with status new: LIB-20261201-x" in text
    assert "Calls report (step a0): 2026-12-01" in text
    assert "- line 34: **Агенти (квант, лише замір):** частка постів вотчера" in text


def test_short_with_no_tail_does_not_repeat_the_text():
    assert aq.short("x" * 50, 10, 0) == "x" * 10 + " …"


def test_main_never_fails(tmp_path):
    out = subprocess.run(
        [sys.executable, "-I", str(ROOT / "scripts/agents_queue.py"), "--root", str(tmp_path / "none")], capture_output=True, text=True
    )
    assert out.returncode == 0


def test_the_launcher_appends_the_queue():
    sh = (ROOT / "scripts/nightly_agents.sh").read_text(encoding="utf-8")
    assert 'QUEUE="$(python3 -I "$REPO/scripts/agents_queue.py" --root "$WT"' in sh
    assert "OWNER CARDS" in (ROOT / ".claude/nightly.md").read_text(encoding="utf-8")
