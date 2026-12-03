"""The demo bands are written twice: in docs/CHECKPOINT-2026-11-30.md (section «Таблиця», registered before the review)
and in ``analytics.checkpoint.DEMO`` (the report's constants). A silent drift would give a wrong «узгоджується» / «ні» in
the one report of the review, so the n 30 and n 100 pairs (i.i.d. and rolling) of the table are parsed and compared with
the code. No network. A pair the document does not give («n 100 не пораховано»; none since S12 n 100, item 318) is
skipped explicitly and listed, so a new gap cannot pass unnoticed. A mismatch is not fixed here: the document's numbers are registered (item 249).
S28 is the exception (item 507): the table's row is the score >= 2 band, the code holds the score >= 1 band of «Факти на
17.11», п. 5 and «Смуги n 50 / 100» and the -0.501R threshold («Факти на 24.11», п. 4); its fill share stays the 61 %
of «Загальне правило демо»."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from tradedesk.analytics.checkpoint import DEMO, S28_FLOOR_30, S28_SCORE1_MS, Band, DemoSpec

DOC = Path(__file__).resolve().parent.parent / "docs/CHECKPOINT-2026-11-30.md"
TOL = 0.0005
NS = (30, 100)  # the n the main table gives per demo setup (n 50 lives in «Смуги n 50 / 100», not checked here)

_NUM = r"([−+-]?\d+\.\d+)"
_PAIR = rf"i\.i\.d\. {_NUM} … {_NUM}, ковзна {_NUM} … {_NUM}"
_BAND = {
    30: re.compile(rf"(?:\bn 30|\b30 заповнених): {_PAIR}"),  # S28 / S17 say «30 заповнених»; «30 розміщень» is another band
    100: re.compile(rf"\bn 100: {_PAIR}"),
}
_SKIP = {100: re.compile(r"\bn 100 не пораховано")}
_ROW = re.compile(r"^\| Демо (S\d+)\b[^|]*\|[^|]*\|([^|]*)\|", re.MULTILINE)


def _f(s: str) -> float:
    return float(s.replace("−", "-"))


def table_section(text: str) -> str:
    """The text of «### Таблиця» up to the next heading of the same or a higher level."""
    m = re.search(r"^### Таблиця\s*$(.*?)(?=^#{1,3} )", text, re.MULTILINE | re.DOTALL)
    assert m, "section «### Таблиця» not found in the CHECKPOINT document"
    return m.group(1)


def parse_doc(text: str) -> tuple[dict[str, dict[int, Band]], list[str], list[str]]:
    """(setup -> {n: ((iid lo, hi), (rolling lo, hi))}, explicit skips «S12 n 100», problems) from the demo rows."""
    bands: dict[str, dict[int, Band]] = {}
    skips: list[str] = []
    problems: list[str] = []
    for m in _ROW.finditer(table_section(text)):
        setup, cell = m.group(1), m.group(2)
        if setup in bands:
            problems.append(f"{setup}: more than one table row")
            continue
        bands[setup] = {}
        for n in NS:
            found = _BAND[n].findall(cell)
            if len(found) == 1:
                a, b, c, d = (_f(x) for x in found[0])
                bands[setup][n] = ((a, b), (c, d))
            elif len(found) > 1:
                problems.append(f"{setup} n {n}: {len(found)} i.i.d. / rolling pairs in the cell, expected one")
            elif n in _SKIP and _SKIP[n].search(cell):
                skips.append(f"{setup} n {n}")
            else:
                problems.append(f"{setup} n {n}: no i.i.d. / rolling pair and no explicit «не пораховано»")
    return bands, skips, problems


def compare(doc: dict[str, dict[int, Band]], specs: Iterable[DemoSpec], tol: float = TOL) -> list[str]:
    """Mismatches between the parsed table and the code bands, one readable line each."""
    out: list[str] = []
    specs = list(specs)
    for s in specs:
        if s.setup not in doc:
            out.append(f"{s.setup}: in DEMO, no row «Демо {s.setup}» in the table")
            continue
        for n in NS:
            got, want = s.bands.get(n), doc[s.setup].get(n)
            if want is None:
                if got is not None:
                    out.append(f"{s.setup} n {n}: band in the code, none in the document")
                continue
            if got is None:
                out.append(f"{s.setup} n {n}: band in the document, none in the code")
                continue
            for kind, g, w in (("i.i.d.", got[0], want[0]), ("ковзна", got[1], want[1])):
                for end, gv, wv in (("p5", g[0], w[0]), ("p95", g[1], w[1])):
                    if abs(gv - wv) > tol:
                        out.append(f"{s.setup} n {n} {kind} {end}: code {gv:+.3f}, document {wv:+.3f}")
    out += [f"{k}: row in the table, not in DEMO" for k in sorted(set(doc) - {s.setup for s in specs})]
    return out


