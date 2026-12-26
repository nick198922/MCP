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
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

DEFAULT_STREAMS = Path.home() / ".cache/tradedesk-agents/savage/streams"
DEFAULT_MD = Path(__file__).resolve().parent.parent / "docs/library/savage-streams"

# Keys under which different batches stored rules, factors and divergences.
RULE_KEYS = ("rules_stated", "rules_said", "rules", "stated_rules")
FACTOR_KEYS = ("factors", "new_factors", "factors_glossary_hits", "factors_mentioned", "known_factors_restated")
# First archive batch (v1 rule tables); rows after it are the second batch.
V1_ROWS = 112
DIVERGENCE_KEYS = ("words_vs_actions", "divergences", "divergence")
TEXT_FIELDS = ("rule", "factor", "f", "text", "quote", "what", "note", "claim", "where")
TIME_FIELDS = ("t", "ts", "time", "video", "time_video")
RESULT_FIELDS = ("label", "result", "result_R", "result_his_words", "result_said")
# Result fields of the second batch (rows 113+): his Notion journal, our 1m reconstruction
# ('UM: ...'), a lowercase numeric 'result_r'. Appended after the v1 fields, so the v1 rows
# (which do not carry them) classify exactly as before.
RESULT_FIELDS_V2 = ("outcome", "result_notion", "notion", "result_r", "result_basis", "result_on_stream", "result_note")
ASSET_KEYS = ("asset", "symbol", "instrument")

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
# Words at the fill are not an announcement before it (second batch: 'yes, in the moment', 'said while entering').
_AT_ENTRY = re.compile(
    r"at the moment|in the moment|at (?:the )?entry|at the fill|during the entry|while entering|same breath|said while"
    r"|on entering|as he (?:entered|opened|filled)|seconds before|\b\d+(?:\s*-\s*\d+)?\s?s before",
    re.IGNORECASE,
)
# A quoted basis in the past tense of the fill ('Я открыл позицию', 'Позицию открыл', 'зажал') was said after it.
_FILLED_QUOTE = re.compile(r"открыл|зажал|відкрив|\bopened\b", re.IGNORECASE)
_QUOTE_START = re.compile(r"['\"«\[(]")
_QUOTED = re.compile(r"«[^»]*»|'[^']*'|\"[^\"]*\"|“[^”]*”")


def _announce_state(s: str) -> str:
    """State of one announcement string from its lead (text before the first quote) and its first quote."""
    s = re.sub(r"^\s*\[[\d:–\-]+\]\s*", "", s.strip().strip("'\"")).lower()
    # Second-batch enum values: 'after_entry', 'at_entry', 'before_entry_condition'.
    s = re.sub(r"^([a-z]+)_([a-z_]+)\b", lambda m: m.group(0).replace("_", " "), s)
    if not s or s == "null" or re.match(r"null\b", s):
        return "unknown"
    lead = _QUOTE_START.split(s, maxsplit=1)[0]
    if s.startswith(("no", "false", "probably not", "silent")) or _AFTER.search(lead):
        return "no"
    if _AT_ENTRY.search(lead):
        return "at_entry"
    is_yes = s.startswith(("yes", "true", "before", "plan in advance", "in words before"))
    first = _QUOTED.search(s[len(lead) :])
    if is_yes and "before" not in lead and first and _FILLED_QUOTE.search(first.group(0)):
        return "no"
    return "yes" if is_yes else "uncertain"


def announced(trade: dict) -> str:
    """'yes' (before the entry) | 'at_entry' | 'no' | 'uncertain' | 'unknown'.

    Only the lead of the string (before the first quote) is read, so a quote that
    happens to contain 'after' does not flip a 'yes'; a lead with 'after' anywhere is 'no'.
    A quoted basis with the past tense of the fill ('Я открыл позицию') is 'no'. A boolean
    flag is checked against its companion note ('announcement', 'announce_note'): True with
    'said while entering' there is 'at_entry', not 'yes'.
    """
    key = next((k for k in ANNOUNCE_KEYS if k in trade), None)
    raw = trade.get(key) if key else None
    companion = " ".join(s for k, v in trade.items() if k.lower().startswith("announce") and k != key for s in _strings(v))
    if raw is False:
        return "no"
    if raw is True:
        if not companion.strip():
            return "yes"
        st = _announce_state("yes, " + companion)
        if st in ("no", "at_entry"):
            return st
        # A lead that dates the words before the fill ('setup described before the fill', '~15 min before
        # entry') stays 'yes'; otherwise our note text outside his quotes decides ('- said while entering').
        lead = _QUOTE_START.split(companion.lower(), maxsplit=1)[0]
        if "before" in lead:
            return "yes"
        return "at_entry" if _AT_ENTRY.search(_QUOTED.sub(" ", companion)) else "yes"
    if not isinstance(raw, str):
        return tri_state(raw, (), ())
    return _announce_state(raw)


_VENUES = (
    ("tradelocker", re.compile(r"trade ?locker|texaris|texas|texares|таксарис|техас", re.IGNORECASE)),
    ("bybit", re.compile(r"bybit|байбит", re.IGNORECASE)),
)
_DEMO = re.compile(r"\bdemo\b|демо", re.IGNORECASE)


def account(trade: dict) -> str:
    """Execution account named in the trade note: 'tradelocker' | 'bybit' | 'both' | 'null'.

    Chart references ('Bybit 1m traded ...') also match, so this is a rough tag.
    """
    venue_text = " ".join(_strings({k: v for k, v in trade.items() if k in ("venue", "exchange", "instrument", "symbol", "broker_panel")}))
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
    r"|\b(?:below|under|not even|less than|short of)\s+(?:a\s+)?(?:1\s*R\b|1 ?: ?1(?![\d.])|one to one)"
    # Our 1m reconstruction of an excursion: 'UM high 0.4174 at 15:00 (+0.54 R)'.
    r"|\b(?:high|low)\b[^|;()]*\(\s*[+\-−]?\d+(?:[.,]\d+)?\s*R\s*\)",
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
    # C2 (26.12): v1 rows whose second-batch fields the extended reader now sees; v1 class kept.
    ("ckS9BVIZ_SA", 1): ("null", "'result null (BE ≈0R if the BE stop was set, else open)': conditional, not a result"),
    ("pbgb_yk1Sso", 0): ("null", "'not reported'; the +1.09R is our 1m reconstruction, not his result"),
    # C2 audit of the second batch (classes checked against the result text, 26.12).
    ("Rq2w3B-6Llo", 3): ("win", "part fix ≈+1 % of deposit, remainder stopped above the entry (≈+97 USD): 'ровно плюс 1%'"),
    ("gZCaim1e8-I", 0): ("null", "'one of Notion 65 SL / 68 TP ... which one is not provable'"),
    ("2H1hrit_xh8", 0): ("be", "Notion 320 BE; 'дошло до тейка после бу' = price reached the take after the BE exit"),
    ("ADkJjkuL10o", 0): ("be", "'бушечку поставил' [1:12:01], Notion 110 XAU NY short BE; 'in profit' was a mark on air"),
    # C2 fix round (critic review 26.12): v1 rows the new 'our estimate' rule would flip; the estimate is
    # only the size there, the partial fix / profit itself is recorded (v1 class kept).
    ("_WHCl56mbXg", 1): ("win", "'#2 partial + BE': the partial is recorded; 'probably' is about which USD rows are the BE closes"),
    ("_WHCl56mbXg", 2): ("win", "≈30 ETH fixed, rest BE; only the USD size is our estimate"),
    ("e0KyONm8Bqw", 1): ("win", "'profit, 5.18 % ROI on the card'; only the USD size is our inference"),
    # Second batch: classes the rules cannot read.
    ("JHMSGeSbkbU", 0): ("win", "Notion 205 'Part fix + BE +1.2 %'; the 'second entry' clause is the journal row's own add"),
    ("cPIIS8YUzEI", 2): ("null", "note writer leaves it null: Notion 418 BE but its Profit field 0.006 contradicts the BE tag"),
    ("buDnoKVD-eM", 0): ("null", "manual exit near entry, price null; '≈ −0.3R' is our estimate, not his result"),
    # Full pass over the second batch's live wins / BE / null (C2 fix round, 26.12).
    ("4-yxtVo6LZE", 1): ("null", "'≈+3.8 % ... if #298 refers to this trade; otherwise null': conditional, not journaled"),
    ("ZT5qo5XrgcY", 0): ("be", "'BE ≈15:21 UTC, ≈0 R before fees ... partial fix not seen'"),
    ("ZT5qo5XrgcY", 1): ("null", "open at the end; 'две частичные фиксации, 2 без убытка' is a summary of all positions"),
    ("rRQ5y5y-_AU", 3): ("be", "Notion 102 EUR NY long BE; the +0.87 R is our proxy excursion"),
    ("Rq2w3B-6Llo", 0): ("null", "open at the end at BE, no Notion row: an unrealised mark (v1 rule 'open at the end')"),
    ("Rq2w3B-6Llo", 1): ("null", "open at the end at BE, no Notion row: an unrealised mark (v1 rule 'open at the end')"),
    ("w1l3tukvb00", 0): ("null", "open at the end; 'Notion 199 BE fits, but ... the link is not proven'"),
    ("TfQEkyl2tok", 0): ("null", "no Notion row; '≈0' is what a BE stop 'would have' done on our 1m reconstruction"),
    ("09kAAUEjG18", 0): ("null", "BE only from our 1m reconstruction after the stream; Notion 416 SL is an off-air re-entry"),
    ("WMSTgHuEifk", 4): ("win", "closed by hand with GER and SPX: 'тремя позициями шорт ... давали плюс 2%' [1:19:28]"),
    # Critic reviews 26.12 (item 11) and 22.12 (remainder 13), checked against the md and notes.json.
    ("Ta-0kzhZ1YU", 2): ("win", "'перезаход, стоп отбил с плюсом', closed in plus before 16:38; the 'combined row SL' is #1's Notion 336"),
    ("vUpUdROpbjU", 1): ("win", "'по 90% каждой зафиксировал' [56:45]: notes 'confirms two positions', md 'ведення — те саме'"),
    # Critic review 26.12 (fixes 2), item 1: the '-> BE (inference)' arrow is ours, but the journal says BE too.
    ("Z_sK-BC9hs0", 2): (
        "be",
        "Notion 299 BE, note 'два бу, потом перезашел все-таки и забрал': the two BEs are the two on-air ALICE "
        "entries (#1 and this re-entry, 'чуточку выше получилось зайти' [1:21:21]); the profitable third entry "
        "was after the stream (Target 1 0.12171 never hit, Bybit low 0.12212; BE stop 0.12586 taken at 18:52)",
    ),
}
# R from the notes that is not the R of this trade -> replaced (None = unknown).
R_OVERRIDES: dict[tuple[str, int], tuple[float | None, str]] = {
    ("DgRT6AkHCbM", 0): (None, "+1.75R is the TradeLocker 'Today Total P&L'; Texaris page shows 5 closes that day"),
    ("Kb9OQS_s9wI", 1): (None, "size of the first-attempt loss is not stated"),
    ("xQ6SIolfKFI", 0): (None, "result_r 1.49 is our estimate for fix 1 (md: 'результат, наша оцінка'), not his words"),
}

