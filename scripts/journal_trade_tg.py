"""Record a trade in the local journal from the owner's Telegram command and answer with rules 1-5 and 8 for it (of
rule 3 the alt-notional half: open alt notional <= 2 deposits, and the liquidation half only when the owner types the
liquidation price, ``liq``, which is never written to the journal), rule 6
as a warning for an alt long (a reason outside the chart: code cannot judge it) and of rule 7 only the averaging half
(the journal's open position on the same asset and side has a better entry; stop moves are not checked).

    uv run python scripts/journal_trade_tg.py --text "/trade BTC long 84000 size 0.1 stop 82000 target 90000 thesis ..."
    uv run python scripts/journal_trade_tg.py --text "..." --db PATH      # another SQLite file

Called by scripts/tg_bridge.py for "/trade …" (the bridge runs on the system python3, so it starts this script with
uv in the project's environment); the bridge has already checked that the message is the owner's, in the group and
topic it serves, and sends the printed Telegram HTML back. The text is untrusted: analytics.trade_command parses it
strictly (an unknown word is an error, not a guess) into the journal_add fields only. The row goes in through the
same store call as the journal_add tool (Store.init + journal_insert, status 'open', opened now, tags ['telegram']
plus 'option' for an option symbol), into the dashboard's journal DB that the MCP server writes too; a missing file is
refused rather than created. The rules come from analytics.rules_check with its default thresholds (deposit
$10 000), as on the panel: trade_checks on the new row among the owner's real trades of the journal (no airdrop, no
*-paper rows: dashboard.journal_kind), read back through the same Store right after the insert, and open_risk on the
open ones. Rules 1, 5 and 8 depend on the new row only; rule 2 (total open risk <= 3 %, at most 3 alt longs) and rule
4 (day stop, and the 48 h pause after a big-loss day) on the journal, so they are 'unknown' when it cannot be read. Nothing here places, changes or cancels an
order or touches a limit: it only writes one journal row. Never raises: any failure is a short message.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import dashboard as db  # noqa: E402

from tradedesk.analytics import rules_check as rc  # noqa: E402
from tradedesk.analytics.trade_command import KEYWORDS, MAX_THESIS, parse_number, parse_trade_command  # noqa: E402
from tradedesk.store.db import Store  # noqa: E402

DB_DEFAULT = Path(os.environ.get("TRADEDESK_DATA_DIR", "/var/lib/tradedesk-mcp")) / "tradedesk.sqlite"  # = dashboard.JOURNAL_DB
SOURCE_TAG = "telegram"
THESIS_SHOWN = 200  # characters of the thesis echoed back
USAGE = (
    "Формат: <code>/trade BTC long 84000 size 0.1 stop 82000 target 90000 thesis чому входжу</code>\n"
    "Обов'язково: символ, long / short, ціна входу, size (монети / контракти). Необов'язково: stop, target, "
    "liq (ціна ліквідації з біржі, для правила 3; не записується), thesis (до кінця повідомлення). Опціон: <code>/trade BTC-31OCT26-90000-C long 1200 size 0.01 target 95000 thesis …</code> — "
    "вхід у $ за 1 монету (менше за 1 — лише з $, напр. $0.4), target — ціна базового активу."
)
LIQ_WRONG_SIDE_UA = "ціна ліквідації з іншого боку від входу (у лонга — нижче, у шорта — вище)"
LIQ_NOT_LINEAR_UA = "liq — лише для лінійної угоди (перп), не для опціону"
# a liquidation price typed after 'thesis' is thesis text (the parser gives thesis the rest of the message)
LIQ_IN_THESIS_UA = "⚠ liq після thesis — це текст тези, ліквідацію не перевірено"  # each reply adds what to do
ERRORS_UA = {
    "empty": "порожнє повідомлення",
    "not_trade_command": "повідомлення має починатися з /trade",
    "too_long": "повідомлення задовге",
    "missing_symbol": "немає символу",
    "bad_symbol": "символ — лише латинські літери, цифри та / : . _ -, до 40 знаків",
    "missing_side": "немає напрямку: long або short",
    "missing_entry": "немає ціни входу",
    "bad_number": "число має бути додатним, на кшталт 84000, 0.1, 0,1 або 84k (не 84,000)",
    "missing_value": "після слова немає числа",
    "unknown_word": "незнайоме слово: дозволено size, stop, target, liq, thesis",
    "duplicate": "поле вказано двічі",
    "missing_size": "немає size (розмір у монетах чи контрактах)",
    "stop_wrong_side": "стоп з іншого боку від входу (у лонга — нижче, у шорта — вище)",
    "target_wrong_side": "ціль з іншого боку від входу (у лонга — вище, у шорта — нижче)",
    "liq_wrong_side": LIQ_WRONG_SIDE_UA,
    "liq_not_linear": LIQ_NOT_LINEAR_UA,
    "thesis_too_long": f"теза довша за {MAX_THESIS} знаків",
    "option_entry_in_coin": "схоже на премію в BTC/ETH: вкажіть $ за 1 монету, напр. 1200 або $0.4",
    "option_expired": "дата експірації опціону вже минула — перевірте дату в символі",
}
STATUS_UA = {rc.OK: "✓ виконано", rc.VIOLATED: "✗ порушено", rc.UNKNOWN: "? невідомо", rc.NA: "— не стосується"}
SIDE_UA = {"long": "лонг", "short": "шорт"}
CAVEAT = (
    "Лише запис у локальний журнал: жодних ордерів, ліміти не змінюються. Правила — з депозитом $10 000; "
    "{rules} — за реальними угодами журналу (відкрита — доки не закрито /close; імпорт з бірж може запізнюватися)."
)  # {rules}: "2, 3 і 4" for an alt (a rule 3 line), else "2 і 4"
STOP_REASON_UA = {"streak": "2 збиткові поспіль", "day_loss": "−2 % за день", "both": "2 збиткові поспіль і −2 % за день"}
NO_JOURNAL = "журнал не прочитано"


def _h(x: object) -> str:
    return html.escape(str(x), quote=False)


def fmt(v: float) -> str:
    """84000 -> '84 000', 0.1 -> '0.1', 0.00000123 -> '0.00000123'."""
    s = f"{v:.10f}".rstrip("0").rstrip(".")
    whole, _, frac = s.partition(".")
    whole = f"{int(whole):,}".replace(",", " ")
    return whole + (f".{frac}" if frac else "")


def usd(v: float) -> str:
    """$ to the cent from $1 up; below $1 three significant digits, so a tiny premium never reads as '$0'."""
    if v == 0 or abs(v) >= 1:
        return "$" + fmt(round(v, 2))
    s = fmt(float(f"{v:.3g}"))
    return "$" + (s if s != "0" else f"{v:.2e}")


def error_reply(parsed: dict[str, Any]) -> str:
    why = ERRORS_UA.get(parsed.get("error") or "", "не вдалося розібрати")
    field = parsed.get("field")
    return f"❌ Угоду не записано: {_h(why)}" + (f" (поле {_h(field)})" if field else "") + ".\n" + USAGE


def tags_for(trade: dict[str, Any]) -> list[str]:
    return [SOURCE_TAG] + (["option"] if rc.option_expiry_ts(trade["symbol"]) is not None else [])


def _rule1_line(trade: dict[str, Any], status: str, budget: float) -> str:
    is_opt = rc.option_expiry_ts(trade["symbol"]) is not None
    size, entry, stop = trade["size"], trade["entry"], trade["stop"]
    if is_opt and trade["side"] == "long":
        why = f"ризик = премія {usd(size * entry)} при межі {usd(budget)}"
    elif is_opt:
        why = "проданий опціон: ризик залежить від стопу на біржі чи захисних крил, із запису його не порахувати"
    elif stop is None:
        why = "без стопу ризик не порахувати: додайте stop"
    else:
        why = f"ризик до стопу {usd(size * abs(entry - stop))} при межі {usd(budget)}"
    return f"Правило 1 · ризик ≤ 1 % депозиту: {STATUS_UA[status]} — {_h(why)}."


def _rule2_line(check: dict[str, Any], risk: dict[str, Any] | None) -> str:
    head = f"Правило 2 · відкритий ризик ≤ {fmt(rc.OPEN_RISK_PCT)} %, ≤ {rc.MAX_ALT_LONGS} лонги в альтах"
    if risk is None:
        return f"{head}: {STATUS_UA[rc.UNKNOWN]} — {NO_JOURNAL}."
    alt = check["rules"][2]
    status = rc.NA if risk["status"] == alt == rc.NA else rc.conditions_status(risk["status"], alt)
    parts = [f"відкритий ризик {usd(risk['total'])} при межі {usd(risk['limit'])} (відкритих угод {risk['n_open']})"]
    if risk["n_unknown"]:
        parts.append(f"ризик ще {risk['n_unknown']} не пораховано (без стопу або проданий опціон)")
    if alt in (rc.OK, rc.VIOLATED):
        parts.append(f"лонгів в альтах відкрито {check['alt_longs']}" + (" — новий альт понад межу" if alt == rc.VIOLATED else ""))
    elif alt == rc.UNKNOWN:
        parts.append("символ HIP-3 (акції, золото) у ліміт лонгів в альтах не входить")
    return f"{head}: {STATUS_UA[status]} — {_h('; '.join(parts))}."


EXPIRED_IDS_SHOWN = 10  # ids named in the expired line; the rest are counted so a stale journal cannot flood the reply


def expired_line(risk: dict[str, Any] | None) -> str | None:
    """One line naming the options still 'open' in the journal after their expiry (open_risk's ``expired``, left out
    of rule 2's sum): the first EXPIRED_IDS_SHOWN ids, then how many more; None when there are none or the journal
    was not read."""
    expired = (risk or {}).get("expired") or []
    if not expired:
        return None
    ids = ", ".join(str(e["id"]) for e in expired[:EXPIRED_IDS_SHOWN])
    if (more := len(expired) - EXPIRED_IDS_SHOWN) > 0:
        ids += f" …ще {more}"
    return f"Прострочені в журналі, закрийте: id {_h(ids)} (опціони після експірації, у ризик правила 2 не входять)."


def rule3_status(check: dict[str, Any], journal_read: bool) -> str:
    """Rule 3's alt-notional half for a new row: trade_checks' status, but without the journal only a row whose own
    notional is over the cap is known (violated); anything else is 'unknown', never 'ok'."""
    st = check["rules"][3]
    return st if journal_read or st in (rc.VIOLATED, rc.NA) else rc.UNKNOWN


MARK = {rc.OK: "✓", rc.VIOLATED: "✗", rc.UNKNOWN: "?"}


def show_rule3(status: str, liq: dict[str, Any] | None) -> bool:
    """A rule 3 line in the reply: for an alt (its notional half applies), or when a liquidation price was given."""
    return status != rc.NA or liq is not None


def liq_in_thesis(thesis: str | None, liq: float | None, option: bool) -> bool:
    """True when no ``liq`` was given for a linear trade but the thesis holds a liquidation keyword the parser knows
    (liq / liquidation / ліквідація) followed by a number, after a space or '=' (parse_number; a trailing '.', ',' or ':' ignored): most
    likely a liquidation price typed after 'thesis', so rule 3's liquidation half went unchecked. A reply hint only:
    the parser and what is written are unchanged. False for an option (it is never liquidated)."""
    if liq is not None or option or not thesis:
        return False
    toks = [t.rstrip(".,;:") for t in thesis.split()]
    pairs = [*zip(toks, toks[1:], strict=False), *(t.split("=", 1) for t in toks if "=" in t)]  # 'liq 150', 'liq=150'
    return any(KEYWORDS.get(a.lower()) == "liq" and parse_number(b) is not None for a, b in pairs)


def liq_why(liq: dict[str, Any]) -> str:
    """The liquidation half (rules_check.liquidation_check) in words. The multiple is rounded to 2 decimals and kept
    on the side of its verdict, so a near miss (1.996) never reads as the limit itself."""
    lim = rc.LIQ_STOP_RATIO
    head = f"ліквідація {fmt(liq['liq'])}" if liq["liq"] is not None else "ліквідація"
    if liq["status"] in (rc.OK, rc.VIOLATED):
        m = round(liq["multiple"], 2)
        m = max(m, lim) if liq["status"] == rc.OK else min(m, lim - 0.01)
        return f"{head} {MARK[liq['status']]}: від входу {fmt(m)} × відстані до стопу (треба ≥ {fmt(lim)} ×)"
    if liq["why"] == "no_stop":
        return f"{head} ?: без стопу відстані не порівняти — додайте stop"
    return f"{head} ?: не порівняти зі стопом"


def _notional_parts(check: dict[str, Any], journal_read: bool) -> list[str]:
    cap = rc.DEPOSIT_USD * rc.ALT_NOTIONAL_DEPOSITS
    own = check["notional"]
    parts = [f"номінал цієї {usd(own)}" if own is not None else "номінал цієї не порахувати (немає розміру)"]
    if not journal_read:
        parts.append(f"межа {usd(cap)}; {NO_JOURNAL}")
    else:
        parts.append(f"разом з відкритими в журналі позиціями в альтах {usd(check['alt_notional'] or 0.0)} при межі {usd(cap)}")
        if check["alt_notional_upper"]:  # Binance / Hyperliquid imports: size = all opened over the trade
            parts.append(f"з них {check['alt_notional_upper']} — імпорт Binance/Hyperliquid, номінал лише верхня оцінка")
        others = check["alt_notional_unknown"] - (1 if own is None else 0)
        if others:
            parts.append(f"ще {others} відкритих без номіналу — сума занижена")
        if check["alt_maybe_open"]:
            parts.append(f"ще {check['alt_maybe_open']} без часу відкриття, закриті пізніше, — могли бути відкриті")
    return parts


def rule3_line(
    check: dict[str, Any], symbol: str, status: str, journal_read: bool, liq: dict[str, Any] | None = None, note: str | None = None
) -> str:
    """Rule 3 in words. ``status`` is its alt-notional half (this row's notional, size x entry, USD, and the open alt
    notional with it, against ALT_NOTIONAL_DEPOSITS deposits). Without ``liq`` (no liquidation price given) that half
    only, the head saying the liquidation is not checked. With ``liq`` (rules_check.liquidation_check) both halves,
    the line's status rules_check.rule3_pretrade_status of the two; ``note`` is one more clause at the end."""
    cap_head = f"номінал альтів ≤ {fmt(rc.ALT_NOTIONAL_DEPOSITS)} депозитів"
    hip3 = "символ HIP-3 (акції, золото) у номінал альтів не входить"
    if liq is None:
        head = f"Правило 3 · лише {cap_head}, ліквідацію не перевірено"
        if status == rc.NA:
            return f"{head}: {STATUS_UA[status]} (не альт: BTC, ETH чи опціон)."
        if rc.is_hip3(symbol):
            return f"{head}: {STATUS_UA[status]} — {hip3}."
        return f"{head}: {STATUS_UA[status]} — {_h('; '.join(_notional_parts(check, journal_read)))}."
    head = f"Правило 3 · ліквідація ≥ {fmt(rc.LIQ_STOP_RATIO)} × стоп від входу" + ("" if status == rc.NA else f", {cap_head}")
    parts = [liq_why(liq)]
    if status != rc.NA:
        parts.append(f"альти {MARK.get(status, '?')}: " + (hip3 if rc.is_hip3(symbol) else "; ".join(_notional_parts(check, journal_read))))
    if note:
        parts.append(note)
    return f"{head}: {STATUS_UA[rc.rule3_pretrade_status(status, liq['status'])]} — {_h('; '.join(parts))}."


RULE6_HEAD = "Правило 6 · лонг в альті лише з причиною поза графіком (новина, перекіс funding, подія)"
RULE7_HEAD = "Правило 7 · лише «не усереднювати збиткову», «стоп не відсувати» не перевірено"
RULE7_IDS_SHOWN = 3  # open rows named in the rule 7 line; the rest are counted


def rule6_line(reason: dict[str, Any]) -> str | None:
    """Rule 6 for an alt long (rules_check.alt_long_reason) as a warning, never a pass: code cannot judge whether the
    thesis is a reason outside the chart. None when the rule does not apply (not an alt long)."""
    if not reason["applies"]:
        return None
    why = "теза записана — чи це причина поза графіком, код не оцінює" if reason["thesis"] else "тези немає — причину не записано"
    return f"{RULE6_HEAD}: ⚠ перевірте самі — {_h(why)}."


def _open_rows(items: list[dict[str, Any]], side: str) -> str:
    shown = [f"#{x['id']} {x['symbol']}" + (f" за {fmt(x['entry'])}" if x["entry"] is not None else " без ціни входу") for x in items]
    more = len(shown) - RULE7_IDS_SHOWN
    return f"відкритий {SIDE_UA.get(side, side)} " + ", ".join(shown[:RULE7_IDS_SHOWN]) + (f" …ще {more}" if more > 0 else "")


def rule7_line(avg: dict[str, Any], side: str, entry: float) -> str | None:
    """The averaging half of rule 7 (rules_check.averaging_check) in words: the open rows on the same asset and side the
    new entry is worse for, or why it cannot tell; 'do not move the stop' is not checked (the head says so). None when
    it does not apply (an option, nothing open on that asset and side). Journal symbols are escaped."""
    st = avg["status"]
    if st == rc.NA:
        return None
    if st == rc.VIOLATED:
        why = f"{_open_rows(avg['worse'], side)}; вхід {fmt(entry)} гірший — це усереднення збиткової позиції"
        return f"{RULE7_HEAD}: {STATUS_UA[st]} — {_h(why)}."
    if st == rc.UNKNOWN:
        why = _open_rows(avg["unknown"], side) + " — не порівняти" if avg["unknown"] else NO_JOURNAL
        return f"{RULE7_HEAD}: {STATUS_UA[st]} — {_h(why)}."
    why = f"{_open_rows(avg['better'], side)}; вхід {fmt(entry)} не гірший — додавання за кращою ціною не порушує цієї половини"
    return f"{RULE7_HEAD}: ✓ не усереднення збиткової — {_h(why)}."


def pause_why(pause: dict[str, Any] | None) -> str | None:
    """Rule 4's 48 h pause after a big-loss day (rules_check.in_pause) in words; None outside a pause."""
    if pause is None:
        return None
    day = datetime.strptime(pause["day"], "%Y-%m-%d").strftime("%d.%m")
    end = datetime.fromtimestamp(pause["end"], UTC).strftime("%d.%m %H:%M")
    return (
        f"{fmt(rc.PAUSE_HOURS)} год перерви після дня з великим збитком ({day}: −${fmt(round(-pause['pnl'], 2))}, "
        f"поріг −{fmt(rc.BIG_LOSS_PCT)} % депозиту): нових угод до {end} UTC не відкривати"
    )


def rule4_why(opened: float, status: str, stops: dict[str, dict[str, Any]], pause: dict[str, Any] | None) -> str:
    """Rule 4 in words for a trade opened at ``opened``: the day stop of that UTC day and the 48 h pause."""
    if status != rc.VIOLATED:
        return (
            f"сьогодні (UTC) за закритими угодами журналу не спрацював ({rc.DAY_LOSING_STREAK} збиткові поспіль або "
            f"−{fmt(rc.DAY_LOSS_PCT)} %); {fmt(rc.PAUSE_HOURS)} год перерви після дня з великим збитком немає"
        )
    parts = []
    s = stops.get(rc.utc_day(opened))
    if s is not None and opened > s["ts"]:
        at = datetime.fromtimestamp(s["ts"], UTC).strftime("%H:%M")
        parts.append(
            f"сьогодні спрацював о {at} UTC ({STOP_REASON_UA.get(s['reason'], s['reason'])}): нових угод до кінця дня UTC не відкривати"
        )
    p = pause_why(pause)
    if p is not None:
        parts.append(p)
    return "; ".join(parts)


def _rule4_line(check: dict[str, Any], stops: dict[str, dict[str, Any]] | None) -> str:
    head = "Правило 4 · денний стоп"
    if stops is None:
        return f"{head}: {STATUS_UA[rc.UNKNOWN]} — {NO_JOURNAL}."
    status = check["rules"][4]
    why = rule4_why(check["opened_ts"], status, stops, check.get("pause"))
    return f"{head}: {STATUS_UA[status]} — {_h(why)}."


def _rule5_line(trade: dict[str, Any], status: str) -> str:
    head = f"Правило 5 · ціль ≥ {fmt(rc.MIN_RR)} × стоп"
    if status == rc.NA:
        return f"{head}: {STATUS_UA[status]} (опціон)."
    entry, stop, target = trade["entry"], trade["stop"], trade["target"]
    if status == rc.UNKNOWN:
        miss = [w for w, v in (("stop", stop), ("target", target)) if v is None]
        why = "R:R не порахувати" + (": додайте " + " і ".join(miss) if miss else "")
    else:
        why = f"R:R {fmt(round(abs(target - entry) / abs(entry - stop), 2))}"
    return f"{head}: {STATUS_UA[status]} — {_h(why)}."


def real_trades(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The owner's real trades, as the dashboard's rules block takes them: no airdrop, no *-paper rows."""
    return [t for t in rows if db.journal_kind(db.journal_tags(t.get("tags")))[0] == "real"]


def _rule8_line(trade: dict[str, Any], check: dict[str, Any], cap: float, now: float) -> str:
    status = check["rules"][8]
    if status == rc.NA:
        return f"Правило 8 · купівля опціонів: {STATUS_UA[status]} (це не куплений опціон)."
    parts = [f"премія {usd(trade['size'] * trade['entry'])} при межі {usd(cap)}" + (" — завелика" if check["big_premium"] else "")]
    exp = rc.option_expiry_ts(trade["symbol"])
    zone = check["buy_zone"]
    if exp is not None:
        parts.append(f"до експірації {fmt(round((exp - now) / 86400.0, 1))} дн.")
    if zone == rc.ZONE_BAN:
        parts.append("менше 24 год до експірації — купувати не можна")
    elif zone == rc.ZONE_COND:
        conds = check["buy_conditions"] or {}
        thesis_ok = conds.get("thesis") == rc.OK
        parts.append("1–3 доби: лише з трьома умовами; теза й ціль " + ("записані" if thesis_ok else "не записані — умова (а) не виконана"))
        parts.append("рух до беззбитку й IV проти RV тут не перевіряються — перевірте в конструкторі «Опціони»")
    elif zone == rc.ZONE_FREE:
        parts.append("понад 3 доби — лише ліміт премії")
    else:
        parts.append("експірацію з символу не прочитано")
    return f"Правило 8 · купівля опціонів: {STATUS_UA[status]} — {_h('; '.join(parts))}."


def build_reply(
    trade: dict[str, Any], trade_id: int, now: float, journal: list[dict[str, Any]] | None = None, liq: float | None = None
) -> str:
    """Telegram HTML for a recorded trade: what was written and rules 1, 2, 4, 5 and 8 on it (3: its alt-notional
    half, for an alt, and its liquidation half when ``liq``, the liquidation price the owner typed, is given; 6: a
    warning for an alt long; 7: its averaging half, when the journal has the same asset and side open). Pure (time
    passed in); the rules are analytics.rules_check (trade_checks, open_risk, day_stops, liquidation_check,
    alt_long_reason, averaging_check) with its default thresholds on this row among the real trades of ``journal``
    (all journal rows; None = not read: rules 2, 4 and 7 are 'unknown'). ``liq`` is never written anywhere; without it,
    a liq-like price in the thesis (liq_in_thesis) adds a hint line after rule 3's place."""
    row = {
        "id": trade_id,
        "opened_ts": int(now),
        "closed_ts": None,
        "status": "open",
        "symbol": trade["symbol"],
        "side": trade["side"],
        "size": trade["size"],
        "entry": trade["entry"],
        "stop": trade["stop"],
        "target": trade["target"],
        "thesis": trade["thesis"],
        "tags": tags_for(trade),
        "pnl": None,
    }
    others = None if journal is None else [r for r in real_trades(journal) if r.get("id") != trade_id]
    rows = [row] if others is None else [*others, row]
    check = next(c for c in rc.trade_checks(rows, now_ts=now) if c["id"] == trade_id)
    head = f"<b>✅ Записано в журнал: угода #{trade_id}</b>"
    what = [_h(trade["symbol"]), SIDE_UA[trade["side"]], f"{fmt(trade['size'])} за {fmt(trade['entry'])}"]
    if trade["stop"] is not None:
        what.append(f"стоп {fmt(trade['stop'])}")
    if trade["target"] is not None:
        what.append(f"ціль {fmt(trade['target'])}")
    lines = [head, " · ".join(what)]
    thesis = trade["thesis"]
    if thesis:
        shown = " ".join(thesis.split())
        lines.append("Теза: " + _h(shown if len(shown) <= THESIS_SHOWN else shown[: THESIS_SHOWN - 1] + "…"))
    else:
        lines.append("Тези немає (для купівлі опціону за 1–3 доби до експірації вона обов'язкова).")
    lines.append(_rule1_line(trade, check["rules"][1], rc.DEPOSIT_USD * rc.RISK_PCT / 100.0))
    risk = None if others is None else rc.open_risk(rows, now_ts=now)
    lines.append(_rule2_line(check, risk))
    if (exp := expired_line(risk)) is not None:
        lines.append(exp)
    st3 = rule3_status(check, others is not None)
    lq = note = None
    if liq is not None:  # the parser gives liq for a linear trade only
        lq = rc.liquidation_check(trade["side"], trade["entry"], trade["stop"], liq, option="option" in row["tags"])
        note = "ціну ліквідації в журнал не записано"
    if show_rule3(st3, lq):  # an alt, or a liquidation price given, as /check shows it
        lines.append(rule3_line(check, trade["symbol"], st3, others is not None, lq, note))
    if liq_in_thesis(trade["thesis"], liq, "option" in row["tags"]):  # the row is written: cancel it before a new /trade
        redo = f"щоб перевірити ліквідацію: /cancel {trade_id}, тоді той самий /trade з liq перед thesis"
        lines.append(f"{_h(LIQ_IN_THESIS_UA)} (угоду вже записано; {redo}).")
    lines.append(_rule4_line(check, None if others is None else rc.day_stops(rows)))
    lines.append(_rule5_line(trade, check["rules"][5]))
    avg = rc.averaging_check(others, row)
    lines += [x for x in (rule6_line(rc.alt_long_reason(row)), rule7_line(avg, trade["side"], trade["entry"])) if x is not None]
    lines.append(_rule8_line(trade, check, rc.DEPOSIT_USD * rc.PREMIUM_PCT / 100.0, now))
    caveat = CAVEAT.format(rules="2, 3 і 4" if st3 != rc.NA else "2 і 4")
    lines += ["", f"<i>{_h(caveat)} Закрити: /close {trade_id} ЦІНА_ВИХОДУ; не відбулася: /cancel {trade_id}.</i>"]
    return "\n".join(lines)


async def record(db_path: Path, trade: dict[str, Any], now: float) -> tuple[int, list[dict[str, Any]] | None]:
    """Write the trade as journal_add does (Store.init, then journal_insert, status 'open'); the new id and the
    journal read back through the same store (journal_list, the new row included; None if that read failed)."""
    store = Store(db_path)
    try:
        await store.init()
        trade_id = await store.journal_insert(
            opened_ts=int(now),
            symbol=trade["symbol"],
            side=trade["side"],
            size=trade["size"],
            entry=trade["entry"],
            stop=trade["stop"],
            target=trade["target"],
            thesis=trade["thesis"],
            tags=tags_for(trade),
        )
        try:
            journal = await store.journal_list(limit=db.JOURNAL_MAX_ROWS)
        except Exception:  # noqa: BLE001 - the row is written; rules 2 and 4 become 'unknown'
            journal = None
        return trade_id, journal
    finally:
        await store.aclose()


def handle(text: str, db_path: Path, now: float) -> str:
    """Parse, record and answer. Never raises: a bad command gives the format, a store failure a short reason."""
    parsed = parse_trade_command(text, now=now)
    if not parsed["ok"]:
        return error_reply(parsed)
    trade = parsed["trade"]
    if not db_path.exists():
        return f"❌ Угоду не записано: файла журналу {_h(db_path)} немає (його створює MCP-сервер)."
    try:
        trade_id, journal = asyncio.run(record(db_path, trade, now))
    except Exception as e:  # noqa: BLE001 - the owner gets a reason, the bridge keeps running
        return f"❌ Угоду не записано: збій бази ({_h(type(e).__name__)}). Спробуйте ще раз або journal_add у Claude."
    try:
        return build_reply(trade, trade_id, now, journal, parsed["liq"])
    except Exception as e:  # noqa: BLE001 - the row is written; only the rules text failed
        return f"✅ Записано в журнал: угода #{trade_id}. Перевірку правил не вдалося зібрати ({_h(type(e).__name__)})."


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--text", required=True, help="the owner's /trade message")
    ap.add_argument("--db", type=Path, default=DB_DEFAULT, help="SQLite file (default: the dashboard's journal DB)")
    a = ap.parse_args(argv)
    print(handle(a.text, a.db, time.time()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
