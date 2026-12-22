"""Roll up the per-stream Savage notes into live-trade stats and rule counts.

Reads ``<streams-dir>/<id>/notes.json`` (written by the quant per stream, card
IDEA-20261219-savage-system item A) and the short notes
``docs/library/savage-streams/<date>-<id>.md``. No network. The notes are free
text with a drifting schema, so every classification here is a keyword
heuristic; the full per-trade table goes to ``--out`` so it can be audited.
Text inside the notes (quotes from transcripts) is untrusted data: it is only
matched against regexes, never executed.

Usage:
    uv run python scripts/savage_rules_rollup.py \
        --out ~/.cache/tradedesk-agents/savage-rules/rollup.json
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

DEFAULT_STREAMS = Path.home() / ".cache/tradedesk-agents/savage/streams"
DEFAULT_MD = Path(__file__).resolve().parent.parent / "docs/library/savage-streams"

# Keys under which different batches stored rules, factors and divergences.
RULE_KEYS = ("rules_stated", "rules_said", "rules", "stated_rules")
FACTOR_KEYS = ("factors", "new_factors", "factors_glossary_hits", "factors_mentioned")
DIVERGENCE_KEYS = ("words_vs_actions", "divergences", "divergence")
TEXT_FIELDS = ("rule", "factor", "f", "text", "quote", "what", "note", "claim", "where")
TIME_FIELDS = ("t", "ts", "time", "video", "time_video")
RESULT_FIELDS = ("label", "result", "result_R", "result_his_words", "result_said")

# Rule / factor dictionary: (key, section, regex). Patterns cover the Ukrainian
# notes, English notes and Russian quotes. Case-insensitive except (?-i:...).
RULES: list[tuple[str, str, str]] = [
    (
        "liquidity_delta",
        "direction",
        r"дельт\w* ліквідн|дельт\w* ликвидн|liquidity delta|bid.?ask|біди|аски\b|bids?\b.{0,20}asks?|bookdepth|depth ?±",
    ),
    ("htf_trend", "direction", r"\bHTF\b|200.?(тиж|week|недел)|старш\w+ тф|higher time|тижнев|weekly|денн\w* тренд|daily trend"),
    ("etf_flows", "direction", r"\bETF\b|IBIT"),
    ("stocks_background", "direction", r"S&P|\bSPX\b|\bSPY\b|\bQQQ\b|nasdaq|насдак|акці\w* США|stocks?\b"),
    ("premium_discount", "zones", r"premium|discount|преміум|премиум|дискаунт|дисконт"),
    ("round_levels", "zones", r"кругл|round (number|level)"),
    ("poc_profile_block", "zones", r"\bPOC\b|профіл|профил|profile|\bблок|\bblock"),
    ("big_limits_walls", "zones", r"лімітк|лимитк|стін|стен[аы]|\bwall|large limit|legend|плотност"),
    ("session_opens", "zones", r"daily open|midnight|миднайт|денн\w* відкрит|year(ly)? open|річн\w* відкрит|monthly open"),
    ("liquidity_sweep", "zones", r"свіп|свип|sweep|винос|вынос|зняв ліквід|снял ликвид|stop hunt|захоплен\w* ліквід"),
    ("liquidations", "zones", r"ліквідац|ликвидац|liquidation"),
    ("fvg_imbalance", "zones", r"\bFVG\b|imbalance|неефектив|неэффектив"),
    ("taker_delta_absorption", "entry", r"\bCVD\b|маркет.?дельт|market delta|тейкер|taker|поглин|поглощ|absorption|\bдельт"),
    ("close_confirmation", "entry", r"закріплен|закрепл|закриття \d+m|close above|close below|\bM5\b|\bM15\b"),
    ("nyse_session", "entry", r"\bNYSE\b|нью.?йорк|\bNY\b|\bAM\b|lunch|ланч|opening range|initial balance"),
    ("smt", "entry", r"\bSMT\b"),
    ("stop_beyond_extreme", "stop", r"стоп\w* (під|за|под) (лоє|лой|лоу|хай|хаєм|мінімум)|stop (below|under|above) the (low|high)"),
    ("breakeven", "management", r"(?-i:\bBE\b|\bБУ\b)|беззбит|безубыт|без убыт|бэушк|беушк|бушк|бэуш|безуш|breakeven"),
    ("partial_fix", "management", r"part ?fix|партфікс|партфикс|часткова фіксац|частичн|подфикс|\b90 ?%"),
    ("min_rr", "management", r"1 ?: ?1(?![\d.])|1 к 1|один к одному|R ?: ?R|\b1[.,]5 ?R|\b2 ?R\b"),
    ("event_no_trade", "no_trade", r"\bFOMC\b|\bCPI\b|\bNFP\b|новин|news|ФРС|пауел|powell"),
    ("time_window_no_trade", "no_trade", r"04:00|п'ятниц|пятниц|friday|понеділ|понедельн|monday|вихідн|выходн|weekend"),
    ("margin_borrow", "no_trade", r"позик|займ|borrow|margin data|marg\w* loan|korgi"),
    ("doji_4h", "no_trade", r"доджі|додж|doji"),
]
_COMPILED = {k: re.compile(p, re.IGNORECASE) for k, _, p in RULES}


def _strings(obj: Any) -> list[str]:
    """All string values inside obj (dict keys excluded), depth-first."""
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for v in obj.values() for s in _strings(v)]
    if isinstance(obj, list):
        return [s for v in obj for s in _strings(v)]
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        return [str(obj)]
    return []


def item_text(item: Any) -> str:
    if isinstance(item, dict):
        parts = [item[k] for k in TEXT_FIELDS if isinstance(item.get(k), str)]
        return " | ".join(parts) if parts else " ".join(_strings(item))
    return " ".join(_strings(item))


def item_time(item: Any) -> str | None:
    if isinstance(item, dict):
        for k in TIME_FIELDS:
            v = item.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return None


def _items(notes: dict, keys: tuple[str, ...]) -> list[Any]:
    out: list[Any] = []
    for k in keys:
        v = notes.get(k)
        if isinstance(v, list):
            out.extend(v)
        elif isinstance(v, str) and v.strip():
            out.append(v)
    return out


def norm_asset(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    tok = re.split(r"[\s/(,]", raw.strip())[0].upper()
    tok = re.sub(r"(\.P|PERP)$", "", tok)
    tok = re.sub(r"(USDT|USDC|USD)$", "", tok) or tok
    return tok or None


def norm_side(raw: Any) -> str | None:
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s.startswith("long"):
            return "long"
        if s.startswith("short"):
            return "short"
    return None


def tri_state(raw: Any, yes: tuple[str, ...], no: tuple[str, ...]) -> str:
    """True/False/strings -> 'yes' | 'no' | 'uncertain' | 'unknown'."""
    if raw is True:
        return "yes"
    if raw is False:
        return "no"
    if not isinstance(raw, str) or not raw.strip() or raw.strip().lower() == "null":
        return "unknown"
    s = raw.strip().strip("'\"").lower()
    if s.startswith(no):
        return "no"
    if s.startswith(yes):
        return "yes"
    return "uncertain"


def opened_live(trade: dict) -> str:
    return tri_state(trade.get("opened_on_stream"), ("yes", "true", "at the start"), ("no", "false", "probably not"))


def opened_live_raw(trade: dict) -> str:
    """Why opened_live is 'unknown': the key is absent (early batches) or set to null."""
    if "opened_on_stream" not in trade:
        return "no_key"
    v = trade["opened_on_stream"]
    return "null" if v is None or (isinstance(v, str) and v.strip().lower() in {"", "null"}) else "set"


ANNOUNCE_KEYS = ("announced_to_viewers", "announced", "announced_before_entry")
_AFTER = re.compile(r"\bafter\b|afterwards|only during|post factum", re.IGNORECASE)
_AT_ENTRY = re.compile(r"at the moment|at (?:the )?entry|at the fill|during the entry", re.IGNORECASE)


def announced(trade: dict) -> str:
    """'yes' (before the entry) | 'at_entry' | 'no' | 'uncertain' | 'unknown'.

    Only the lead of the string (before the first quote) is read, so a quote that
    happens to contain 'after' does not flip a 'yes'; a lead with 'after' anywhere is 'no'.
    """
    raw = next((trade[k] for k in ANNOUNCE_KEYS if k in trade), None)
    if raw is True or raw is False or not isinstance(raw, str):
        return tri_state(raw, (), ())
    s = re.sub(r"^\s*\[[\d:–\-]+\]\s*", "", raw.strip().strip("'\"")).lower()
    if not s or s == "null":
        return "unknown"
    lead = re.split(r"['\"«\[]", s, maxsplit=1)[0]
    if s.startswith(("no", "false", "probably not")) or _AFTER.search(lead):
        return "no"
    if _AT_ENTRY.search(lead):
        return "at_entry"
    if s.startswith(("yes", "true", "before", "plan in advance", "in words before")):
        return "yes"
    return "uncertain"


_VENUES = (
    ("tradelocker", re.compile(r"trade ?locker|texaris|texas|texares|таксарис|техас", re.IGNORECASE)),
    ("bybit", re.compile(r"bybit|байбит", re.IGNORECASE)),
)
_DEMO = re.compile(r"\bdemo\b|демо", re.IGNORECASE)


def account(trade: dict) -> str:
    """Execution account named in the trade note: 'tradelocker' | 'bybit' | 'both' | 'null'.

    Chart references ('Bybit 1m traded ...') also match, so this is a rough tag.
    """
    venue_text = " ".join(_strings({k: v for k, v in trade.items() if k in ("venue", "exchange", "instrument", "broker_panel")}))
    hits = [name for name, rx in _VENUES if rx.search(venue_text)]
    return "both" if len(hits) > 1 else hits[0] if hits else "null"


_CLOCK = re.compile(r"(?<![\d:\[])(\d{1,2}):(\d{2})(?!\d)")


def entry_minute(trade: dict) -> int | None:
    """First HH:MM in the entry time text, as minutes of the day (UTC as written)."""
    raw = trade.get("entry_time_utc") or trade.get("entry_utc")
    if not isinstance(raw, str):
        return None
    m = _CLOCK.search(raw)
    if not m or int(m.group(1)) > 23:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


_NUM = re.compile(r"^[+\-−]?\d+(?:\.\d+)?$")
_R_TOKEN = re.compile(r"(?<![\w.])([+\-−~≈]{0,2}\d+(?:[.,]\d+)?)\s*R\b")
_LOSS = re.compile(
    r"(?<![\w.])[-−]1(?:\.0)?\s*R\b|stopped out|stop hit|stopped at \d|выбило стоп|вибило стоп|стоп вибито|стопарик|\bfull stop\b|завалили|full loss|попытка\s*-\s*стоп|тут был стоп|^stop\b",
    re.IGNORECASE,
)
_WIN = re.compile(
    r"\bTP\b|take ?profit|тейк|part ?fix|partial|партфикс|фикс|профит|profit|забрал|\+\s?\d|\b1 ?: ?1(?![\d.])|✔|план выполнен|daily goal done|позабирать|\b\d(?:[.,]\d+)? ?R\b",
    re.IGNORECASE,
)
_BE = _COMPILED["breakeven"]
# Hypothetical or comparative numbers of the note writer: not his result.
_HYPO = re.compile(
    r"\bMFE\b[^|;]*|max(?:imum)? favou?rable[^|;]*|\bwould\b[^|;]*"
    r"|\b(?:below|under|not even|less than|short of)\s+(?:a\s+)?(?:1\s*R\b|1 ?: ?1(?![\d.])|one to one)",
    re.IGNORECASE,
)
# A BE / scratch exit stated in other words.
_NO_PROFIT = re.compile(
    r"\b(?:without|no) profit|без профит|без прибут|без прибыл|at the average entry|exit at (?:the )?average"
    r"|(?<![\w.])[≈~]\s?0\s?R\b|\(0\s?R\)",
    re.IGNORECASE,
)
# The result starts with BE ('BE, +3 USD', 'closed at BE, below 1R'); a USD tail does not make it a win.
_BE_HEAD = re.compile(
    r"^(?:\w+:\s*)?(?:[\w ]{0,20}?\b(?:at|in|to)\s+)?(?-i:BE|БУ)\b"
    r"|^(?:\w+:\s*)?(?:closed (?:at|in) )?(?:breakeven|беззбит|безубыт)",
    re.IGNORECASE,
)
_PART = re.compile(r"\bpart\b|part ?fix|partial|\bTP\b|тейк|фикс|фікс|take ?profit", re.IGNORECASE)
# A loss smaller than 1R ('≈−0.1R', '-0.02R before fees'); -1R is in _LOSS.
_NEG_R = re.compile(r"(?<![\w.])[≈~]?\s?[-−]\s?\d+(?:[.,]\d+)?\s*R\b|tiny loss|small loss|\bscratch\b")
# Still open when the recording ends: an unrealised mark is not a result.
_OPEN_END = re.compile(r"\bopen at (?:the )?(?:end|stream end)|still open|open at end of", re.IGNORECASE)

# Manual corrections after reading the stream notes (stream id, index in live_trades) -> class.
# Each was checked against docs/library/savage-streams/<date>-<id>.md (critic review 2026-12-22).
OUTCOME_OVERRIDES: dict[tuple[str, int], tuple[str, str]] = {
    ("bGdR5FyQWIc", 3): ("win", "recap 'Три попытка - тейк' [2:36:30] is this trade; 'стоп' there is attempt two"),
    ("bGdR5FyQWIc", 1): ("be", "exit 'из позиции вышел' at the average entry [17:55], note: ≈0R"),
    ("Kb9OQS_s9wI", 1): ("loss", "first attempt: 'попытка 76 и 5 стопарик' [1:02:46]; a loss of unknown size"),
    ("wxy534VrAok", 3): ("be", "BE, no partial: 'не было даже соотношение один к одному' [1:36:38]"),
    ("uIZUh1WtxLk", 3): ("be", "BE ≈0R minus fee; +1.04R is MFE"),
    ("KZ9_8cj-_x4", 3): ("be", "BE stop 61 785.6 hit: +13.6 USD/BTC gross, ≈0 net"),
    ("aVUKfe99u-w", 0): ("be", "BE, +3 USD"),
    ("25iQ_Qy_pqc", 0): ("be", "BE +7.5 filled at +5.5 USD"),
    ("EdyDaa_wFUg", 0): ("be", "BE stop ≈ +13 USD/BTC above the average, ≈ +12 USD before fees"),
    ("RD56CpXzrOg", 2): ("be", "'не судьба сегодня позицию забрать' [20:01]: closed without profit"),
    ("gQ--0sgc0DE", 2): ("win", "part fixed at Target 1 before 16:00 (realised PnL on 1:50:47), remainder open"),
    ("4GM0DF6NxCI", 2): ("loss", "exit 'Не, тут я вышел' [47:02] ≈60-120 below the entry: ≈−0.1R"),
    ("4sHUuzsuMOE", 0): ("loss", "tool removed at open P&L −9.4 (≈−0.02R before fees, ≈−0.24R after)"),
    ("_PbD8x3sVQc", 0): ("win", "realised +803.69 USDT on part of the position before 16:35, rest open at the end"),
    # Rows the classifier left 'null' (result fields empty, partial fix in other fields); full null-list audit.
    ("4VrqE7c_pnA", 1): ("win", "'Artfix [Part fix]' [1:25:06] at the part-fix line, rest unknown"),
    ("oeh59eBp_8E", 0): ("win", "'Я сделал портфикс только что' [59:12], 90 %; 'забираем позицию' [1:03:35]"),
    ("o8zSPHDr4Uc", 0): ("win", "'зафиксировал на первом таргете 75 %' [1:01:00], BE on the rest"),
    ("vUpUdROpbjU", 0): ("win", "partial closed ('закрыл там'), 'что можно было забрать позиции, забрал' [1:16:12]"),
    ("5GKqwa0K9yE", 2): ("be", "'его [б]ушку закрыл' [43:01]: closed at breakeven"),
    # Full BE-list audit: 'остатки ушли в безушку' means the rest after a partial (md table rows 1 and 3).
    ("wxy534VrAok", 0): ("win", "part at 72 167.35 ('Делаю партфиксы' [1:08:51]) ≈ +1.0R on the part, rest BE"),
    ("wxy534VrAok", 2): ("win", "ETH: partial fix, rest BE [1:37:39]"),
}
# R from the notes that is not the R of this trade -> replaced (None = unknown).
R_OVERRIDES: dict[tuple[str, int], tuple[float | None, str]] = {
    ("DgRT6AkHCbM", 0): (None, "+1.75R is the TradeLocker 'Today Total P&L'; Texaris page shows 5 closes that day"),
    ("Kb9OQS_s9wI", 1): (None, "size of the first-attempt loss is not stated"),
}

_EXIT_FALLBACK = ("exit", "exit_price", "result_our_estimate")


def _result_text(trade: dict) -> str:
    """Result fields; exit description and our estimate are a fallback when they are all empty."""
    text = " | ".join(s for k in RESULT_FIELDS for s in _strings(trade.get(k)) if s.strip())
    if not any(_strings(trade.get(k)) for k in RESULT_FIELDS[1:]):
        text = " | ".join([text] + [s for k in _EXIT_FALLBACK for s in _strings(trade.get(k))])
    return text.strip(" |")


def outcome(trade: dict) -> str:
    """'win' | 'be' | 'loss' | 'null' from the result fields of the notes.

    'win' includes partial fixes with the rest at BE (net positive by his words);
    'be' includes BE exits with a few USD either way; 'loss' includes losses below 1R.
    """
    text = _result_text(trade).strip()
    if not text or text.lower() in {"null", "none"} or re.match(r"null\b", text, re.IGNORECASE):
        return "null"
    rv = trade.get("result_R")
    if isinstance(rv, (int, float)) and not isinstance(rv, bool) and not text.lower().startswith("null"):
        return "win" if rv > 0.05 else "loss" if rv < -0.05 else "be"
    clean = _HYPO.sub(" ", text)
    # The 'result' field (when present) leads; label and quotes are context.
    head = _HYPO.sub(" ", " | ".join(_strings(trade.get("result")))) or clean
    head = re.sub(r"^[\s'\"(]+", "", head).strip()
    if (_BE_HEAD.search(head) or _NO_PROFIT.search(head)) and not _PART.search(head):
        return "be"
    if head.lower().startswith("null") and not _WIN.search(clean):
        return "null"
    if _OPEN_END.search(clean) and not _PART.search(clean):
        return "null"
    if (_LOSS.search(clean) or _NEG_R.search(clean)) and not _BE.search(clean):
        return "loss"
    if _NO_PROFIT.search(clean) and not _PART.search(clean):
        return "be"
    if _WIN.search(clean):
        return "win"
    if _BE.search(clean):
        return "be"
    if _LOSS.search(clean) or _NEG_R.search(clean):
        return "loss"
    return "null"


def r_said(trade: dict, cls: str) -> float | None:
    """R from the notes: numeric result_R, an explicit 'xR' token, BE -> 0, -1R stop -> -1.

    Hypothetical numbers of the note writer (MFE, 'below 1R', 'would be hit', estimates)
    and day totals are skipped; a token with the wrong sign for the class is ignored.
    """
    if cls == "null":
        return None
    v = trade.get("result_R")
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if cls == "be":
        return 0.0
    texts = [v] if isinstance(v, str) else []
    texts += [s for k in ("result", "result_his_words", "result_said") for s in _strings(trade.get(k))]
    for t in texts:
        if re.search(r"partial|total null|remain|rest null|estimate|\bif\b|today total|day total|daily total", t, re.IGNORECASE):
            continue
        m = _R_TOKEN.search(_HYPO.sub(" ", t))
        if m:
            num = m.group(1).replace(",", ".").replace("−", "-").lstrip("~≈")
            try:
                val = float(num)
            except ValueError:
                continue
            if (cls == "win" and val > 0) or (cls == "loss" and val < 0):
                return val
    rt = _result_text(trade)
    if cls == "loss" and _LOSS.search(rt) and re.search(r"[-−]1(?:\.0)?\s*R\b|stopped out|stop hit|стоп", rt, re.IGNORECASE):
        return -1.0
    return None


def price(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    if isinstance(raw, str):
        s = raw.strip().replace("\u202f", "").replace("\u00a0", "")
        s = re.sub(r"(?<=\d) (?=\d{3}\b)", "", s)
        if _NUM.match(s):
            return float(s.replace("−", "-"))
    return None


def has_full_prices(trade: dict) -> bool:
    entry = price(trade.get("entry_price", trade.get("entry")))
    stop = price(trade.get("stop"))
    ex = trade.get("exit_price")
    if ex is None and isinstance(trade.get("exit"), dict):
        ex = trade["exit"].get("price")
    return entry is not None and stop is not None and price(ex) is not None


def md_sections(text: str) -> dict[str, str]:
    """Split a short stream note into 'rules' and 'factors' section texts."""
    out = {"rules": "", "factors": ""}
    for block in re.split(r"(?m)^## ", text)[1:]:
        head, _, body = block.partition("\n")
        if "равил" in head:
            out["rules"] += body
        elif "актор" in head:
            out["factors"] += body
    return out


# Assumed R ranges for trades whose R the notes do not give (sensitivity, not an estimate).
FILL_RANGES: dict[str, tuple[float, float]] = {"win": (0.5, 1.2), "loss": (-1.0, -0.1), "null": (-0.3, 0.0)}


def median(xs: list[float]) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2


def r_range(rows: list[dict], fill: dict[str, tuple[float, float]] = FILL_RANGES) -> tuple[float, float] | None:
    """Mean R over all rows with missing R filled by the low / high end of `fill` per class.

    Descriptive sensitivity: the R the notes record is not a random sample (BE and stops
    nearly always carry R, wins rarely do), so no confidence interval is computed.
    """
    if not rows:
        return None
    lo = hi = 0.0
    for t in rows:
        r = t["r_said"]
        a, b = (r, r) if r is not None else fill.get(t["outcome"], fill["null"])
        lo += a
        hi += b
    return lo / len(rows), hi / len(rows)


def idea_ids(trades: list[dict], window_min: int = 10) -> list[str]:
    """Group trades of one stream, asset and side whose entry times are within window_min.

    Parallel legs of one idea on two accounts count once. Trades without a parsed entry
    time stay separate, so the count is an upper bound on independent ideas.
    """
    ids: list[str] = []
    anchors: list[tuple[str, str | None, str | None, int, str]] = []
    for t in trades:
        m = t["_entry_min"]
        hit = None
        if m is not None:
            for sid, asset, side, am, iid in anchors:
                if (sid, asset, side) == (t["stream"], t["asset"], t["side"]) and abs(am - m) <= window_min:
                    hit = iid
                    break
        if hit is None:
            hit = f"{t['stream']}#{t['i']}"
            if m is not None:
                anchors.append((t["stream"], t["asset"], t["side"], m, hit))
        ids.append(hit)
    return ids


def rollup(notes_by_id: dict[str, dict], md_by_id: dict[str, str]) -> dict:
    """Pure aggregation over parsed notes (id -> notes dict) and md texts."""
    trades: list[dict] = []
    for sid in sorted(notes_by_id):
        lt = notes_by_id[sid].get("live_trades")
        for i, t in enumerate(lt if isinstance(lt, list) else []):
            if not isinstance(t, dict):
                continue
            cls = outcome(t)
            override = OUTCOME_OVERRIDES.get((sid, i))
            if override:
                cls = override[0]
            r = r_said(t, cls)
            if (sid, i) in R_OVERRIDES:
                r = R_OVERRIDES[(sid, i)][0]
            text = " ".join(_strings(t))
            trades.append(
                {
                    "stream": sid,
                    "i": i,
                    "asset": norm_asset(t.get("asset")),
                    "side": norm_side(t.get("side")),
                    "opened_live": opened_live(t),
                    "opened_live_raw": opened_live_raw(t),
                    "announced": announced(t),
                    "outcome": cls,
                    "overridden": bool(override) or (sid, i) in R_OVERRIDES,
                    "r_said": r,
                    "account": account(t),
                    "demo_mentioned": bool(_DEMO.search(text)),
                    "full_prices": has_full_prices(t),
                    "entry_time_utc": t.get("entry_time_utc") or t.get("entry_utc"),
                    "result_text": _result_text(t)[:240],
                    "_entry_min": entry_minute(t),
                    "_text": text,
                    # Trade text without result / exit fields: for rule-word counts.
                    "_ctx": " ".join(_strings({k: v for k, v in t.items() if not k.lower().startswith(("result", "exit", "label"))})),
                }
            )
    for t, iid in zip(trades, idea_ids(trades), strict=True):
        t["idea"] = iid
    live = [t for t in trades if t["opened_live"] == "yes"]

    def stats(rows: list[dict]) -> dict:
        rs = [t["r_said"] for t in rows if t["r_said"] is not None]
        oc = Counter(t["outcome"] for t in rows)
        known = oc["win"] + oc["be"] + oc["loss"]
        ann = Counter(t["announced"] for t in rows)
        n_r_by = {c: sum(1 for t in rows if t["outcome"] == c and t["r_said"] is not None) for c in ("win", "be", "loss", "null")}
        win_rs = [t["r_said"] for t in rows if t["outcome"] == "win" and t["r_said"] is not None]
        rng = r_range(rows)
        return {
            "n": len(rows),
            "n_ideas": len({t["idea"] for t in rows}),
            "n_streams": len({t["stream"] for t in rows}),
            "outcomes": dict(oc),
            "win_share_of_known": round(oc["win"] / known, 3) if known else None,
            "be_share_of_known": round(oc["be"] / known, 3) if known else None,
            "loss_full_stop": sum(1 for t in rows if t["outcome"] == "loss" and t["r_said"] == -1.0),
            "loss_other": sum(1 for t in rows if t["outcome"] == "loss" and t["r_said"] != -1.0),
            "announced": dict(ann),
            "n_r_said": len(rs),
            "n_r_said_by_outcome": n_r_by,
            "n_r_streams": len({t["stream"] for t in rows if t["r_said"] is not None}),
            # Descriptive only: R is recorded for nearly all BE / stops and few wins.
            "mean_r_said_descriptive": None if not rs else round(sum(rs) / len(rs), 3),
            "median_r_wins_with_r": None if not win_rs else round(median(win_rs), 3),
            "mean_r_range_filled": None if rng is None else [round(rng[0], 3), round(rng[1], 3)],
            "accounts": dict(Counter(t["account"] for t in rows)),
            "n_demo_mentioned": sum(t["demo_mentioned"] for t in rows),
            "n_full_prices": sum(t["full_prices"] for t in rows),
        }

    by_group: dict[str, list[dict]] = defaultdict(list)
    for t in live:
        by_group[f"{t['asset']}/{t['side']}"].append(t)

    rules_out = []
    for key, section, _ in RULES:
        rx = _COMPILED[key]
        rule_streams, factor_streams, viol_streams = set(), set(), set()
        examples: list[str] = []
        violations: list[str] = []
        for sid, notes in notes_by_id.items():
            for it in _items(notes, RULE_KEYS):
                txt = item_text(it)
                if rx.search(txt):
                    rule_streams.add(sid)
                    if len(examples) < 2:
                        examples.append(f"{sid} [{item_time(it) or 'null'}] {txt[:140]}")
            for it in _items(notes, FACTOR_KEYS):
                if rx.search(item_text(it)):
                    factor_streams.add(sid)
            divs = _items(notes, DIVERGENCE_KEYS)
            divs += [it for it in _items(notes, ("stated_rules",)) if isinstance(it, dict) and it.get("followed") is False]
            for it in divs:
                txt = item_text(it)
                if rx.search(txt):
                    viol_streams.add(sid)
                    if len(violations) < 2:
                        violations.append(f"{sid} [{item_time(it) or 'null'}] {txt[:140]}")
        for sid, md in md_by_id.items():
            sec = md_sections(md)
            if rx.search(sec["rules"]):
                rule_streams.add(sid)
            if rx.search(sec["factors"]):
                factor_streams.add(sid)
        rules_out.append(
            {
                "rule": key,
                "section": section,
                "streams_rule": len(rule_streams),
                "streams_factor": len(factor_streams),
                "streams_any": len(rule_streams | factor_streams),
                # Word match in the trade note outside result / exit / label fields; not rule use.
                "live_trades_word_outside_result": sum(1 for t in live if rx.search(t["_ctx"])),
                "streams_divergence": len(viol_streams),
                "examples": examples,
                "divergence_examples": violations,
            }
        )

    for t in trades:
        for k in ("_text", "_ctx", "_entry_min"):
            t.pop(k)
    return {
        "n_streams_notes": len(notes_by_id),
        "n_streams_md": len(md_by_id),
        "n_streams_with_live_trades_key": sum(isinstance(n.get("live_trades"), list) for n in notes_by_id.values()),
        "trade_rows": len(trades),
        "opened_live": dict(Counter(t["opened_live"] for t in trades)),
        "opened_live_unknown_why": dict(Counter(t["opened_live_raw"] for t in trades if t["opened_live"] == "unknown")),
        "fill_ranges": {k: list(v) for k, v in FILL_RANGES.items()},
        "live": stats(live),
        "uncertain_live": stats([t for t in trades if t["opened_live"] == "uncertain"]),
        # Early batches did not record opened_on_stream; their list is still named live_trades.
        "live_or_unknown": stats([t for t in trades if t["opened_live"] in ("yes", "unknown")]),
        "by_side": {s: stats([t for t in live if t["side"] == s]) for s in ("long", "short", None)},
        "by_asset_side": {g: stats(rows) for g, rows in sorted(by_group.items(), key=lambda kv: -len(kv[1]))},
        "rules": rules_out,
        "trades": trades,
    }


def load(streams_dir: Path, md_dir: Path) -> tuple[dict[str, dict], dict[str, str]]:
    notes = {}
    for p in sorted(streams_dir.glob("*/notes.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            notes[p.parent.name] = d
    md = {}
    for p in sorted(md_dir.glob("*.md")):
        if re.match(r"\d{4}-\d{2}-\d{2}-", p.name):
            md[p.stem[11:]] = p.read_text(encoding="utf-8")
    return notes, md


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--streams-dir", type=Path, default=DEFAULT_STREAMS)
    ap.add_argument("--md-dir", type=Path, default=DEFAULT_MD)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    notes, md = load(a.streams_dir, a.md_dir)
    res = rollup(notes, md)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(
        f"streams notes={res['n_streams_notes']} md={res['n_streams_md']} trade_rows={res['trade_rows']} "
        f"opened_live={res['opened_live']} unknown_why={res['opened_live_unknown_why']}"
    )
    for name in ("live", "uncertain_live", "live_or_unknown"):
        print(name, json.dumps(res[name], ensure_ascii=False))
    for s, st in res["by_side"].items():
        print("side", s, json.dumps(st, ensure_ascii=False))
    print("asset/side            n ideas  win/be/loss/null  ann y/at/n/?  meanR_descr(nR)  range")
    for g, st in list(res["by_asset_side"].items())[:15]:
        oc = st["outcomes"]
        an = st["announced"]
        print(
            f"{g:20s} {st['n']:3d} {st['n_ideas']:5d}  {oc.get('win', 0)}/{oc.get('be', 0)}/{oc.get('loss', 0)}/{oc.get('null', 0)}"
            f"  {an.get('yes', 0)}/{an.get('at_entry', 0)}/{an.get('no', 0)}/{an.get('uncertain', 0) + an.get('unknown', 0)}"
            f"  {st['mean_r_said_descriptive']}({st['n_r_said']})  {st['mean_r_range_filled']}"
        )
    print("rule                     sect        rule fact any  words div")
    for r in res["rules"]:
        print(
            f"{r['rule']:24s} {r['section']:10s} {r['streams_rule']:4d} {r['streams_factor']:4d} {r['streams_any']:4d}"
            f"  {r['live_trades_word_outside_result']:5d} {r['streams_divergence']:3d}"
        )
    print(f"wrote {a.out}")


if __name__ == "__main__":
    main()
