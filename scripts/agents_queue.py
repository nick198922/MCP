"""The agents' work queue in one compact block, appended to the coordinator's prompt by scripts/nightly_agents.sh.

Before this, the coordinator rebuilt the same picture every run with dozens of Grep / Read calls and one-off
`python -c` snippets over cards of 60-600 KB: from 25.11 to 04.12 that choice phase took ~69 turns and 56 % of the
coordinator's tokens (half of all agent tokens were the coordinator's). This script prints what the choice needs
besides the owner's cards, which scripts/owner_cards.py lists with every open item: unmerged agent branches and the
cards they touch, open questions, other workable cards, new library items and the calls report date. The coordinator
then opens a card only at the item it chose.

It only reads: the clone's files (detached at origin/main) and `git branch -r`. Run inside the agents' clone:
    python3 -I scripts/agents_queue.py            # the block, at most --max-chars characters
Stdlib only; any failure prints nothing and exits 0, and the coordinator falls back to its own reading.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path

WORKABLE = ("proposed", "accepted", "testing", "confirmed")
OPEN_ITEM = re.compile(r"^\s*- \[ \]\s*(.*)$")
QID = re.compile(r"Q-\d{8}-\d+")


def git(root: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=60)
    return out.stdout if out.returncode == 0 else ""


def field(text: str, name: str) -> str:
    m = re.search(rf"^{name}:\s*(.+)$", text, re.M)
    return m.group(1).strip() if m else ""


def short(s: str, head: int, tail: int) -> str:
    s = " ".join(s.split())
    if len(s) <= head + tail + 5:
        return s
    return f"{s[:head]} …" + (f" {s[-tail:]}" if tail else "")


def open_questions(root: Path) -> dict[str, str]:
    p = root / "docs/QUESTIONS.md"
    if not p.exists():
        return {}
    out = {}
    for block in re.split(r"^## ", p.read_text(encoding="utf-8"), flags=re.M)[1:]:
        head = block.splitlines()[0]
        m = QID.match(head)
        if m and re.search(r"^Статус:\s*open", block, re.M):
            out[m.group(0)] = head[len(m.group(0)) :].lstrip(": ").strip()
    return out


def branches(root: Path) -> list[tuple[str, list[str]]]:
    rows = []
    for line in git(root, "branch", "-r", "--no-merged", "origin/main", "--list", "origin/agent/*").splitlines():
        b = line.strip()
        if not b or "->" in b:
            continue
        cards = git(root, "diff", "--name-only", f"origin/main...{b}", "--", "docs/ideas").split()
        rows.append((b.removeprefix("origin/"), [Path(c).stem for c in cards]))
    return rows


def other_cards(root: Path) -> list[tuple[str, str, int, str]]:
    """(name, status, open items, «Цінність» score) of workable cards without `Пріоритет: власник` (steps b, c)."""
    rows = []
    for p in sorted((root / "docs/ideas").glob("IDEA-*.md")):
        text = p.read_text(encoding="utf-8")
        if re.search(r"^Пріоритет:\s*власник", text, re.M):
            continue
        status = (field(text, "Статус").split() or ["?"])[0].strip("*:;,—(")
        if status not in WORKABLE:
            continue
        prog = re.search(r"^## Прогрес\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
        n = sum(1 for line in prog.group(1).splitlines() if OPEN_ITEM.match(line)) if prog else 0
        val = re.search(r"^## Цінність\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
        m = re.search(r"(?:score|оцінка|бал)[^0-9\n]{0,20}([0-9]+(?:[.,][0-9]+)?)", val.group(1), re.I) if val else None
        rows.append((p.stem, status, n, m.group(1) if m else ""))
    return rows


def library_new(root: Path) -> list[str]:
    out = []
    for p in sorted((root / "docs/library").glob("LIB-*.md")):
        if re.search(r"^(?:\*\*)?Статус:?(?:\*\*)?:?\s*`?new`?\s*$", p.read_text(encoding="utf-8"), re.M):
            out.append(p.stem)
    return out


def backlog_agent_items(root: Path) -> list[tuple[int, str]]:
    """(line, text) of open docs/BACKLOG.md items tagged for the agents (`- [ ] **Агенти …`), anywhere in the file.

    On 06.12 the coordinator read only the first 25 open items of the 280-line BACKLOG and missed two agent items the
    owner had just appended at its end: two idle runs in a row. Items for Claude in a session or the owner start with
    another bold tag and are left out."""
    p = root / "docs/BACKLOG.md"
    if not p.exists():
        return []
    return [
        (i, m.group(1))
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if (m := OPEN_ITEM.match(line)) and m.group(1).startswith("**Агенти")
    ]


def calls_report(root: Path) -> str:
    p = root / "docs/calls/REPORT.md"
    if not p.exists():
        return "missing"
    m = re.search(r"Звіт на (\d{4}-\d{2}-\d{2})", p.read_text(encoding="utf-8"))
    if not m:
        return "no date"
    age = (datetime.now(UTC).date() - date.fromisoformat(m.group(1))).days
    return f"{m.group(1)} ({age} d old)"


def render(root: Path) -> str:
    qs = open_questions(root)
    br = branches(root)
    other = other_cards(root)
    lines = [
        "QUEUE (computed by scripts/agents_queue.py from origin/main at launch; use it to choose the step instead of "
        "grepping; the owner's cards and their open items are in the OWNER CARDS block):",
        "",
        "Unmerged agent branches (the WIP limit counts those without -fix-, minus a CONTINUE branch):",
    ]
    lines += [f"- {b}" + (f" — cards: {', '.join(c)}" if c else "") for b, c in br] or ["- none"]
    lines += ["", f"Open questions in docs/QUESTIONS.md ({len(qs)}):"]
    lines += [f"- {q}: {short(t, 110, 0)}" for q, t in qs.items()] or ["- none"]
    lines += ["", "Other workable cards (status, «Цінність» score if found):"]
    lines += [f"- {s} — {st}" + (f", score {sc}" if sc else "") + (f", {n} open" if n else "") for s, st, n, sc in other] or ["- none"]
    bl = backlog_agent_items(root)
    lines += ["", f"Open docs/BACKLOG.md items tagged «Агенти» (step e; a source of the standing card) ({len(bl)}):"]
    lines += [f"- line {n}: {short(t, 150, 0)}" for n, t in bl] or ["- none"]
    lib = library_new(root)
    lines += ["", f"Library items with status new: {', '.join(lib) if lib else 'none'}"]
    lines += [f"Calls report (step a0): {calls_report(root)}"]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=".", help="the agents' clone (default: current directory)")
    ap.add_argument("--max-chars", type=int, default=6000)
    args = ap.parse_args()
    root = Path(args.root).resolve()
    try:
        print(render(root)[: args.max_chars])
    except Exception as e:  # never block a run: the coordinator then reads the cards itself
        print(f"agents_queue: skipped ({type(e).__name__})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
