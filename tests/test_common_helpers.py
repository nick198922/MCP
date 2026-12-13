"""scripts/common_helpers.py: the read-only SQLite helpers shared by the report scripts and the dashboard."""

import asyncio
import json
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import common_helpers as cmn  # noqa: E402


def _store(path: Path) -> Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE journal (id INTEGER PRIMARY KEY, symbol TEXT)")
    con.execute("INSERT INTO journal (symbol) VALUES ('BTCUSDT')")
    con.execute("CREATE VIEW trade_plan AS SELECT * FROM journal")  # a view is not a table
    con.commit()
    con.close()
    return path


def test_connect_ro_reads_refuses_writes_and_quotes_the_path(tmp_path):
    # '?', '#', '%' and a space would end or mangle an unquoted URI file name (and could drop mode=ro)
    p = _store(tmp_path / "a b?mode=rwc#x%20.sqlite")
    con = cmn.connect_ro(p)
    try:
        assert con.execute("SELECT symbol FROM journal").fetchall() == [("BTCUSDT",)]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            con.execute("INSERT INTO journal (symbol) VALUES ('X')")
    finally:
        con.close()
    assert sorted(x.name for x in tmp_path.iterdir()) == [p.name]  # nothing created next to it


def test_connect_ro_never_creates_a_missing_file(tmp_path):
    with pytest.raises(sqlite3.OperationalError):
        cmn.connect_ro(str(tmp_path / "none.sqlite"))
    assert not (tmp_path / "none.sqlite").exists()


def test_connect_ro_passes_uri_and_timeout(tmp_path, monkeypatch):
    seen = {}
    real = sqlite3.connect

    def spy(database, *a, **k):
        seen.update(uri=database, kw=k)
        return real(database, *a, **k)

    monkeypatch.setattr(cmn.sqlite3, "connect", spy)
    cmn.connect_ro(_store(tmp_path / "s.sqlite")).close()
    assert seen["uri"].startswith("file:") and seen["uri"].endswith("?mode=ro")
    assert seen["kw"] == {"uri": True, "timeout": 5}
    cmn.connect_ro(tmp_path / "s.sqlite", timeout=10).close()
    assert seen["kw"]["timeout"] == 10


def test_open_ro_reasons_and_never_raises(tmp_path, monkeypatch):
    assert cmn.open_ro(tmp_path / "none.sqlite") == (None, "missing")
    con, why = cmn.open_ro(_store(tmp_path / "s.sqlite"))
    try:
        assert why is None and con.execute("SELECT count(*) FROM journal").fetchone() == (1,)
    finally:
        con.close()

    def boom(*a, **k):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(cmn.sqlite3, "connect", boom)
    assert cmn.open_ro(tmp_path / "s.sqlite") == (None, "unreadable: OperationalError")


def test_open_ro_permission_error_from_exists():
    class Closed:  # exists() on a path under a directory without +x raises PermissionError
        def exists(self) -> bool:
            raise PermissionError("closed")

    assert cmn.open_ro(Closed()) == (None, "unreadable: PermissionError")


def test_backup_db_copies_through_a_quoted_read_only_source(tmp_path):
    # a space and '?' in both paths: the source is opened read-only by its real name, nothing else is created
    (tmp_path / "src dir").mkdir()
    src = _store(tmp_path / "src dir" / "a b?mode=rwc.sqlite")
    dst = tmp_path / "out dir?x" / "new" / "copy b?.sqlite"  # parent dirs created
    cmn.backup_db(src, dst)
    con = cmn.connect_ro(dst)
    try:
        assert con.execute("SELECT symbol FROM journal").fetchall() == [("BTCUSDT",)]
        assert cmn.has_table(con, "journal")
    finally:
        con.close()
    assert sorted(x.name for x in src.parent.iterdir()) == [src.name]
    assert sorted(x.name for x in dst.parent.iterdir()) == [dst.name]
    stale = sqlite3.connect(dst)
    stale.execute("INSERT INTO journal (symbol) VALUES ('STALE')")
    stale.commit()
    stale.close()
    cmn.backup_db(str(src), dst)  # a str source works and an existing copy is replaced, not merged
    con = cmn.connect_ro(dst)
    try:
        assert con.execute("SELECT count(*) FROM journal").fetchone() == (1,)
    finally:
        con.close()