_EXIT_FALLBACK = ("exit", "exit_price", "result_our_estimate")

# Second batch: his Notion journal writes results as tags ('SL -0.5 %', 'Notion 410 'Part fix' +0.4 %',
# '13 EUR NY Short SL −0.5 % rr 2.8', 'BE (row 167)') and our notes end with '-> SL'. A tag is read when
# it follows 'Notion N', an arrow, or is followed by a signed percent / '(row|Notion'. Case-sensitive.
_TAG = r"(?P<tag>SL|TP|BE|БУ|[Pp]art ?fix)"
_NOTION_TAG = re.compile(
    r"(?:->|→)\s*(?:Notion\s*\d*\s*)?'?" + _TAG + r"\b"
    r"|Notion\s*(?:row\s*)?\d+\s*[:(]?\s*'?" + _TAG.replace("tag", "tag2") + r"\b"
    r"|(?<![\w'])" + _TAG.replace("tag", "tag3") + r"\b'?(?:\s*,\s*BE)?'?\s*(?:,\s*)?(?:[+\-−]\s?\d+(?:[.,]\d+)?\s?%|\((?:row|Notion))"
    r"|(?:^|\|\s*)'?" + _TAG.replace("tag", "tag4") + r"\s*[:,]\s*Notion"
)
# Result built only from our 1m reconstruction after he stopped talking about the trade:
# like v1's 'open at the end of the recording', this is unknown unless his journal has a tag.
_UM_LEAD = re.compile(
    r"^\s*(?:on air\s+)?UM\b|^\s*after the stream\b[^|]{0,30}?\b(?:UM|Bybit|Binance|proxy)\b|^\s*proxy\b",
    re.IGNORECASE,
)
_TAG_CLASS = {"SL": "loss", "TP": "win", "BE": "be", "БУ": "be"}
_T1 = re.compile(r"\bT1\b(?! (?:2[\d.]|not|never|\d))|\bTarget 1\b(?! (?:not|never))|первый таргет|первом таргете")
# Partial fixes said in other words in the second batch ('75 % fixed on air', 'Я по 75% посрезал');
# a negation before the verb ('ничего не зафиксировал', 'nothing fixed') is not a fix.
_FIXED = re.compile(
    r"(?<!not )(?<!nothing )\b\d{2} ?% fixed|(?<!not )(?<!nothing )\bfixed \d{2} ?%|(?<!не )(?<!ни )посрезал"
    r"|(?<!не )(?<!ни )зафиксировал|(?<!не )(?<!ні )зафіксував",
    re.IGNORECASE,
)
# The note writer says the result cannot be settled: unknown even when a journal tag is quoted.
# Only about the outcome itself: 'mismatch with 1.4R unresolved' (the size) does not count.
_UNRESOLVED = re.compile(
    r"(?:outcome|result|class)\s+(?:is\s+|stays\s+)?unresolved|unresolved without|not provable"
    r"|cannot be (?:settled|resolved|proved)|outcome conflicting",
    re.IGNORECASE,
)
# Our estimate / reconstruction (anywhere in the text) without his journal tag and without his words.
_OUR_EST = re.compile(r"\bproxy\b|\bprobably\b|\binference\b|our (?:estimate|reconstruction)|not mentioned again", re.IGNORECASE)
# A negated fix ('ничего не зафиксировал', 'nothing fixed') is removed before the win words are read.
_NEG_FIX = re.compile(
    r"(?:ничего\s+)?\bне\s+(?:за)?фикс\w*|(?:нічого\s+)?\bне\s+зафікс\w*|nothing (?:fixed|taken)|\bno (?:part ?fix|partial)\w*",
    re.IGNORECASE,
)
# His own words: a quote in Cyrillic or a video timestamp.
_HIS_WORDS = re.compile(r"[«'\"‘“][^'\"«»‘’“”]{0,80}[а-яёіїє][^'\"«»‘’“”]{0,200}['\"»’”]|\[\d{1,2}:\d{2}", re.IGNORECASE)
# A partial fix / T1 next to a BE tag that is not a fix of this trade (a plan, another entry).
_PART_OTHER = re.compile(
    r"consider|re-?entry|(?:second|third|another|other|next) entry|\bplann?ed\b|intend|wanted|\bno part|without part"
    r"|\bnear\b|not reached|missed|возле|\bpart of\b|\bне\s+\w*фикс|ничего не|nothing (?:fixed|taken)|\bno fix",
    re.IGNORECASE,
)
# A clause of the result text: journal rows and our notes separate them with '|', ';' or ' — '.
_CLAUSE = re.compile(r"\s*(?:\||;|\s[—–]\s)\s*")
# A row of his journal ('(row 163)', 'rr 2.8', '11 XAU NY Long SL ...', 'Notion 274').
_JOURNAL_ROW = re.compile(r"\(row \d+|\brow \d+\b|\brr \d|\b\d{1,3} [A-Z]{3} (?:NY|LDN|London|Asia)\b|\bNotion\s*(?:row\s*)?\d+")
_NO_ROW = re.compile(r"\bno (?:own )?Notion row\b|not in Notion|no Notion (?:entry|record)", re.IGNORECASE)


# The note writer marks his own conclusion as ours ('-> BE (inference)', '-> BE (our check, not his words)').
_INFERRED = re.compile(r"\binference\b|\bour check\b|\bnot his words\b", re.IGNORECASE)


def _clause_at(text: str, pos: int) -> str:
    """The clause of the result text (split by _CLAUSE) that contains position pos."""
    start, end = 0, len(text)
    for c in _CLAUSE.finditer(text):
        if c.end() <= pos:
            start = c.end()
        elif c.start() >= pos:
            end = c.start()
            break
    return text[start:end]


def _tag_hits(text: str) -> list[tuple[str, bool, bool]]:
    """(class, ours, inferred) for each journal tag / arrow conclusion, in text order.

    ours: our notes' arrow ('-> BE') without 'Notion N' after it, i.e. not a row of his journal;
    inferred: ours, and its clause marks it as our inference (critic review 26.12, item 12).
    """
    hits = []
    for m in _NOTION_TAG.finditer(text):
        tag = next(g for g in m.groups() if g)
        ours = m.group("tag") is not None and "Notion" not in m.group(0)
        inferred = ours and bool(_INFERRED.search(_clause_at(text, m.start())))
        hits.append((_TAG_CLASS.get(tag, "win"), ours, inferred))
    return hits


def notion_tag(text: str, *, journal_only: bool = False, skip_inferred: bool = False) -> str | None:
    """Class from the first journal tag / arrow conclusion in the text, else None.

    journal_only: skip our own arrows ('-> BE' without 'Notion N'); skip_inferred: skip our arrows
    marked as inference.
    """
    for cls, ours, inferred in _tag_hits(text):
        if (journal_only and ours) or (skip_inferred and inferred):
            continue
        return cls
    return None


