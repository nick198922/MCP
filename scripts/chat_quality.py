"""Code checks on the Telegram chat's answers (the "💬 Claude" topic, scripts/tg_bridge.py): a cheap regression signal.

Born from an error analysis of 100 sampled exchanges (2026-12-04, docs/design/EVALS.md): the failures a regex can
catch are counted here, so a change to .claude/telegram.md (or the model) shows up as a rate that moves. Judging
substance (an unverified verdict, a risky proposal) is left to the owner and to a periodic manual review.

Checks, one per failure mode (binary, per answer):
  empty      the final answer, which the bridge sends as is, is empty or a bare progress note (< 60 characters);
             a run the bridge cut at its time limit also lands here (the owner then got only «⌛ Не встиг»)
  asks       the answer ends with a question asking leave for work the owner had already asked for («Зробити?»)
  complaint  the owner's next message repeats an instruction or complains («я ж сказав», «знову не …»)

It reads the chat's Claude Code transcripts (~/.claude/projects/-home-tradedesk-tradedesk-chat/*.jsonl), stdlib only,
no network, no writes; prints a weekly table with the rates and example timestamps.

    python3 -I scripts/chat_quality.py [--dir PATH] [--weeks 8]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

DEFAULT_DIR = Path.home() / ".claude/projects/-home-tradedesk-tradedesk-chat"
SHORT = 60
ASK = re.compile(
    r"(?:^|\s)(?:зробити|робити|робимо|запустити|запускаю|додати|записати|ставимо|ставити|дати|merge|злити)"
    r"(?:\s[^?\n]{0,60})?\?\W*$",
    re.I,
)
COMPLAINT = re.compile(r"я ж (?:сказав|просив|писав)|знову не|ти не зробив|чому не зробив|не те,? що я", re.I)
CHECKS = ("empty", "asks", "complaint")
# user-role strings that are not the owner's messages: an image Read's note, a background task's notice, a command
NOT_OWNER = ("[Image:", "<task-notification>", "<command-", "<local-command", "Caveat:")


def exchanges(lines: list[str]) -> list[dict]:
    """Owner message → the last text the assistant wrote before the next owner message (what the bridge sent)."""
    out: list[dict] = []
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        m = d.get("message") or {}
        if d.get("type") == "user" and isinstance(m.get("content"), str):
            if d.get("isMeta") or m["content"].lstrip().startswith(NOT_OWNER):
                continue
            out.append({"ts": str(d.get("timestamp", ""))[:16], "q": m["content"], "a": ""})
        elif d.get("type") == "assistant" and out:
            for c in m.get("content") or []:
                text = str(c.get("text", "")).strip() if isinstance(c, dict) and c.get("type") == "text" else ""
                if text and text != "No response requested.":
                    out[-1]["a"] = text
    return out


def flags(items: list[dict]) -> list[dict]:
    """Each exchange with its binary check results; `complaint` is read off the owner's next message."""
    rows = []
    for i, x in enumerate(items):
        a = x["a"].strip()
        last = next((ln.strip(" *_") for ln in reversed(a.splitlines()) if ln.strip()), "")
        nxt = items[i + 1]["q"] if i + 1 < len(items) else ""
        rows.append(
            {
                "ts": x["ts"],
                "empty": len(a) < SHORT,
                "asks": bool(ASK.search(last)),
                "complaint": bool(COMPLAINT.search(nxt)),
            }
        )
    return rows


def week(ts: str) -> str:
    try:
        y, w, _ = date.fromisoformat(ts[:10]).isocalendar()
    except ValueError:
        return "?"
    return f"{y}-W{w:02d}"


def report(rows: list[dict], weeks: int) -> str:
    by: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by[week(r["ts"])].append(r)
    keys = sorted(k for k in by if k != "?")[-weeks:]
    out = ["Чат «💬 Claude»: код-перевірки відповідей (частка відповідей з проблемою)", ""]
    out.append("тиждень   n    " + "  ".join(f"{c:>9}" for c in CHECKS))
    for k in keys:
        rs = by[k]
        out.append(f"{k}  {len(rs):>3}  " + "  ".join(f"{sum(r[c] for r in rs) / len(rs):>9.0%}" for c in CHECKS))
    for c in CHECKS:
        ex = [r["ts"] for r in rows if r[c] and week(r["ts"]) in keys][-5:]
        out.append(f"{c}: останні {', '.join(ex) if ex else '—'}")
    out.append("Мало відповідей на тиждень: дивитися на тренд за кілька тижнів, не на один.")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    ap.add_argument("--weeks", type=int, default=8)
    args = ap.parse_args(argv)
    rows: list[dict] = []
    for f in sorted(args.dir.glob("*.jsonl")):
        rows += flags(exchanges(f.read_text(encoding="utf-8", errors="replace").splitlines()))
    if not rows:
        print(f"chat_quality: no exchanges under {args.dir}", file=sys.stderr)
        return 1
    print(report(rows, args.weeks))
    return 0


if __name__ == "__main__":
    sys.exit(main())