def test_backup_db_missing_source_raises_and_creates_nothing(tmp_path):
    with pytest.raises(sqlite3.OperationalError):
        cmn.backup_db(tmp_path / "no ne?.sqlite", tmp_path / "out" / "copy.sqlite")
    assert not (tmp_path / "no ne?.sqlite").exists()
    assert not (tmp_path / "out").exists()  # not even the destination directory


def test_backup_db_closes_both_connections_on_failure(tmp_path, monkeypatch):
    closed = []
    real = sqlite3.connect

    class Con:
        def __init__(self, c):
            self.c = c

        def backup(self, other):
            raise sqlite3.OperationalError("disk I/O error")

        def close(self):
            closed.append(self)
            self.c.close()

    src = _store(tmp_path / "s.sqlite")
    monkeypatch.setattr(cmn.sqlite3, "connect", lambda *a, **k: Con(real(*a, **k)))
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        cmn.backup_db(src, tmp_path / "c.sqlite")
    assert len(closed) == 2


def test_has_table(tmp_path):
    con = cmn.connect_ro(_store(tmp_path / "s.sqlite"))
    try:
        assert cmn.has_table(con, "journal") is True
        assert cmn.has_table(con, "trade_plan") is False  # a view of that name is not a table
        assert cmn.has_table(con, "demo_trade") is False
        assert cmn.has_table(con, "journal' OR '1'='1") is False  # a parameter, not SQL
    finally:
        con.close()


def test_rss_mb_is_peak_rss_in_mb(monkeypatch):
    seen = []

    class Usage:
        ru_maxrss = 1537  # KiB on Linux

    def fake(who):
        seen.append(who)
        return Usage()

    monkeypatch.setattr(cmn.resource, "getrusage", fake)
    v = cmn.rss_mb()
    assert isinstance(v, float) and v == 1537 / 1024.0  # same value the '/ 1024.0' copies gave
    assert f"{v:.0f}" == "2"
    assert seen == [cmn.resource.RUSAGE_SELF]


def test_rss_mb_real_process():
    assert cmn.rss_mb() > 0


@pytest.mark.parametrize(
    "name",
    ["verify_negrisk_step0", "verify_pm_touch", "verify_unlock_schedules", "verify_free_supply_history"],
)
def test_scripts_use_the_shared_rss_mb(name):
    # item 36 of the standing-improvements card: the local copies are gone, the script logs through common_helpers
    mod = __import__(name)
    assert not hasattr(mod, "rss_mb") and not hasattr(mod, "resource")
    assert mod.cmn.rss_mb is cmn.rss_mb


def test_write_json_is_compact_atomic_and_makes_the_directory(tmp_path):
    p = tmp_path / "a" / "b" / "x.json"
    obj = {"k": [1, 2.5, None], "s": "é", "n": {"z": True}}
    cmn.write_json(p, obj)
    # byte for byte what the local 'wr' copies wrote: json.dumps with (",", ":") separators, ensure_ascii on
    assert p.read_text() == '{"k":[1,2.5,null],"s":"\\u00e9","n":{"z":true}}'
    assert sorted(f.name for f in p.parent.iterdir()) == ["x.json"]  # the temp file was renamed over x.json
    cmn.write_json(p, [3])  # overwrites
    assert p.read_text() == "[3]"
    assert cmn.read_json(p) == [3]


def test_write_json_tmp_name_carries_the_pid_and_a_counter(tmp_path, monkeypatch):
    # item 584: was p.with_suffix(".tmp"), one name for every process writing p
    seen = []
    real = Path.replace

    def spy(self, target):
        seen.append((self.name, Path(target).name))
        return real(self, target)

    monkeypatch.setattr(Path, "replace", spy)
    monkeypatch.setattr(cmn.os, "getpid", lambda: 4242)
    cmn.write_json(tmp_path / "x.json", {})
    cmn.write_json(tmp_path / "x.json", {})
    (a, ta), (b, tb) = seen
    assert ta == tb == "x.json"
    assert a.startswith("x.4242.") and a.endswith(".tmp") and b.startswith("x.4242.") and b.endswith(".tmp")
    assert a != b  # the counter differs between two calls of one process
    assert [f.name for f in tmp_path.glob("*.json")] == ["x.json"]  # what the cache readers glob


def _aged(p: Path, days: float = 2, text: str = "{") -> Path:
    p.write_text(text)
    t = cmn.time.time() - days * 86400
    cmn.os.utime(p, (t, t))
    return p


