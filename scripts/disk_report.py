"""Disk report: how full the server's disk is and how much the project's big directories take (item 589 of
docs/ideas/IDEA-20261102-standing-improvements.md: the disk went 53 -> 62 % between 02 and 08.12.2026).

    uv run python scripts/disk_report.py [--summary] [--json] [--out FILE] [--top 5] [--threshold 80]

Read only: sizes are computed in Python (``os.scandir``, du-style: allocated blocks, symlinks not followed, a hard-linked
file counted once per listed directory, other file systems mounted inside a directory skipped as ``du -x``; a target
that resolves to the same or a nested path of another is marked ``within`` it and not summed twice), nothing is deleted or written except the ``--out`` file, no network, no keys.
A missing or unreadable directory is reported as ``n/a`` with the reason; a directory with unreadable subdirectories
gets a lower bound (``>=``) and their count. Never raises on a path.

Directories: ``~/private``, ``~/.cache/tradedesk-agents``, ``/var/lib/tradedesk-mcp`` (its ``backups/`` shown again on
its own, not counted twice in the summary), the restic staging and cache of scripts/backup.sh
(``~/.cache/tradedesk-backup``, ``~/.cache/restic``; the off-server backup itself lives in S3, docs/AGENTS.md
«Бекап поза сервером») and the Claude session directories of ``tradedesk`` and of the agents' user ``tdagent``.
``~`` is the ``tradedesk`` home (``--home``), not the caller's: the agents and the doctor run as ``tdagent``.

The disk share is the ``df`` one: used / (used + available) of ``shutil.disk_usage`` on ``--mount``; at or above
``--threshold`` (default 80 %) the report has a ``WARNING`` line. :func:`summary_line` is the one-line form for the
doctor's daily report (``--summary`` prints only it).

``--stale-cache [--out FILE] [--days 14]`` (item 638 of the same card): every top-level directory of the agents' cache
with its size, the newest mtime inside and who reads it: scripts ``scripts/**/*.py`` naming the directory as a path
part (and, transitively, the scripts importing them), the cards ``docs/ideas/IDEA-*.md`` mentioning those scripts with
their ``Статус:``, ``deploy/`` files (timers) naming the directory or a consumer, and other code naming it
(``src/**/*.py``, ``scripts/**/*.sh``, the agents' ``.claude/`` instructions). A candidate is unchanged for
``--days`` or more, read by no timer, named by no such other code, and every such card has a final status (or no script names the directory); the
rest are listed with the reason. ``--out`` then writes the candidates' absolute paths, one per line, the input of
``scripts/server/35-prune-agents-cache.sh`` (the owner's step via ``nick``). This mode deletes nothing either.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_HOME = Path("/home/tradedesk")
DEFAULT_AGENT_HOME = Path("/home/tdagent")
DEFAULT_DATA_DIR = Path("/var/lib/tradedesk-mcp")
DEFAULT_MOUNT = "/"
REPO = Path(__file__).resolve().parent.parent
WARN_PCT = 80.0
TOP_CHILDREN = 5
SUMMARY_TOP = 3


@dataclass(frozen=True)
class Target:
    label: str
    path: Path
    within: str | None = None  # label of the target that already contains this one (not summed twice)


@dataclass
class Entry:
    label: str
    path: str
    bytes: int | None = None  # None = n/a
    files: int = 0
    unreadable: int = 0  # subdirectories that could not be listed: bytes is then a lower bound
    error: str | None = None  # why n/a
    within: str | None = None
    top: list[dict[str, Any]] = field(default_factory=list)  # largest immediate children [{name, bytes}]
    other_fs: int = 0  # directories on another file system (mount points) inside, not counted (du -x)
    real: str | None = None  # the path with symlinks resolved: what was measured


def default_targets(home: Path = DEFAULT_HOME, data_dir: Path = DEFAULT_DATA_DIR, agent_home: Path = DEFAULT_AGENT_HOME) -> list[Target]:
    data = "collector data"
    return [
        Target("private", home / "private"),
        Target("agents cache", home / ".cache" / "tradedesk-agents"),
        Target(data, data_dir),
        Target("db backups", data_dir / "backups", within=data),
        Target("backup staging", home / ".cache" / "tradedesk-backup"),
        Target("restic cache", home / ".cache" / "restic"),
        Target("claude sessions", home / ".claude" / "projects"),
        Target("agent claude sessions", agent_home / ".claude" / "projects"),
    ]


# ---- I/O: walking the tree (read only) ----


def _reason(e: OSError) -> str:
    if isinstance(e, FileNotFoundError):
        return "немає"
    if isinstance(e, PermissionError):
        return "немає доступу"
    return f"{type(e).__name__}: {e.strerror or e}"


def _printable(name: str) -> str:
    """A file system name safe for UTF-8 output: undecodable bytes (surrogateescape) become ``\\xNN``."""
    return os.fsencode(name).decode("utf-8", "backslashreplace")


def _blocks(st: os.stat_result) -> int:
    """Allocated bytes (what ``du`` counts); the apparent size where the OS has no block count."""
    return st.st_blocks * 512 if hasattr(st, "st_blocks") else st.st_size


def _first_link(st: os.stat_result, seen: set[tuple[int, int]]) -> bool:
    """False for the second and later names of a hard-linked file (``du`` counts it once)."""
    if st.st_nlink <= 1 or stat.S_ISDIR(st.st_mode):
        return True
    key = (st.st_dev, st.st_ino)
    if key in seen:
        return False
    seen.add(key)
    return True


def _tree(path: str, seen: set[tuple[int, int]], dev: int) -> tuple[int, int, int, int, float | None]:
    """(bytes, files, unreadable dirs, skipped mount points, newest mtime) of a directory tree on device ``dev`` (the
    caller checked ``path`` itself), its own block and mtime included; never raises. A subdirectory on another device is
    neither counted nor entered, as ``du -x``. The mtime is the newest of every entry seen (files, directories, links)."""
    total = files = bad = other = 0
    try:
        st = os.lstat(path)
    except OSError:
        return 0, 0, 1, 0, None
    total += _blocks(st)
    newest = st.st_mtime
    stack = [path]
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            bad += 1
            continue
        try:
            with it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue  # vanished while walking
                    if stat.S_ISDIR(st.st_mode) and st.st_dev != dev:
                        other += 1  # a mount point: another file system, not this disk's share
                        continue
                    newest = max(newest, st.st_mtime)
                    if not _first_link(st, seen):
                        continue
                    total += _blocks(st)
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(e.path)
                    else:
                        files += 1
        except OSError:  # readdir failed mid-listing (EIO, ESTALE): keep what was counted, a lower bound
            bad += 1
    return total, files, bad, other, newest


def measure(target: Target, top: int = TOP_CHILDREN) -> Entry:
    """Size of one target; a missing or unreadable path gives ``bytes=None`` and the reason, never an exception."""
    out = Entry(target.label, _printable(str(target.path)), within=target.within)
    try:
        root = os.path.realpath(target.path)
        out.real = _printable(root)
        st = os.stat(root)
        if not stat.S_ISDIR(st.st_mode):
            out.bytes, out.files = _blocks(st), 1
            return out
        with os.scandir(root) as it:
            children = list(it)
    except OSError as e:
        out.error = _reason(e)
        return out
    except Exception as e:  # never raise on a path (e.g. a NUL byte in --home)
        out.error = f"{type(e).__name__}: {e}"
        return out
    seen: set[tuple[int, int]] = set()
    total, files, bad, other = _blocks(st), 0, 0, 0
    sizes: list[dict[str, Any]] = []
    for c in children:
        try:
            is_dir = c.is_dir(follow_symlinks=False)
            if is_dir:
                if c.stat(follow_symlinks=False).st_dev != st.st_dev:
                    other += 1  # the child itself is a mount point: not counted, not listed (du -x)
                    continue
                b, f, u, x, _ = _tree(c.path, seen, st.st_dev)
            else:
                cst = c.stat(follow_symlinks=False)
                if not _first_link(cst, seen):
                    continue
                b, f, u, x = _blocks(cst), 1, 0, 0
        except OSError:
            continue
        total, files, bad, other = total + b, files + f, bad + u, other + x
        sizes.append({"name": _printable(c.name) + ("/" if is_dir else ""), "bytes": b})
    out.bytes, out.files, out.unreadable, out.other_fs = total, files, bad, other
    out.top = sorted(sizes, key=lambda x: -x["bytes"])[: max(top, 0)]
    return out


def disk(mount: str = DEFAULT_MOUNT) -> dict[str, Any]:
    """``shutil.disk_usage`` of the mount; ``{"mount", "error"}`` when it cannot be read."""
    try:
        u = shutil.disk_usage(mount)
    except OSError as e:
        return {"mount": mount, "error": _reason(e)}
    except ValueError as e:
        return {"mount": mount, "error": f"ValueError: {e}"}
    return {"mount": mount, "total": u.total, "used": u.used, "free": u.free}


def collect(
    targets: list[Target], mount: str = DEFAULT_MOUNT, now: datetime | None = None, top: int = TOP_CHILDREN, threshold: float = WARN_PCT
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    return build_report(disk(mount), mark_nested([measure(t, top) for t in targets]), now, threshold)


# ---- pure: numbers and text ----


def _inside(inner: str, outer: str) -> bool:
    return inner == outer or inner.startswith(outer.rstrip("/") + "/")


def mark_nested(entries: list[Entry]) -> list[Entry]:
    """Set ``within`` on a measured target whose real path is the same as, or inside, another measured target's
    (a symlinked target can land there), so :func:`summary_line` does not count it twice. Of two equal paths the
    first keeps its place; a target already ``within`` stays as it is."""
    for i, e in enumerate(entries):
        if e.within or e.real is None:
            continue
        for j, c in enumerate(entries):
            if j == i or c.bytes is None or c.real is None or not _inside(e.real, c.real):
                continue
            if c.real != e.real or j < i:
                e.within = c.label
                break
    return entries


def usage_pct(used: int, free: int) -> float | None:
    """The ``df`` share in percent: used / (used + available); None when both are zero."""
    denom = used + free
    return None if denom <= 0 else 100.0 * used / denom


def is_warning(pct: float | None, threshold: float = WARN_PCT) -> bool:
    return pct is not None and pct >= threshold


def fmt_bytes(n: int | None) -> str:
    if n is None:
        return "n/a"
    v = float(n)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if v < 1024 or unit == "GiB":
            return f"{v:.0f} {unit}" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024
    return f"{v:.1f} GiB"  # pragma: no cover


def fmt_size(e: dict[str, Any]) -> str:
    if e.get("bytes") is None:
        return f"n/a ({e.get('error') or 'невідомо'})"
    s = fmt_bytes(e["bytes"])
    return f">= {s}" if e.get("unreadable") else s


def build_report(dsk: dict[str, Any], entries: list[Entry], now: datetime, threshold: float = WARN_PCT) -> dict[str, Any]:
    pct = None if "error" in dsk else usage_pct(dsk["used"], dsk["free"])
    return {
        "as_of": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "disk": {**dsk, "pct": None if pct is None else round(pct, 1)},
        "threshold_pct": threshold,
        "warning": is_warning(pct, threshold),
        "targets": [asdict(e) for e in entries],
    }


def _warning_text(r: dict[str, Any]) -> str:
    d = r["disk"]
    return f"WARNING: диск {d['mount']} зайнято {d['pct']:.1f} % (поріг {r['threshold_pct']:g} %)"


def render_text(r: dict[str, Any]) -> str:
    d = r["disk"]
    lines = [f"Звіт диска, {r['as_of']}"]
    if d.get("pct") is None:
        lines.append(f"Диск {d['mount']}: n/a ({d.get('error') or 'нульовий розмір'})")
    else:
        lines.append(
            f"Диск {d['mount']}: зайнято {d['pct']:.1f} % ({fmt_bytes(d['used'])} з {fmt_bytes(d['total'])}, "
            f"вільно {fmt_bytes(d['free'])}), поріг попередження {r['threshold_pct']:g} %"
        )
    if r["warning"]:
        lines.append(_warning_text(r))
    lines.append("")
    lines.append("Розміри (du: виділені блоки, без переходу за посиланнями й на інші томи):")
    for e in r["targets"]:
        note = f", уже в «{e['within']}»" if e.get("within") else ""
        extra = f", недоступних тек: {e['unreadable']}" if e.get("unreadable") else ""
        extra += f", інших томів пропущено: {e['other_fs']}" if e.get("other_fs") else ""
        files = f", файлів {e['files']}" if e.get("bytes") is not None else ""
        lines.append(f"  {e['label']}: {fmt_size(e)}  {e['path']}{files}{extra}{note}")
        for c in e.get("top") or []:
            lines.append(f"      {fmt_bytes(c['bytes']):>10}  {c['name']}")
    return "\n".join(lines) + "\n"


def summary_line(r: dict[str, Any], n: int = SUMMARY_TOP) -> str:
    """One line for the doctor's daily report: disk share and the largest top-level targets (nested ones skipped)."""
    d = r["disk"]
    head = "Диск n/a" if d.get("pct") is None else f"Диск {d['pct']:.1f} % ({fmt_bytes(d['used'])} з {fmt_bytes(d['total'])})"
    known = [e for e in r["targets"] if e.get("bytes") is not None and not e.get("within")]
    big = sorted(known, key=lambda e: -e["bytes"])[: max(n, 0)]
    parts = [f"{e['label']} {fmt_size(e)}" for e in big]
    na = [e["label"] for e in r["targets"] if e.get("bytes") is None]
    line = head + ("; найбільші: " + ", ".join(parts) if parts else "") + (f"; n/a: {', '.join(na)}" if na else "")
    return ("WARNING: " + line) if r["warning"] else line


