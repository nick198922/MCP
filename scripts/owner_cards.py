"""The owner's priority cards that still have open checklist items, in the coordinator's order (step p of
.claude/nightly.md: `Порядок: N` ascending, then cards without it, oldest first). The launcher appends this list to the
coordinator's prompt (the newest card first among cards with the same `Порядок`: the owner's latest decision leads;
at most LIMIT cards). Its own Grep over ~150 cards was cut off on 12.11 and it reported «nothing to do» while the
owner's profit-search card had open items.

    python3 scripts/owner_cards.py [docs/ideas]
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ORDER = re.compile(r"^Порядок:\s*(\d+)", re.M)
STATUS = re.compile(r"^Статус:\s*(\S+)", re.M)
OPEN_ITEM = re.compile(r"^\s*- \[ \] (.+)$", re.M)
# Checklist sections whose open items are work. 09.12: the depth card keeps the weekly audits' items (S38 review on
# 100 trades, S14 1d, one bet per signal day) under «## Покращення», the note listed only «## Прогрес», and the
# coordinator idled two runs while those items were workable.
CHECKLISTS = ("Прогрес", "Покращення")
DONE_STATUSES = {"rejected", "confirmed", "built", "inconclusive"}
LIMIT = 12
REFILL_HEADING = r"^## Як поповнювати"  # the standing card: refilled from this list, never "empty" (FOCUS rule)


CHECKBOX = re.compile(r"^\s*- \[[ xX]\] ")
CONTINUE = "Продовжити з"


def open_blocks(text: str) -> list[tuple[str, str]]:
    """(item, note) for each open `- [ ]` line of the card's checklist sections (CHECKLISTS, in file order), without
    struck-through ones (~~…~~: dropped by the card). The note is the item's last indented sub-line when it says
    «Продовжити з» (its current state), else "". 01.01.2027: the doctor wrote the passed gates of the repeating
    depth item 6 as such a sub-line; the note showed only the item's first line («коли ≥ 30 угод») and the
    coordinator idled four runs calling it blocked. A card without «## Прогрес» has none."""
    if "## Прогрес" not in text:
        return []
    out: list[tuple[str, str]] = []
    for section in ("\n" + text).split("\n## ")[1:]:
        if not section.startswith(CHECKLISTS):
            continue
        current = None  # index in `out` of the open item whose sub-lines follow
        for line in section.splitlines():
            m = OPEN_ITEM.match(line)
            if m:
                out.append((m[1], ""))
                current = len(out) - 1
            elif CHECKBOX.match(line) or (line.strip() and not line[0].isspace()):
                current = None
            elif current is not None and line.strip():  # an older «Продовжити з» followed by a result is stale
                out[current] = (out[current][0], line.strip() if CONTINUE in line else "")
    return [(i, n) for i, n in out if not i.lstrip().startswith("~~")]


def open_items(text: str) -> list[str]:
    """The open `- [ ]` lines of the card's checklist sections (see `open_blocks`)."""
    return [i for i, _ in open_blocks(text)]


def excerpt(item: str, head: int, tail: int) -> str:
    """Start and end of an item: the end is where cards keep «не раніше …», «заблоковано …» and results."""
    item = re.sub(r"\s+", " ", item).strip()
    if len(item) <= head + tail + 3:
        return item
    return item[:head] + " … " + item[-tail:] if tail else item[: head - 1] + "…"


Card = tuple[str, int | None, str, int, str, list[str], list[str]]