def test_unique_tmp_sweeps_only_stale_orphans_of_its_own_name(tmp_path):
    # item 610: a writer killed by kill -9 / OOM left '<stem>.<PID>.<n><suffix>' behind for good
    target = _aged(tmp_path / "x.json", text="[1]")  # the target, old as well
    stale = [_aged(tmp_path / "x.111.0.tmp"), _aged(tmp_path / "x.4242.17.tmp")]
    stale_part = _aged(tmp_path / "x.111.3.part")
    fresh = tmp_path / "x.222.0.tmp"
    fresh.write_text("{")  # a live writer's temp file
    kept = [  # stale too, but not this target's pattern for '.tmp'
        _aged(tmp_path / name)
        for name in (
            "y.111.0.tmp",  # other stem
            "xx.111.0.tmp",
            "x.111.0.json",  # other suffix
            "x.111.0.tmp.bak",
            "x.111.tmp",  # not '<digits>.<digits>'
            "x.a.0.tmp",
            "x.1.2.3.tmp",
            "x..0.tmp",
            "x.tmp",
            "notes.txt",
        )
    ]
    (tmp_path / "x.333.0.tmp").mkdir()  # a directory with a matching name
    t = cmn.time.time() - 2 * 86400
    cmn.os.utime(tmp_path / "x.333.0.tmp", (t, t))
    link = tmp_path / "x.444.0.tmp"
    link.symlink_to(stale_part)  # a symlink with a matching name
    cmn.os.utime(link, (t, t), follow_symlinks=False)
    (tmp_path / "sub").mkdir()
    deeper = _aged(tmp_path / "sub" / "x.111.0.tmp")  # another directory

    name = cmn.unique_tmp(target)
    assert name.parent == tmp_path and name.name.endswith(".tmp") and not name.exists()
    assert not any(p.exists() for p in stale)
    assert stale_part.exists()  # '.part' is swept only by a '.part' call
    assert fresh.exists() and all(p.exists() for p in kept) and deeper.exists()
    assert (tmp_path / "x.333.0.tmp").is_dir() and link.is_symlink()
    assert target.read_text() == "[1]"

    cmn.unique_tmp(target, ".part")
    assert not stale_part.exists() and fresh.exists() and all(p.exists() for p in kept)
    assert link.is_symlink()  # dangling now, still not removed


def test_unique_tmp_sweep_keeps_the_target_and_never_raises(tmp_path, monkeypatch):
    target = _aged(tmp_path / "x.5.6.tmp", text="keep")  # a target whose own name looks like a temp name
    orphan = _aged(tmp_path / "x.5.6.7.8.tmp")
    cmn.sweep_stale_tmp(target)
    assert target.read_text() == "keep" and not orphan.exists()
    other = _aged(tmp_path / "x.5.6.9.9.tmp")

    def gone(path, *a, **k):
        raise FileNotFoundError(path)  # another process swept it first

    monkeypatch.setattr(cmn.os, "unlink", gone)
    cmn.unique_tmp(target)  # no exception
    assert other.exists()
    cmn.unique_tmp(tmp_path / "missing dir" / "x.json")  # a missing directory: nothing to sweep, no exception
    # a file just under a day old stays, one just over goes (now passed in)
    monkeypatch.undo()
    edge = _aged(tmp_path / "e.1.1.tmp", days=0)
    m = edge.stat().st_mtime
    cmn.sweep_stale_tmp(tmp_path / "e.json", now=m + cmn.TMP_MAX_AGE_S - 1)
    assert edge.exists()
    cmn.sweep_stale_tmp(tmp_path / "e.json", now=m + cmn.TMP_MAX_AGE_S + 1)
    assert not edge.exists()


def test_write_json_two_writers_on_the_same_file_both_finish(tmp_path, monkeypatch):
    # two processes (or threads) write the same cache file: write A, write B, rename A, rename B. With one shared
    # 'x.tmp' the second rename found it gone (FileNotFoundError) and B's writer died
    barrier = threading.Barrier(2, timeout=10)
    real = Path.replace

    def held(self, target):
        barrier.wait()  # both temp files are written before either is renamed
        return real(self, target)

    monkeypatch.setattr(Path, "replace", held)
    p = tmp_path / "c" / "x.json"
    errors = []

    def run(obj):
        try:
            cmn.write_json(p, obj)
        except Exception as e:  # noqa: BLE001 - collected and asserted below
            errors.append(e)

    threads = [threading.Thread(target=run, args=(obj,)) for obj in ({"w": "a"}, {"w": "b"})]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert errors == []
    assert cmn.read_json(p) in ({"w": "a"}, {"w": "b"})  # whole, from one writer
    assert sorted(f.name for f in p.parent.iterdir()) == ["x.json"]  # no temp file left behind