def doctor_line(home: Path = DEFAULT_HOME, mount: str = DEFAULT_MOUNT, threshold: float = WARN_PCT) -> str:
    """:func:`summary_line` of a fresh report with the default directories; never raises."""
    try:
        return summary_line(collect(default_targets(home), mount, top=0, threshold=threshold))
    except Exception as e:  # a report line must not break the doctor
        return f"Диск: звіт не вдався ({type(e).__name__})"


# ---- --stale-cache: old top-level directories of the agents' cache and who still reads them (item 638) ----

STALE_DAYS = 14
FINAL_STATUSES = frozenset({"rejected", "confirmed", "inconclusive", "built"})
_STATUS = re.compile(r"^\**Статус\**:\**\s*\**\s*([A-Za-z]+)", re.M)
# A directory name as a path part in code: after / or a quote, before / or a quote, a space, ")", "]", "," or the end
_PATH_PART = re.compile(r"(?<=[/\"'`])([^/\"'`\s),\]]+)(?=[/\"'`\s),\]]|$)", re.M)
_IMPORT = re.compile(r"^[ \t]*(?:from|import)[ \t]+([A-Za-z_]\w*)", re.M)
_PY_NAME = re.compile(r"(?<![\w.-])([\w-]+\.py)\b")


@dataclass
class Repo:
    """What the classification needs from the clone: path parts and imports of every script, the script names each card
    and each deploy file mentions, and the cards' statuses."""

    script_parts: dict[str, set[str]] = field(default_factory=dict)  # scripts/... -> path parts in its text
    script_imports: dict[str, set[str]] = field(default_factory=dict)  # scripts/... -> bare module names imported
    card_status: dict[str, str] = field(default_factory=dict)  # card file name -> first word of «Статус:» ("?" if none)
    card_scripts: dict[str, set[str]] = field(default_factory=dict)  # card file name -> *.py names it mentions
    deploy_parts: dict[str, set[str]] = field(default_factory=dict)  # deploy/... -> path parts and *.py names
    code_parts: dict[str, set[str]] = field(default_factory=dict)  # src/**/*.py, scripts/**/*.sh, .claude/ -> path parts