def _present(v: Any) -> bool:
    """A second-batch field with content ('none (no row)', 'null', 'n/a' and a bare number count as empty).

    A bare number in 'notion' is a journal row id (274), not a result: the exit field then holds the tag.
    """
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return False
    s = " ".join(_strings(v)).strip()
    return bool(s) and not re.match(r"(?:none|null|n/a)\b", s, re.IGNORECASE) and not _NUM.match(s)


def _result_text(trade: dict) -> str:
    """Result fields; exit description and our estimate are a fallback when they are all empty."""
    parts = [s for k in RESULT_FIELDS for s in _strings(trade.get(k)) if s.strip()]
    has_v1 = any(_strings(trade.get(k)) for k in RESULT_FIELDS[1:])
    # Second-batch fields are read only when no v1 result field exists (v1 rows keep their class).
    v2 = [] if has_v1 else [k for k in RESULT_FIELDS_V2 if _present(trade.get(k))]
    parts += [s for k in v2 for s in _strings(trade.get(k)) if s.strip()]
    # A numeric result_r is kept (the class then follows its sign), but it does not block the exit fallback.
    rnum = [] if has_v1 or "result_r" in v2 or price(trade.get("result_r")) is None else [str(trade["result_r"])]
    text = " | ".join(parts + rnum)
    if not has_v1 and not v2:
        text = " | ".join([text] + [s for k in _EXIT_FALLBACK for s in _strings(trade.get(k))])
    return text.strip(" |")


def _num_r(trade: dict) -> float | None:
    """Numeric result_R (v1), or the second batch's 'result_r' when it is a plain number string."""
    v = trade.get("result_R")
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    has_v1 = any(_strings(trade.get(k)) for k in RESULT_FIELDS[1:])
    if not has_v1 and isinstance(trade.get("result_r"), (str, int, float)):
        return price(trade["result_r"])
    return None


def result_source(trade: dict) -> str:
    """Where the result comes from: 'journal' (his Notion tag or journal row) | 'um' (our 1m reconstruction) | 'words'.

    'no Notion row' is not a journal source; a journal row without the word Notion ('(row 163)', 'rr 2.8') is.
    Our own arrow conclusion ('-> BE') is not his journal either.
    """
    text = _result_text(trade)
    probe = _NO_ROW.sub(" ", text)
    if notion_tag(probe, journal_only=True) or _JOURNAL_ROW.search(probe):
        return "journal"
    if re.match(r"\s*(?:on air\s+|after the stream:?\s+)?UM\b", text) or re.search(r"\bon UM\b", text):
        return "um"
    return "words"


def outcome(trade: dict) -> str:
    """'win' | 'be' | 'loss' | 'null' from the result fields of the notes.

    'win' includes partial fixes with the rest at BE (net positive by his words);
    'be' includes BE exits with a few USD either way; 'loss' includes losses below 1R.
    """
    text = _result_text(trade).strip()
    # The note writer's own 'unresolved' / 'not provable' beats a quoted journal tag.
    if _UNRESOLVED.search(text):
        return "null"
    # Journal tags are read on the raw text and before the 'null ...' lead: 'null on the stream;
    # Notion 248 Part fix +0.7 %' has a result, and an 'MFE ...' clause must not hide '-> Notion 315 SL'.
    # Our arrow marked as inference is our reconstruction, not a result (critic review 26.12, item 12).
    tag = notion_tag(text, skip_inferred=True)
    inferred_only = tag is None and any(h[2] for h in _tag_hits(text))
    # A BE tag next to a partial fix / target 1 of this trade is the remainder ('T1 + BE'): v1 logic
    # decides. A clause that speaks of another entry, a fix only considered, a target only neared, or
    # a negated fix does not cancel the BE (critic C2: '-> BE; re-entry ... row 128 Part fix').
    clauses = _CLAUSE.split(_HYPO.sub(" ", text))
    if tag == "be" and any((_PART.search(c) or _T1.search(c)) and not _PART_OTHER.search(c) for c in clauses):
        return "win"
    if tag:
        return tag
    if inferred_only:
        return "null"
    # 'T1 + BE' without a journal tag: the remainder after target 1 (v1 definition: a win).
    if any(_T1.search(c) and _BE.search(c) and not _PART_OTHER.search(c) for c in clauses):
        return "win"
    if not text or text.lower() in {"null", "none"} or re.match(r"null\b", text, re.IGNORECASE):
        return "null"
    rv = _num_r(trade)
    if rv is not None and not text.lower().startswith("null"):
        return "win" if rv > 0.05 else "loss" if rv < -0.05 else "be"
    clean = _NEG_FIX.sub(" ", _HYPO.sub(" ", text))
    if notion_tag(text) is None and (_UM_LEAD.match(text) or (_OUR_EST.search(clean) and not _HIS_WORDS.search(clean))):
        return "null"
    if _FIXED.search(clean) and not _LOSS.search(clean):
        return "win"
    # The 'result' field (when present) leads; label and quotes are context.
    head = _NEG_FIX.sub(" ", _HYPO.sub(" ", " | ".join(_strings(trade.get("result"))))) or clean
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
    num = _num_r(trade)
    if num is not None:
        return num
    v = trade.get("result_R")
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


# Periods by stream date (YYYY-MM-DD); 'old' June-September 2025 vs calendar 2026 is the
# comparison asked for in item C2 (the year 2025 is the quant's choice: the card gives no year).
# Bounds are inclusive month prefixes; no separate registration commit was made (descriptive item).
ERAS: tuple[tuple[str, str, str], ...] = (
    ("2025-02..05", "2025-02", "2025-05"),
    ("2025-06..09", "2025-06", "2025-09"),
    ("2025-10..12", "2025-10", "2025-12"),
    ("2026-01..06", "2026-01", "2026-06"),
    ("2026-07..12", "2026-07", "2026-12"),
)
COMPARE_OLD = ("2025-06..09",)
COMPARE_NEW = ("2026-01..06", "2026-07..12")

# Tools named anywhere in a stream's notes or md (share of streams per period; a mention, not use).
TOOLS: list[tuple[str, str]] = [
    ("coinglass", r"coin ?glass|legend|крупн\w+ заявк|order book pressure"),
    ("mmt", r"\bMMT\b"),
    ("kiyotaka", r"kiyotaka"),
    ("cryptocode", r"crypto ?code"),
    ("clusters_footprint", r"atas|exocharts|clusterbtc|procluster|mobchart|footprint|кластер"),
    ("liquidation_maps", r"imchart|hyblock|liquidation (?:map|heatmap)|карт\w* ліквідац|карт\w* ликвидац"),
    ("margin_loans", r"korgi|margin ?data|borrow monitor|margin monitor|займ|позик"),
    ("etf_flows", r"sosovalue|\bETF\b|IBIT"),
    ("tradfi_charts", r"\bQQQ\b|\bSPY\b|\bSPX\b|S&P|nasdaq|\bCME\b|\bDXY\b|NAS100|US500|GER40|\bXAU\b|золот|gold"),
    ("news_calendar", r"forex ?factory|cryptopanic|календар"),
    ("tradingview_profile", r"\bVRVP\b|\bVWAP\b|volume profile|профіл\w* обсяг|профил\w* объ"),
    ("notion_journal", r"notion"),
    ("tradelocker", r"trade ?locker|texaris"),
    ("bybit", r"bybit|байбит"),
    # Not the bare stem 'проп': it matches 'пропущено / пропуск / пропустив' (critic C2, 26.12).
    (
        "prop_firms",
        r"\bCFT\b|for ?traders|brightfunded|hedgehog|\bпроп(?:и|ів|ах|ом|ова|ові|і|у|а|ы|ов|е)?\b|проп-?(?:фірм|фирм|рахун|счет|счёт|акаунт|аккаунт)"
        r"|prop ?firm|prop account|\bPROP\b",
    ),
]
_TOOLS_RX = {k: re.compile(p, re.IGNORECASE) for k, p in TOOLS}


def era_of(date: Any) -> str | None:
    """Period label for a stream date 'YYYY-MM-DD...' (None if missing or outside ERAS)."""
    if not isinstance(date, str) or not re.match(r"\d{4}-\d{2}", date):
        return None
    ym = date[:7]
    return next((name for name, lo, hi in ERAS if lo <= ym <= hi), None)


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """Wilson score interval for a binomial share k/n (ignores clustering by stream)."""
    if n <= 0:
        return None
    p = k / n
    den = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / den
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / den
    return max(0.0, mid - half), min(1.0, mid + half)


