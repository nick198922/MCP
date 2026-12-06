"""Tool calls per run of one agent type, from the agents' Claude Code transcripts (subagents/*.jsonl + *.meta.json).

Used to judge experiments such as the quant's expertise file (docs/agents/expertise/quant.md): compare the calls of the
runs before and after a date. Fix rounds (description with "fix") are listed but kept out of the averages.

    uv run --no-project python scripts/agent_tool_calls.py quant [--since 2026-12-07] [--last 10]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
from pathlib import Path

PROJECT = Path.home() / ".claude" / "projects" / "-home-tradedesk-tradedesk-agents"


def tool_calls(transcript: Path) -> int:
    n = 0
    for line in transcript.open(encoding="utf-8", errors="replace"):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("type") != "assistant":
            continue
        for part in (entry.get("message") or {}).get("content") or []:
            if isinstance(part, dict) and part.get("type") == "tool_use":
                n += 1
    return n


def runs(project: Path, agent: str) -> list[tuple[dt.datetime, int, str]]:
    out = []
    for meta_path in project.glob("*/subagents/*.meta.json"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if meta.get("agentType") != agent:
            continue
        transcript = meta_path.with_name(meta_path.name.replace(".meta.json", ".jsonl"))
        if not transcript.exists():
            continue
        when = dt.datetime.fromtimestamp(transcript.stat().st_mtime, dt.UTC)
        out.append((when, tool_calls(transcript), str(meta.get("description", ""))))
    return sorted(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("agent")
    ap.add_argument("--since", type=dt.date.fromisoformat, help="only runs on or after this date")
    ap.add_argument("--last", type=int, default=10, help="how many runs (default 10)")
    ap.add_argument("--project", type=Path, default=PROJECT)
    args = ap.parse_args()
    rows = runs(args.project, args.agent)
    if args.since:
        rows = [r for r in rows if r[0].date() >= args.since]
    rows = rows[-args.last :]
    for when, n, desc in rows:
        print(f"{when:%Y-%m-%d %H:%M}  {n:4d}  {desc[:70]}")
    main_runs = [n for _, n, desc in rows if "fix" not in desc.lower()]
    if main_runs:
        print(
            f"runs {len(rows)}, without fix rounds {len(main_runs)}: mean {statistics.mean(main_runs):.0f}, "
            f"median {statistics.median(main_runs):.0f} tool calls"
        )


if __name__ == "__main__":
    main()