@pytest.mark.parametrize("fail", ["write_text", "replace"])
def test_write_json_failed_write_removes_its_temp_file(tmp_path, monkeypatch, fail):
    def boom(self, *a, **k):
        if fail == "write_text":
            with Path.open(self, "w") as f:
                f.write("{")  # a partial temp file, as a full disk leaves it
        raise OSError("disk full")

    monkeypatch.setattr(Path, fail, boom)
    p = tmp_path / "d" / "x.json"
    with pytest.raises(OSError, match="disk full"):
        cmn.write_json(p, {"k": 1})
    assert list(p.parent.iterdir()) == []  # neither x.json nor a temp file


WR_ALIASED = [  # item 584: byte-identical local 'wr' copies (mkdir + compact JSON via with_suffix(".tmp")) replaced
    "verify_course_s14_ema",  # s1.wr / s14.wr in the course scripts
    "verify_funding_crowding",  # fc.wr in the cross-section scripts
    "verify_listing_drift",
    "verify_news_events",  # v0.wr in verify_news_events_0b / 0c / 0d, verify_market_makers_news
]


@pytest.mark.parametrize("name", WR_ALIASED)
def test_scripts_write_through_the_shared_write_json(name):
    mod = __import__(name)
    assert mod.wr is cmn.write_json  # the name stays a module attribute for the scripts that call it from here


def test_inline_temp_writes_now_go_through_write_json(tmp_path, monkeypatch):
    # item 584: the inline mkdir + compact dump + with_suffix(".tmp") rename in verify_session_stop_hunt.fetch and
    # verify_tradfi_offhours_reopen.Fetcher.one became write_json
    vssh, vtor = __import__("verify_session_stop_hunt"), __import__("verify_tradfi_offhours_reopen")
    assert vssh.write_json is cmn.write_json
    calls = []
    real = cmn.write_json
    monkeypatch.setattr(cmn, "write_json", lambda p, obj: (calls.append(p.name), real(p, obj)))
    path = tmp_path / "k" / "SPY" / "2025-01.json"

    async def go():
        return [[1, 2.5]]

    fx = vtor.Fetcher()
    asyncio.run(fx.one(path, go))
    assert calls == ["2025-01.json"] and fx.done == 1
    assert path.read_text() == "[[1,2.5]]"
    assert sorted(f.name for f in path.parent.iterdir()) == ["2025-01.json"]


def test_read_json_roundtrip_and_errors(tmp_path):
    p = tmp_path / "x.json"
    obj = {"a": [1, {"b": "c"}], "f": 0.1}
    cmn.write_json(p, obj)
    assert cmn.read_json(p) == obj
    with pytest.raises(FileNotFoundError):
        cmn.read_json(tmp_path / "missing.json")
    (tmp_path / "bad.json").write_text("{")
    with pytest.raises(ValueError):
        cmn.read_json(tmp_path / "bad.json")


def test_ymd_day():
    assert cmn.ymd_day(0) == "1970-01-01"
    assert cmn.ymd_day(19723) == "2024-01-01"  # 1704067200 s / 86400
    assert cmn.ymd_day(19782) == "2024-02-29"
    assert cmn.ymd_day(-1) == "1969-12-31"


def test_ymd_ms():
    assert cmn.ymd_ms(0) == "1970-01-01"
    assert cmn.ymd_ms(1_704_067_200_000) == "2024-01-01"
    assert cmn.ymd_ms(1_704_067_199_999) == "2023-12-31"  # the last millisecond of a day stays in that day
    assert cmn.ymd_ms(1_709_193_600_000) == "2024-02-29"  # a Deribit expiry, 08:00 UTC
    assert cmn.ymd_ms(1_709_193_600_000.0) == "2024-02-29"  # float milliseconds, as some callers pass
    assert cmn.ymd_ms(-1) == "1969-12-31"