def cluster_boot_share(rows: list[tuple[str, bool]], reps: int = 2000, seed: int = 7) -> tuple[float, float] | None:
    """95 % percentile CI of a share, resampling whole streams (rows = (stream, hit)).

    Trades of one stream share the market and the author's mood, so the trade-level
    Wilson interval is too narrow; this one keeps the within-stream correlation.
    """
    import random

    by: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for sid, hit in rows:
        by[sid][0] += int(hit)
        by[sid][1] += 1
    groups = list(by.values())
    if len(groups) < 2:
        return None
    rng = random.Random(seed)
    shares = []
    for _ in range(reps):
        k = n = 0
        for _ in groups:
            g = groups[rng.randrange(len(groups))]
            k += g[0]
            n += g[1]
        shares.append(k / n)
    shares.sort()
    return shares[int(0.025 * reps)], shares[min(reps - 1, int(0.975 * reps))]


def share_block(rows: list[dict], key: str, hit: tuple[str, ...], known: tuple[str, ...]) -> dict:
    """k / n of rows whose `key` is in `hit` among those in `known`, with Wilson and cluster CIs."""
    kn = [t for t in rows if t[key] in known]
    k = sum(1 for t in kn if t[key] in hit)
    w = wilson(k, len(kn))
    cb = cluster_boot_share([(t["stream"], t[key] in hit) for t in kn])
    return {
        "k": k,
        "n": len(kn),
        "share": round(k / len(kn), 3) if kn else None,
        "wilson95": None if w is None else [round(w[0], 3), round(w[1], 3)],
        "cluster95": None if cb is None else [round(cb[0], 3), round(cb[1], 3)],
    }


def era_block(rows: list[dict]) -> dict:
    oc = Counter(t["outcome"] for t in rows)
    return {
        "n": len(rows),
        "n_ideas": len({t["idea"] for t in rows}),
        "n_streams": len({t["stream"] for t in rows}),
        "outcomes": {c: oc.get(c, 0) for c in ("win", "be", "loss", "null")},
        "win_of_known": share_block(rows, "outcome", ("win",), ("win", "be", "loss")),
        "loss_of_known": share_block(rows, "outcome", ("loss",), ("win", "be", "loss")),
        "announced_before_of_known": share_block(rows, "announced", ("yes",), ("yes", "at_entry", "no")),
        "announced_counts": dict(Counter(t["announced"] for t in rows)),
        "sources": dict(Counter(t["source"] for t in rows)),
        "n_r_said": sum(1 for t in rows if t["r_said"] is not None),
        "median_r_wins_with_r": median([t["r_said"] for t in rows if t["outcome"] == "win" and t["r_said"] is not None]),
        "long_share": round(sum(t["side"] == "long" for t in rows) / len(rows), 3) if rows else None,
        "btc_share": round(sum(t["asset"] == "BTC" for t in rows) / len(rows), 3) if rows else None,
        "accounts": dict(Counter(t["account"] for t in rows)),
    }


def two_prop_z(k1: int, n1: int, k2: int, n2: int) -> float | None:
    """Pooled two-proportion z statistic (trade level; ignores clustering by stream)."""
    if not n1 or not n2:
        return None
    p = (k1 + k2) / (n1 + n2)
    se = (p * (1 - p) * (1 / n1 + 1 / n2)) ** 0.5
    return None if se == 0 else round((k1 / n1 - k2 / n2) / se, 2)


def cluster_share_se(rows: list[tuple[str, bool]]) -> tuple[float, float] | None:
    """Share k/n and its cluster-robust (CR1) standard error over streams (rows = (stream, hit)).

    Var = G / (G - 1) * sum_g (k_g - p * n_g)^2 / n^2, G = number of streams.
    """
    by: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for sid, hit in rows:
        by[sid][0] += int(hit)
        by[sid][1] += 1
    g = len(by)
    n = sum(v[1] for v in by.values())
    if g < 2 or not n:
        return None
    p = sum(v[0] for v in by.values()) / n
    var = g / (g - 1) * sum((k - p * m) ** 2 for k, m in by.values()) / n**2
    return p, var**0.5


def cluster_z_mde(a: list[tuple[str, bool]], b: list[tuple[str, bool]]) -> tuple[float | None, float | None]:
    """Cluster-robust z of share(a) - share(b) and the minimum detectable difference (5 % two-sided, 80 % power).

    MDE = (1.96 + 0.84) * sqrt(se_a^2 + se_b^2): a smaller true difference is likely to go unseen.
    """
    sa, sb = cluster_share_se(a), cluster_share_se(b)
    if sa is None or sb is None:
        return None, None
    se = (sa[1] ** 2 + sb[1] ** 2) ** 0.5
    if se == 0:
        return None, 0.0
    return round((sa[0] - sb[0]) / se, 2), round(2.8 * se, 3)


def trade_context(trade: dict) -> str:
    """Trade text without result / exit / label fields (v1 and second-batch result fields): for rule-word counts."""
    skip = {k.lower() for k in RESULT_FIELDS_V2}
    return " ".join(
        _strings({k: v for k, v in trade.items() if not k.lower().startswith(("result", "exit", "label")) and k.lower() not in skip})
    )


def _divergence_items(notes: dict) -> list[Any]:
    divs = _items(notes, DIVERGENCE_KEYS)
    return divs + [it for it in _items(notes, ("stated_rules",)) if isinstance(it, dict) and it.get("followed") is False]


def rule_coverage(notes_by_id: dict[str, dict], md_by_id: dict[str, str]) -> dict[str, int]:
    """Denominators of the s / f / r counters: streams whose notes record rules, factors, divergences at all.

    A stream without a factor or divergence field cannot count in that column, so a column's count
    is comparable across batches only as a share of these denominators.
    """
    ids = set(notes_by_id) | set(md_by_id)
    secs = {sid: md_sections(md) for sid, md in md_by_id.items()}

    def has(sid: str, keys: tuple[str, ...], sec: str | None) -> bool:
        if any(item_text(it).strip() for it in _items(notes_by_id.get(sid, {}), keys)):
            return True
        return bool(sec and secs.get(sid, {}).get(sec, "").strip())

    return {
        "n_streams": len(ids),
        "with_rules": sum(has(s, RULE_KEYS, "rules") for s in ids),
        "with_factors": sum(has(s, FACTOR_KEYS, "factors") for s in ids),
        "with_divergence": sum(any(item_text(it).strip() for it in _divergence_items(notes_by_id.get(s, {}))) for s in ids),
    }


def rule_counts(
    notes_by_id: dict[str, dict], md_by_id: dict[str, str], live_ctx: list[str]
) -> tuple[list[dict], dict[str, dict[str, set[str]]]]:
    """Per-rule s / f / u / r counters: streams with the topic in rules / in factors, live trades whose
    non-result text has the word (live_ctx: one trade_context per live trade), streams with the topic
    in a divergence note. Topic word search, not rule use. Also returns rule -> {'rule', 'factor'} stream sets."""
    rules_out = []
    rule_sets: dict[str, dict[str, set[str]]] = {}
    secs = {sid: md_sections(md) for sid, md in md_by_id.items()}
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
            for it in _divergence_items(notes):
                txt = item_text(it)
                if rx.search(txt):
                    viol_streams.add(sid)
                    if len(violations) < 2:
                        violations.append(f"{sid} [{item_time(it) or 'null'}] {txt[:140]}")
        for sid, sec in secs.items():
            if rx.search(sec["rules"]):
                rule_streams.add(sid)
            if rx.search(sec["factors"]):
                factor_streams.add(sid)
        rule_sets[key] = {"rule": rule_streams, "factor": factor_streams}
        rules_out.append(
            {
                "rule": key,
                "section": section,
                "streams_rule": len(rule_streams),
                "streams_factor": len(factor_streams),
                "streams_any": len(rule_streams | factor_streams),
                # Word match in the trade note outside result / exit / label fields; not rule use.
                "live_trades_word_outside_result": sum(1 for c in live_ctx if rx.search(c)),
                "streams_divergence": len(viol_streams),
                "examples": examples,
                "divergence_examples": violations,
            }
        )
    return rules_out, rule_sets


