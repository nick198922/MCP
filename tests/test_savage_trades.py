"""Tests for analytics.savage_trades (card IDEA-20261219-savage-system, item 1)."""

import json
from datetime import UTC, datetime
from pathlib import Path

from tradedesk.analytics.savage_trades import MINUTE_MS, Trade, asset_of, merge_duplicates, move_check, same_as_ids

FIX = Path(__file__).parent / "fixtures" / "savage_trade_8ZsawhQ2_1m.json"
T0 = 1_800_000_000_000 // MINUTE_MS * MINUTE_MS


def ms(s: str) -> int:
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return int((d if d.tzinfo else d.replace(tzinfo=UTC)).timestamp() * 1000)


def iso(t: int | None) -> str | None:
    return None if t is None else datetime.fromtimestamp(t / 1000, UTC).strftime("%Y-%m-%dT%H:%M")


def real():
    obj = json.loads(FIX.read_text())
    tr = obj["trade"]
    bars = [(int(r[0]), r[1], r[2]) for r in obj["rows"]]
    kw = dict(
        side=tr["side"],
        entry=tr["entry"],
        stop=tr["stop"],
        target=tr["target"],
        entry_ms=ms(tr["entry_time_utc"]),
        precision_min=tr["precision_min"],
        announce_ms=ms(tr["announce_utc"]),
    )
    return bars, kw


def test_real_sample_nyse_open_short_announced_before_move():
    bars, kw = real()
    res = move_check(bars, **kw)
    assert res.announced_before_move is True
    assert res.fill_ms is not None and ms("2026-12-08T14:15") <= res.fill_ms <= ms("2026-12-08T14:46")
    # 0.5R = 375.55 below the entry: 46980.75; first reached in the 14:45 bar, the stop side (47731.85) at 18:08
    assert iso(res.fav_ms) == "2026-12-08T14:45"
    assert iso(res.adv_ms) == "2026-12-08T18:08"
    assert res.missing_bars == 0


def test_real_sample_later_post_flips_flag():
    bars, kw = real()
    kw["announce_ms"] = ms("2026-12-08T15:00")
    assert move_check(bars, **kw).announced_before_move is False


def test_bars_after_the_post_do_not_change_the_flag():
    bars, kw = real()
    base = move_check(bars, **kw)
    ann = kw["announce_ms"]
    # any path after the announcement (here a crash and a squeeze) cannot change "announced before the move"
    for shock in (0.8, 1.2):
        changed = [(t, h * shock, lo * shock) if t >= ann else (t, h, lo) for t, h, lo in bars]
        res = move_check(changed, **kw)
        assert res.announced_before_move is base.announced_before_move is True
        assert res.fill_ms == base.fill_ms


def flat(n, price=100.0):
    return [(T0 + i * MINUTE_MS, price + 0.5, price - 0.5) for i in range(n)]


def test_synthetic_long_timing_rules():
    bars = flat(10)
    bars[3] = (bars[3][0], 105.5, 99.5)  # +0.5R of R=10 reached in minute 3
    kw = dict(side="long", entry=100.0, stop=90.0, target=120.0, entry_ms=T0, precision_min=2)
    assert move_check(bars, announce_ms=T0 + 5 * MINUTE_MS, **kw).announced_before_move is False
    # move bar opens exactly at the post or later: after the post
    assert move_check(bars, announce_ms=T0 + 3 * MINUTE_MS, **kw).announced_before_move is True
    assert move_check(bars, announce_ms=T0 + 2 * MINUTE_MS + 30_000, **kw).announced_before_move is True
    # post inside the move minute: counted as after the move (conservative)
    assert move_check(bars, announce_ms=T0 + 3 * MINUTE_MS + 30_000, **kw).announced_before_move is False


def test_adverse_half_r_counts_as_move_too():
    bars = flat(10)
    bars[2] = (bars[2][0], 100.5, 94.0)  # -0.6R
    res = move_check(bars, side="long", entry=100.0, stop=90.0, target=None, entry_ms=T0, precision_min=2, announce_ms=T0 + 4 * MINUTE_MS)
    assert res.announced_before_move is False and res.adv_ms == T0 + 2 * MINUTE_MS and res.fav_ms is None


def test_short_mirror_and_target_stop_times():
    bars = flat(10)
    bars[4] = (bars[4][0], 100.5, 79.0)
    res = move_check(bars, side="short", entry=100.0, stop=110.0, target=80.0, entry_ms=T0, precision_min=2, announce_ms=T0 + MINUTE_MS)
    assert res.announced_before_move is True
    assert res.fav_ms == res.target_ms == T0 + 4 * MINUTE_MS and res.stop_ms is None