def test_ymd_ms_matches_the_removed_copies():
    # the local 'ymd' copies were datetime.fromtimestamp(t / 1000, UTC).strftime("%Y-%m-%d"), with or without tz=
    from datetime import UTC, datetime

    for t in (0, 1, 86_399_999, 86_400_000, 1_609_459_200_000, 1_704_067_199_999, 1_760_000_000_123, 1_790_000_000_000.5):
        assert (
            cmn.ymd_ms(t)
            == datetime.fromtimestamp(t / 1000, UTC).strftime("%Y-%m-%d")
            == datetime.fromtimestamp(t / 1000, tz=UTC).strftime("%Y-%m-%d")
        )


SIXTH_ROUND = {  # item 37 of the standing-improvements card: local copies removed in favour of common_helpers
    "verify_funding_settlement": ["rss_mb", "rd", "wr", "ymd"],
    "verify_spot_perp_flow": ["rss_mb", "rd", "wr", "ymd"],
    "verify_alt_downside_beta": ["rd", "wr", "ymd"],
    "verify_market_makers_depth": ["rss_mb", "rd", "wr"],
    "verify_hodler_step0": ["rss_mb", "rd", "wr"],
    "verify_alt_basket_leverage": ["rss_mb", "rd", "ymd"],
    "verify_post_listing_midage": ["rss_mb", "ymd"],
    "verify_carry_a_bybit_inventory": ["rss_mb", "rd"],
    "verify_hl_spot_perp_carry": ["rss_mb", "rd"],
    "verify_xs_factor_ic_panel": ["ymd"],
}


@pytest.mark.parametrize("name", sorted(SIXTH_ROUND))
def test_scripts_use_the_shared_json_and_day_helpers(name):
    mod = __import__(name)
    for local in SIXTH_ROUND[name]:
        assert not hasattr(mod, local), local
    if "rss_mb" in SIXTH_ROUND[name]:
        assert not hasattr(mod, "resource")
    assert mod.cmn is cmn


SEVENTH_ROUND = {  # item 38 of the standing-improvements card: 'ymd' here took epoch milliseconds -> cmn.ymd_ms
    "verify_perp_launch_existing": ["rss_mb", "ymd", "rd", "wr"],
    "verify_funding_interval_cut": ["rss_mb", "ymd"],
    "verify_coinm_funding": ["rss_mb", "ymd"],
    "verify_dvol_filtered_straddle": ["rss_mb", "ymd"],
    "verify_assistant_recs": ["rss_mb", "ymd"],
    "verify_daily_iv_har": ["rss_mb", "ymd"],
    "verify_vrp_real_marks": ["rss_mb", "ymd"],
    "verify_strangle_sell_far": ["rss_mb", "ymd"],
    "verify_event_straddle": ["ymd"],
    "verify_weekly_straddle": ["ymd"],
}


@pytest.mark.parametrize("name", sorted(SEVENTH_ROUND))
def test_scripts_use_the_shared_ymd_ms(name):
    mod = __import__(name)
    for local in SEVENTH_ROUND[name]:
        assert not hasattr(mod, local), local
    if "rss_mb" in SEVENTH_ROUND[name]:
        assert not hasattr(mod, "resource")
    assert mod.cmn is cmn