def rollup(notes_by_id: dict[str, dict], md_by_id: dict[str, str], batches: dict[str, set[str]] | None = None) -> dict:
    """Pure aggregation over parsed notes (id -> notes dict) and md texts.

    batches: optional name -> stream ids; rule counters are then also given per batch ('rules_by_batch').
    """
    trades: list[dict] = []
    era_by_stream = {sid: era_of(n.get("date")) for sid, n in notes_by_id.items()}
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
                    "era": era_by_stream[sid],
                    "source": result_source(t),
                    "asset": norm_asset(next((t[k] for k in ASSET_KEYS if t.get(k)), None)),
                    "side": norm_side(t.get("side")),
                    "opened_live": opened_live(t),
                    "opened_live_raw": opened_live_raw(t),
                    "announced": announced(t),
                    "outcome": cls,
                    "overridden": bool(override) or (sid, i) in R_OVERRIDES,
                    "r_said": r,
                    # Where R comes from: v1 'result_R', second-batch 'result_r' (mixed: his journal
                    # Profit % / Risk %, per-coin ratios, our estimates), a token in the text, BE -> 0.
                    "r_src": None
                    if r is None
                    else "override"
                    if (sid, i) in R_OVERRIDES
                    else "result_R"
                    if isinstance(t.get("result_R"), (int, float)) and not isinstance(t.get("result_R"), bool)
                    else "result_r"
                    if _num_r(t) is not None
                    else "be_zero"
                    if cls == "be"
                    else "text",
                    "account": account(t),
                    "demo_mentioned": bool(_DEMO.search(text)),
                    "full_prices": has_full_prices(t),
                    "entry_time_utc": t.get("entry_time_utc") or t.get("entry_utc"),
                    "result_text": _result_text(t)[:240],
                    "_entry_min": entry_minute(t),
                    "_text": text,
                    # Trade text without result / exit fields: for rule-word counts.
                    "_ctx": trade_context(t),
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
            "r_src_wins": dict(Counter(t["r_src"] for t in rows if t["outcome"] == "win" and t["r_said"] is not None)),
            "mean_r_range_filled": None if rng is None else [round(rng[0], 3), round(rng[1], 3)],
            "accounts": dict(Counter(t["account"] for t in rows)),
            "n_demo_mentioned": sum(t["demo_mentioned"] for t in rows),
            "n_full_prices": sum(t["full_prices"] for t in rows),
        }

    by_group: dict[str, list[dict]] = defaultdict(list)
    for t in live:
        by_group[f"{t['asset']}/{t['side']}"].append(t)

    rules_out, rule_sets = rule_counts(notes_by_id, md_by_id, [t["_ctx"] for t in live])
    rule_any = {k: v["rule"] | v["factor"] for k, v in rule_sets.items()}
    rules_batches = {}
    for name, ids in (batches or {}).items():
        sub_notes = {k: v for k, v in notes_by_id.items() if k in ids}
        sub_md = {k: v for k, v in md_by_id.items() if k in ids}
        ctx = [t["_ctx"] for t in live if t["stream"] in ids]
        rows, _ = rule_counts(sub_notes, sub_md, ctx)
        rules_batches[name] = {
            "coverage": rule_coverage(sub_notes, sub_md),
            "n_live_trades": len(ctx),
            "rules": [{k: v for k, v in r.items() if not k.endswith("examples")} for r in rows],
        }

    era_names = [e[0] for e in ERAS]
    streams_in = {e: {s for s, v in era_by_stream.items() if v == e} for e in era_names}
    live_or_unknown = [t for t in trades if t["opened_live"] in ("yes", "unknown")]
    by_era = {e: era_block([t for t in live if t["era"] == e]) for e in era_names}
    by_era_lou = {e: era_block([t for t in live_or_unknown if t["era"] == e]) for e in era_names}

    def compare(rows: list[dict]) -> dict:
        old = [t for t in rows if t["era"] in COMPARE_OLD]
        new = [t for t in rows if t["era"] in COMPARE_NEW]
        out = {"old": era_block(old), "new": era_block(new)}
        spec = {
            "win_of_known": ("outcome", ("win",), ("win", "be", "loss")),
            "loss_of_known": ("outcome", ("loss",), ("win", "be", "loss")),
            "announced_before_of_known": ("announced", ("yes",), ("yes", "at_entry", "no")),
        }
        for name, (key, hit, known) in spec.items():
            a, b = out["old"][name], out["new"][name]
            out[f"z_{name}"] = two_prop_z(a["k"], a["n"], b["k"], b["n"])
            pa = [(t["stream"], t[key] in hit) for t in old if t[key] in known]
            pb = [(t["stream"], t[key] in hit) for t in new if t[key] in known]
            out[f"z_cluster_{name}"], out[f"mde80_{name}"] = cluster_z_mde(pa, pb)
        return out

    def stream_share(ids: set[str], era: str) -> float | None:
        base = streams_in[era]
        return round(len(ids & base) / len(base), 3) if base else None

    rules_by_era = {key: {e: stream_share(ids, e) for e in era_names} for key, ids in rule_any.items()}
    # Rules field only: recorded in almost every stream of both batches, unlike factors (second batch: few).
    rules_only_by_era = {key: {e: stream_share(v["rule"], e) for e in era_names} for key, v in rule_sets.items()}
    tool_text = {
        sid: " ".join(_strings({k: v for k, v in n.items() if "tool" in k.lower()})) + " " + md_by_id.get(sid, "")
        for sid, n in notes_by_id.items()
    }
    tools_by_era = {
        key: {e: stream_share({s for s, txt in tool_text.items() if rx.search(txt)}, e) for e in era_names} for key, rx in _TOOLS_RX.items()
    }

    for t in trades:
        for k in ("_text", "_ctx", "_entry_min"):
            t.pop(k)
    return {
        "eras": {e: len(streams_in[e]) for e in era_names},
        "streams_without_era": sorted(s for s, v in era_by_stream.items() if v is None),
        "by_era_live": by_era,
        "by_era_live_or_unknown": by_era_lou,
        "compare_old_new_live": compare(live),
        "compare_old_new_live_or_unknown": compare(live_or_unknown),
        "rules_by_era_stream_share": rules_by_era,
        "rules_only_by_era_stream_share": rules_only_by_era,
        "tools_by_era_stream_share": tools_by_era,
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
        "rule_coverage": rule_coverage(notes_by_id, md_by_id),
        "rules_by_batch": rules_batches,
        "trades": trades,
    }


# --- Hand labels "rule -> trade" (item C, batch 1 on 26.12: 40 newest BTC live trades) ---
# Each label is applied / violated / unknown with a short quote or number from OUR notes
# (notes.json / docs/library/savage-streams), never from memory. The definitions and thresholds
# were set by us from his words; batch 1 has no git proof that they preceded the labels (the
# definitions, the CSV and the counts were committed together). Descriptive, not a test of an edge.
DEFAULT_LABELS = Path(__file__).resolve().parent.parent / "docs/verification/2026-12-26-savage-rule-labels-batch1.csv"
# Batch 2 (BTC live trades ranked 41..80 by stream date) reuses LABEL_RULES and the bounds unchanged;
# its registration (trade list) is docs/verification/2026-12-26-savage-rule-labels-batch2-registration.md.
DEFAULT_LABELS_BATCH2 = DEFAULT_LABELS.with_name("2026-12-26-savage-rule-labels-batch2.csv")
# Batch 3 (ranks 81..120, 29.04-10.07.2026): registered alone before labelling,
# docs/verification/2026-12-26-savage-rule-labels-batch3-registration.md.
DEFAULT_LABELS_BATCH3 = DEFAULT_LABELS.with_name("2026-12-26-savage-rule-labels-batch3.csv")
# Batch 4 (ranks 121..160, 04.04.2025-28.04.2026, first with US winter time): registered alone before
# labelling, docs/verification/2026-12-26-savage-rule-labels-batch4-registration.md.
DEFAULT_LABELS_BATCH4 = DEFAULT_LABELS.with_name("2026-12-26-savage-rule-labels-batch4.csv")
# Batch 5 (ranks 161..168, the last BTC live trades, 19.02-04.04.2025): registered alone before labelling,
# docs/verification/2026-12-26-savage-rule-labels-batch5-registration.md; labelled 27.12.
DEFAULT_LABELS_BATCH5 = DEFAULT_LABELS.with_name("2026-12-27-savage-rule-labels-batch5.csv")
DEFAULT_LABEL_FILES = (DEFAULT_LABELS, DEFAULT_LABELS_BATCH2, DEFAULT_LABELS_BATCH3, DEFAULT_LABELS_BATCH4, DEFAULT_LABELS_BATCH5)
LABEL_VALUES = ("applied", "violated", "unknown")
# When the evidence was said relative to the entry (direction / trigger / level_block only):
# 'after' = told after the fill (self-report); an applied label said after counts as unknown in the
# strict shares, any label said after counts as unknown in the symmetric shares.
# at_entry = said within the entry's one-minute candle AND describing the market in the present
# tense; past tense about his own fill ('I tapped it') = after. 'said' follows his words only;
# a price fact from our notes (a level not touched, no hold on the 1m) does not set it (that
# reading is the post hoc PRICE_FACT_SAID_POST_HOC variant below). Required for applied
# and (since the batch 2 fix round) violated labels of these rules. The batch 2 registration
# draft widened at_entry to 'a just finished action on the tape'; that wording was never in this
# definition and was dropped in the fix round (no label rests on it).
SAID_VALUES = ("", "before", "at_entry", "after")
SAID_RULES = ("direction", "level_block", "trigger")
# Post hoc (chosen after the batch 2 counts, exploratory, never the headline): rows where the rule /
# level was named before the entry and a price fact before the fill shows whether it held, so
# 'said' is read as 'before' instead of his words. Partial: the five rows found in the batch 2
# fix round and review; the other applied/after level_block / trigger rows were not re-read.
PRICE_FACT_SAID_POST_HOC: dict[tuple[str, int, str], str] = {
    ("uGfHhgzlCqU", 0, "level_block"): "before",  # 42.5k / 42k untouched by the 16:49 fill
    ("uGfHhgzlCqU", 0, "trigger"): "before",  # no hold above 43k, no tap before the 16:49 fill
    ("IesljJ-9rzg", 2, "level_block"): "before",  # 75 000 wall named 19:48-21:50, fill at 75k [32:02]
    ("o8zSPHDr4Uc", 0, "level_block"): "before",  # 86 500 named [25:28], fill on its break
    ("a6gwGI6wJL8", 1, "trigger"): "before",  # 'close above' named [07:59], fill ~13:50 on the close
}
LABEL_REQUIRED_COLUMNS = ("stream", "i", "rule", "label", "evidence")
LABEL_RULES: tuple[tuple[str, str], ...] = (
    (
        "direction",
        "side matches a bias stated before the entry (liquidity delta, bids/asks, a stated plan); a statement after the entry = unknown",
    ),
    ("zone_pd", "long from discount / after a dump, short from premium / the top; 'too high' for a long = violated"),
    ("level_block", "entry at a level he named: round number, volume block / POC / FVG / wall; skipping his own level = violated"),
    (
        "trigger",
        "entry after a named trigger (reaction, inversion, absorption, hold, flip, retest); chase, no hold, limit or 'aggressive from current' = violated; "
        "a conditional plan ('if it flips, one can tap') without a sign that the condition was met before the fill = unknown",
    ),
    ("stop_size", "stop known and <= 1 % from entry (x = distance as a decimal fraction); > 1 % or no stop = violated"),
    (
        "stop_place",
        "stop behind the sweep low/high, the nearest volume reference or his named invalidation level = applied; on the inner side by more than 0.01 % = violated; "
        "within 0.01 % either side, or size alone = unknown",
    ),
    ("target_rr", "first target / fix at 0.8-1.6R (x = R); outside = violated; a tool top alone is not a first target (unknown)"),
    ("be_partfix", "BE after the first impulse and / or a 75-90 % fix at the target; an explicit miss in the notes = violated"),
    (
        "nyse_window",
        "entry within [NYSE open - 15 min, open + 90 min] (x = minutes after the open); NYSE 13:30 UTC in US DST, 14:30 UTC otherwise; "
        "a range across a bound = unknown",
    ),
)
# Base bounds of the numeric rules (x_lo / x_hi columns) and the sensitivity variants.
NUMERIC_BOUNDS: dict[str, tuple[float, float]] = {"stop_size": (0.0, 0.01), "target_rr": (0.8, 1.6), "nyse_window": (-15.0, 90.0)}
SENSITIVITY: dict[str, tuple[tuple[float, float], ...]] = {
    "stop_size": ((0.0, 0.0075), (0.0, 0.008), (0.0, 0.01), (0.0, 0.012), (0.0, 0.015)),
    "target_rr": ((0.8, 1.6), (1.0, 1.5), (0.7, 1.8)),
    # (0, 30) = his own words '15:30 / 15:45 / 16:00 UTC+1' in winter = open .. open + 30 min.
    "nyse_window": ((-15.0, 90.0), (0.0, 60.0), (0.0, 30.0), (-15.0, 120.0)),
}