def test_none_cases():
    bars = flat(5)
    kw = dict(side="long", entry=100.0, target=None, entry_ms=T0, precision_min=1, announce_ms=T0 + 2 * MINUTE_MS)
    assert move_check(bars, stop=None, **kw).announced_before_move is None
    assert move_check(bars, stop=110.0, **kw).announced_before_move is None  # stop above a long
    far = dict(kw, entry=150.0)
    assert "not touched" in move_check(bars, stop=140.0, **far).reason
    late = dict(kw, announce_ms=T0 + 60 * MINUTE_MS)
    res = move_check(bars, stop=90.0, **late)
    assert res.announced_before_move is None and "end before" in res.reason
    assert move_check([], stop=90.0, **kw).announced_before_move is None


def tr(key, side="long", entry=100.0, t=0, ann=0, rv=True, note="", conf="high", chart=None, p=5):
    return Trade(
        key=key,
        chart=chart or key.split("#")[0],
        post="1",
        asset="BTC",
        venue_symbol="BINANCE:BTCUSDT.P",
        side=side,
        entry=entry,
        stop=entry * 0.99 if side == "long" else entry * 1.01,
        target=None,
        entry_ms=T0 + t * MINUTE_MS,
        precision_min=p,
        announce_ms=T0 + ann * MINUTE_MS,
        result_visible=rv,
        confidence=conf,
        source="x",
        note=note,
    )


def test_merge_duplicates_rules():
    a = tr("AAAAAAAA#1", entry=50000, t=0, ann=60, rv=False, conf="low")
    b = tr("B#1", entry=50040, t=10, ann=30, rv=True)  # 0.08 % and 10 min apart: same trade, posted earlier
    c = tr("C#1", side="short", entry=50000, t=0, ann=20)  # other side
    d = tr("D#1", entry=50000, t=300, ann=400)  # 5 h later: another trade
    e = tr("E#1", entry=50200, t=0, ann=90, note="same as AAAAAAAA")  # 0.4 %: only via the note
    m = merge_duplicates([a, b, c, d, e])
    assert len(m) == 3
    big = next(x for x in m if len(x.members) == 3)
    assert {t.key for t in big.members} == {"AAAAAAAA#1", "B#1", "E#1"}
    assert big.announce_ms == T0 + 30 * MINUTE_MS and big.result_visible_first is True
    assert big.best.key == "B#1"  # high confidence beats low


def test_merge_note_needs_a_real_chart_id():
    a = tr("Abcdef12#1", entry=50000, t=0)
    e = tr("Zyxwvu98#1", entry=50200, t=0, note="same as Abcdef12")
    assert same_as_ids(e.note) == ["Abcdef12"]
    assert len(merge_duplicates([a, e])) == 1
    assert len(merge_duplicates([a, tr("Q#1", entry=50200, t=0)])) == 2


def test_asset_of():
    assert asset_of("BYBIT:BTCUSDT.P") == "BTC"
    assert asset_of("BINANCE:BTCUSDT") == "BTC"
    assert asset_of("BINANCE:ETHUSDT.P") == "ETH"
    assert asset_of("SOLUSD") == "SOL"


def test_exclusive_attempts_of_one_stream_never_merge_even_through_a_bridge():
    # two re-entries on one stream 12 min apart at almost the same price, and one public snapshot between them that is
    # close to both: the snapshot joins one attempt, the attempts stay separate trades
    s1 = tr("STREAMID#2", entry=46990, t=0, ann=1, rv=False, conf="medium")
    s2 = tr("STREAMID#3", entry=47001, t=12, ann=13, rv=False, conf="medium")
    s1.on_air = s2.on_air = True
    snap = tr("SNAPSHOT#1", entry=46995, t=6, ann=120, rv=True)
    out = merge_duplicates([s1, snap, s2])
    assert len(out) == 2
    groups = sorted(sorted(t.key for t in m.members) for m in out)
    assert ["STREAMID#3"] in groups
    assert ["SNAPSHOT#1", "STREAMID#2"] in groups
    # the on-air record is the group's best even though the snapshot was read with higher confidence
    pair = next(m for m in out if len(m.members) == 2)
    assert pair.best.key == "STREAMID#2"
    assert pair.announce_ms == T0 + MINUTE_MS  # said on air, earlier than the snapshot's post
    # without the flag the same three rows are one trade (old behaviour kept for snapshots)
    s1.on_air = s2.on_air = False
    assert len(merge_duplicates([s1, snap, s2])) == 1


def test_unknown_announcement_takes_the_known_one_or_stays_none():
    live = tr("STREAMID#1", entry=50000, t=0, ann=0, rv=False, conf="medium")
    live.announce_ms = None
    post = tr("POSTCHRT#1", entry=50010, t=2, ann=90, rv=True, conf="high")
    (m,) = merge_duplicates([live, post])
    assert m.announce_ms == T0 + 90 * MINUTE_MS  # the only known announcement is the post
    assert m.members[0].key == "POSTCHRT#1"  # members sorted with unknown announcements last
    (alone,) = merge_duplicates([live])
    assert alone.announce_ms is None
    assert alone.result_visible_first is False