RSS_MB_IMPORTED = [  # item 75 of the standing-improvements card: 'from common_helpers import rss_mb' replaced the copy
    "verify_btc_shock_alt_lag",
    "verify_carry_a_delisting",  # dl.rss_mb in verify_carry_a_entry_filter
    "verify_catalyst_scalp",
    "verify_course_s14_ema",
    "verify_course_s1_spot_alts",
    "verify_course_step2_early_exit",
    "verify_course_step3_s18",
    "verify_course_step4_fvg_ob",
    "verify_course_step5_s17",
    "verify_course_step6_s13",
    "verify_course_step7_basics",  # s7.rss_mb in verify_deviation_weekly_trend
    "verify_course_step8_macro_drift",
    "verify_demo_context_filters",
    "verify_demo_stop_management",  # dsm.rss_mb in verify_short_setups / verify_trail_no_target
    "verify_expiry_pin_mirror",
    "verify_gex_taker_flow",
    "verify_macro_b1b",
    "verify_macro_regimes",
    "verify_macro_release",
    "verify_macro_slow",
    "verify_mark_stop",
    "verify_market_makers_onchain",  # base.rss_mb in verify_market_makers_b2
    "verify_news_events",  # v0.rss_mb in verify_news_events_0b / 0c / 0d, verify_market_makers_news
    "verify_ny_midnight_open",
    "verify_oi_liquidation_flush",
    # item 87, second batch
    "verify_per_asset_recheck",
    "verify_pm_dislocation_reversion",
    "verify_pm_favorites",
    "verify_pm_longdated_tail_no",
    "verify_pre_event_vol",
    "verify_premarket_fade",
    "verify_premarket_inventory",
    "verify_regime_side",  # vrs.rss_mb in verify_seller_exhaustion
    "verify_risk_overlay",
    "verify_session_stop_hunt",  # 'from verify_session_stop_hunt import rss_mb' in verify_session_stop_hunt_fx
    "verify_setup_passport",  # vsp.rss_mb in the verify_s*_modules scripts (also inside Pool workers)
    "verify_smart_money_polymarket_h1",
    "verify_smt_divergence",
    "verify_tradfi_offhours_reopen",
    "verify_usde_funding",
    # item 91: '/ 1024.0' copies (same float as '/ 1024') and 'return v0.rss_mb()' wrappers (v0.rss_mb is the helper)
    "verify_option_modules",
    "verify_pm_h7_qlike",
    "verify_news_events_0b",
    "verify_news_events_0c",
    "verify_news_events_0d",
    "verify_market_makers_news",
]


@pytest.mark.parametrize("name", RSS_MB_IMPORTED)
def test_scripts_import_the_shared_rss_mb(name):
    mod = __import__(name)
    assert mod.rss_mb is cmn.rss_mb  # the name stays a module attribute for the scripts that read it from here
    assert not hasattr(mod, "resource")


RSS_LABEL = {  # item 123: local 'rss() -> str' labels now format cmn.rss_mb() instead of reading ru_maxrss themselves
    "verify_carry_modules": "",
    "verify_market_flow_reader": "peak RSS ",
    "verify_oi_turnover_short": "peak RSS ",
    "verify_pump_fade": "rss ",
    "verify_residual_momentum_short_leg": "peak RSS ",
    "verify_sector_pair_spread": "rss ",
    "verify_taker_imbalance": "peak RSS ",
    "verify_toptrader_divergence": "peak RSS ",
    "verify_weekend_idio_reversal": "peak RSS ",
    "verify_xs_anchor_nearness": "peak RSS ",
    "verify_xs_factor_ic_panel": "peak RSS ",
    "verify_xs_volume_liquidity_factors": "peak RSS ",
}


@pytest.mark.parametrize("name", sorted(RSS_LABEL))
def test_script_rss_labels_use_the_shared_rss_mb(name, monkeypatch):
    mod = __import__(name)
    assert mod.cmn is cmn and not hasattr(mod, "resource")
    for kib in (1, 511, 512, 1537, 2_097_663, 52_428_800):

        class Usage:
            ru_maxrss = kib

        monkeypatch.setattr(cmn.resource, "getrusage", lambda who, u=Usage: u())
        # the removed body: f"<prefix>{resource.getrusage(RUSAGE_SELF).ru_maxrss / 1024:.0f} MB"
        assert mod.rss() == f"{RSS_LABEL[name]}{kib / 1024:.0f} MB"
    assert mod.rss() == f"{RSS_LABEL[name]}51200 MB"


# item 561: the verify_pm_* writers store a failed request as {"error": f"{type}: {str(e)[:200]}", <data key>: empty};
# 200 non-ASCII characters dump as \uXXXX (6 bytes each), far over the old 600-byte "never re-read" shortcut
LONG_ERR = "ProviderError: polymarket:clob: backend_error: HTTP 503: " + "помилка сервера " * 13


def _dump(p: Path, obj: object, **kw) -> Path:
    p.write_text(json.dumps(obj, **kw))
    return p


def test_needs_fetch_error_record_of_any_size(tmp_path):
    small = _dump(tmp_path / "s.json", {"error": "TimeoutError: ", "pts": []})
    big = _dump(tmp_path / "b.json", {"error": LONG_ERR[:200], "pts": {}})
    compact = _dump(tmp_path / "c.json", {"error": LONG_ERR, "trades": []}, separators=(",", ":"))  # write_json style
    assert big.stat().st_size > 600 and compact.stat().st_size > 600  # the old code kept both forever
    assert cmn.needs_fetch(small) and cmn.needs_fetch(big) and cmn.needs_fetch(compact)