def _opt_float(row: dict, key: str) -> float | None:
    v = (row.get(key) or "").strip()
    if not v:
        return None
    try:
        f = float(v)
    except ValueError:
        raise ValueError(f"non-numeric {key}={v!r} in label row {row}") from None
    if f != f or f in (float("inf"), float("-inf")):
        raise ValueError(f"non-finite {key}={v!r} in label row {row}")
    return f


def load_labels(path: Path) -> list[dict]:
    """Read the labels CSV and validate it; any bad row raises ValueError (never silently skipped).

    Columns: stream, i, rule, label, evidence (required); said, x_lo, x_hi (optional). Checks: rule
    and label names, integer i, no duplicate (stream, i, rule), 'said' values, numeric x_lo <= x_hi,
    and that an applied direction label rests on something said before the entry.
    """
    import csv

    rules = {r for r, _ in LABEL_RULES}
    out: list[dict] = []
    seen: set[tuple[str, int, str]] = set()
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in LABEL_REQUIRED_COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"labels CSV {path}: missing columns {missing}")
        for row in reader:
            if row["label"] not in LABEL_VALUES or row["rule"] not in rules or not row["stream"]:
                raise ValueError(f"bad label row: {row}")
            try:
                i = int(row["i"])
            except (TypeError, ValueError):
                raise ValueError(f"bad trade index i={row['i']!r} in label row {row}") from None
            key = (row["stream"], i, row["rule"])
            if key in seen:
                raise ValueError(f"duplicate label row {key}")
            seen.add(key)
            said = (row.get("said") or "").strip()
            if said not in SAID_VALUES:
                raise ValueError(f"bad said={said!r} in label row {row}")
            if row["rule"] == "direction" and row["label"] == "applied" and said != "before":
                raise ValueError(f"direction 'applied' needs a bias said before the entry: {row}")
            if row["rule"] in SAID_RULES and row["label"] != "unknown" and not said:
                raise ValueError(f"{row['rule']} '{row['label']}' needs 'said' (before / at_entry / after): {row}")
            x_lo, x_hi = _opt_float(row, "x_lo"), _opt_float(row, "x_hi")
            if (x_lo is None) != (x_hi is None) or (x_lo is not None and x_hi is not None and x_lo > x_hi):
                raise ValueError(f"bad x_lo / x_hi in label row {row}")
            out.append(
                {"stream": row["stream"], "i": i, "rule": row["rule"], "label": row["label"], "said": said, "x_lo": x_lo, "x_hi": x_hi}
                | {"evidence": row["evidence"]}
            )
    return out


def check_label_trades(labels: list[dict], trades: list[dict]) -> list[str]:
    """Problems with the labelled trades: (stream, i) absent from the rollup or not opened live."""
    by_key = {(t["stream"], t["i"]): t for t in trades}
    probs = []
    for key in sorted({(r["stream"], r["i"]) for r in labels}):
        t = by_key.get(key)
        if t is None:
            probs.append(f"{key[0]} #{key[1]}: not among the rollup trades")
        elif t.get("opened_live") != "yes":
            probs.append(f"{key[0]} #{key[1]}: opened_live={t.get('opened_live')!r}, not 'yes'")
    return probs


def merge_label_files(per_file: dict[str, list[dict]]) -> list[dict]:
    """Pool the label rows of several batch files; a trade labelled in two files raises ValueError."""
    owner: dict[tuple[str, int], str] = {}
    out: list[dict] = []
    for name, rows in per_file.items():
        for key in {(r["stream"], r["i"]) for r in rows}:
            if key in owner:
                raise ValueError(f"trade {key[0]} #{key[1]} is labelled in both {owner[key]} and {name}")
            owner[key] = name
        out.extend(rows)
    return out


def newest_live_trades(
    trades: list[dict], dates: dict[str, str], asset: str = "BTC", n: int = 40, until: str | None = None
) -> list[tuple[str, int]]:
    """Batch selection rule: the n newest live trades of an asset by stream date (then index), dates <= until."""
    pool = [
        t
        for t in trades
        if t.get("opened_live") == "yes"
        and t.get("asset") == asset
        and dates.get(t["stream"])
        and (until is None or str(dates[t["stream"]])[:10] <= until)
    ]
    pool.sort(key=lambda t: (str(dates[t["stream"]])[:10], t["i"]), reverse=True)
    return [(t["stream"], t["i"]) for t in pool[:n]]


def relabel(x_lo: float, x_hi: float, lo: float, hi: float) -> str:
    """applied if [x_lo, x_hi] lies inside [lo, hi], violated if fully outside, unknown if it straddles a bound."""
    if lo <= x_lo and x_hi <= hi:
        return "applied"
    if x_hi < lo or x_lo > hi:
        return "violated"
    return "unknown"


def numeric_mismatches(labels: list[dict]) -> list[str]:
    """Rows whose hand label differs from the label recomputed from x_lo / x_hi at the base bounds."""
    out = []
    for r in labels:
        if r["rule"] in NUMERIC_BOUNDS and r["x_lo"] is not None:
            lab = relabel(r["x_lo"], r["x_hi"], *NUMERIC_BOUNDS[r["rule"]])
            if lab != r["label"]:
                out.append(f"{r['stream']} #{r['i']} {r['rule']}: hand {r['label']} vs numbers {lab}")
    return out


def _share_block(rows: list[tuple[str, str]]) -> dict:
    """rows: (stream, label) -> counts, share applied of known, Wilson and cluster-bootstrap CIs."""
    c = Counter(lab for _, lab in rows)
    known = [(s, lab == "applied") for s, lab in rows if lab != "unknown"]
    k, n = c["applied"], c["applied"] + c["violated"]
    ci, cl = wilson(k, n), cluster_boot_share(known)
    return {
        "applied": k,
        "violated": c["violated"],
        "unknown": c["unknown"],
        "known": n,
        "n_streams_known": len({s for s, _ in known}),
        "share_applied_of_known": round(k / n, 3) if n else None,
        "wilson95": [round(x, 3) for x in ci] if ci else None,
        "cluster95": [round(x, 3) for x in cl] if cl else None,
    }