# ------------------------------------------------------------------------------------------- the real document


def section(text: str, heading: str) -> str:
    """The text under ``### <heading>`` up to the next heading of the same or a higher level."""
    m = re.search(rf"^### {re.escape(heading)}\s*$(.*?)(?=^#{{1,3}} )", text, re.MULTILINE | re.DOTALL)
    assert m, f"section «### {heading}» not found in the CHECKPOINT document"
    return m.group(1)


def _item(sec: str, k: int) -> str:
    m = re.search(rf"^{k}\. (.*)$", sec, re.MULTILINE)
    assert m, f"item {k} not found"
    return m.group(1)


_SLASH = rf"\s*{_NUM} … {_NUM} / {_NUM} … {_NUM}\s*"  # «i.i.d. / ковзна» cell of «Смуги n 50 / 100»
_S28_S1_ROW = re.compile(rf"^\|\s*\**S28 \(заповнені, бал ≥ 1[^|]*\|\s*\d+\s*\|{_SLASH}\|{_SLASH}\|", re.MULTILINE)


_RULE_SHARE = re.compile(
    r"^- \*\*Частка заповнення \(S28, S17\):\*\*.*частку паспорта \((\d+(?:\.\d+)?) % / (\d+(?:\.\d+)?) %\)", re.MULTILINE
)


def parse_s28_score1(text: str) -> tuple[dict[int, Band], float, float]:
    """S28 for score >= 1 (trades after 10.11; item 507): ({30, 50, 100: band}, rule fill share, drop threshold).
    n 30 from «Факти на 17.11», п. 5; n 50 / 100 from the row «S28 (заповнені, бал ≥ 1; після 10.11)» of «Смуги n 50 /
    100»; the threshold from «Факти на 24.11», п. 4. The fill share is the rule's (line «Частка заповнення» of «Загальне
    правило демо»): the report of 18.11 keeps 61 % (P1 61.5 % ≈ ref 61.3 %), п. 5 gives 61.5 % only as a fact about P1."""
    p5 = _item(section(text, "Факти на 17.11 (тижневий аудит)"), 5)
    assert p5.startswith("**S28") and "бал ≥ 1" in p5
    n30 = _BAND[30].findall(p5)
    assert len(n30) == 1, n30
    a, b, c, d = (_f(x) for x in n30[0])
    bands: dict[int, Band] = {30: ((a, b), (c, d))}
    rows = _S28_S1_ROW.findall(section(text, "Смуги n 50 / 100 (02.11, лише читання)"))
    assert len(rows) == 1, rows
    v = [_f(x) for x in rows[0]]
    bands[50] = ((v[0], v[1]), (v[2], v[3]))
    bands[100] = ((v[4], v[5]), (v[6], v[7]))
    p1_share = re.findall(r"частка заповнення (\d+\.\d+) %", p5)
    assert len(p1_share) == 1, p1_share  # descriptive: P1's share, close to the rule's, not the rule
    rule = _RULE_SHARE.findall(section(text, "Загальне правило демо (S3 — за Q-20261030-3, S28 — за Q-20261030-2, решта — так)"))
    assert len(rule) == 1, rule
    p4 = _item(section(text, "Факти на 24.11 (тижневий аудит)"), 4)
    floor = re.findall(rf"\*\*{_NUM}R\*\* на 30 заповнених \(Q-20261118-1", p4)
    assert len(floor) == 1, floor
    return bands, float(rule[0][0]) / 100, _f(floor[0])


def test_demo_bands_in_code_match_the_checkpoint_table():
    text = DOC.read_text(encoding="utf-8")
    doc, skips, problems = parse_doc(text)
    assert problems == []
    assert sorted(doc) == sorted(s.setup for s in DEMO) == sorted(["S3", "S12", "S28", "S17", "S14", "S16", "S38", "S39", "S40"])
    # every pair is given since item 318 (S12 n 100); a new gap must be added here on purpose
    assert skips == []
    # the table's «Демо S28» row is the score >= 2 band (before 10.11), the code holds the score >= 1 one (item 507)
    assert re.search(r"^\| Демо S28 [^|]*для балу ≥ 2, до 10\.11", table_section(text), re.MULTILINE)
    s1, _share, _floor = parse_s28_score1(text)
    assert compare(doc | {"S28": s1}, DEMO) == []