def owner_cards(ideas: Path) -> list[Card]:
    """(file name, order, status, open items, first open item, all open items, their «Продовжити з» notes) of each
    owner card with open items, in order."""
    out = []
    for f in sorted(ideas.glob("IDEA-*.md")):
        text = f.read_text(encoding="utf-8", errors="replace")
        if not re.search(r"^Пріоритет:\s*власник", text, re.M):
            continue
        status = (STATUS.search(text) or [None, "?"])[1].rstrip(" (—,")
        blocks = open_blocks(text)
        if status in DONE_STATUSES or not blocks:
            continue
        items, notes = [i for i, _ in blocks], [n for _, n in blocks]
        m = ORDER.search(text)
        out.append((f.name, int(m[1]) if m else None, status, len(items), items[0], items, notes))
    out.sort(key=lambda c: c[0], reverse=True)  # newest first within the same order (names start with the date)
    with_order = sorted((c for c in out if c[1] is not None), key=lambda c: c[1])  # stable: newest first per order
    without = sorted((c for c in out if c[1] is None), key=lambda c: c[0])  # step p: cards without an order, oldest first
    return with_order + without


def note(cards: list[Card], head: int = 170, tail: int = 120) -> str:
    """Every open item of each card, start and end (04.12: the note gave only the first item and told the coordinator
    to open each card in full; the cards are 60-600 KB, mostly «Прогрес» history, and choosing a step took ~69 turns
    and 56 % of its tokens before the first subagent)."""
    if not cards:
        return ""
    lines = [
        "OWNER CARDS with open items (step p, in this order), each open `- [ ]` item of «Прогрес» as start … end. Decide "
        "from this list; do not Read a card in full: for the item you take or must check, Grep the card for its number "
        "or opening words and Read only that range. An item marked as a repeating batch is never blocked by an earlier "
        "batch.",
        "A `↳` line is the item's latest sub-line with «Продовжити з»: its current state, newer than the item's own "
        "condition; such an item is workable unless that line itself names a block:",
    ]
    for name, order, status, n, _first, items, notes in cards[:LIMIT]:
        lines.append(f"- {name} (Порядок {order if order is not None else '—'}, {status}, open {n}):")
        for item, latest in zip(items, notes, strict=True):
            lines.append(f"    - [ ] {excerpt(item, head, tail)}")
            if latest:
                lines.append(f"      ↳ {excerpt(latest, head + 60, tail - 20)}")  # its start names what is ready
    return "\n".join(lines)


def refill_cards(ideas: Path) -> list[tuple[str, int]]:
    """(file name, open items) of each open owner card with a «Як поповнювати» section (the standing card), even
    with no open items: such a card is never "empty" while its refill sources have work."""
    out = []
    for f in sorted(ideas.glob("IDEA-*.md")):
        text = f.read_text(encoding="utf-8", errors="replace")
        if not re.search(r"^Пріоритет:\s*власник", text, re.M) or not re.search(REFILL_HEADING, text, re.M):
            continue
        status = (STATUS.search(text) or [None, "?"])[1].rstrip(" (—,")
        if status in DONE_STATUSES:
            continue
        out.append((f.name, len(open_items(text))))
    return out


def refill_note(cards: list[tuple[str, int]]) -> str:
    """13.11: the coordinator idled 13 runs in a row, copying the previous idle summary («open items need server
    data»), while the standing card had 2 open items, both blocked, and its refill sources had work."""
    return "\n".join(
        f"REFILL: {name} has {n} open item(s). Count only those the agents can start now (not those waiting on "
        "server data, the owner, a date or more trades). Fewer than three -> before step f, add the next item from "
        "its «Як поповнювати» list (role, critic, what gets better, how to check, like the items above) and take "
        "it in this run, unless a BUDGET note says to skip cards with «Темп: за графіком». A previous idle "
        "summary is not evidence: idle only after naming in your summary each source of that list (open BACKLOG "
        "items, «не блокує» remarks in the newest docs/reviews/, technical debt, panel) and why it has nothing."
        for name, n in cards
    )


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    ideas = Path(args[0] if args else "docs/ideas")
    print("\n".join(t for t in (note(owner_cards(ideas)), refill_note(refill_cards(ideas))) if t))
    return 0


if __name__ == "__main__":
    sys.exit(main())