def strict_label(r: dict) -> str:
    """Strict label: an 'applied' trigger / level_block resting only on words said after the fill = unknown.

    The asymmetry is deliberate: a post-entry claim of following the rule can be a rationalisation,
    while a post-entry admission of breaking it is testimony against himself, so it is kept. The
    price of that choice: the strict share is biased towards 'violated', so it is not a conservative
    bound; symmetric_label is reported next to it.
    """
    if r["rule"] in SAID_RULES and r["label"] == "applied" and r["said"] == "after":
        return "unknown"
    return r["label"]


def symmetric_label(r: dict) -> str:
    """Symmetric label: any trigger / level_block / direction label resting only on words said after the fill = unknown."""
    if r["rule"] in SAID_RULES and r["label"] != "unknown" and r["said"] == "after":
        return "unknown"
    return r["label"]


def price_fact_label(r: dict, overrides: dict[tuple[str, int, str], str] | None = None) -> str:
    """Post hoc variant of symmetric_label: 'said' replaced from overrides (default PRICE_FACT_SAID_POST_HOC)."""
    ov = PRICE_FACT_SAID_POST_HOC if overrides is None else overrides
    said = ov.get((r["stream"], r["i"], r["rule"]), r["said"])
    return symmetric_label(r | {"said": said})


def label_shares(labels: list[dict], outcomes: dict[tuple[str, int], str] | None = None) -> dict:
    """Per rule: applied / violated / unknown counts and the share applied among known labels.

    Primary counts are strict (strict_label: post-entry admissions of a violation kept); for
    direction / trigger / level_block also the symmetric counts (symmetric_label: any post-entry
    words = unknown) and the lenient counts (post-entry self-reports taken at face value). CIs: Wilson (trade level) and a cluster
    bootstrap over streams. With outcomes ((stream, i) -> win / be / loss / null) also the win share
    among known outcomes for applied vs violated trades: descriptive only (tiny n, labels from notes
    written after the result); for be_partfix and target_rr it is partly circular, because an exit
    at BE or at the fix is itself the evidence of 'applied'.
    """
    trades = {(r["stream"], r["i"]) for r in labels}
    per: dict[str, dict] = {}
    for rule, definition in LABEL_RULES:
        rows = [r for r in labels if r["rule"] == rule]
        block = {"definition": definition, "n_trades": len(rows)} | _share_block([(r["stream"], strict_label(r)) for r in rows])
        if rule in SAID_RULES:
            block["lenient"] = _share_block([(r["stream"], r["label"]) for r in rows])
            block["symmetric"] = _share_block([(r["stream"], symmetric_label(r)) for r in rows])
            block["symmetric_price_fact_post_hoc"] = _share_block([(r["stream"], price_fact_label(r)) for r in rows])
            block["applied_said_after"] = sum(r["label"] == "applied" and r["said"] == "after" for r in rows)
            block["violated_said_after"] = sum(r["label"] == "violated" and r["said"] == "after" for r in rows)
        if outcomes is not None:
            for lab in ("applied", "violated"):
                ocs = [outcomes[(r["stream"], r["i"])] for r in rows if strict_label(r) == lab]
                kn = [o for o in ocs if o in ("win", "be", "loss")]
                w = sum(o == "win" for o in kn)
                wci = wilson(w, len(kn))
                block[f"win_of_known_outcome_{lab}"] = {
                    "n": len(kn),
                    "win": w,
                    "share": round(w / len(kn), 3) if kn else None,
                    "wilson95": [round(x, 3) for x in wci] if wci else None,
                }
        per[rule] = block
    return {"n_trades": len(trades), "n_streams": len({s for s, _ in trades}), "rules": per}


def label_sensitivity(labels: list[dict], stream_start_min: dict[str, float | None] | None = None) -> dict:
    """Numeric rules relabelled at each SENSITIVITY bound from x_lo / x_hi (rows without numbers keep the hand label).

    nyse_window also gets 'covered' variants: trades from streams that started after the window
    closed (start > hi), or with under 10 minutes of the window left (start > hi - 10), are dropped
    as 'outside the stream', because a live trade cannot be opened before its stream began.
    """
    out: dict[str, list[dict]] = {}
    for rule, variants in SENSITIVITY.items():
        rows = [r for r in labels if r["rule"] == rule]
        res = []
        for lo, hi in variants:
            lab = [(r, relabel(r["x_lo"], r["x_hi"], lo, hi) if r["x_lo"] is not None else r["label"]) for r in rows]
            v = {"bounds": [lo, hi], "all": _share_block([(r["stream"], x) for r, x in lab])}
            if rule == "nyse_window" and stream_start_min is not None:
                for name, slack in (("covered", 0.0), ("covered_10min", 10.0)):
                    keep = [
                        (r["stream"], x)
                        for r, x in lab
                        if (stream_start_min.get(r["stream"]) is None or stream_start_min[r["stream"]] <= hi - slack)
                    ]
                    v[name] = _share_block(keep) | {"dropped_trades": len(lab) - len(keep)}
            res.append(v)
        out[rule] = res
    return out


def us_dst(d: Any) -> bool:
    """US daylight saving time on date d: second Sunday of March .. first Sunday of November (exclusive)."""
    from datetime import date, timedelta

    def nth_sunday(month: int, nth: int) -> date:
        first = date(d.year, month, 1)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))

    return nth_sunday(3, 2) <= d < nth_sunday(11, 1)


_ISO_T = re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{1,2}):(\d{2})(?::(\d{2}))?")
_HM = re.compile(r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?\b")


def stream_start_min(n: dict) -> float | None:
    """Minutes from the NYSE open (13:30 UTC in US DST, else 14:30) to the stream start (video 00:00) in notes."""
    from datetime import date

    tm = n.get("time_mapping")
    cands = [n.get("t0_utc")]
    if isinstance(tm, dict):
        cands += [tm.get(k) for k in ("video_t0_utc", "t0_utc", "video_00_00_utc")]
    elif isinstance(tm, str):
        cands.append(tm)
    for c in cands:
        if not isinstance(c, str) or not c:
            continue
        m = _ISO_T.search(c)
        if m:
            d, hh, mm, ss = date.fromisoformat(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4) or 0)
        else:
            m2 = _HM.search(c)
            if not m2 or not n.get("date"):
                continue
            d, hh, mm, ss = date.fromisoformat(str(n["date"])[:10]), int(m2.group(1)), int(m2.group(2)), int(m2.group(3) or 0)
        open_min = 13 * 60 + 30 if us_dst(d) else 14 * 60 + 30
        return round(hh * 60 + mm + ss / 60 - open_min, 1)
    return None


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


def read_ids(path: Path) -> list[str]:
    """Archive ids in row order (row n = n-th non-empty, non-comment line of ids.txt)."""
    if not path.exists():
        return []
    return [ln.split()[0] for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.lstrip().startswith("#")]


def gaps(ids: list[str], have: set[str]) -> list[list[Any]]:
    """[[row, id], ...] for archive rows that have no notes.json."""
    return [[i, sid] for i, sid in enumerate(ids, start=1) if sid not in have]