@dataclass
class CacheDir:
    name: str
    path: str
    bytes: int | None = None
    unreadable: int = 0
    newest: str | None = None  # newest mtime inside, ISO UTC
    age_days: float | None = None
    error: str | None = None
    scripts: list[str] = field(default_factory=list)
    cards: list[dict[str, Any]] = field(default_factory=list)  # [{card, status, final}]
    timers: list[str] = field(default_factory=list)
    code: list[str] = field(default_factory=list)  # src/, scripts/*.sh, .claude/ files naming the directory
    candidate: bool = False
    reason: str = ""


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


CODE_READERS = ("src/**/*.py", "scripts/**/*.sh", ".claude/*.md", ".claude/agents/*.md")


def load_repo(root: Path) -> Repo:
    """Read the clone's scripts/**/*.py, docs/ideas/IDEA-*.md, deploy/** and the other readers of :data:`CODE_READERS`
    (the server's providers, shell jobs, the agents' instructions); unreadable files count as empty."""
    r = Repo()
    for pattern in CODE_READERS:
        for p in sorted(root.glob(pattern)):
            if p.is_file() and "__pycache__" not in p.parts:
                r.code_parts[p.relative_to(root).as_posix()] = set(_PATH_PART.findall(_read(p)))
    for p in sorted((root / "scripts").rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        text = _read(p)
        rel = p.relative_to(root).as_posix()
        r.script_parts[rel] = set(_PATH_PART.findall(text))
        r.script_imports[rel] = set(_IMPORT.findall(text))
    for p in sorted((root / "docs" / "ideas").glob("IDEA-*.md")):
        text = _read(p)
        m = _STATUS.search(text)
        r.card_status[p.name] = m.group(1).lower() if m else "?"
        r.card_scripts[p.name] = set(_PY_NAME.findall(text))
    for p in sorted((root / "deploy").rglob("*")):
        if p.is_file():
            text = _read(p)
            r.deploy_parts[p.relative_to(root).as_posix()] = set(_PATH_PART.findall(text)) | set(_PY_NAME.findall(text))
    return r


def consumers(repo: Repo, name: str) -> list[str]:
    """Scripts naming ``name`` as a path part, plus (transitively) the scripts importing one of them: an importer reuses
    the module's cache path (as ``verify_liquidation_flush``'s kline cache is reused by later studies)."""
    found = {s for s, parts in repo.script_parts.items() if name in parts}
    queue = list(found)
    while queue:
        stem = Path(queue.pop()).stem
        for s, imports in repo.script_imports.items():
            if s not in found and stem in imports:
                found.add(s)
                queue.append(s)
    return sorted(found)


def classify(d: CacheDir, repo: Repo, days: float = STALE_DAYS) -> CacheDir:
    """Fill consumers, cards, timers and other code of a measured directory and decide: a candidate is unchanged for
    ``days`` or more, read by no timer, named by no code outside scripts/*.py, and every card naming one of its scripts has a final status (or no script names it)."""
    d.scripts = consumers(repo, d.name)
    names = {Path(s).name for s in d.scripts}
    d.cards = [
        {"card": c, "status": repo.card_status[c], "final": repo.card_status[c] in FINAL_STATUSES}
        for c in sorted(repo.card_scripts)
        if names & repo.card_scripts[c]
    ]
    d.timers = sorted(f for f, parts in repo.deploy_parts.items() if d.name in parts or names & parts)
    d.code = sorted(f for f, parts in repo.code_parts.items() if d.name in parts)
    open_cards = [f"{c['card']} ({c['status']})" for c in d.cards if not c["final"]]
    if d.bytes is None:
        d.reason = f"n/a: {d.error or 'невідомо'}"
    elif d.unreadable:
        d.reason = f"недоступних тек усередині: {d.unreadable}, розмір і дата неповні"
    elif d.age_days is None or d.age_days < days:
        d.reason = f"свіжа: змінювали {d.age_days:.0f} дн. тому (< {days:g})" if d.age_days is not None else "дата невідома"
    elif d.timers:
        d.reason = "читає таймер: " + ", ".join(d.timers)
    elif d.code:
        d.reason = "згадує код поза scripts/*.py: " + ", ".join(d.code)
    elif open_cards:
        d.reason = "скрипт відкритої картки: " + ", ".join(open_cards)
    else:
        d.candidate = True
        if d.cards:
            d.reason = "усі картки закриті: " + ", ".join(f"{c['card']} ({c['status']})" for c in d.cards)
        elif d.scripts:
            d.reason = "скрипти без карток: " + ", ".join(d.scripts)
        else:
            d.reason = "споживачів у scripts/ нема"
    return d


def measure_cache_dirs(cache: Path, now: datetime) -> tuple[list[CacheDir], str | None]:
    """Every real top-level directory of ``cache`` (symlinks, files and other file systems skipped) with its size and
    newest mtime; the second item is why the root itself could not be listed. Never raises."""
    try:
        root = os.path.realpath(cache)
        dev = os.stat(root).st_dev
        with os.scandir(root) as it:
            children = sorted(it, key=lambda e: e.name)
    except (OSError, ValueError) as e:
        return [], _reason(e) if isinstance(e, OSError) else f"ValueError: {e}"
    out = []
    for c in children:
        try:
            if not c.is_dir(follow_symlinks=False) or c.stat(follow_symlinks=False).st_dev != dev:
                continue
        except OSError:
            continue
        d = CacheDir(_printable(c.name), _printable(os.path.join(root, c.name)))
        if "\n" in c.name or d.name != c.name:  # the --out list is one UTF-8 path per line
            d.error = "назва з переносом рядка або не UTF-8"
            out.append(d)
            continue
        try:
            os.scandir(c.path).close()  # an unreadable directory is n/a, not a size of 4 KiB
        except OSError as e:
            d.error = _reason(e)
            out.append(d)
            continue
        b, _, u, _, newest = _tree(c.path, set(), dev)
        d.bytes, d.unreadable = b, u
        if newest is not None:
            d.newest = datetime.fromtimestamp(newest, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            d.age_days = max(0.0, (now.timestamp() - newest) / 86400)  # a file written after ``now`` is age 0
        out.append(d)
    return out, None


def stale_cache_report(cache: Path, repo_root: Path, now: datetime | None = None, days: float = STALE_DAYS) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    dirs, error = measure_cache_dirs(cache, now)
    repo = load_repo(repo_root)
    dirs = [classify(d, repo, days) for d in dirs]
    cand = [d for d in dirs if d.candidate]
    return {
        "as_of": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cache": _printable(str(cache)),
        "error": error,
        "days": days,
        "dirs": [asdict(d) for d in dirs],
        "candidates_bytes": sum(d.bytes or 0 for d in cand),
        "candidates": len(cand),
    }


def _row(d: dict[str, Any]) -> str:
    age = "n/a" if d["age_days"] is None else f"{d['age_days']:.0f} дн."
    size = fmt_size(d)
    return f"  {size:>12}  {age:>8}  {(d['newest'] or 'n/a')[:10]:>10}  {d['name']}/  — {d['reason']}"


def render_stale(r: dict[str, Any]) -> str:
    lines = [f"Старі теки кешу агентів, {r['as_of']}: {r['cache']}"]
    if r["error"]:
        lines.append(f"Кеш: n/a ({r['error']})")
        return "\n".join(lines) + "\n"
    lines.append(
        f"Кандидат: не змінювали ≥ {r['days']:g} дн., не читає таймер (deploy/), не згадують src/, scripts/*.sh і "
        f".claude/, усі картки docs/ideas/, що згадують "
        f"скрипти-споживачі, мають кінцевий статус ({', '.join(sorted(FINAL_STATUSES))}) або споживачів нема."
    )
    lines.append(
        "Споживачі — scripts/**/*.py із назвою теки в рядку шляху та їхні імпортери; шлях, складений у коді динамічно, "
        "не видно: перед видаленням переглянь перелік. Нічого не видаляється."
    )
    by_size = sorted(r["dirs"], key=lambda d: -(d["bytes"] or 0))
    cand = [d for d in by_size if d["candidate"]]
    rest = [d for d in by_size if not d["candidate"]]
    lines += ["", f"Кандидати ({len(cand)}):", "  розмір  вік  остання зміна  тека — причина"]
    lines += [_row(d) for d in cand] or ["  (нема)"]
    lines += ["", f"Не кандидати ({len(rest)}):"]
    lines += [_row(d) for d in rest] or ["  (нема)"]
    lines += ["", f"Разом кандидатів: {len(cand)} тек, {fmt_bytes(r['candidates_bytes'])}"]
    return "\n".join(lines) + "\n"


def write_candidates(r: dict[str, Any], out: Path) -> None:
    """The candidates' absolute paths, one per line, for scripts/server/35-prune-agents-cache.sh."""
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(d["path"] + "\n" for d in r["dirs"] if d["candidate"]), encoding="utf-8")


def _main_stale(a: argparse.Namespace) -> int:
    r = stale_cache_report(a.cache_dir or a.home / ".cache" / "tradedesk-agents", a.repo, days=a.days)
    text = json.dumps(r, ensure_ascii=False, indent=2) + "\n" if a.json else render_stale(r)
    sys.stdout.write(text.encode("utf-8", "backslashreplace").decode("utf-8"))
    if a.out:
        try:
            write_candidates(r, a.out)
        except OSError as e:
            print(f"--out: {_reason(e)}: {a.out}", file=sys.stderr)
            return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only disk report of the project's big directories.")
    ap.add_argument("--home", type=Path, default=DEFAULT_HOME, help="home of the tradedesk user (default %(default)s)")
    ap.add_argument("--agent-home", type=Path, default=DEFAULT_AGENT_HOME, help="home of the agents' user")
    ap.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR, help="collector data directory")
    ap.add_argument("--mount", default=DEFAULT_MOUNT, help="mount point for the disk share")
    ap.add_argument("--threshold", type=float, default=WARN_PCT, help="warning threshold, percent")
    ap.add_argument("--top", type=int, default=TOP_CHILDREN, help="largest immediate children per directory")
    ap.add_argument("--summary", action="store_true", help="print only the one-line summary")
    ap.add_argument("--json", action="store_true", help="JSON instead of text")
    ap.add_argument("--out", type=Path, help="also write the report to this file (with --stale-cache: the candidates' paths)")
    ap.add_argument("--stale-cache", action="store_true", help="old top-level directories of the agents' cache and who reads them")
    ap.add_argument("--cache-dir", type=Path, help="agents' cache for --stale-cache (default HOME/.cache/tradedesk-agents)")
    ap.add_argument("--repo", type=Path, default=REPO, help="clone whose scripts, cards and deploy/ are searched (default %(default)s)")
    ap.add_argument("--days", type=float, default=STALE_DAYS, help="--stale-cache: unchanged for at least this many days")
    a = ap.parse_args(argv)
    if a.stale_cache:
        return _main_stale(a)
    r = collect(default_targets(a.home, a.data_dir, a.agent_home), a.mount, top=a.top, threshold=a.threshold)
    if a.json:
        text = json.dumps({**r, "summary": summary_line(r)}, ensure_ascii=False, indent=2) + "\n"
    elif a.summary:
        text = summary_line(r) + "\n"
    else:
        text = render_text(r) + "\n" + summary_line(r) + "\n"
    text = text.encode("utf-8", "backslashreplace").decode("utf-8")  # any leftover surrogate (e.g. from --mount)
    sys.stdout.write(text)
    if a.out:
        try:
            a.out.parent.mkdir(parents=True, exist_ok=True)
            a.out.write_text(text, encoding="utf-8")
        except OSError as e:
            print(f"--out: {_reason(e)}: {a.out}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