def test_needs_fetch_keeps_whole_answers_and_reads_only_the_ends(tmp_path, monkeypatch):
    pts = [{"t": 1_790_000_000 + 60 * i, "p": 0.1} for i in range(500)]
    q = _dump(tmp_path / "q.json", {"n": 500, "step": 60, "pts": pts})
    t = _dump(tmp_path / "t.json", {"trades": [{"price": 0.1, "title": "error"} for _ in range(50)]})
    nested = _dump(tmp_path / "n.json", {"trades": [{"error": "x"}]})  # an "error" key inside the data is not a record
    empty = _dump(tmp_path / "e.json", {"n": 0, "step": None, "pts": []})
    assert q.stat().st_size > 10_000
    read: list[int] = []
    real_open = Path.open

    class Spy:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.f.close()

        def seek(self, *a):
            return self.f.seek(*a)

        def read(self, n=-1):
            r = self.f.read(n)
            read.append(len(r))
            return r

    monkeypatch.setattr(Path, "open", lambda self, *a, **k: Spy(real_open(self, *a, **k)))
    for p in (q, t, nested, empty):
        assert not cmn.needs_fetch(p), p.name
    assert read and max(read) <= 16  # head and tail only, never the whole file


@pytest.mark.parametrize(
    "text",
    [
        "",  # empty (e.g. disk full while writing)
        '{"n": 3, "step": 60, "pts": [{"t": 1, "p": 0.1}, {"t": 2',  # cut short
        '{"n": 60, "step": 60, "pts": [' + ", ".join(['{"t": 1, "p": 0.1}'] * 60)[:-3],  # cut short, > 600 bytes
        '{"error": "ProviderError: HTTP 503',  # a cut-short error record
        "null",
        "[]",
        "garbage",
    ],
    ids=["empty", "truncated", "truncated-large", "truncated-error", "null", "list", "garbage"],
)
def test_needs_fetch_damaged_file_is_fetched_again(tmp_path, text):
    p = tmp_path / "x.json"
    p.write_text(text)
    assert cmn.needs_fetch(p)


def test_needs_fetch_missing_or_unreadable(tmp_path):
    assert cmn.needs_fetch(tmp_path / "none.json")
    assert cmn.needs_fetch(tmp_path)  # a directory: IsADirectoryError is an OSError


@pytest.mark.parametrize("name", ["verify_pm_longdated_tail_no", "verify_pm_yes_calibration"])
def test_pm_scripts_use_the_shared_needs_fetch(name, tmp_path):
    # both scripts had the same local '_needs_fetch' with the 600-byte shortcut; a long error record written by the
    # script's own _write is fetched again, a long answer is not
    mod = __import__(name)
    assert mod._needs_fetch is cmn.needs_fetch
    err, ok = tmp_path / "err.json", tmp_path / "ok.json"
    mod._write(err, {"error": LONG_ERR[:200], "pts": []})
    mod._write(ok, {"n": 200, "step": 60, "pts": [{"t": 1_790_000_000 + i, "p": 0.1} for i in range(200)]})
    assert err.stat().st_size > 600 and ok.stat().st_size > 600
    assert mod._needs_fetch(err) and not mod._needs_fetch(ok)


def test_pm_favorites_trades_file_skips_a_long_own_error_record(tmp_path, monkeypatch):
    # favorites imports _needs_fetch from yes-calibration (review of item 561, note 2): a long {"error": ...} in its own
    # cache must fall through to the intact yes-calibration file, not be returned as data
    fav = __import__("verify_pm_favorites")
    yes = tmp_path / "yes"
    monkeypatch.setattr(fav, "YES_CACHE", yes)
    mid, h = "0xabc123", 24
    own, cal = fav.tpath(tmp_path / "fav", mid, h), fav.yes_tpath(yes, mid, h)
    fav._write(own, {"error": LONG_ERR[:200], "trades": []})  # the favorites trades stage's error record
    fav._write(cal, {"trades": [{"price": 0.93, "size": 10.0, "timestamp": 1_790_000_000}]})
    assert own.stat().st_size > 600
    assert fav.trades_file(tmp_path / "fav", mid, h) == cal
    cal.unlink()  # no intact file anywhere: nothing to read, the pair is fetched again
    assert fav.trades_file(tmp_path / "fav", mid, h) is None