def _fmt_share(b: dict) -> str:
    ci = b["cluster95"] or b["wilson95"]
    return f"{b['k']}/{b['n']}={b['share']} [{ci[0]}, {ci[1]}]" if ci else f"{b['k']}/{b['n']}"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--streams-dir", type=Path, default=DEFAULT_STREAMS)
    ap.add_argument("--md-dir", type=Path, default=DEFAULT_MD)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--first-rows", type=int, default=0, help="only the first N rows of ids.txt (0 = all; 112 = v1 batch)")
    ap.add_argument("--quiet", action="store_true", help="print only the totals")
    ap.add_argument(
        "--labels",
        type=Path,
        nargs="+",
        default=list(DEFAULT_LABEL_FILES),
        help="hand labels CSVs 'rule -> trade', pooled (missing files are skipped)",
    )
    a = ap.parse_args()
    notes, md = load(a.streams_dir, a.md_dir)
    ids = read_ids(a.streams_dir / "ids.txt")
    if a.first_rows:
        keep = set(ids[: a.first_rows])
        notes = {k: v for k, v in notes.items() if k in keep}
        md = {k: v for k, v in md.items() if k in keep}
        ids = ids[: a.first_rows]
    batches = {f"rows_1_{V1_ROWS}": set(ids[:V1_ROWS]), f"rows_{V1_ROWS + 1}_plus": set(ids[V1_ROWS:])}
    res = rollup(notes, md, batches)
    res["archive_rows"] = len(ids)
    res["gaps"] = gaps(ids, set(notes))
    label_files = [p for p in (a.labels or []) if p.exists()]
    explicit = "--labels" in sys.argv[1:]
    for p in a.labels or []:
        if explicit and not p.exists():
            print(f"warning: labels file {p} not found, skipped", file=sys.stderr)
    if label_files:
        per_file = {p.name: load_labels(p) for p in label_files}
        labels = merge_label_files(per_file)
        probs = check_label_trades(labels, res["trades"])
        if probs:
            raise SystemExit("labels CSV does not match the rollup trades:\n  " + "\n  ".join(probs))
        outcomes = {(t["stream"], t["i"]): t["outcome"] for t in res["trades"]}
        res["rule_labels"] = label_shares(labels, outcomes)
        res["rule_labels"]["files"] = list(per_file)
        if len(per_file) > 1:
            res["rule_labels"]["by_file"] = {name: label_shares(rows) for name, rows in per_file.items()}
        lab_streams = {r["stream"] for r in labels}
        starts = {s: stream_start_min(notes[s]) for s in lab_streams}
        res["rule_labels"]["stream_start_min_after_nyse_open"] = starts
        res["rule_labels"]["sensitivity"] = label_sensitivity(labels, starts)
        res["rule_labels"]["numeric_mismatches"] = mism = numeric_mismatches(labels)
        if mism:
            raise SystemExit("hand labels disagree with their x_lo / x_hi at the base bounds:\n  " + "\n  ".join(mism))
        dates = {s: str(n.get("date")) for s, n in notes.items()}
        if not lab_streams:
            raise SystemExit(f"labels CSV {[str(p) for p in label_files]} is empty")
        until = max(dates[s][:10] for s in lab_streams)
        pick = set(newest_live_trades(res["trades"], dates, "BTC", len({(r["stream"], r["i"]) for r in labels}), until))
        res["rule_labels"]["selection_matches_newest_btc_live"] = pick == {(r["stream"], r["i"]) for r in labels}
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(
        f"streams notes={res['n_streams_notes']} md={res['n_streams_md']} trade_rows={res['trade_rows']} "
        f"opened_live={res['opened_live']} unknown_why={res['opened_live_unknown_why']}"
    )
    keys = ("n", "n_ideas", "n_streams", "outcomes", "win_share_of_known", "loss_full_stop", "loss_other", "announced")
    keys += ("n_r_said_by_outcome", "median_r_wins_with_r", "mean_r_range_filled", "accounts", "n_full_prices")
    for name in ("live", "uncertain_live", "live_or_unknown"):
        print(name, json.dumps({k: res[name][k] for k in keys}, ensure_ascii=False))
    _print_labels(res)
    if a.quiet:
        return
    for s, st in res["by_side"].items():
        print("side", s, json.dumps({k: st[k] for k in keys[:6]}, ensure_ascii=False))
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
    print("coverage (all):", json.dumps(res["rule_coverage"]), "live trades:", res["live"]["n"])
    for name, b in res["rules_by_batch"].items():
        print(f"[{name}] coverage {json.dumps(b['coverage'])} live_trades={b['n_live_trades']}")
        print(
            "  "
            + " ".join(
                f"{r['rule']}={r['streams_rule']}/{r['streams_factor']}/{r['live_trades_word_outside_result']}/{r['streams_divergence']}"
                for r in b["rules"]
            )
        )
    print(f"archive rows={res['archive_rows']} gaps={res['gaps']} eras(streams)={res['eras']} no_era={res['streams_without_era']}")
    for label, key in (("live", "by_era_live"), ("live+unknown", "by_era_live_or_unknown")):
        print(f"[{label}] era           n ideas str  win/be/loss/null   win|known [cluster95]     ann_before|known [cluster95]  src")
        for e, b in res[key].items():
            oc = b["outcomes"]
            print(
                f"  {e:12s} {b['n']:4d} {b['n_ideas']:4d} {b['n_streams']:3d}  {oc['win']}/{oc['be']}/{oc['loss']}/{oc['null']}"
                f"  {_fmt_share(b['win_of_known'])}  {_fmt_share(b['announced_before_of_known'])}  {b['sources']}"
            )
    for key in ("compare_old_new_live", "compare_old_new_live_or_unknown"):
        c = res[key]
        print(
            key,
            "old",
            _fmt_share(c["old"]["win_of_known"]),
            _fmt_share(c["old"]["announced_before_of_known"]),
            "new",
            _fmt_share(c["new"]["win_of_known"]),
            _fmt_share(c["new"]["announced_before_of_known"]),
            "z_win",
            c["z_win_of_known"],
            "z_loss",
            c["z_loss_of_known"],
            "z_ann",
            c["z_announced_before_of_known"],
            "| cluster z win/loss/ann",
            c["z_cluster_win_of_known"],
            c["z_cluster_loss_of_known"],
            c["z_cluster_announced_before_of_known"],
            "mde80 win/loss/ann",
            c["mde80_win_of_known"],
            c["mde80_loss_of_known"],
            c["mde80_announced_before_of_known"],
        )
    print("rule/tool share of streams by era:", " ".join(e[0] for e in ERAS))
    for name, d in list(res["rules_by_era_stream_share"].items()) + list(res["tools_by_era_stream_share"].items()):
        print(f"  {name:24s}", " ".join(f"{v:.2f}" if v is not None else "  — " for v in d.values()))
    print("rule share of streams by era, rules field only (s):", " ".join(e[0] for e in ERAS))
    for name, d in res["rules_only_by_era_stream_share"].items():
        print(f"  {name:24s}", " ".join(f"{v:.2f}" if v is not None else "  — " for v in d.values()))
    print(f"wrote {a.out}")


def _print_labels(res: dict) -> None:
    if "rule_labels" not in res:
        return
    lab = res["rule_labels"]
    print(f"hand labels: trades={lab['n_trades']} streams={lab['n_streams']}  (descriptive, notes written after the result)")
    print("rule          app/vio/unk  share|known  wilson95       cluster95      win|known app  win|known vio")
    for rule, b in lab["rules"].items():
        wa, wv = b.get("win_of_known_outcome_applied", {}), b.get("win_of_known_outcome_violated", {})
        print(
            f"  {rule:12s} {b['applied']:3d}/{b['violated']:2d}/{b['unknown']:2d}  {b['share_applied_of_known']}  "
            f"{b['wilson95']}  {b['cluster95']}  {wa.get('win')}/{wa.get('n')}  {wv.get('win')}/{wv.get('n')}"
        )
        if "symmetric" in b:
            sy = b["symmetric"]
            print(
                f"    symmetric (any post-entry words = unknown, {b['violated_said_after']} violated said after): "
                f"{sy['applied']}/{sy['violated']}/{sy['unknown']}  {sy['share_applied_of_known']}  {sy['wilson95']}  {sy['cluster95']}"
            )
        if "symmetric_price_fact_post_hoc" in b:
            pf = b["symmetric_price_fact_post_hoc"]
            print(
                f"    POST HOC symmetric + price-fact said (partial, {len(PRICE_FACT_SAID_POST_HOC)} rows): "
                f"{pf['applied']}/{pf['violated']}/{pf['unknown']}  {pf['share_applied_of_known']}  {pf['wilson95']}  {pf['cluster95']}"
            )
        if "lenient" in b:
            le = b["lenient"]
            print(
                f"    lenient (post-entry words counted, {b['applied_said_after']} such): {le['applied']}/{le['violated']}/{le['unknown']}"
                f"  {le['share_applied_of_known']}  {le['wilson95']}  {le['cluster95']}"
            )
    print("sensitivity (numeric rules relabelled from x_lo/x_hi):")
    for rule, vs in lab.get("sensitivity", {}).items():
        for v in vs:
            line = f"  {rule:12s} {str(v['bounds']):16s}"
            for name in ("all", "covered", "covered_10min"):
                if name in v:
                    b = v[name]
                    extra = f" -{b['dropped_trades']}" if "dropped_trades" in b else ""
                    line += f"  {name}{extra}: {b['applied']}/{b['violated']}/{b['unknown']} {b['share_applied_of_known']} w{b['wilson95']} c{b['cluster95']}"
            print(line)
    for name, sub in lab.get("by_file", {}).items():
        print(f"  by file {name}: trades={sub['n_trades']} streams={sub['n_streams']}")
        for rule, b in sub["rules"].items():
            le, sy, pf = b.get("lenient"), b.get("symmetric"), b.get("symmetric_price_fact_post_hoc")
            extra = f"  lenient {le['applied']}/{le['violated']}/{le['unknown']} {le['share_applied_of_known']}" if le else ""
            if sy:
                extra += f"  symmetric {sy['applied']}/{sy['violated']}/{sy['unknown']} {sy['share_applied_of_known']} c{sy['cluster95']}"
            if pf:
                extra += f"  post_hoc_price_fact {pf['applied']}/{pf['violated']}/{pf['unknown']} {pf['share_applied_of_known']}"
            print(
                f"    {rule:12s} {b['applied']:3d}/{b['violated']:2d}/{b['unknown']:2d}  {b['share_applied_of_known']}  "
                f"w{b['wilson95']}  c{b['cluster95']}{extra}"
            )
    print("numeric mismatches (hand vs x at base bounds):", lab.get("numeric_mismatches"))
    print("selection = newest BTC live trades by stream date:", lab.get("selection_matches_newest_btc_live"))
    print("stream start, min after NYSE open:", json.dumps(lab.get("stream_start_min_after_nyse_open"), sort_keys=True))


if __name__ == "__main__":
    main()