def test_s28_code_holds_the_score1_band_fill_share_and_threshold_of_the_doc():
    """Item 507: n 30 / 50 / 100 (i.i.d. and rolling) and the -0.501R threshold of S28 for score >= 1 are the
    document's; the threshold is the i.i.d. p5 of n 30 (Q-20261118-1). The fill share stays the rule's 61 % (review C of
    item 507, remark 1: Q-20261118-1 changed only the R threshold), not P1's descriptive 61.5 %."""
    bands, share, floor = parse_s28_score1(DOC.read_text(encoding="utf-8"))
    s28 = next(s for s in DEMO if s.setup == "S28")
    assert sorted(s28.bands) == sorted(bands) == [30, 50, 100]
    for n, ((il, ih), (rl, rh)) in bands.items():
        (gil, gih), (grl, grh) = s28.bands[n]
        assert max(abs(gil - il), abs(gih - ih), abs(grl - rl), abs(grh - rh)) <= TOL, n
    assert abs((s28.fill_share or 0.0) - share) <= TOL and abs(share - 0.61) < 1e-9
    assert abs(S28_FLOOR_30 - floor) <= TOL and abs(floor - bands[30][0][0]) <= TOL
    assert s28.signal_from == S28_SCORE1_MS


def test_s28_n30_is_the_filled_band_not_the_placements_one():
    doc, _, _ = parse_doc(DOC.read_text(encoding="utf-8"))
    (iid_lo, iid_hi), _rolling = doc["S28"][30]
    assert abs(iid_lo - -0.438) < 1e-9 and abs(iid_hi - 0.247) < 1e-9  # not «30 розміщень»: −0.333 … +0.218


# ------------------------------------------------------------------------------------------------- fixtures

_FIX = """# x

### Таблиця

| Форвард | Що порівнюємо | Смуга бектесту (джерело) | Мінімум n | «ні» |
|---|---|---|---|---|
| Демо S90 (4h) | середній R | n 30: i.i.d. −0.473 … +0.361, ковзна −0.719 … +0.652 ([п](x.md)); **n 100: i.i.d. −0.299 … +0.157, ковзна −0.418 … +0.307** | 30 | x |
| Демо S91 (лімітка) | R | 30 заповнених: i.i.d. −0.438 … +0.247, ковзна −0.667 … +0.397; 30 розміщень: i.i.d. −0.333 … +0.218; n 100 не пораховано | 30 | x |
| Папір carry A | x | n 30: i.i.d. −9.000 … +9.000, ковзна −9.000 … +9.000 | x | x |

### Інше

| Демо S92 | x | n 30: i.i.d. −1.000 … +1.000, ковзна −1.000 … +1.000 | x | x |
"""


def _spec(setup: str, bands) -> DemoSpec:
    return DemoSpec(setup, setup, None, bands)


S90 = {30: ((-0.473, 0.361), (-0.719, 0.652)), 100: ((-0.299, 0.157), (-0.418, 0.307))}
S91 = {30: ((-0.438, 0.247), (-0.667, 0.397))}


def test_fixture_parses_demo_rows_of_the_table_only_and_lists_the_skip():
    doc, skips, problems = parse_doc(_FIX)
    assert problems == []
    assert sorted(doc) == ["S90", "S91"]  # not «Папір carry», not S92 from another section
    assert doc["S90"] == S90
    assert doc["S91"] == S91  # «30 заповнених», not «30 розміщень»
    assert skips == ["S91 n 100"]
    assert compare(doc, [_spec("S90", S90), _spec("S91", S91)]) == []


def test_fixture_reports_a_mismatched_pair_beyond_the_tolerance():
    doc, _, _ = parse_doc(_FIX)
    near = {30: ((-0.4734, 0.361), (-0.719, 0.652)), 100: S90[100]}  # within 0.0005
    assert compare(doc, [_spec("S90", near), _spec("S91", S91)]) == []
    off = {30: S90[30], 100: ((-0.299, 0.157), (-0.418, 0.044))}
    assert compare(doc, [_spec("S90", off), _spec("S91", S91)]) == ["S90 n 100 ковзна p95: code +0.044, document +0.307"]


def test_fixture_reports_a_missing_setup_and_a_band_the_document_skips():
    doc, _, _ = parse_doc(_FIX)
    extra = {**S91, 100: ((-0.1, 0.1), (-0.1, 0.1))}
    got = compare(doc, [_spec("S90", S90), _spec("S91", extra), _spec("S93", S91)])
    assert got == ["S91 n 100: band in the code, none in the document", "S93: in DEMO, no row «Демо S93» in the table"]
    assert compare(doc, [_spec("S90", S90)]) == ["S91: row in the table, not in DEMO"]


def test_fixture_flags_a_row_with_no_pair_and_no_explicit_skip():
    text = _FIX.replace("; n 100 не пораховано", "")
    _, skips, problems = parse_doc(text)
    assert skips == []
    assert problems == ["S91 n 100: no i.i.d. / rolling pair and no explicit «не пораховано»"]
