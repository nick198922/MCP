"""scripts/dashboard.py: the project dashboard (pure helpers and the page)."""

import json
import re
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import dashboard as db  # noqa: E402

H = 3600.0


def test_usage_eta_from_samples_after_the_last_reset():
    now = 100 * 86400.0
    samples = [(now - 30 * H, 90.0), (now - 26 * H, 3.0), (now - 20 * H, 10.0), (now - 2 * H, 28.0), (now, 30.0)]
    t = db.usage_eta(samples, now, 97.0)
    # within the last 24 h: 10 % at -20 h, 30 % now -> 24 % a day; 67 points left -> 67 h
    assert t["rate_per_day"] == pytest.approx(24.0)
    assert t["eta"] == pytest.approx(now + 67 / 24 * 86400)
    assert db.usage_eta([(now, 50.0)], now, 97.0) == {"rate_per_day": None, "eta": None}
    assert db.usage_eta([(now - 10 * H, 98.0), (now, 98.5)], now, 97.0)["eta"] is None


def test_history_rows_newest_first_without_markup():
    lines = [
        "2026-10-17_005046\tdelivered\t✅ **Агенти здали крок:** `agent/x`\t⏱ 0 год 49 хв · ліміт",
        "2026-10-17_014721\terror\t❌ збій",
        "broken line",
    ]
    rows = db.history_rows(lines)
    assert [r["status"] for r in rows] == ["error", "delivered"]
    assert rows[1]["when"] == "17.10 00:50" and rows[1]["text"] == "✅ Агенти здали крок: agent/x" and rows[1]["cost"].startswith("⏱")


def test_table_freshness_reads_seconds_millis_and_days(tmp_path):
    p = tmp_path / "t.sqlite"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE funding_hist (ts INTEGER)")
    con.execute("CREATE TABLE ohlcv_hist (ts INTEGER)")
    con.execute("CREATE TABLE trader_snapshot (day TEXT)")
    now = 1_800_000_000.0
    con.execute("INSERT INTO funding_hist VALUES (?)", (int(now - 600),))
    con.execute("INSERT INTO ohlcv_hist VALUES (?)", (int((now - 10 * 86400) * 1000),))
    con.execute("INSERT INTO trader_snapshot VALUES ('2027-01-15')")
    con.commit()
    con.close()
    rows = {r["table"]: r for r in db.table_freshness(p, now)}
    assert rows["funding_hist"]["ok"] is True and rows["funding_hist"]["age_s"] == pytest.approx(600)
    assert rows["ohlcv_hist"]["ok"] is False and rows["funding_hist"]["rows"] == 1
    assert "trader_snapshot" in rows and "basis_hist" not in rows
    assert rows["trader_snapshot"]["age_s"] == pytest.approx(8 * H)  # 2027-01-15 08:00 UTC; a day row counts from midnight
    assert db.table_freshness(tmp_path / "none.sqlite", now) == []


def _project_snap() -> dict:
    return {
        "generated_at": 1_800_000_000.0,
        "agents": {
            "line": "🟢 Працюють над кроком з 10:10",
            "activity": "квант (10:47) працює: «<script>»",
            "work": ("agent/2026-10-17-x", 2),
            "parked": [("agent/2026-10-17-fx", "17.10 20:30")],
            "awaiting_review": ["agent/2026-10-17-y"],
            "counts_24h": {"delivered": 11, "error": 1},
            "history": [{"when": "17.10 08:31", "status": "delivered", "text": "здано", "cost": "⏱ 1 год"}],
            "progress": ["**10:47 квант:** Running stage 0"],
            "doctor": "",
        },
        "usage": {
            "five_hour": {"pct": 66.0, "resets_at": "2026-10-17T09:10:00+00:00"},
            "seven_day": {"pct": 85.0, "resets_at": "2026-10-20T17:00:00+00:00"},
            "trend": {"rate_per_day": 18.6, "eta": 1_800_100_000.0, "eta_owner_only": None, "limit": 97.0, "owner_only_at": 80.0},
        },
        "cards": [
            {
                "name": "IDEA-20261017-forward-paper-carry",
                "title": "паперовий carry",
                "status": "accepted",
                "verdict": "",
                "owner": True,
                "order": 2,
                "report": "",
            },
            {
                "name": "IDEA-20261016-session-stop-hunt",
                "title": "SSH",
                "status": "rejected",
                "verdict": "−0.214R",
                "owner": True,
                "order": None,
                "report": "",
            },
        ],
        "progress": {
            "done": 30,
            "total": 90,
            "pct": 33.3,
            "groups": [{"label": "Фінал: прогін і обгортка", "done": 0, "total": 5}],
            "cards_left": 40,
            "pace": 8.0,
            "eta_days": 5.0,
        },
        "commits": [["abc1234", "17.10 12:00", "Owner's decisions"]],
        "commits_24h": 3,
        "questions": ["Q-1: ключ?"],
        "services": [{"label": "MCP", "unit": "tradedesk-mcp", "state": "active"}],
        "machine": {
            "mem_total": 12 * 1024**3,
            "mem_used": 1024**3,
            "load": ["0.1", "0.1", "0.1"],
            "uptime_s": 86400.0,
            "disk_used": 22 * 1024**3,
            "disk_total": 193 * 1024**3,
            "db_bytes": 100 * 1024**2,
            "backup_age_s": 3600.0,
        },
        "tables": [{"label": "funding", "table": "funding_hist", "rows": 12345, "age_s": 600.0, "ok": True}],
    }


def test_render_has_all_sections_and_escapes():
    page = db.render(_project_snap())
    for text in (
        "Прогрес проєкту",
        "Фінал: прогін і обгортка",
        "Агенти зараз",
        "Ліміт Claude",
        "Черга",
        "Результати перевірок",
        "Кроки агентів",
        "Сервер",
        "Колектор даних",
        "Останні зміни в main",
        "Питання агентів до тебе",
        "паперовий carry",
        "12 345",
        "agent/2026-10-17-y",
    ):
        assert text in page
    assert "«<script>»" not in page and "«&lt;script&gt;»" in page  # the only <script> is the tooltip one
    assert page.count("<script>") == 1 and "querySelectorAll('.info')" in page
    assert "http-equiv='refresh'" in page and 'class="bar"' in page
    assert "href='/brief'" in page  # the «Ринок» tab


def test_system_tab_follows_panel_rules():
    # standing improvements, item 65: docs/design/PANEL.md rules 1-7 on the «Система» tab
    import re

    page = db.render(_project_snap())
    main = page[page.index("<main>") : page.index("</main>")]
    # 1. «what now» and «what to do» first
    assert main.index("class='lead'") < main.index("<div class='tiles'>") < main.index("Агенти зараз")
    assert "<span class='chip ev'>чекають тебе</span>" in main and "Чекають твого перегляду PR: 1; відкритих питань агентів: 1." in main
    # 2. every tile has an action line of at most 8 words
    tiles = re.findall(r"<div class='tile[^']*'>.*?</div>", main)
    assert len(tiles) == 4
    acts = [re.search(r"<span class='act'>(.*?)</span>", t) for t in tiles]
    assert all(acts) and all(len(x.group(1).split()) <= 8 for x in acts)
    assert "<span class='v'>85 %</span>" in main and "агенти лише на твоїх картках" in main  # 85 % ≥ OWNER_ONLY_AT
    assert "<span class='v'>2</span><span class='s '>PR 1 · питань 1</span>" in main
    # 3. every «i» on the tab is an instruction (low → do, high → do), not the long «for a trade» form
    assert "Для угоди:" not in page and page.count("<span class='do'>") >= 2 * page.count("<span class='info'")
    # 4. the secondary blocks are folded, each with its one-line summary and a stable id for the auto-refresh
    folds = re.findall(r"<section class='wide fold' id='(p-\w+)'><details><summary>.*?<span class='fs'>(.*?)</span>", main)
    assert dict(folds) == {
        "p-limit": "тиждень 85 % · 5 год 66 % · темп +18.6 п. п./добу",
        "p-progress": "33 % · зроблено 30 з 90 кроків · ≈ 5 дн. роботи агентів",
        "p-queue": "твоїх карток 1 · від агентів 0 · далі: паперовий carry",
        "p-results": "підтверджено 0 · форвард 0 · без вердикту 0 · відхилено 1",
        "p-steps": "за добу здано 11 з 12 · останній 17.10 08:31 — здано",
        "p-collector": "свіжі 1 з 1 таблиць",
        "p-server": "диск 11 % · пам&#x27;ять 8 % · бекап 1 год тому",
        "p-changes": "комітів за добу 3 · останній 17.10 12:00 — Owner&#x27;s decisions",
    }
    # item 331: no history / no commit count keep the old forms (no count to show, never a crash)
    bare = _project_snap()
    bare["agents"] = bare["agents"] | {"counts_24h": {}, "history": []}
    bare.pop("commits_24h")
    p0 = db.render(bare)
    assert "<span class='fs'>кроків ще немає</span>" in p0 and "<span class='fs'>останній 17.10 12:00 — Owner&#x27;s decisions</span>" in p0
    assert "<details open>" not in main
    # 6. what waits for the owner stays open, above the folds
    assert main.index("Питання агентів до тебе") < main.index("class='wide fold'") and "Q-1: ключ?" in main
    # 5. the caveats once, at the bottom, and no longer inside the blocks
    assert page.count("<b>Застереження</b>") == 1 and page.index("</main>") < page.index("<b>Застереження</b>")
    for text in ("кожен крок важить однаково", "Ліміт спільний", "спільний із твоїми сесіями"):
        assert text not in main, text
    assert "Ліміт Claude спільний із твоїми сесіями: від 80 % агенти беруть лише твої картки, від 97 % — пауза." in page


def test_system_lead_and_tiles_name_the_first_thing_that_needs_the_owner():
    def lead(**changes) -> str:
        s = _project_snap() | changes
        return db.system_lead(db.system_status(s))

    def agents(**kw) -> dict:
        return _project_snap()["agents"] | kw

    calm = {"agents": agents(awaiting_review=[]), "questions": []}
    low = {"five_hour": {"pct": 10.0, "resets_at": None}, "seven_day": {"pct": 40.0, "resets_at": None}, "trend": {"rate_per_day": None}}
    assert "<span class='chip calm'>усе працює</span>" in lead(**calm, usage=low) and "нічого робити не треба" in lead(**calm, usage=low)
    assert "лише твої картки" in lead(**calm)  # the fixture's week is 85 %
    full = low | {"seven_day": {"pct": 98.0, "resets_at": None}}
    assert "агенти на паузі" in lead(**calm, usage=full) and "98 %" in lead(**calm, usage=full)
    # data lagging beats waiting PRs, a stopped service beats both
    stale = [{"label": "funding", "table": "funding_hist", "rows": 1, "age_s": 9 * 3600.0, "ok": False}]
    assert "дані відстають" in lead(tables=stale) and "старший за норму: funding" in lead(tables=stale)
    flagged = {"rows": [{"status": "low"}, {"status": "ok"}], "error": None, "window_days": 7}
    assert "серій із дірами за 7 днів: 1" in lead(health=flagged)
    down = [{"label": "MCP", "unit": "tradedesk-mcp", "state": "failed"}]
    assert "служба стоїть" in lead(services=down, tables=stale) and "Не працює: MCP." in lead(services=down, tables=stale)
    # the tiles: no usage read, a lagging table, a full disk
    s = _project_snap() | {"usage": None, "tables": stale}
    s["machine"] = s["machine"] | {"disk_used": 180 * 1024**3}
    tiles = db.block_system_tiles(db.system_status(s))
    assert "не прочитано: глянь пізніше" in tiles and "<span class='v'>0 / 1</span>" in tiles
    assert "напиши Claude, що відстає" in tiles and "напиши Claude: звільнити місце" in tiles and "class='tile t-bad'" in tiles
    page = db.render(s)  # no usage: the fold says so, the page still renders
    assert "<span class='fs'>не вдалося прочитати</span>" in page and "Блок не вдалося показати" not in page


def test_system_lead_says_the_limit_is_unknown_when_usage_was_not_read():
    # standing improvements, item 66 (b): no usage read must not read as the green «усе працює»
    s = _project_snap() | {"agents": _project_snap()["agents"] | {"awaiting_review": []}, "questions": [], "usage": None}
    lead = db.system_lead(db.system_status(s))
    assert "<span class='chip ev'>ліміт невідомий</span>" in lead and "ліміт Claude не прочитано" in lead
    assert "усе працює" not in lead and "chip calm" not in lead
    assert "ліміт невідомий" in db.render(s)


@pytest.mark.parametrize("tables", [[], [{"label": "x", "table": "x", "rows": 0, "age_s": None, "ok": None}]])
def test_system_lead_does_not_call_unchecked_collector_data_fresh(tables):
    # deferred review nits 03-05.11 (panel-system-nits, finding 1): with the limit read and nothing waiting, an
    # unreadable DB (table_freshness gives []) or no table with a norm must not read as «дані колектора свіжі»
    low = {"five_hour": {"pct": 10.0, "resets_at": None}, "seven_day": {"pct": 40.0, "resets_at": None}, "trend": {"rate_per_day": None}}
    s = _project_snap() | {"agents": _project_snap()["agents"] | {"awaiting_review": []}, "questions": [], "usage": low}
    s["tables"] = tables
    lead = db.system_lead(db.system_status(s))
    assert "<span class='chip ev'>дані не перевірено</span>" in lead and "свіжість колектора невідома" in lead
    assert "усе працює" not in lead and "chip calm" not in lead and "свіжі" not in lead.replace("свіжість", "")
    assert "дані не перевірено" in db.render(s)
    # one checked fresh table is enough for the green lead
    s["tables"] = [{"label": "x", "table": "x", "rows": 1, "age_s": 60.0, "ok": True}]
    assert "<span class='chip calm'>усе працює</span>" in db.system_lead(db.system_status(s))


@pytest.mark.parametrize("machine", [{}, None, {"mem_total": "x", "disk_total": 0, "load": None}])
def test_server_fold_survives_an_empty_machine(machine):
    # standing improvements, item 66 (a): the «Сервер» fold used m["mem_total"] directly and fell on an empty machine
    s = _project_snap() | {"machine": machine}
    page = db.render(s)
    fold = page[page.index("id='p-server'") :]
    fold = fold[: fold.index("</section>")]
    assert "<p class='empty'>даних немає</p>" in fold and "диск — · пам&#x27;ять — · бекап —" in fold
    assert "Блок не вдалося показати" not in page
    del s["machine"]
    assert "даних немає" in db.render(s)


def test_read_usage_prefers_the_agents_cache_and_throttles_own_calls(tmp_path, monkeypatch):
    import json as _json
    import time as _time

    cache = tmp_path / "usage.json"
    cache.write_text(_json.dumps({"five_hour": {"utilization": 12.0, "resets_at": "x"}, "seven_day": {"utilization": 65.0}}))
    monkeypatch.setattr(db, "USAGE_CACHE", cache)
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/.credentials.json").write_text(_json.dumps({"claudeAiOauth": {"accessToken": "t"}}))
    monkeypatch.setattr(db, "HOME", tmp_path)
    calls = []
    monkeypatch.setattr(db.urllib.request, "urlopen", lambda *a, **k: calls.append(1) or (_ for _ in ()).throw(OSError("429")))
    now = _time.time()
    assert db.read_usage(now)["seven_day"]["pct"] == 65.0 and calls == []  # fresh cache: no call
    old = now + 1500  # cache 25 min old: one own call (fails), then the cache is still used under an hour
    db._usage_last_call[0] = 0.0
    assert db.read_usage(old)["five_hour"]["pct"] == 12.0 and calls == [1]
    assert db.read_usage(old + 60)["five_hour"]["pct"] == 12.0 and calls == [1]  # throttled: no second call


def test_project_progress_counts_owner_card_steps_and_milestones():
    cards = [
        {"owner": True, "status": "testing", "steps_done": 2, "steps_total": 5},
        {"owner": True, "status": "rejected", "steps_done": 0, "steps_total": 0},
        {"owner": True, "status": "accepted", "steps_done": 0, "steps_total": 0},
        {"owner": False, "status": "accepted", "steps_done": 0, "steps_total": 9},
    ]
    md = "# P\n\n## Основа\n- [x] a\n- [x] b\n\n## Фінал\n- [ ] c\n- [ ] d\n"
    p = db.project_progress(cards, md, pace=2.0)
    assert p["groups"][0]["done"] == 3 and p["groups"][0]["total"] == 7
    assert (p["done"], p["total"]) == (5, 11) and round(p["pct"], 1) == 45.5
    assert p["cards_left"] == 4 and p["eta_days"] == 2.0
    assert db.project_progress(cards, "", pace=0.0)["eta_days"] is None


def test_delivered_pace_counts_recent_deliveries_only():
    now = datetime(2026, 10, 17, 12, 0).timestamp()
    lines = ["2026-10-16_100000\tdelivered\tx", "2026-10-15_100000\tcontinues\ty", "2026-10-01_100000\tdelivered\tz"]
    assert db.delivered_pace(lines, now, days=7) == 1 / 7


# ---------------------------------------------------------------- «Ринок» tab (/brief, assistant snapshot)

SNAP_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "assistant_snapshot_2026-10-20.json"


def _snap() -> tuple[dict, float]:
    snap, err = db.load_snapshot(SNAP_FIXTURE)
    assert err is None
    return snap, db.parse_utc(snap["asof_utc"]).timestamp()


def test_brief_renders_the_real_snapshot():
    snap, asof = _snap()
    page = db.render_brief(snap, None, asof + 300)
    for text in (
        "Головне сьогодні",
        "BTC за 120 днів і що закладають опціони",
        "Сценарії на 27.11",
        "Волатильність",
        "Події · час Київ",
        "Funding · річних",
        "Страх і жадібність",
        "16-й перцентиль за рік",
        "5 хв тому",
        "ризик-нейтральні",
        "vrp-real-marks",
        "Не інвестиційна порада",
        "Oct 2026 FOMC",
        "Hyperliquid",
        "беззбиток стреддлу до 23.10",
        "aria-current=page>Ринок",
    ):
        assert text in page, text
    assert page.count("<svg") == 2 and "старший за 30 хв" not in page and "Блок не вдалося" not in page
    if db.KYIV is not None:
        assert "28.10 20:00" in page  # 18:00 UTC FOMC in Kyiv summer time
    assert "<script" not in page and "googleapis" not in page  # no JS needed, no CDN


def test_range_probabilities_match_the_analytics_reference():
    from tradedesk.analytics.options import Smile
    from tradedesk.analytics.probability import prob_above

    snap, _ = _snap()
    F, T, pts = db.chain_smile(snap["sections"]["chain"]["data"])
    smile = Smile(F, T, [k for k, _ in pts], [v for _, v in pts])
    for K in [60000.0, 70000.0, 80000.0, F, 90000.0, 110000.0]:
        assert db.prob_above(pts, F, T, K) == pytest.approx(prob_above(smile, K), abs=1e-9)
    cuts = db.scenario_cuts(F)
    assert cuts == [70000.0, 75000.0, 80000.0, 85000.0, 90000.0, 95000.0]
    bands = db.range_probabilities(pts, F, T, cuts)
    assert len(bands) == 7 and all(b["p"] >= 0 for b in bands)
    assert sum(b["p"] for b in bands) == pytest.approx(1.0)
    assert bands[3]["lo"] == 80000.0 and bands[3]["p"] == max(b["p"] for b in bands)  # the forward's band is the likeliest


def test_brief_lead_actions_and_folded_blocks():
    """docs/design/PANEL.md (owner, 28.10): «what now / what to do» first, an action line under the tiles, the rest
    folded with a one-line summary, the caveats once at the end."""
    snap, asof = _snap()
    lead = db.brief_lead(snap)
    assert "<span class='chip calm'>спокій</span>" in lead and "BTC 82 791 (+0.9 % за добу)." in lead
    assert "<b>Що робити:</b> звичайні правила; стоп — за межами тижневого діапазону 81.1k – 84.4k." in lead
    # a high-impact event within 48 h wins over calm
    ev = json.loads(json.dumps(snap))
    ev["sections"]["events"]["data"]["high_impact_within_48h"] = True
    assert "<span class='chip risk'>подія</span>" in db.brief_lead(ev) and "Oct 2026 FOMC" in db.brief_lead(ev)
    s = db.brief_summaries(snap)
    assert s["conditions"] == "купівля: за 1, проти 0 · продаж: за 0, проти 1"
    assert s["chart"] == "120 днів: +32 %, від 58.6k до 86.6k"
    assert s["scenarios"] == "найімовірніше 80k – 85k — 22 % (ціна страховки)"  # «не прогноз»: once, at the bottom (rule 5)
    assert s["funding"] == "BTC +4…+11 % · ETH +3…+11 % річних" and s["events"] == "Oct 2026 FOMC 28.10 20:00, через 8 дн"
    assert db.key_summary(db.key_items(snap)) == "ризик: захист · подія: подія · спокій: ринок, діапазон, волатильність"
    page = db.render_brief(snap, None, asof)
    for act in ("опціони дешеві: купувати вигідніше", "стоп — за межами цього діапазону", "перекосу натовпу нема", "звичайний розмір"):
        assert f"<span class='act'>{act}</span>" in page, act
    import re

    folds = re.findall(r"<section class='wide fold' id='(.*?)'><details><summary>", page)
    assert folds == ["b-key", "b-conditions", "b-scenarios", "b-events", "b-chart", "b-vol", "b-funding", "b-stables"]
    assert "<details open" not in page
    assert page.index("class='lead'") < page.index("<summary><h2>Головне сьогодні") < page.index("</main>")
    assert page.index("</main>") < page.index("<b>Застереження</b>") and page.count("перевірено 18.10") == 1
    assert db.brief_summaries({"sections": {}}) == {} and "звичайні правила." in db.brief_lead({"sections": {}})


def test_market_tab_short_info_notes_and_less_text():
    """docs/design/PANEL.md, the «Ринок» step (card standing-improvements, item 4): every «i» on the tab is the short
    instruction (what it is, «low → do», «high → do»), the risk-neutral caveat is said once at the bottom, and the
    blocks do not repeat the event advice of the lead line."""
    snap, asof = _snap()
    ev = json.loads(json.dumps(snap))
    ev["sections"]["events"]["data"]["high_impact_within_48h"] = True
    for s in (snap, ev):
        page = db.render_brief(s, None, asof + 300)
        n = page.count("<span class='info' tabindex='0' role='button'")
        assert n >= 15 and page.count("<span class='do'><i>") == 2 * n, n  # each icon: exactly the two action lines
        assert "Для угоди:" not in page and "class='rd'" not in page
        assert page.count("ризик-нейтральні") == 1 and page.index("ризик-нейтральні") > page.index("</main>")
        for gone in ("До події з високим впливом менше 48 год", "За 48 год до події", "Прогнози асистента", "лонги платять шортам"):
            assert gone not in page, gone
        assert "<h1>Ринок</h1>" in page and "<title>tradedesk — ринок</title>" in page
    assert "<span class='chip risk'>подія</span>" in page and "<b>Що робити:</b> до релізу" in page  # the advice stays in the lead
    assert set(db.ACT) <= set(db.HELP) and {"price", "key", "chart", "vol"} <= set(db.ACT)
    assert set(db.ACT) == set(db.HELP)  # item 278: every note is the short instruction now


def test_market_tiles_all_have_an_action_line_from_their_notes_thresholds():
    """Item 294 (docs/design/PANEL.md rule 2): every «Ринок» tile has a «what to do» line, including the price tiles,
    the folded DVOL / RV30 / IV − RV30 tiles and a DVOL tile without its percentile; the thresholds are the ones its
    «i» note names (ACT), so the line never contradicts the note or the tile's badge."""
    import re

    # the thresholds: ACT["price"] «до ±3 %», ACT["dvol"] 30th / 70th percentile, vol_lean's IV − RV30 ≤ 0 / ≥ +10 vp
    assert f"±{db.BRIEF_PRICE_MOVE:g} %" in db.ACT["price"][0] and "30-го" in db.ACT["dvol"][0] and "70-го" in db.ACT["dvol"][2]
    assert db.price_act(None) == "зміни за добу немає: дивись рівні"
    assert db.price_act(2.99) == db.price_act(-2.99) == "звичайний день: рішення за рівнями"
    assert db.price_act(3.0) == db.price_act(-3.0) == db.price_act(-12.0) == "різкий рух: не входь услід"
    assert db.dvol_act(0.29) == "опціони дешеві: купувати вигідніше" and db.dvol_act(0.3) == db.dvol_act(0.7) == "опціони за звичною ціною"
    assert db.dvol_act(0.71) == "опціони дорогі: купівля переплачує" and "перцентиля немає" in db.dvol_act(None)
    assert db.rv_act(0.3, 0.4) == "ринок пожвавився: ширший стоп, менший розмір" and db.rv_act(0.3, 0.2) == "ринок заспокоївся: ближчі цілі"
    assert db.rv_act(0.3, 0.3) == "темп руху той самий" and db.rv_act(0.3, None) == "7 дн немає: порівняти нема з чим"
    for spr, act, badge in (
        (-0.01, "не дорожчі за рух: сприяє покупцю", "покупцю дешево"),
        (0.0, "не дорожчі за рух: сприяє покупцю", "покупцю дешево"),
        (0.0999, "звична премія продавцю", ""),
        (0.10, "покупець переплачує; продавцю вигідніше", "покупцю дорого"),
    ):
        tone = db.vol_lean(None, spr)[0][0]
        assert db.vrp_act(tone) == act and db.lean_badge(tone) == badge, spr
    tile = re.compile(r"<div class='tile[^']*'><span class='k'>(.*?)<span class='info'.*?<span class='v'>.*?</div>", re.S)
    act = re.compile(r"<span class='act'>([^<]*)</span></div>\Z")

    def acts(page: str) -> dict[str, str]:
        out = {}
        for m in tile.finditer(page):
            a = act.search(m.group(0))
            out[m.group(1)] = a.group(1) if a else None
        return out

    snap, asof = _snap()  # the real snapshot: BTC +0.9 %, ETH +1.9 %, SOL +2.0 %, DVOL 16th pct, RV7 < RV30, +5.2 vp
    assert acts(db.render_brief(snap, None, asof + 300)) == {
        "BTC": "звичайний день: рішення за рівнями",
        "ETH": "звичайний день: рішення за рівнями",
        "SOL": "звичайний день: рішення за рівнями",
        "DVOL (IV BTC, 30 дн)": "опціони дешеві: купувати вигідніше",
        "Рух до 23.10": "стоп — за межами цього діапазону",
        "Funding BTC": "перекосу натовпу нема",
        "Страх і жадібність": "звичайний розмір",
        "DVOL": "опціони дешеві: купувати вигідніше",
        "Реалізована 30 дн": "ринок заспокоївся: ближчі цілі",
        "Премія IV − RV30": "звична премія продавцю",
    }
    # the other branches on the page: a sharp day, no 24 h change, no percentile, a livelier week, rich options
    odd = json.loads(json.dumps(snap))
    ticks = odd["sections"]["tickers"]["data"]["tickers"]
    ticks[0]["percentage"], ticks[1]["percentage"], ticks[2]["percentage"] = -4.2, None, 3.0
    cur = odd["sections"]["vrp"]["data"]["current"]
    cur["dvol_percentile_365d"], cur["rv_7d"], cur["spread_vs_rv30"] = None, 0.45, 0.12
    got = acts(db.render_brief(odd, None, asof + 300))
    assert got["BTC"] == got["SOL"] == "різкий рух: не входь услід" and got["ETH"] == "зміни за добу немає: дивись рівні"
    assert got["DVOL (IV BTC, 30 дн)"] == got["DVOL"] == "перцентиля немає: дивись премію IV − RV30"
    assert got["Реалізована 30 дн"] == "ринок пожвавився: ширший стоп, менший розмір"
    assert got["Премія IV − RV30"] == "покупець переплачує; продавцю вигідніше"
    assert None not in got.values() and "Блок не вдалося" not in db.render_brief(odd, None, asof + 300)


def test_nav_three_sections_then_the_rest_under_detailed():
    """docs/design/PANEL.md: Ринок · Мої угоди · Система, every other tab in a «Детально» drop-down; URLs unchanged."""
    main = db._nav("brief")
    assert main.index(">Ринок<") < main.index(">Мої угоди<") < main.index(">Система<") < main.index("<details class='more'>")
    assert "href='/brief' aria-current=page>Ринок" in main and "<summary>Детально</summary>" in main
    for href in ("/", "/brief", "/journal", "/options", "/positions", "/radar", "/flows", "/liquidity", "/demo", "/polymarket"):
        assert main.count(f"href='{href}'") == 1, href  # every tab still reachable, once
    assert main.count("aria-current") == 1 and "class='howto'" in main
    radar = db._nav("radar")  # a tab under «Детально»: the closed drop-down names it and is marked current
    assert "<details class='more cur'><summary>Детально · Радар</summary>" in radar
    assert "href='/radar' aria-current=page>Радар" in radar and radar.count("aria-current") == 1 and "<details open" not in radar
    project = db._nav("project")
    assert "href='/' aria-current=page>Система" in project and "class='howto'" not in project
    assert "<details class='more'>" in project


def test_brief_missing_and_corrupt_snapshot(tmp_path, monkeypatch):
    snap, err = db.load_snapshot(tmp_path / "none.json")
    assert (snap, err) == (None, "missing")
    monkeypatch.setattr(db, "SNAPSHOT_PATH", tmp_path / "none.json")
    page = db.brief_page(now=1_800_000_000.0)
    assert "Знімка асистента ще немає" in page and "assistant_snapshot" in page and "Не інвестиційна порада" in page
    for raw in ("{bad", "[1, 2]", '{"sections": []}', ""):
        p = tmp_path / "snap.json"
        p.write_text(raw, encoding="utf-8")
        assert db.load_snapshot(p) == (None, "corrupt")
        monkeypatch.setattr(db, "SNAPSHOT_PATH", p)
        assert "пошкоджений" in db.brief_page(now=1_800_000_000.0)


def test_brief_warns_on_stale_snapshot_and_carried_sections():
    snap, asof = _snap()
    snap["sections"]["chain"]["stale"] = True
    snap["sections"]["chain"]["asof_utc"] = "2026-10-20T18:00:00Z"
    snap["stale"] = ["chain"]
    snap["sections"]["ohlc"] = {
        "ok": False,
        "data": None,
        "missing": [{"reason": "error", "detail": "market_ohlcv: timeout"}],
        "warnings": [],
    }
    snap["missing"] = ["ohlc"]
    page = db.render_brief(snap, None, asof + 2 * 3600)
    assert "старший за 30 хв" in page and "2 год тому" in page
    assert "з попереднього знімка: ланцюжок опціонів" in page and "без даних: свічки BTC" in page
    assert "Свічок BTC у знімку немає" in page and "market_ohlcv: timeout" in page
    assert "Сценарії на 27.11" in page and "Блок не вдалося" not in page  # the carried chain still renders


def test_brief_escapes_hostile_strings_from_the_snapshot():
    snap, asof = _snap()
    s = snap["sections"]
    evil = "<script>alert(1)</script>"
    s["events"]["data"]["events"][0]["title"] = evil
    s["events"]["data"]["next_event"]["title"] = evil
    s["events"]["warnings"] = ["<img src=x onerror=alert(2)>"]
    s["tickers"]["data"]["tickers"][0]["symbol"] = "<img src=x onerror=alert(3)>/USDT:USDT"
    s["funding_btc"]["data"]["venues"][0]["venue"] = "<b>evil</b>"
    s["skew"]["data"]["expiries"][2]["expiry"] = "<i>x</i>"
    s["vrp"]["warnings"] = [evil]
    s["term"]["data"]["shape"] = "<svg onload=alert(4)>"
    s["fng"]["data"]["latest"]["zone"] = "<u>z</u>"
    s["ohlc"] = {"ok": False, "data": None, "missing": [{"detail": "<iframe src=//x.example>"}], "warnings": []}
    snap["missing"] = ["<svg onload=alert(5)>"]
    snap["schema"] = "<b>2</b>"
    page = db.render_brief(snap, None, asof + 60)
    for raw in ("<script", "<img", "<iframe", "<b>evil", "<i>x", "<u>z", "<svg onload", "<b>2"):
        assert raw not in page, raw
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page and "&lt;iframe" in page and "&lt;b&gt;evil" in page


def test_brief_survives_malformed_sections():
    snap, asof = _snap()
    s = snap["sections"]
    s["tickers"]["data"] = {"tickers": "x"}
    s["ohlc"]["data"]["rows"] = [[1, "a"], None, "z"]
    s["chain"]["data"]["strikes"] = [None, 1, {"strike": "x"}, {"strike": 80000.0, "put": {"iv": float("nan")}}]
    s["term"]["data"]["expiries"] = [{"days": "a"}, 3]
    s["events"]["data"] = {"events": [1, None, {"title": 5}], "next_event": "soon"}
    s["funding_btc"]["data"]["venues"] = 5
    s["vrp"]["data"]["current"] = []
    s["fng"]["data"]["latest"] = "x"
    s["skew"] = "broken"
    snap["expiries"] = None
    snap["asof_utc"] = "yesterday"
    page = db.render_brief(snap, None, asof)
    assert "Час знімка невідомий" in page
    assert "Свічок BTC у знімку немає" in page and "Ланцюжка опціонів у знімку немає" in page
    assert "Funding · річних" in page and "Hyperliquid" in page  # ETH funding is intact
    assert "Сценарії на місячну експірацію" in page  # no expiry label without its data


def test_brief_no_expiry_label_when_the_chain_was_dropped():
    snap, asof = _snap()
    snap["sections"]["chain"] = {"ok": False, "data": None, "missing": [{"detail": "too old"}], "warnings": []}
    page = db.render_brief(snap, None, asof)  # `expiries.month` still says 27NOV26
    assert "Сценарії на місячну експірацію" in page and "Сценарії на 27.11" not in page


def test_expiry_utc_parses_deribit_tokens():
    assert db.expiry_utc("27NOV26").isoformat() == "2026-11-27T08:00:00+00:00"
    assert db.expiry_utc("6NOV26").day == 6
    assert db.expiry_utc("31FEB26") is None and db.expiry_utc("bad") is None and db.expiry_utc(None) is None


# ---------------------------------------------------------------- «Опціони» tab (strategy builder on the snapshot chain)


def _legs(strat: str, qty: float = 0.1) -> tuple[dict, list[dict]]:
    snap, _ = _snap()
    ch = db.option_chain(snap)
    legs, err = db.option_legs(ch, strat, db.default_strikes(ch, strat), qty)
    assert err is None
    return ch, legs


def test_options_tab_renders_the_real_snapshot():
    snap, asof = _snap()
    page = db.render_options(snap, None, asof + 300, db.parse_options_query(""))
    for text in (
        "Конструктор · BTC, експірація 27.11 · 37.5 дн · форвард 83 215",
        "aria-current=page>Опціони",
        "value='long_strangle' aria-pressed=true",
        "value='77000' selected",  # 25Δ put
        "value='90000' selected",  # 25Δ call
        "Платиш премію",
        "$291",  # long 25Δ strangle on 0.1 BTC, as in the card («≈ $291 (2.9 %)»)
        "$74.1k / $92.9k",
        "Макс. прибуток",
        "необмежений",
        "Ймовірність прибутку",
        "32 %",
        "Ризик на угоду: <b class='num'>$100</b>",
        "більше за ризик у 2.9 раза",
        "до <b class='num'>0.03 BTC</b>",
        "ризик-нейтральні",
        "vrp-real-marks",
        "Не інвестиційна порада",
        "5 хв тому",
        "localStorage",
        "name='dep' min='100' max='1e+08' step='100' value='10000'",
        "name='riskp' min='0.1' max='100' step='0.1' value='1'",
        "name='qty' min='0.01' max='100' step='0.01' value='0.1'",
    ):
        assert text in page, text
    assert page.count("<svg") == 1 and "старший за 30 хв" not in page and "не вдалося" not in page
    assert "googleapis" not in page and "<script src" not in page  # inline JS only, no CDN
    assert "href='/options'" in db.render_brief(snap, None, asof)  # the tab is in the shared nav


def test_options_numbers_match_the_analytics_reference():
    from tradedesk.analytics import strategy

    for strat in db.OPT_STRATEGIES:
        ch, legs = _legs(strat)
        F, T, iv = ch["F"], ch["T"], ch["iv"]
        mine, ref = db.payoff_extremes(legs), strategy.payoff_extremes(legs)
        for key in ("max_profit", "max_loss"):
            assert (mine[key] is None) == (ref[key] is None) and (ref[key] is None or mine[key] == pytest.approx(ref[key], abs=1e-6))
        prices = [F * 0.3 + F * 2.2 * i / 20000 for i in range(20001)]
        pnl = strategy.payoff_curve(legs, prices)
        assert all(db.payoff(legs, p) == pytest.approx(v, abs=1e-9) for p, v in zip(prices[::500], pnl[::500], strict=True))
        ref_be = strategy.breakevens(prices, pnl)
        assert db.payoff_breakevens(legs) == pytest.approx(ref_be, abs=1e-6)
        ref_pop = strategy.prob_of_profit(legs, prices, pnl, forward=F, days=ch["days"], iv=iv)
        assert db.prob_of_profit(legs, F, T, iv) == pytest.approx(ref_pop, abs=1e-9)
    # long + short of the same structure are complementary
    ch, ls = _legs("long_strangle")
    F, T, iv = ch["F"], ch["T"], ch["iv"]
    _, ss = _legs("short_strangle")
    assert db.prob_of_profit(ls, F, T, iv) + db.prob_of_profit(ss, F, T, iv) == pytest.approx(1.0)


def test_options_greeks_and_scenarios_match_the_analytics_reference():
    from tradedesk.analytics import strategy

    snap, _ = _snap()
    rows = {r["strike"]: r for r in snap["sections"]["chain"]["data"]["strikes"]}
    for strat in db.OPT_STRATEGIES:
        ch, legs = _legs(strat, qty=0.3)
        F, T, days, iv = ch["F"], ch["T"], ch["days"], ch["iv"]
        mine = db.position_greeks(legs, F, T, iv)
        ref = {"delta": 0.0, "gamma": 0.0, "vega": 0.0, "theta": 0.0}
        deribit = dict(ref)
        for leg in legs:  # aggregate_greeks takes one IV, so it is applied leg by leg at the leg's own IV
            g = strategy.aggregate_greeks([leg], forward=F, days=days, iv=leg["iv"])
            sign = 1 if leg["side"] == "long" else -1
            dg = rows[leg["strike"]][leg["kind"]]
            for k in ref:
                ref[k] += g[k]
                deribit[k] += sign * leg["size"] * dg[k]
        for k in ref:
            assert mine[k] == pytest.approx(ref[k], rel=1e-9, abs=1e-12), (strat, k)
            assert mine[k] == pytest.approx(deribit[k], rel=0.02, abs=2e-3 if k == "delta" else 1e-9), (strat, k)  # Deribit's own greeks
        for s in (F * 0.8, F, F * 1.13):
            for left, d_iv in ((days, 0.0), (days, 0.05), (days - 10, 0.0), (0.5, -0.03)):
                want = sum(
                    strategy.mtm_value([lg], forward=s, days=left, iv=lg["iv"] + d_iv)
                    - strategy.mtm_value([lg], forward=F, days=days, iv=lg["iv"])
                    for lg in legs
                )
                assert db.value_change(legs, s, left, F, T, iv, d_iv) == pytest.approx(want, abs=1e-6)
        sc = db.scenario_rows(legs, ch, "27.11")
        assert [r["label"] for r in sc] == ["сьогодні", "сьогодні, IV +5 п.", "через 10 дн", "через 20 дн", "на експірацію 27.11"]
        prices = [F * (1 + m / 100) for m in db.OPT_MOVES]
        assert sc[-1]["pnl"] == pytest.approx(strategy.payoff_curve(legs, prices), abs=1e-9)
        assert sc[0]["pnl"][db.OPT_MOVES.index(0)] == pytest.approx(0.0, abs=1e-9)  # today, no move: exactly zero


def test_options_greeks_against_analytic_references():
    # ATM straddle, F = K = 100, σ = 0.5, 30 d: Δ = 2Φ(v/2) − 1, vega = 2·F·φ(v/2)·√T / 100, θ = −2·F·φ·σ / (2√T) / 365
    F, days, iv = 100.0, 30.0, 0.5
    T = days / 365
    legs = [
        {"kind": "call", "side": "long", "size": 1.0, "strike": 100.0, "entry_premium": 5.0, "iv": None},
        {"kind": "put", "side": "long", "size": 1.0, "strike": 100.0, "entry_premium": 5.0, "iv": None},
    ]
    v = iv * T**0.5
    phi = db._npdf(v / 2)
    G = db.position_greeks(legs, F, T, iv)  # no leg IV: the ATM IV is used
    assert G["delta"] == pytest.approx(2 * db._ncdf(v / 2) - 1, abs=1e-12)
    assert G["vega"] == pytest.approx(2 * F * phi * T**0.5 / 100, rel=1e-12)
    assert G["theta"] == pytest.approx(-2 * F * phi * iv / (2 * T**0.5) / 365, rel=1e-12)
    assert G["gamma"] == pytest.approx(2 * phi / (F * v), rel=1e-12)
    # +5 vol points ≈ 5 × vega (vega of an ATM straddle is almost linear in σ); a short day ≈ theta
    assert db.value_change(legs, F, days, F, T, iv, 0.05) == pytest.approx(5 * G["vega"], rel=0.01)
    assert db.value_change(legs, F, days - 1, F, T, iv) == pytest.approx(G["theta"], rel=0.03)
    # at expiry the model value is the intrinsic one: value_change = intrinsic − model price now
    now = db._b76(F, 100.0, T, iv, True) + db._b76(F, 100.0, T, iv, False)
    assert db.value_change(legs, 112.0, 0.0, F, T, iv) == pytest.approx(12.0 - now, abs=1e-12)
    # the slider: whole days, clamped to the last day before expiry
    assert db.horizon_days(10, 37.46) == 10 and db.horizon_days(99, 37.46) == 37 and db.horizon_days(-3, 37.46) == 0
    assert db.horizon_days(5, 0.4) == 0
    assert db.parse_options_query("hzn=12.7")["hzn"] == 12 and db.parse_options_query("hzn=abc")["hzn"] == db.OPT_HZN_DEFAULT


def test_options_tab_shows_greeks_verdict_vol_and_scenarios():
    snap, asof = _snap()
    page = db.render_options(snap, None, asof + 60, db.parse_options_query(""))
    for text in (
        "Греки позиції",
        "Вега</td><td class='r num ok' style='white-space:nowrap'>+$17",
        "Тета</td><td class='r num bad' style='white-space:nowrap'>−$8",
        "зросте на 1 пункт",
        "Що це означає",
        "Ти купуєш волатильність за <b class='num'>$291</b> на 0.10 BTC",
        "нижче <b class='num'>$74.1k</b> або вище <b class='num'>$92.9k</b>",
        "Чи дорога зараз волатильність",
        "16-й",
        "<tr class=cur><td>0%-20% · зараз",
        "відхилено (H1)",
        "лише гіпотеза",
        "ризик-нейтральні",
        "Сценарії · P&amp;L позиції, USD",
        "сьогодні, IV +5 п.",
        "через 20 дн",
        "на експірацію 27.11",
        "type='range' id='hzn' name='hzn' min='0' max='37' step='1' value='10'",
        "через 10 дн (ті самі IV)",
        "stroke-dasharray:6 4",  # the «through N days» line
    ):
        assert text in page, text
    page = db.render_options(snap, None, asof, db.parse_options_query("s=short_strangle&hzn=99"))
    assert "Ти продаєш волатильність" in page and "Ризик необмежений" in page and "value='37'" in page
    # no VRP section: the vol block still shows the chain's ATM IV, the verdict skips the DVOL line
    snap["sections"]["vrp"] = {"ok": False, "data": None, "missing": [{"detail": "deribit_vrp: timeout"}], "warnings": []}
    page = db.render_options(snap, None, asof)
    assert "Чи дорога зараз волатильність" in page and "ATM IV 27.11" in page and "deribit_vrp: timeout" in page
    assert "перцентилі за рік" not in page and "не вдалося" not in page
    # hostile VRP strings are escaped
    snap, asof = _snap()
    snap["sections"]["vrp"]["data"]["by_dvol_level"][0]["dvol_percentile_365d"] = "<img src=x onerror=alert(1)>"
    snap["sections"]["vrp"]["data"]["current"]["dvol_percentile_365d"] = "<b>x</b>"
    page = db.render_options(snap, None, asof)
    assert "<img" not in page and "&lt;img src=x" in page and "<b>x" not in page and "не вдалося" not in page


def test_options_formulas_against_analytic_references():
    F, T, iv = 100.0, 30 / 365, 0.5
    # long straddle at K = F, premium P: breakevens K ± P, PoP = 1 − [Φ(z(K+P)) − Φ(z(K−P))]
    legs = [
        {"kind": "call", "side": "long", "size": 1.0, "strike": 100.0, "entry_premium": 4.0},
        {"kind": "put", "side": "long", "size": 1.0, "strike": 100.0, "entry_premium": 3.0},
    ]
    assert db.payoff_breakevens(legs) == pytest.approx([93.0, 107.0])
    v = iv * T**0.5

    def z(x: float) -> float:
        return db._ncdf((db.math.log(x / F) + 0.5 * v * v) / v)

    assert db.prob_of_profit(legs, F, T, iv) == pytest.approx(1 - (z(107.0) - z(93.0)), abs=1e-12)
    assert db.payoff_extremes(legs) == {"max_profit": None, "max_loss": pytest.approx(-7.0)}
    # iron condor 80/90/110/120 for a 4.5 credit: max profit 4.5, max loss 10 − 4.5, breakevens 85.5 / 114.5
    condor = [
        {"kind": "put", "side": "long", "size": 1.0, "strike": 80.0, "entry_premium": 1.0},
        {"kind": "put", "side": "short", "size": 1.0, "strike": 90.0, "entry_premium": 4.0},
        {"kind": "call", "side": "short", "size": 1.0, "strike": 110.0, "entry_premium": 2.0},
        {"kind": "call", "side": "long", "size": 1.0, "strike": 120.0, "entry_premium": 0.5},
    ]
    assert db.payoff_extremes(condor) == {"max_profit": pytest.approx(4.5), "max_loss": pytest.approx(-5.5)}
    assert db.payoff_breakevens(condor) == pytest.approx([85.5, 114.5])
    assert db.prob_of_profit(condor, F, T, iv) == pytest.approx(z(114.5) - z(85.5), abs=1e-12)
    # risk budget: $10 000 × 1 % = $100; a $291 loss on 0.1 BTC is 2.9× it, 0.03 BTC fits
    fit = db.risk_fit(-290.74, 0.1, 10000.0, 1.0)
    assert fit["budget"] == pytest.approx(100.0) and fit["fits"] is False and fit["ratio"] == pytest.approx(2.9074)
    assert fit["qmax"] == 0.03 and fit["pct_dep"] == pytest.approx(2.9074)
    assert db.risk_fit(-50.0, 0.1, 10000.0, 1.0)["fits"] is True and db.risk_fit(-100.0, 0.5, 10000.0, 1.0)["qmax"] == 0.5
    assert db.risk_fit(None, 0.1, 10000.0, 1.0) == {"budget": 100.0, "unbounded": True}


def test_options_strategies_and_query_parameters():
    snap, asof = _snap()
    # switching the strategy resets the strikes to its defaults; the condor gets 10Δ wings
    page = db.render_options(snap, None, asof, db.parse_options_query("s=iron_condor&cur=long_strangle&kput=80000&qty=1"))
    assert "value='iron_condor' aria-pressed=true" in page and "Захисний пут" in page
    assert "value='70000' selected" in page and "value='97000' selected" in page and "value='77000' selected" in page
    assert "Отримуєш премію" in page and "$1 940" in page  # 1 BTC condor credit
    # a strike change within the same strategy is kept
    page = db.render_options(snap, None, asof, db.parse_options_query("cur=short_strangle&kput=75000&kcall=92000&dep=50000&riskp=2"))
    assert "value='75000' selected" in page and "value='92000' selected" in page and "ризик необмежений" in page
    assert "Ризик на угоду: <b class='num'>$1 000</b>" in page
    # straddles sit at the strike nearest the forward, the selects are locked
    page = db.render_options(snap, None, asof, db.parse_options_query("s=short_straddle&kput=60000"))
    assert "value='83000' selected" in page and " disabled>" in page
    # a condor with crossed strikes is explained, not raised
    page = db.render_options(snap, None, asof, db.parse_options_query("cur=iron_condor&kputw=80000&kput=77000"))
    assert "Кондор: захисний пут &lt; пут" in page and "<svg" not in page
    # hostile or out-of-range parameters fall back to the defaults
    p = db.parse_options_query("s=<script>&kput=nan&dep=-5&riskp=1e9&qty=inf&" + "x=1&" * 60)
    assert p["strat"] == "long_strangle" and p["dep"] == 10000.0 and p["riskp"] == 1.0 and p["qty"] == 0.1 and p["kput"] is None
    page = db.render_options(snap, None, asof, db.parse_options_query("s=<script>alert(1)</script>"))
    assert page.count("<script") == 1 and "alert(1)" not in page  # only our own inline script


def test_options_missing_snapshot_chain_and_stale(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "SNAPSHOT_PATH", tmp_path / "none.json")
    page = db.options_page("s=long_straddle", now=1_800_000_000.0)
    assert "Знімка асистента ще немає" in page and "Не інвестиційна порада" in page and "aria-current=page>Опціони" in page
    p = tmp_path / "snap.json"
    p.write_text("{bad", encoding="utf-8")
    monkeypatch.setattr(db, "SNAPSHOT_PATH", p)
    assert "пошкоджений" in db.options_page(now=1_800_000_000.0)
    snap, asof = _snap()
    snap["sections"]["chain"] = {"ok": False, "data": None, "missing": [{"detail": "deribit_option_chain: timeout"}], "warnings": []}
    page = db.render_options(snap, None, asof)
    assert "Ланцюжка опціонів у знімку немає" in page and "deribit_option_chain: timeout" in page
    snap, asof = _snap()
    snap["sections"]["chain"]["data"]["strikes"] = [None, 1, {"strike": "x"}, {"strike": 80000.0, "put": {"mark_usd": float("nan")}}]
    assert "Ланцюжка опціонів у знімку немає" in db.render_options(snap, None, asof)
    snap, asof = _snap()
    page = db.render_options(snap, None, asof + 2 * 3600)
    assert "старший за 30 хв" in page and "2 год тому" in page and "Платиш премію" in page


def test_options_escapes_hostile_strings_from_the_snapshot():
    snap, asof = _snap()
    snap["sections"]["chain"]["data"]["expiry"] = "<img src=x onerror=alert(1)>"
    snap["sections"]["chain"]["stale"] = True
    snap["sections"]["chain"]["asof_utc"] = "<script>alert(2)</script>"
    snap["missing"] = ["<svg onload=alert(3)>"]
    page = db.render_options(snap, None, asof)
    for raw in ("<img", "<script>alert", "<svg onload"):
        assert raw not in page, raw
    assert "&lt;img src=x" in page and "Платиш премію" in page


# ---------------------------------------------------------------- «Журнал» tab

T0 = 1_790_000_000
J_COLS = "opened_ts, closed_ts, symbol, side, size, entry, thesis, tags, status, exit, outcome, pnl, r_multiple, note"
R_COLS = (
    "opened_ts, currency, structure, expiry_ts, spot, forward, t_years, legs, premium_per_btc, entry_fees_per_btc, max_loss_per_btc,"
    " risk_basis, size_btc, deposit_usd, risk_pct, risk_usd, within_risk, status, pnl_usd, pnl_pct_spot, r_worst_case, r_study,"
    " source, trigger"
)


def _jrow(day: int, symbol: str, side: str, tags: str, status: str, outcome: str | None, pnl: float | None, r=None, thesis="t", note=None):
    closed = T0 + day * 86400 + 3600 if status == "closed" else None
    return (T0 + day * 86400, closed, symbol, side, 0.01, 80000.0, thesis, tags, status, 81000.0, outcome, pnl, r, note)


def _rrow(day: int, status: str, pnl=None, pct=None, rw=None, rs=None, source="method", trigger="chain", structure="long_strangle_25d"):
    return (
        T0 + day * 86400, "BTC", structure, T0 + (day + 40) * 86400, 80000.0, 80100.0, 40 / 365, "[]", 2900.0, 48.0, 2950.0,
        "max_loss", 0.1, 10000.0, 1.0, 295.0, 0, status, pnl, pct, rw, rs, source, trigger,
    )  # fmt: skip


def _journal_db(path: Path, journal: list[tuple] | None, rec: list[tuple] | None, versions=None) -> Path:
    """A store built from the real migrations; ``versions`` limits them (e.g. without v16 = no rec_paper)."""
    from tradedesk.store.schema import MIGRATIONS

    con = sqlite3.connect(path)
    con.execute("PRAGMA synchronous=OFF")  # a throwaway file: an fsync per DDL statement costs ~1 s per migrated store
    for v in sorted(MIGRATIONS):
        if versions is None or v in versions:
            for sql in MIGRATIONS[v]:
                con.execute(sql)
    con.executemany(f"INSERT INTO journal ({J_COLS}) VALUES ({','.join('?' * 14)})", journal or [])
    if rec is not None:
        con.executemany(f"INSERT INTO rec_paper ({R_COLS}) VALUES ({','.join('?' * 24)})", rec)
    con.commit()
    con.close()
    return path


def _sample_journal() -> list[tuple]:
    return [
        _jrow(0, "BTCUSDT", "long", '["bybit", "import", "linear"]', "closed", "win", 10.0, note="bybit:linear:1"),
        _jrow(1, "ETHUSDT", "short", '["bybit", "import", "linear"]', "closed", "loss", -100.0),
        _jrow(2, "SOLUSDT", "long", '["binance", "import", "usdm"]', "closed", "win", 30.0),
        _jrow(3, "BTC-31OCT26-90000-C", "long", '["bybit", "import", "option"]', "closed", "win", 20.0, r=0.5),
        _jrow(4, "HYPE", "long", '["hyperliquid", "import", "perp", "airdrop"]', "closed", "win", 500.0),
        _jrow(5, "BTC", "long", '["pp-paper", "carry"]', "closed", "loss", -5.0),
        _jrow(6, "ETHUSDT", "long", '["setup:breakout", "conf:2"]', "open", None, None, thesis="пробій рейнджу"),
    ]


def _sample_rec() -> list[tuple]:
    return [
        _rrow(0, "settled", 50.0, 0.02, 0.4, 0.5),
        _rrow(1, "settled", -30.0, -0.01, -0.3, -0.3, source="manual", trigger=None),
        _rrow(2, "open"),
    ]


def test_journal_tab_renders_trades_sources_and_paper_recs(tmp_path):
    p = _journal_db(tmp_path / "s.sqlite", _sample_journal(), _sample_rec())
    data, err = db.load_journal(p)
    assert err is None and len(data["journal"]) == 7 and len(data["rec_paper"]) == 3
    page = db.render_journal(data, None, float(T0 + 10 * 86400), path=p)
    # real closed trades: +10 −100 +30 +20 (airdrop and *-paper rows left out); 3 of 4 in profit; drawdown 100 after the loss
    for text in (
        "aria-current=page>Мої угоди",
        "лише читання",
        "<b>Застереження</b>",
        "Угод (закритих)<span class='info'",
        "<span class='v'>4</span>",
        "75 %",
        "−$40",
        "−$10",
        "Найбільша просадка<span class='info'",
        "<span class='v'>−$100</span>",
        "+0.50 R",
        f"Відкритих{db._info('j_open')}</span><span class='v'>1</span>",
        "<td>Bybit</td><td class='num'>2</td>",
        "<td>Binance</td>",
        "<td>Bybit опціони</td>",
        "Паперові carry-угоди (теги *-paper): 1 рядків",
        "Рядків з тегом airdrop: 1",
        "пробій рейнджу",
        "<i>setup:breakout</i><i>conf:2</i>",
        "<span class='chip jo' title='відкрита з цієї дати'>відкрита</span>",
        "сторінка 1 з 1 · 5 угод",
        "USD, усі біржі й опціони разом",
        "USD, одна крива P&L усіх бірж і опціонів",
        # paper recommendations: the main tiles are the method chain group only (+50, 2 % of spot, 1 open);
        # the manual trade (−30) is shown on its own line
        "гіпотеза</span>",
        "−0.59 % спота",
        f"Розраховано{db._info('rec_n')}</span><span class='v'>1</span>",
        "метод за ланцюгом · відкритих 1",
        "+2.00 %",
        "+0.40 R",
        "+$50",
        "порівнянні з тестом H1), як method",
        "Ручні угоди (обрані людиною чи моделлю, не метод): розраховано 1, відкритих 0; у плюсі 0 %, "
        "середнє −1.00 % спота, P&amp;L разом −$30.",
        "ланцюг (як у тесті H1)",
        "вручну",
    ):
        assert text in page, text
    assert "+0.50 %" not in page and "Додаткові угоди методу" not in page  # no mixed mean, no empty group line
    assert "HYPE" not in page and "<svg" not in page and "<script" not in page
    snap, asof = _snap()
    assert "href='/journal'" in db.render_brief(snap, None, asof)  # the tab is in the shared nav


def test_journal_summaries_match_the_analytics_reference(tmp_path):
    from tradedesk.analytics import journal as aj
    from tradedesk.analytics import rec_paper as ar

    data, _ = db.load_journal(_journal_db(tmp_path / "s.sqlite", _sample_journal(), _sample_rec()))
    real = [t for t in data["journal"] if db.journal_kind(db.journal_tags(t["tags"]))[0] == "real"]
    mine, ref = db.journal_summary(real), aj.summary(real)
    for key in ("closed_trades", "wins", "losses", "win_rate", "total_pnl", "expectancy_per_trade", "avg_r", "r_count"):
        assert mine[key] == pytest.approx(ref[key]), key
    settled = [t for t in data["rec_paper"] if t["status"] == "settled"]
    assert db.rec_summary(data["rec_paper"]) == pytest.approx(ar.summarize(settled))
    assert db.journal_summary([]) == aj.summary([]) and db.rec_summary([]) == ar.summarize([])
    assert db.max_drawdown_usd(real) == pytest.approx(100.0) and db.max_drawdown_usd([]) == 0.0
    # tags: the kind and the source label
    assert db.journal_kind(["hyperliquid", "import", "perp", "airdrop"]) == ("airdrop", "Hyperliquid")
    assert db.journal_kind(["cc-paper"]) == ("paper", "cc-paper") and db.journal_kind([]) == ("real", "без біржі")
    assert db.journal_tags("{bad") == [] and db.journal_tags('{"a": 1}') == [] and db.journal_tags(None) == []


def test_journal_missing_db_tables_and_empty_states(tmp_path):
    none = tmp_path / "none.sqlite"
    data, err = db.load_journal(none)
    assert data is None and err == "missing" and not none.exists()  # read-only: nothing is created
    page = db.render_journal(data, err, float(T0), path=none)
    assert "Бази ще немає" in page and "Не інвестиційна порада" in page and "aria-current=page>Мої угоди" in page
    # an old store: journal without rec_paper (schema before v16)
    p = _journal_db(tmp_path / "old.sqlite", _sample_journal(), None, versions=range(1, 16))
    page = db.render_journal(*db.load_journal(p), float(T0))
    assert "Таблиці rec_paper у базі ще немає" in page and "Угод (закритих)" in page
    # no journal table at all
    p = tmp_path / "bare.sqlite"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE funding_hist (ts INTEGER)")
    con.close()
    page = db.render_journal(*db.load_journal(p), float(T0))
    assert "Таблиці journal у базі ще немає" in page and "Таблиці rec_paper" in page
    # empty tables: how to add the first trade; open-only paper recs
    p = _journal_db(tmp_path / "empty.sqlite", [], [_rrow(0, "open")])
    page = db.render_journal(*db.load_journal(p), float(T0))
    assert "Угод ще немає." in page and "journal_add" in page
    assert "Розрахованих паперових угод методу за ланцюгом (порівнянних з H1) ще немає (відкритих: 1)" in page
    p = _journal_db(tmp_path / "empty2.sqlite", [], [])
    assert "assistant_paper записує їх щоранку" in db.render_journal(*db.load_journal(p), float(T0))
    # not a database
    p = tmp_path / "junk.sqlite"
    p.write_bytes(b"not a database at all" * 100)
    data, err = db.load_journal(p)
    assert data is None and err.startswith("unreadable")
    assert "Базу не вдалося прочитати" in db.render_journal(data, err, float(T0))


def test_rec_paper_main_tiles_use_the_tools_method_group(tmp_path):
    """Main tiles = assistant_paper_status 'method' (source method, trigger NULL or 'chain'); the triggered and the
    manual trades are summarized separately, never mixed in."""
    from tradedesk.analytics import rec_paper as ar

    rec = [
        _rrow(0, "settled", 50.0, 0.02, 0.4, 0.5),
        _rrow(1, "settled", -10.0, -0.004, -0.1, -0.1, trigger=None),  # method with NULL trigger: H1-comparable
        _rrow(2, "settled", 100.0, 0.05, 0.8, 1.0, trigger="regime"),
        _rrow(3, "settled", 80.0, 0.04, 0.6, 0.8, trigger="event"),
        _rrow(4, "settled", -30.0, -0.01, -0.3, -0.3, source="manual", trigger=None),
        _rrow(5, "open"),
        _rrow(6, "open", trigger="event"),
    ]
    data, _ = db.load_journal(_journal_db(tmp_path / "s.sqlite", [], rec))
    rows = data["rec_paper"]
    groups = db.rec_groups(rows)
    # the tool's definitions (src/tradedesk/tools/assistant_paper.py, summary_settled)
    meth = [x for x in rows if x["source"] == "method"]
    ref = {
        "method": [x for x in meth if x.get("trigger") in (None, "chain")],
        "method_triggered": [x for x in meth if x.get("trigger") not in (None, "chain")],
        "manual": [x for x in rows if x["source"] == "manual"],
    }
    for key in ref:
        assert [t["id"] for t in groups[key]] == [t["id"] for t in ref[key]], key
        settled = [t for t in ref[key] if t["status"] == "settled"]
        assert db.rec_summary(groups[key]) == pytest.approx(ar.summarize(settled)), key
    assert [db.rec_summary(groups[k])["n"] for k in ref] == [2, 2, 1]
    page = db.block_rec_paper(rows)
    for text in (
        f"Розраховано{db._info('rec_n')}</span><span class='v'>2</span>",
        "метод за ланцюгом · відкритих 1",
        "+0.80 %",  # (2 % − 0.4 %) / 2: method group only
        "+$40",
        "Додаткові угоди методу (зміна режиму / подія; перекриваються з ланцюгом, корельовані): розраховано 2, "
        "відкритих 1; у плюсі 100 %, середнє +4.50 % спота, P&amp;L разом +$180.",
        "Ручні угоди (обрані людиною чи моделлю, не метод): розраховано 1, відкритих 0; у плюсі 0 %, "
        "середнє −1.00 % спота, P&amp;L разом −$30.",
    ):
        assert text in page, text
    assert "+1.92 %" not in page  # the mixed mean over all five settled trades


def _sim_rows(n: int, pattern: list[tuple[bool, float]] | None = None, **kw) -> list[dict]:
    """Settled method chain trades shaped like rec_paper rows: a long strangle with the live id 1's spot, forward,
    booked mean / q05 and max loss (its q05 is under its total loss), or a ~14-day straddle whose q05 is testable.
    Every P&L is reachable (not under the trade's floor)."""
    pattern = pattern or [(False, -0.01379), (True, -0.058), (False, 0.004), (True, -0.03), (False, 0.09), (True, 0.02), (False, -0.008)]
    out = []
    for i in range(n):
        opened = T0 + i * 40 * 86400
        straddle, pnl = pattern[i % len(pattern)]
        out.append(
            {
                "id": i,
                "source": "method",
                "trigger": "chain",
                "status": "settled",
                "structure": "long_straddle" if straddle else "long_strangle10",
                "spot": 82535.87,
                "forward": 83021.21,
                "method_mean_pct": 0.04 if straddle else 0.0603,
                "method_q05_pct": -0.055 if straddle else -0.01431,
                "max_loss_per_btc": 5049.52 if straddle else 1138.23,
                "risk_basis": "max_loss",
                "pnl_pct_spot": pnl,
                "r_study": pnl * 82535.87 / (5000.0 if straddle else 1088.71),
                "opened_ts": opened,
                "expiry_ts": opened + (14 if straddle else 38) * 86400,
                **kw,
            }
        )
    return out


def test_rec_sim_compare_is_the_analytics_copy_and_renders_by_its_rules(tmp_path):
    """IDEA-20261018-assistant item 16: the panel's stdlib rec_sim_compare equals analytics.rec_paper.paper_vs_simulation
    on the same rows (empty, below / at min n, triggered and manual rows mixed in, missing fields, overlap); below min n
    the block shows counts and raw numbers only; from min n, descriptive means (not a conclusion); a q05 under the
    trade's total loss is flagged, not tested (the critic's review of 2026-11-25)."""
    import html

    from tradedesk.analytics import rec_paper as ar

    assert db.REC_SIM_MIN_N == ar.COMPARE_MIN_N == 28 and db.REC_Q05_NOMINAL == ar.Q05_NOMINAL
    assert db.REC_WALK_FORWARD_H1 == ar.WALK_FORWARD_H1
    assert db.ACT["rec_sim"][0] == f"Менше {db.REC_SIM_MIN_N} угод за ланцюгом" and db.ACT["rec_sim"][2] == f"Від {db.REC_SIM_MIN_N} угод"
    n = db.REC_SIM_MIN_N
    mixed = _sim_rows(n + 2)
    mixed[0] = {**mixed[0], "method_mean_pct": None}
    mixed[1] = {**mixed[1], "pnl_pct_spot": None}
    mixed[2] = {**mixed[2], "expiry_ts": mixed[3]["opened_ts"] + 86400}  # held past the next chain trade's entry
    mixed += [
        {**_sim_rows(1)[0], "id": 90, "trigger": "regime", "pnl_pct_spot": 0.5},
        {**_sim_rows(1)[0], "id": 91, "source": "manual", "trigger": None, "pnl_pct_spot": 0.6},
        {**_sim_rows(1)[0], "id": 92, "status": "open", "pnl_pct_spot": None},
        {**_sim_rows(1)[0], "id": 93, "source": None, "pnl_pct_spot": 0.7},  # counted under 'other'
    ]
    mixed[4] = {**mixed[4], "max_loss_per_btc": None}  # floor unreadable: counted, not tested
    mixed[5] = {**mixed[5], "risk_basis": "stress_up_30pct"}  # unbounded loss: no floor
    mixed[6] = {**mixed[6], "r_study": 1e200, "expiry_ts": mixed[6]["opened_ts"] + 24 * 86400}  # out of bounds; between the bands
    straddles = _sim_rows(n, [(True, -0.058), (True, 0.02), (True, -0.03), (True, 0.05)])
    for rows in ([], _sim_rows(n - 1), _sim_rows(n), _sim_rows(2 * n), straddles, mixed):
        assert db.rec_sim_compare(rows) == ar.paper_vs_simulation(rows)
    assert (db.REC_SHORT_MAX_DAYS, db.REC_LONG_MIN_DAYS) == (ar.SHORT_MAX_DAYS, ar.LONG_MIN_DAYS)
    assert (db.REC_LIM_PCT, db.REC_LIM_R, db.REC_LIM_USD, db.REC_LIM_TS) == (ar.LIM_PCT, ar.LIM_R, ar.LIM_USD, ar.LIM_TS)
    # the block on SQLite rows of the journal tab (the table has no booked mean there: counted, not dropped)
    data, _ = db.load_journal(_journal_db(tmp_path / "s.sqlite", [], _sample_rec()))
    assert db.rec_sim_compare(data["rec_paper"]) == ar.paper_vs_simulation(data["rec_paper"])
    page = db.render_journal(data, None, float(T0 + 10 * 86400))
    assert "Порівняння з симуляцією" in page and db._info("rec_sim") in page
    assert "Замало навіть для опису: розраховано 1 угод методу за ланцюгом, середні — від 28 (більше, ніж 27 у тесті H1)" in page
    assert "Тест H1 (walk-forward 2021–2026, n = 27): −0.59 % спота за угоду, 95 % ДІ [−2.43 %; +1.51 %], у плюсі 30 %, −0.12 R" in page
    assert "очікування симуляції — 1" in page and "ручні — розраховано 1, відкритих 0" in page
    # what 28 trades can show, and how the paper differs from H1 (the critic's review of 25.11)
    page_txt = html.unescape(page)
    assert "Що покажуть 28 угод: лише опис, не висновок" in page_txt and "≈ 225 угод ланцюга" in page_txt
    assert "пропускав ≈ 40 днів" in page_txt and "блоковий бутстреп, тут — t" in page_txt and "без ДІ" in page_txt
    # below min n: no mean, no interval, no share; the raw trade row is there
    few = html.unescape(db.block_rec_sim(_sim_rows(n - 1)))
    assert "Замало навіть для опису: розраховано 27" in few
    assert (
        "Нижче 5 % квантиля симуляції: 4 з 12 перевірних (номінально 5 %); "
        "у 15 квантиль на повній втраті, перевірка неможлива (не в частці)"
    ) in few
    assert "За строком угоди (середні — від 28 у групі): ≈ 14 днів — 12, ≈ 40 днів — 15." in few
    assert "Факт у середньому" not in few and "Папір:" not in few and "ДІ [" not in few.split("Тест H1")[0]
    # id 0: −1.379 % against the booked +6.03 % of the forward = +6.07 % of spot; its q05 is under its total loss
    assert "<td class='num'>−1.38 %</td><td class='num'>+6.07 %</td><td class='num'>−7.44 %</td><td>квантиль = повна втрата</td>" in few
    assert "<td>так</td>" in few  # id 1: a straddle below its testable q05
    # from min n: descriptive means with the t-interval; overlapping holding periods withhold it
    full = html.unescape(db.block_rec_sim(_sim_rows(n)))
    assert "Факт у середньому" in full and "95 % ДІ [" in full and "Папір:" in full and "Замало" not in full
    assert "очікується" not in full  # 12 testable < 28: no share
    assert "очікується ≈ 1.4" in html.unescape(db.block_rec_sim(straddles))
    assert "≈ 40 днів — 32 (середнє " in html.unescape(db.block_rec_sim(_sim_rows(2 * n)))
    ov = html.unescape(db.block_rec_sim(mixed))
    assert "ДІ не рахується: строки угод перекриваються або невідомі" in ov and "перекриваються: 1" in ov
    assert "Не входять: додаткові угоди методу — розраховано 1" in ov and "P&L — 1" in ov
    assert "інші джерела — розраховано 1, відкритих 0" in ov and "максимальна втрата — 1" in ov and "R — 1" in ov
    assert "строк невідомий чи між смугами — 1" in ov
    assert "порад" not in few + full + ov  # rule 5: the page says it once, at the bottom
    empty = db.block_rec_sim([])
    assert "ще немає (відкритих: 0): порівнювати нема з чим; описові числа — від 28 угод" in empty


def test_load_journal_os_error_is_reported_not_raised(tmp_path, monkeypatch):
    p = _journal_db(tmp_path / "s.sqlite", _sample_journal(), _sample_rec())

    def denied(self, *a, **k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "exists", denied)
    data, err = db.load_journal(p)
    assert data is None and err == "unreadable: PermissionError"
    assert "Базу не вдалося прочитати" in db.render_journal(data, err, float(T0))


def test_load_journal_connection_is_read_only(tmp_path, monkeypatch):
    p = _journal_db(tmp_path / "s.sqlite", _sample_journal(), _sample_rec())
    seen = {}
    real_connect = sqlite3.connect

    def spy(database, *a, **k):
        con = real_connect(database, *a, **k)
        seen.update(uri=database, kw=k)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            con.execute("INSERT INTO journal (opened_ts, symbol, side, status) VALUES (1, 'X', 'long', 'open')")
        return con

    monkeypatch.setattr(db.sqlite3, "connect", spy)
    data, err = db.load_journal(p)
    assert err is None and len(data["journal"]) == 7
    assert seen["uri"].startswith("file:") and seen["uri"].endswith("?mode=ro") and seen["kw"].get("uri") is True


def test_journal_pages_and_query(tmp_path, monkeypatch):
    rows = [_jrow(i, f"S{i:03d}", "long", '["bybit", "import", "linear"]', "closed", "win", 1.0) for i in range(120)]
    p = _journal_db(tmp_path / "s.sqlite", rows, [])
    monkeypatch.setattr(db, "JOURNAL_DB", p)
    page = db.journal_page("", now=float(T0))
    assert "сторінка 1 з 3 · 120 угод" in page and "href='/journal?page=2#trades'>старіші" in page and "новіші" not in page
    assert "S119" in page and "S069" not in page  # newest first, 50 a page
    page = db.journal_page("page=3", now=float(T0))
    assert "S019" in page and "S020" not in page and "href='/journal?page=2#trades'>← новіші" in page and "старіші" not in page
    assert "сторінка 3 з 3" in db.journal_page("page=999", now=float(T0))  # clamped to the last page
    for q in ("page=0", "page=-1", "page=²", "page=<x>", "page=1e3", "x=1&" * 40):
        assert db.parse_journal_query(q) == {"page": 1, "status": "all"}, q
    assert db.parse_journal_query("page=2") == {"page": 2, "status": "all"}
    assert db.parse_journal_query("status=open&page=3") == {"page": 3, "status": "open"}
    for q in ("status=<b>", "status=OPEN", "status=" + "x" * 100):
        assert db.parse_journal_query(q)["status"] == "all", q
    assert [db._px(x) for x in (82076.6, 3.4412, 0.0123, 0.00001234, None)] == ["82 076.60", "3.4412", "0.0123", "0.00001234", "—"]


def test_journal_filter_open_closed_cancelled(tmp_path, monkeypatch):
    tags = '["bybit", "import", "linear"]'
    rows = [_jrow(i, f"C{i:03d}", "long", tags, "closed", "win", 1.0) for i in range(60)]
    rows += [_jrow(100 + i, f"O{i:03d}", "short", tags, "open", None, None) for i in range(3)]
    p = _journal_db(tmp_path / "s.sqlite", rows, [])
    monkeypatch.setattr(db, "JOURNAL_DB", p)
    page = db.journal_page("", now=float(T0))
    assert "id='trades'" in page and "aria-label='Фільтр угод'" in page
    assert "href='/journal#trades' aria-current='page'>Всі <span class='n'>63</span>" in page
    assert "href='/journal?status=open#trades'>Відкриті <span class='n'>3</span>" in page
    assert "href='/journal?status=closed#trades'>Закриті <span class='n'>60</span>" in page
    assert "Скасовані" not in page  # no cancelled trades: no tab
    page = db.journal_page("status=open", now=float(T0))
    assert "aria-current='page'>Відкриті" in page and "<th>Відкрито</th>" in page
    assert "O002" in page and "C059" not in page and "1 з 1 · 3 угод" in page
    page = db.journal_page("status=closed", now=float(T0))
    trades = page.split("id='trades'")[1].split("</section>")[0]  # open trades stay in «Відкриті зараз» above
    assert "O002" not in trades and "сторінка 1 з 2 · 60 угод" in trades
    assert page.index("<h2>Відкриті зараз") < page.index("id='trades'") and "O002" in page
    assert "href='/journal?status=closed&page=2#trades'>старіші" in page  # the pager keeps the filter
    page = db.journal_page("status=cancelled", now=float(T0))
    assert "Скасованих угод немає." in page and "aria-current='page'>Скасовані" in page


def test_journal_option_rows_comment_duration_fees_and_premium_r():
    exp = 1790841600  # 2026-10-01 08:00 UTC
    burnt = {
        "id": 1, "opened_ts": exp - 77280, "closed_ts": exp + 1, "symbol": "BTC-1OCT26-83000-P-USDT", "side": "long",
        "size": 0.25, "entry": 250.0, "exit": 0.0, "pnl": -66.25, "r_multiple": None, "status": "closed",
        "tags": '["bybit", "import", "option"]', "thesis": "<b>пут</b> на пробій", "note": "bybit:option:x; комісії 3.7500; плече -",
    }  # fmt: skip
    paid = {**burnt, "id": 2, "symbol": "BTC-1OCT26-86000-P", "exit": 875.0, "pnl": 150.0, "note": None, "thesis": None}
    sold = {**burnt, "id": 3, "closed_ts": exp - 70000, "exit": 360.0, "pnl": 27.5, "thesis": None, "note": None, "tags": "[]"}
    perp = {
        "id": 4, "opened_ts": exp, "closed_ts": exp, "symbol": "BTCUSDT", "side": "short", "size": 0.01, "entry": 80000.0,
        "exit": 79000.0, "pnl": 10.0, "r_multiple": 0.5, "status": "closed", "tags": '["bybit"]', "thesis": None,
        "note": "bybit:linear:1; комісії 0.3600; плече 5; час відкриття Bybit не віддає — opened_ts = час закриття",
    }  # fmt: skip
    live = {**sold, "id": 5, "status": "open", "closed_ts": None, "exit": None, "pnl": None, "symbol": "ETH-13NOV26-2800-C-USDT"}
    html_ = db.block_journal_table([burnt, paid, sold, perp, live], 1, now=float(exp + 3 * 86400))
    # the contract as on the owner's screenshot (26.10): strike, put/call, expiry, then the side badge
    assert "<b>BTC</b> 83 000 <span class='put'>put</span> 01.10.2026<span class='badge long'>лонг</span>" in html_
    assert "DTE на вході 0.9" in html_ and "<span class='call'>call</span> 13.11.2026" in html_
    assert "<b>BTCUSDT</b><span class='badge short'>шорт</span>" in html_
    assert "<td class='num'><span class='mut'>0 · згорів</span></td>" in html_  # settled worthless at 08:00 UTC
    assert "875.00 <span class='mut'>· експірація</span>" in html_  # Deribit-style symbol, paid out
    assert "<td class='num'>360.00</td>" in html_  # sold before expiry: a plain exit
    # fees and the result in % of the position's cost (premium 62.50; the perp's notional 800), USD and R below
    assert "21 год" in html_ and "title='$3.75'>−6.00 %" in html_
    assert "−106.00 %" in html_ and "+240.00 %" in html_ and "+44.00 %" in html_
    assert "+1.25 %" in html_ and "+$10 · +0.50 R" in html_  # a recorded R is shown; a premium R would repeat the %
    assert "триває 3 д" in html_  # open trade: running time
    # the comment: thesis escaped, tags as chips, note muted; the corner mark only where there is something to show
    assert "class='info cmt'" in html_ and "&lt;b&gt;пут&lt;/b&gt; на пробій" in html_ and "<b>пут</b>" not in html_
    assert "<span class='rd'>bybit:option:x; комісії 3.7500; плече -</span>" in html_
    assert html_.count("class=has-cmt>") == 1  # burnt: own thesis -> orange corner
    assert html_.count("class='has-cmt auto'") == 1  # perp: only the import note -> grey corner; the rest show nothing


def test_journal_open_trades_first_with_live_marks_and_folded_sections(tmp_path):
    """Owner, 28.10: the 13NOV strangle was lost below the statistics. Open trades now come first, with the mark and
    P&L as the «Позиції» tab counts them (ticker mark, plus the realised opening fee); the rest is folded."""
    now = db.datetime(2026, 10, 28, 16, tzinfo=db.timezone.utc).timestamp()
    put = {
        "id": 1, "opened_ts": now - 2 * 86400, "closed_ts": None, "symbol": "BTC-13NOV26-78000-P-USDT", "side": "long",
        "size": 0.1, "entry": 1590.0, "exit": None, "pnl": None, "r_multiple": None, "status": "open",
        "tags": '["bybit", "option", "strangle"]', "thesis": "стренгл", "note": "комісії 1.6061",
    }  # fmt: skip
    perp = {
        **put,
        "id": 2,
        "symbol": "ETHUSDT",
        "side": "short",
        "size": 1.0,
        "entry": 4000.0,
        "tags": '["hyperliquid"]',
        "opened_ts": now - 3 * 86400,
    }
    closed = {**put, "id": 3, "status": "closed", "closed_ts": now - 86400, "pnl": -10.0, "exit": 1490.0}
    live = {
        "asof_utc": "2026-10-28T15:57:22Z",
        "positions": [{"symbol": "BTC-13NOV26-78000-P-USDT", "side": "Buy", "size": "0.1", "avgPrice": "1590",
                       "markPrice": "1300", "curRealisedPnl": "-1.6061"}],
        "tickers": {"BTC-13NOV26-78000-P-USDT": {"markPrice": "1331.08"}},
    }  # fmt: skip
    html_ = db.block_journal_open([closed, perp, put], live, now)
    assert html_.count("<tr>") == 3 and "1 490" not in html_  # the header and the two open trades only
    assert "1 331.08" in html_ and "до експірації 15 д 16 год" in html_
    assert "−17.29 %" in html_ and "−$27" in html_  # (1331.08 − 1590) × 0.1 − 1.61 = −27.50 of a $159 premium
    assert html_.index("BTC</b> 78 000") < html_.index("ETHUSDT")  # newest first
    assert "<td class='num'>—</td><td class='num'>триває" in html_  # Hyperliquid: no live mark
    assert "оновлено 17:57 за Києвом" in html_ and "href='/positions'" in html_
    assert db.block_journal_open([closed], None, now) == "<p class='empty'>Відкритих угод немає.</p>"
    assert db.journal_live_marks({"positions": [None, {"symbol": 5}, {"symbol": "X", "side": "Buy"}]}) == {
        "X": {"mark": None, "upnl": None}
    }
    data, _ = db.load_journal(_journal_db(tmp_path / "s.sqlite", _sample_journal(), _sample_rec()))
    page = db.render_journal(data, None, float(T0 + 10 * 86400), live=live)
    assert page.index("<h2>Відкриті зараз") < page.index("<h2>Угоди") < page.index("<summary><h2>Статистика")
    assert "4 закритих · у плюсі 75 % · P&amp;L <span class='bad'>−$40</span> · просадка −$100" in page
    assert page.count("<details>") == 7 and "<details open" not in page  # everything below the table starts folded
    assert page.index("</main>") < page.index("<b>Застереження</b>")  # the caveats once, at the end


def test_option_contract_parses_only_option_symbols():
    o = db.option_contract("BTC-13NOV26-78000-P-USDT")
    assert o["base"] == "BTC" and o["strike"] == 78000 and o["kind"] == "P"
    assert o["expiry_ts"] == db.datetime(2026, 11, 13, 8, tzinfo=db.timezone.utc).timestamp()
    assert db.option_contract("ETH-3OCT26-2740-C")["kind"] == "C"
    for bad in ("BTCUSDT", "BTC-PERP", "BTC-31FEB26-1-C", "BTC-13XXX26-1-C", None, "<x>"):
        assert db.option_contract(bad) is None, bad
    assert db._span(34 * 60) == "34 хв" and db._span(79 * 60) == "1 год 19 хв" and db._span(3 * 86400 + 4 * 3600) == "3 д 4 год"


def test_journal_escapes_hostile_strings_from_the_database(tmp_path):
    hostile = [
        _jrow(0, "<script>alert(1)</script>", "<b>x</b>", '["bybit", "<svg onload=alert(3)>"]', "closed", "win", 5.0,
              thesis="<img src=x onerror=alert(2)>", note="</td><iframe src=//e>"),
    ]  # fmt: skip
    rec = [_rrow(0, "settled", 1.0, 0.001, 0.1, 0.1, structure="<iframe>", trigger="<b>t</b>")]
    p = _journal_db(tmp_path / "s.sqlite", hostile, rec)
    page = db.render_journal(*db.load_journal(p), float(T0), path=tmp_path / "<i>.sqlite")
    for raw in ("<script>alert", "<img", "<svg onload", "<iframe", "<b>x", "<b>t", "<i>.sqlite"):
        assert raw not in page, raw
    assert "&lt;script&gt;alert(1)" in page and "&lt;img src=x" in page and "&lt;svg onload" in page


# ---------------------------------------------------------------- «Журнал» tab: the R curve and the weekly review

TG, BOT = '["telegram"]', '["demo-paper", "bybit-demo", "setup:S3", "tf:4h", "auto"]'


def _review_journal() -> list[tuple]:
    """T0 is Monday 2026-09-21 (ISO 2026-W39); day 8 on is 2026-W40. Five real trades with a stop (R 1, −1, 2, −0.5,
    1.5 → cumulative 1, 0, 2, 1.5, 3), one real trade without, and stopped rows that must stay out."""
    return [
        _jrow(0, "BTCUSDT", "long", TG, "closed", "win", 100.0, r=1.0),
        _jrow(1, "ETHUSDT", "short", TG, "closed", "loss", -50.0, r=-1.0),
        _jrow(2, "SOLUSDT", "long", TG, "closed", "win", 200.0, r=2.0),
        _jrow(3, "HYPE", "long", '["hyperliquid", "airdrop"]', "closed", "win", 900.0, r=5.0),
        _jrow(4, "CARRY", "long", '["cc-paper"]', "closed", "win", 900.0, r=5.0),
        _jrow(5, "DEMOBOT", "long", BOT, "closed", "win", 900.0, r=5.0),
        _jrow(5, "AUTOBOT", "long", '["auto"]', "closed", "win", 900.0, r=5.0),
        _jrow(8, "BTCUSDT", "long", TG, "closed", "loss", -25.0, r=-0.5),
        _jrow(9, "ETHUSDT", "long", TG, "closed", "win", 150.0, r=1.5),
        _jrow(10, "XRPUSDT", "long", '["bybit", "import", "linear"]', "closed", "loss", -10.0),
        _jrow(11, "ADAUSDT", "long", TG, "open", None, None),
    ]


def test_journal_r_curve_and_weekly_review(tmp_path):
    data, _ = db.load_journal(_journal_db(tmp_path / "r.sqlite", _review_journal(), []))
    real = db.journal_owner_trades(data["journal"])
    assert sorted(t["symbol"] for t in real if t["status"] == "closed") == [
        "BTCUSDT",
        "BTCUSDT",
        "ETHUSDT",
        "ETHUSDT",
        "SOLUSDT",
        "XRPUSDT",
    ]
    curve = db.jr_r_curve(real)
    assert [c["r"] for c in curve] == pytest.approx([1.0, -1.0, 2.0, -0.5, 1.5])
    assert [c["cum"] for c in curve] == pytest.approx([1.0, 0.0, 2.0, 1.5, 3.0])
    assert db.jr_r_drawdown(curve) == pytest.approx(1.0) and db.jr_r_drawdown([]) == 0.0
    now = float(T0 + 12 * 86400)  # in 2026-W40
    block = db.block_journal_review(data["journal"], now)
    for text in (
        "Крива в R<span class='info'",
        'aria-label="Крива результату в R за угодами"',
        "Угод з R: 5 з 6 закритих; сума +3.00 R, середній +0.60 R на угоду, найбільша просадка −1.00 R. "
        "Решта 1 без стопу: R невідомий, у криву не входять.",
        "<span class='chip ev'>замало для висновку</span>",
        "За тижнями<span class='info'",
        # W40 (current): −25, +150, −10 → 1 of 3 in profit, +$115, +$38 a trade, R (−0.5 + 1.5) / 2 over 2 of 3
        "2026-W40 <span class='mut'>з 28.09 · поточний</span></td><td class='num'>3</td><td class='num'>1 (33 %)</td>"
        "<td class='num ok'>+$115</td><td class='num ok'>+$38</td><td class='num'>+0.50 R <span class='mut'>за 2 з 3</span>",
        "ETHUSDT <span class='ok'>+$150</span>",
        "BTCUSDT <span class='bad'>−$25</span>",
        # W39: +100, −50, +200 → 2 of 3, +$250, +$83, R (1 − 1 + 2) / 3
        "2026-W39 <span class='mut'>з 21.09</span></td><td class='num'>3</td><td class='num'>2 (67 %)</td>"
        "<td class='num ok'>+$250</td><td class='num ok'>+$83</td><td class='num'>+0.67 R <span class='mut'>за 3 з 3</span>",
        "SOLUSDT <span class='ok'>+$200</span>",
        "Тижнів із 30 і більше угодами: 0 з 2",
    ):
        assert text in block, text
    assert "не порада" not in block  # said once, in the page's caveat at the bottom (PANEL.md rule 5, item 262)
    assert block.count("<circle") == 5 and "+3.00 R</text>" in block
    for out in ("HYPE", "CARRY", "DEMOBOT", "AUTOBOT", "ADAUSDT", "+$900"):
        assert out not in block, out
    assert block.index("2026-W40") < block.index("2026-W39")  # newest first
    page = db.render_journal(data, None, now)
    assert "<h2>Крива в R і тижневий розбір<span class='info'" in page and "Блок не вдалося показати" not in page
    assert page.index("<h2>Угоди") < page.index("<h2>За джерелом") < page.index("<h2>Крива в R і тижневий розбір")
    assert "<summary><h2>Крива в R і тижневий розбір" in page  # folded, its summary line visible
    # 30 trades with R: no "too few" label
    many = [_jrow(i % 6, f"S{i}", "long", TG, "closed", "win", 10.0, r=0.5) for i in range(30)]
    data, _ = db.load_journal(_journal_db(tmp_path / "m.sqlite", many, []))
    block = db.block_journal_review(data["journal"], now)
    assert "Угод з R: 30 з 30 закритих; сума +15.00 R" in block and "замало для висновку" not in block
    assert "Тижнів із 30 і більше угодами: 1 з 1" in block


def test_journal_review_without_stops_one_r_trade_and_empty_states(tmp_path):
    no_stop = [_jrow(d, "BTCUSDT", "long", '["bybit", "import", "linear"]', "closed", "win", 5.0) for d in range(3)]
    data, _ = db.load_journal(_journal_db(tmp_path / "n.sqlite", no_stop, []))
    block = db.block_journal_review(data["journal"], float(T0 + 7 * 86400))
    assert "R з&#x27;явиться, коли в угодах будуть стопи: /trade СИМВОЛ long ВХІД size N stop X" in block
    assert "<svg" not in block and "Угод з R" not in block  # an explanation, not an empty chart
    assert "<span class='mut'>невідомо</span>" in block and "2026-W39" in block  # the weekly table is still there
    # one trade with R: no curve from one point, the value in words
    data, _ = db.load_journal(_journal_db(tmp_path / "s.sqlite", _sample_journal(), _sample_rec()))
    block = db.block_journal_review(data["journal"], float(T0 + 10 * 86400))
    assert "Поки одна угода з R (+0.50 R): крива з&#x27;явиться з другою." in block and "<svg" not in block
    # empty journal, open trades only, no table
    p = _journal_db(tmp_path / "e.sqlite", [], [])
    page = db.render_journal(*db.load_journal(p), float(T0))
    assert "<h2>Крива в R і тижневий розбір" in page
    assert "Закритих реальних угод ще немає: крива в R і тижневий розбір з&#x27;являться з першою закритою угодою." in page
    opened, _ = db.load_journal(_journal_db(tmp_path / "o.sqlite", [_jrow(0, "BTCUSDT", "long", TG, "open", None, None)], []))
    assert "Закритих реальних угод ще немає" in db.block_journal_review(opened["journal"], float(T0))
    assert "Таблиці journal у базі ще немає" in db.block_journal_review(None, float(T0))
    assert db.r_curve_svg([]) == "" and db.r_curve_svg([{"id": 1, "ts": 0.0, "r": 1.0, "cum": 1.0}]) == ""


def test_journal_review_matches_the_analytics_reference(tmp_path):
    import journal_close_tg
    import journal_weekly_tg

    from tradedesk.analytics import journal as aj

    assert db.JOURNAL_BOT_TAGS == journal_close_tg.BOT_TAGS and db.JR_SMALL_SAMPLE == aj.SMALL_SAMPLE
    assert db.JR_WEEK_S == aj.WEEK_S
    data, _ = db.load_journal(_journal_db(tmp_path / "r.sqlite", _review_journal(), []))
    rows = data["journal"]
    real = db.journal_owner_trades(rows)
    assert [t["id"] for t in real] == [t["id"] for t in journal_weekly_tg.real_trades(rows)]
    for ts in (T0, T0 + 5.5 * 86400, T0 + 8 * 86400, 0.0):
        assert db.jr_week_start(ts) == aj.week_start(ts)
    keys = ("closed_trades", "wins", "losses", "win_rate", "total_pnl", "expectancy_per_trade", "avg_r", "r_count", "small_sample")
    weeks = db.jr_weeks(real)
    assert len(weeks) == 2
    for w in weeks:
        ref = aj.week_stats(real, w["start_ts"], w["end_ts"])
        for k in keys:
            assert w[k] == pytest.approx(ref[k]), k
        assert w["best"]["id"] == ref["best"]["id"] and w["worst"]["id"] == ref["worst"]["id"]
    rev = aj.weekly_review(real, now_ts=float(T0 + 12 * 86400))
    for mine, ref in ((weeks[0], rev["this"]), (weeks[1], rev["last"])):
        assert mine["start_ts"] == ref["start_ts"] and mine["total_pnl"] == pytest.approx(ref["total_pnl"])
    empty, ref = db.jr_week_stats(real, 0.0, 1.0), aj.week_stats(real, 0.0, 1.0)
    assert empty["closed_trades"] == ref["closed_trades"] == 0 and empty["best"] is ref["best"] is None
    # odd values are skipped as in the reference: a non-numeric P&L, an infinite R
    odd = [
        {"id": 1, "status": "closed", "closed_ts": T0, "pnl": "x"},
        {"id": 2, "status": "closed", "closed_ts": T0, "pnl": 1.0, "r_multiple": float("inf")},
    ]
    assert [x["id"] for x in db.jr_closed_rows(odd)] == [x["id"] for x in aj._closed_rows(odd)] == [2]
    assert db.jr_r_curve(odd) == [] and db.jr_closed_rows(odd)[0]["outcome"] == aj._closed_rows(odd)[0]["outcome"] == "win"


def test_journal_review_drawdown_without_a_fall_has_no_sign(tmp_path):
    rising = [_jrow(d, "BTCUSDT", "long", TG, "closed", "win", 10.0, r=r) for d, r in ((0, 1.0), (1, 0.5), (2, 0.0))]
    data, _ = db.load_journal(_journal_db(tmp_path / "u.sqlite", rising, []))
    block = db.block_journal_review(data["journal"], float(T0 + 3 * 86400))
    assert "найбільша просадка 0.00 R." in block and "−0.00 R" not in block and "+0.00 R" not in block


def test_journal_review_many_rows_is_fast_and_counts_every_week():
    import time

    def row(i: int, day: int) -> dict:
        ts = T0 + day * 86400 + 3600
        return {"id": i, "symbol": "BTCUSDT", "tags": TG, "status": "closed", "opened_ts": ts - 60, "closed_ts": ts,
                "pnl": 1.0 if i % 2 else -1.0, "r_multiple": 0.5 if i % 2 else -0.5, "outcome": None}  # fmt: skip

    # 5 000 trades over 100 weeks (50 a week, all 30+), then 3 newer weeks with one trade each
    rows = [row(i, i % 700) for i in range(5000)] + [row(5000 + k, 800 + 7 * k) for k in range(3)]
    real = db.journal_owner_trades(rows)
    weeks = db.jr_weeks(real)
    n_big = sum(1 for w in weeks if not w["small_sample"])
    assert len(weeks) > db.JR_WEEKS and 0 < n_big < len(weeks) and sum(w["closed_trades"] for w in weeks) == 5003
    t = time.process_time()  # CPU time: wall time went over 1 s (0.2 s alone) when xdist loaded every core
    block = db.block_journal_review(rows, float(T0 + 820 * 86400))
    assert time.process_time() - t < 1.0
    assert f"Тижнів із 30 і більше угодами: {n_big} з {len(weeks)}" in block  # the big weeks are past the 12 shown
    assert f"Показано {db.JR_WEEKS} останніх тижнів з {len(weeks)}." in block and "з 5003 закритих" in block
    assert block.count("<tr>") == db.JR_WEEKS + 1


def test_journal_review_escapes_hostile_symbols(tmp_path):
    hostile = [
        _jrow(0, "<script>alert(1)</script>", "long", TG, "closed", "win", 50.0, r=1.0),
        _jrow(1, "<img src=x onerror=alert(2)>", "long", TG, "closed", "loss", -20.0, r=-1.0),
    ]
    data, _ = db.load_journal(_journal_db(tmp_path / "h.sqlite", hostile, []))
    block = db.block_journal_review(data["journal"], float(T0 + 3 * 86400))
    for raw in ("<script", "<img"):
        assert raw not in block, raw
    assert "&lt;script&gt;alert(1)" in block and "&lt;img src=x" in block and "<svg" in block


# ---------------------------------------------------------------- «Журнал» tab: the assistant's trade plans

P_COLS = (
    "created_ts, exchange, symbol, instrument, side, entry_type, entry, stop, target, expires_ts, verdict, tags, status, outcome, r_result"
)


def _prow(i: int, verdict: str, status: str = "open", outcome: str | None = None, r: float | None = None, tags: str = '["src:own"]'):
    return (T0 + i * 3600, "binance", "BTC/USDT:USDT", "perp", "long", "limit", 80000.0, 79000.0, 82000.0, T0 + 86400 * 3,
            verdict, tags, status, outcome, r)  # fmt: skip


def _plan_db(path: Path, plans: list[tuple], versions=None) -> Path:
    _journal_db(path, [], [], versions=versions)
    con = sqlite3.connect(path)
    con.executemany(f"INSERT INTO trade_plan ({P_COLS}) VALUES ({','.join('?' * 15)})", plans)
    con.commit()
    con.close()
    return path


def _sample_plans() -> list[tuple]:
    return [
        _prow(0, "enter", "resolved", "target", 1.9),
        _prow(1, "enter", "resolved", "stop", -1.05),
        _prow(2, "enter", "resolved", "expired", 0.3),
        _prow(3, "enter", "resolved", "not_filled", None),
        _prow(4, "enter"),
        _prow(5, "wait", "resolved", "stop", -1.0),
        _prow(6, "skip"),
        _prow(7, "enter", "resolved", "target", 2.0, tags='["src:demo-shadow", "demo:taken"]'),  # out of the summary
    ]


def test_journal_tab_summarizes_trade_plans(tmp_path):
    p = _plan_db(tmp_path / "s.sqlite", _sample_plans())
    data, err = db.load_journal(p)
    assert err is None and len(data["trade_plan"]) == 7 and data["plan_shadow"] == 1
    page = db.render_journal(data, None, float(T0 + 86400), path=p)
    for text in (
        "Плани угод асистента<span class='info'",
        "<span class='chip calm'>облік</span>",
        "src:demo-shadow) до підсумку не входять",
        # counts by verdict and status (the shadow plan is not counted)
        "<td>enter (✅ входити)</td><td class='num'>5</td><td class='num'>1</td><td class='num'>4</td>",
        "<td>wait (⏳ чекати)</td><td class='num'>1</td><td class='num'>0</td><td class='num'>1</td>",
        "<td>skip (❌ пропустити)</td><td class='num'>1</td><td class='num'>1</td><td class='num'>0</td>",
        # resolved enter: R 1.9, −1.05, 0.3 (+ one never filled): mean +0.38 R, 2 of 3 in profit, CI wide around 0
        f"Розв'язано{db._info('plan_n')}</span><span class='v'>4</span><span class='s '>з входом 3 · з R 3",
        "67 %",
        "+0.38 R",
        "95 % ДІ містить 0: переваги не видно",
        "1 / 1</span><span class='s '>ціль / стоп · за строком 1 · без входу 1",
        "Замало планів: n = 3 планів enter з R (потрібно ≥ 30)",
        "Тіньових планів демо-трейдера (src:demo-shadow): 1",
    ):
        assert text in page, text
    assert "+0.67 R" not in page  # the shadow plan's +2.0 R is not mixed into the mean


def test_trade_plan_stats_match_the_analytics_reference(tmp_path):
    from tradedesk.analytics.trade_plan import summarize_plans

    rs = [1.9 if i % 3 else -1.05 for i in range(31)]  # 31 R values: df 30 and the normal quantile beyond it
    for plans, vs0 in (
        (_sample_plans(), "95 % ДІ містить 0"),
        ([_prow(i, "enter", "resolved", "target" if v > 0 else "stop", v) for i, v in enumerate(rs)], "95 % ДІ вище 0"),
        ([_prow(i, "enter", "resolved", "stop", -1.0 - 0.01 * i) for i in range(3)], "95 % ДІ нижче 0"),
        ([_prow(0, "enter", "resolved", "stop", -1.0)], "ДІ — від 2 планів з R"),
    ):
        p = _plan_db(tmp_path / f"s{len(plans)}.sqlite", plans)
        data, _ = db.load_journal(p)
        mine = db.plan_stats([x for x in data["trade_plan"] if x["status"] == "resolved" and x["verdict"] == "enter"])
        ref = summarize_plans(data["trade_plan"])["by_verdict"]["enter"]
        for key in ("n", "n_filled", "outcomes", "hit_rate", "win_rate", "mean_r", "median_r", "ci95_mean_r"):
            assert mine[key] == pytest.approx(ref[key]), key
        page = db.block_trade_plans(data["trade_plan"], data["plan_shadow"])
        assert vs0 in page, vs0
        assert ("Замало планів" in page) == (mine["n_r"] < 30)
    assert [db.t975(d) for d in (0, 1, 30, 31)] == [float("inf"), 12.706, 2.042, 1.96]


def test_journal_tab_trade_plans_empty_and_old_store(tmp_path):
    p = _plan_db(tmp_path / "empty.sqlite", [])
    data, err = db.load_journal(p)
    assert err is None and data["trade_plan"] == [] and data["plan_shadow"] == 0
    page = db.render_journal(data, None, float(T0))
    assert "Планів асистента ще немає" in page and "plan_add" in page and "Тіньових планів" not in page
    # only shadow plans: still empty for the assistant, the shadow count shown
    p = _plan_db(tmp_path / "shadow.sqlite", [_prow(0, "enter", tags='["src:demo-shadow"]')])
    page = db.render_journal(*db.load_journal(p), float(T0))
    assert "Планів асистента ще немає" in page and "Тіньових планів демо-трейдера (src:demo-shadow): 1" in page
    # open plans only: counts, no outcome yet, the small-sample note
    p = _plan_db(tmp_path / "open.sqlite", [_prow(0, "enter"), _prow(1, "wait")])
    page = db.render_journal(*db.load_journal(p), float(T0))
    assert "язаних планів enter ще немає" in page and "Замало планів: n = 0" in page
    # a store before schema v17: no trade_plan table
    p = _journal_db(tmp_path / "old.sqlite", _sample_journal(), _sample_rec(), versions=range(1, 17))
    data, err = db.load_journal(p)
    assert err is None and data["trade_plan"] is None
    assert "Таблиці trade_plan у базі ще немає" in db.render_journal(data, err, float(T0))


# ---- «Журнал прогнозів»: forecast_log (schema v20), risk-neutral range forecasts settled at delivery

F_COLS = (
    "day, issued_ts, asset, kind, expiry_ts, spot, forward, atm_iv, t_years, lo, hi, prob, ref_prob, covered, status,"
    " settled_ts, delivery_price, outcome, brier"
)
FC_E1 = int(datetime(2026, 10, 30, 8, tzinfo=UTC).timestamp())  # ISO 2026-W44
FC_E2 = FC_E1 + 7 * 86400  # 2026-W45
FC_E3 = FC_E1 + 14 * 86400  # still open
FC_REF = {"above_spot": 0.5, "in_1sigma": 0.6827}
# (asset, expiry) -> kind -> outcome; prob by issue day 7 and 6 days before the expiry
FC_OUTCOMES = {
    ("BTC", FC_E1): {"above_spot": 1, "in_1sigma": 1, "in_pct_5": 1, "in_pct_10": 1},
    ("ETH", FC_E1): {"above_spot": 0, "in_1sigma": 1, "in_pct_5": 0, "in_pct_10": 1},
    ("BTC", FC_E2): {"above_spot": 0, "in_1sigma": 0, "in_pct_5": 0, "in_pct_10": 1},
    ("ETH", FC_E2): {"above_spot": 1, "in_1sigma": 1, "in_pct_5": 1, "in_pct_10": 1},
}
FC_PROBS = {"above_spot": (0.527, 0.48), "in_1sigma": (0.718, 0.70), "in_pct_5": (0.734, 0.585), "in_pct_10": (0.951, 1.0)}


def _frow(asset: str, kind: str, expiry: int, days_before: int, prob: float, outcome: int | None) -> tuple:
    issued = expiry - days_before * 86400
    day = datetime.fromtimestamp(issued, UTC).date().isoformat()
    settled = outcome is not None
    return (
        day, issued, asset, kind, expiry, 80000.0, 80100.0, 0.35, days_before / 365, 76000.0, 84000.0, prob,
        FC_REF.get(kind), 1, "settled" if settled else "open", expiry + 3600 if settled else None,
        81000.0 if settled else None, outcome, (prob - outcome) ** 2 if settled else None,
    )  # fmt: skip


def _sample_forecasts(with_settled: bool = True) -> list[tuple]:
    rows = []
    if with_settled:
        for (asset, exp), kinds in FC_OUTCOMES.items():
            for kind, o in kinds.items():
                for i, d in enumerate((7, 6)):
                    rows.append(_frow(asset, kind, exp, d, FC_PROBS[kind][i], o))
    for asset in ("BTC", "ETH"):
        for kind in FC_PROBS:
            rows.append(_frow(asset, kind, FC_E3, 7, FC_PROBS[kind][0], None))
    return rows


def _fc_db(path: Path, forecasts: list[tuple], versions=None) -> Path:
    p = _journal_db(path, [], [], versions)
    con = sqlite3.connect(p)
    con.executemany(f"INSERT INTO forecast_log ({F_COLS}) VALUES ({','.join('?' * 19)})", forecasts)
    con.commit()
    con.close()
    return p


def test_journal_tab_shows_forecast_brier_calibration_and_weeks(tmp_path):
    from tradedesk.analytics import forecast_log as af

    p = _fc_db(tmp_path / "f.sqlite", _sample_forecasts())
    data, err = db.load_journal(p)
    assert err is None and len(data["forecast_log"]) == 40
    page = db.render_journal(data, None, float(FC_E2 + 86400), path=p)
    ref = af.score([x for x in data["forecast_log"] if x["status"] == "settled"])
    assert ref["n"] == 32 and ref["n_expiries"] == 4 and ref["n_expiry_dates"] == 2
    # the sample size is named by the field forecast_log_status returns (deferred-review-nits 02.11, item 2)
    assert "(n_expiries)" not in page
    for text in (
        f"<h2>Журнал прогнозів{db._info('fc')}",
        "Ризик-нейтральні ймовірності, не прогноз асистента.",
        "розмір вибірки — кількість дат експірації (n_expiry_dates",
        "n_expiries (актив × експірація) — лише верхня межа",
        "верхня межа вибірки · дат експірації 2 — розмір вибірки",
        f"Прогнозів розраховано{db._info('fc_n')}</span><span class='v'>32</span>",
        "відкритих 8",
        f"Експірацій{db._info('fc_expiries')}</span><span class='v'>4</span>",
        "замало для висновку",
        "Замало дат експірації: n_expiry_dates = 2 (потрібно ≥ 30; актив × експірація — 4)",
        f"<span class='v'>{ref['brier']:.3f}</span>",
        f"Brier {ref['brier_on_ref']:.3f} проти {ref['brier_ref']:.3f} · 16 прогнозів",
        f"Brier {ref['brier']:.3f} проти {ref['brier_climatology']:.3f}",
        f"Калібрування, 10 кошиків{db._info('fc_calib')}",
        'aria-label="Калібрування: прогноз проти частоти події"',
        "90–100 %",
        f"За тижнями{db._info('fc_weekly')}",
        "<td class='num'>2026-W44</td>",
        "<td class='num'>2026-W45</td>",
        "Brier ±1σ",
    ):
        assert text in page, text
    assert page.index("2026-W45") < page.index("2026-W44")  # newest week first
    assert "Блок не вдалося показати" not in page and "<script" not in page
    # one calibration row per non-empty bin of the analytics reference (prob 1.0 falls into the last bin)
    for b in ref["calibration"]:
        assert f"{100 * b['lo']:.0f}–{100 * b['hi']:.0f} %</td><td class='num'>{b['n']}</td>" in page, b


def _fc_rv_db(path: Path) -> Path:
    """The sample forecasts with the RV30 model's prob_rv, as the test below sets them (the «Опціони проти RV30» tile)."""
    p = _fc_db(path, _sample_forecasts())
    con = sqlite3.connect(p)
    con.execute("UPDATE forecast_log SET prob_rv = CASE kind WHEN 'above_spot' THEN 0.5 ELSE MIN(1.0, prob * 1.05) END")
    con.execute("UPDATE forecast_log SET prob_rv = NULL WHERE asset = 'ETH' AND expiry_ts = ?", (FC_E2,))
    con.commit()
    con.close()
    return p


def test_forecast_rv30_comparison_matches_the_analytics_and_renders(tmp_path):
    from tradedesk.analytics import forecast_log as af

    p = _fc_db(tmp_path / "f.sqlite", _sample_forecasts())
    con = sqlite3.connect(p)
    # the RV30 model: a bit wider than the options on in-range events, 0.5 on above_spot (zero drift)
    con.execute("UPDATE forecast_log SET prob_rv = CASE kind WHEN 'above_spot' THEN 0.5 ELSE MIN(1.0, prob * 1.05) END")
    con.execute("UPDATE forecast_log SET prob_rv = NULL WHERE asset = 'ETH' AND expiry_ts = ?", (FC_E2,))  # no RV30 that day
    con.commit()
    con.close()
    data, err = db.load_journal(p)
    rows = data["forecast_log"]
    mine, ref = db.fc_compare(rows), af.compare(rows)
    assert ref["n"] == 24 and ref["n_dates"] == 2 and ref["enough"] is False
    assert {k: v for k, v in mine.items() if k != "ci95"} == pytest.approx({k: v for k, v in ref.items() if k != "ci95"})
    assert mine["ci95"] == pytest.approx(ref["ci95"])
    assert db.fc_compare([]) == af.compare([]) == {"n": 0, "n_dates": 0}
    assert tuple(db.FC_T975) == af.T975
    page = db.render_journal(data, None, float(FC_E2 + 86400), path=p)
    for text in (
        f"Опціони проти RV30{db._info('fc_rv')}",
        f"{ref['diff']:+.3f}</span>",
        f"Brier {ref['brier_risk_neutral']:.3f} проти {ref['brier_rv30']:.3f} · 95 % ДІ {ref['ci95'][0]:+.3f} … {ref['ci95'][1]:+.3f} · 2 дат експірації",
    ):
        assert text in page, text
    # a store before schema v23 (no prob_rv column) still reads, and the tile is left out
    old = _fc_db(tmp_path / "v22.sqlite", _sample_forecasts(), versions=range(1, 23))
    data, err = db.load_journal(old)
    assert err is None and all(x["prob_rv"] is None for x in data["forecast_log"])
    assert "Опціони проти RV30" not in db.render_journal(data, None, float(FC_E2 + 86400), path=old)


def test_forecast_scores_match_the_analytics_reference(tmp_path):
    from tradedesk.analytics import forecast_log as af

    data, _ = db.load_journal(_fc_db(tmp_path / "f.sqlite", _sample_forecasts()))
    rows = data["forecast_log"]
    mine, ref = db.fc_score(rows), af.score(rows)
    assert set(mine) == set(ref)
    for key in ref:
        if key != "calibration":
            assert mine[key] == pytest.approx(ref[key]), key
    assert len(mine["calibration"]) == len(ref["calibration"])
    for a, b in zip(mine["calibration"], ref["calibration"], strict=True):
        assert a == pytest.approx(b)
    assert db.fc_calibration(rows) == db.fc_score(rows)["calibration"]
    mw, rw = db.fc_weekly(rows), af.weekly(rows)
    assert [w["week"] for w in mw] == [w["week"] for w in rw] == ["2026-W44", "2026-W45"]
    for a, b in zip(mw, rw, strict=True):
        assert a["brier_by_kind"] == pytest.approx(b["brier_by_kind"])
        assert {k: v for k, v in a.items() if k != "brier_by_kind"} == pytest.approx({k: v for k, v in b.items() if k != "brier_by_kind"})
    assert db.fc_score([]) == af.score([]) == {"n": 0} and db.fc_weekly([]) == af.weekly([]) == []
    for ts in (FC_E1, FC_E2, int(datetime(2027, 1, 1, tzinfo=UTC).timestamp())):
        assert db.fc_iso_week(ts) == af.iso_week(ts)
    assert tuple(db.FC_KINDS) == af.KINDS and db.FC_N_BINS == af.N_BINS


def test_journal_tab_forecasts_empty_open_only_and_missing_table(tmp_path):
    # the table exists but is empty
    data, err = db.load_journal(_fc_db(tmp_path / "e.sqlite", []))
    assert err is None and data["forecast_log"] == []
    page = db.render_journal(data, None, float(T0))
    assert f"<h2>Журнал прогнозів{db._info('fc')}" in page and "Прогнозів ще немає" in page and "forecast_log" in page
    assert "Калібрування, 10 кошиків" not in page and "<svg" not in page
    # only open forecasts: nothing settled yet, the first delivery date
    page = db.render_journal(*db.load_journal(_fc_db(tmp_path / "o.sqlite", _sample_forecasts(with_settled=False))), float(T0))
    assert "Розрахованих прогнозів ще немає (відкритих: 8)" in page and db._day(FC_E3) in page
    # a store before schema v20: no forecast_log table
    p = _journal_db(tmp_path / "old.sqlite", _sample_journal(), _sample_rec(), versions=range(1, 20))
    data, err = db.load_journal(p)
    assert err is None and data["forecast_log"] is None
    page = db.render_journal(data, err, float(T0))
    assert "Таблиці forecast_log у базі ще немає" in page and "Угод (закритих)" in page
    # an odd row (non-numeric prob) does not take the page down
    con = sqlite3.connect(tmp_path / "e.sqlite")
    con.execute(f"INSERT INTO forecast_log ({F_COLS}) VALUES ({','.join('?' * 19)})", _frow("BTC", "<b>x", FC_E1, 7, 0.5, 1))
    con.execute("UPDATE forecast_log SET prob = 'abc'")
    con.commit()
    con.close()
    page = db.render_journal(*db.load_journal(tmp_path / "e.sqlite"), float(T0))
    assert "Блок не вдалося показати" in page and "<b>x" not in page and "<h2>Мої угоди" in page


# ---------------------------------------------------------------- «Polymarket» tab

PM_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "pm_gap_snapshot_2026-10-21.json"
PM_B = 1792581631  # the latest of the two snapshots in the fixture (the other is 1792563645)
PM_END = 1792598400  # end of both markets that pass the threshold at PM_B (12:00 ET, 21.10)


def _pm_rows() -> tuple[list[str], list[dict]]:
    import json

    d = json.loads(PM_FIXTURE.read_text(encoding="utf-8"))
    return d["columns"], [dict(zip(d["columns"], r, strict=True)) for r in d["rows"]]


def _pm_db(path: Path, rows: list[dict], cols: list[str], extra_cols: tuple[str, ...] = (), upto: int | None = 17) -> Path:
    """A store from the real migrations up to ``upto`` (17 = before book_ts / surface_ts / model_forward; None = all)
    with the given pm_gap_snapshot rows; ``extra_cols`` are added when the migrations did not add them."""
    from tradedesk.store.schema import MIGRATIONS

    con = sqlite3.connect(path)
    con.execute("PRAGMA synchronous=OFF")  # a throwaway file: no fsync per DDL statement
    for v in sorted(MIGRATIONS):
        if upto is None or v <= upto:
            for sql in MIGRATIONS[v]:
                con.execute(sql)
    have = {r[1] for r in con.execute("PRAGMA table_info(pm_gap_snapshot)")}
    for c in extra_cols:
        if c not in have:
            con.execute(f"ALTER TABLE pm_gap_snapshot ADD COLUMN {c} REAL")
    allc = [*cols, *extra_cols]
    con.executemany(
        f"INSERT INTO pm_gap_snapshot ({', '.join(allc)}) VALUES ({','.join('?' * len(allc))})",
        [[r.get(c) for c in allc] for r in rows],
    )
    con.commit()
    con.close()
    return path


def _pm_base(rows: list[dict], market_id: str = "5690024") -> dict:
    return next(r for r in rows if r["ts"] == PM_B and r["market_id"] == market_id)


def test_pm_copies_match_the_analytics_reference_on_real_rows():
    from dataclasses import replace

    from tradedesk.analytics import pm_gap_paper as P
    from tradedesk.analytics.pm_touch import fee_per_share
    from tradedesk.analytics.probability import prob_touch

    _, rows = _pm_rows()
    acc = db.pm_accepted_hashes(rows)
    assert acc == P.accepted_rule_hashes(rows) and len(acc) >= 2
    for r in rows:
        if r["rules"]:
            assert db.pm_rules_accepted(r["rules"], r["asset"]) == P.rules_accepted(r["rules"], r["asset"]), r["market_id"]
    rule = P.EntryRule()
    assert (db.PM_PASS, db.PM_MIN_DEPTH_USD, db.PM_MIN_ASK, db.PM_MAX_ASK) == (
        rule.threshold,
        rule.min_depth_usd,
        rule.min_ask,
        rule.max_ask,
    )
    assert (db.PM_MIN_HOURS, db.PM_MAX_HOURS, db.PM_VOL_KS, db.PM_MAX_SKEW_S) == (
        rule.min_hours_to_end, rule.max_hours_to_end, rule.vol_ks, rule.max_quote_skew_s,
    )  # fmt: skip
    n_elig = 0
    for r in rows:
        assert db.pm_eligible(r, acc) == P.eligible(r, rule, acc), r["market_id"]
        n_elig += db.pm_eligible(r, acc)
        for k in (1.0, 0.92):
            mine, ref = db.pm_model_prob(r, k), P.model_prob(r, k)
            assert (mine is None) == (ref is None) and (mine is None or mine == pytest.approx(ref, abs=1e-12)), (r["market_id"], k)
    assert n_elig >= 30
    # the same sides with the same numbers, at the registered threshold and below it
    n_seen = {}
    for th in (0.0, 0.03, 0.05):
        ref = {(r["ts"], s["market_id"], s["side"]): s for r in rows for s in P.entry_signals(r, replace(rule, threshold=th), acc)}
        mine = {(r["ts"], s["market_id"], s["side"]): s for r in rows for s in db.pm_sides(r, acc) if s["edge"] >= th}
        assert mine.keys() == ref.keys(), th
        for key, s in mine.items():
            for f in ("edge", "cost", "p_win", "ask", "depth_usd"):
                assert s[f] == pytest.approx(ref[key][f], abs=1e-12), (key, f)
        n_seen[th] = len(mine)
    assert n_seen[0.05] == 2 and n_seen[0.03] > n_seen[0.05] and n_seen[0.0] > n_seen[0.03]
    for p, rate, ex in ((0.79, 0.07, 1.0), (0.1, 0.25, 2.0), (0.5, 0.0, 1.0)):
        assert db.pm_fee(p, rate, ex) == pytest.approx(fee_per_share(p, rate, ex))
    for F, K, s, T in ((100.0, 110.0, 0.6, 3 / 365), (100.0, 90.0, 0.5, 7 / 365), (100.0, 100.0, 0.5, 0.01), (100.0, 120.0, 0.0, 0.1)):
        assert db.pm_prob_touch(F, K, s, T) == pytest.approx(prob_touch(F, K, s, T), abs=1e-12)


def test_pm_filters_skew_horizon_rules_and_book():
    from tradedesk.analytics import pm_gap_paper as P

    _, rows = _pm_rows()
    acc = db.pm_accepted_hashes(rows)
    base, rule = _pm_base(rows), P.EntryRule()
    cases = {
        "synced": ({"book_ts": PM_B + 10, "surface_ts": PM_B - 49}, True),
        "skew": ({"book_ts": PM_B + 12, "surface_ts": PM_B - 49}, False),  # 61 s apart
        "one_time_only": ({"book_ts": PM_B + 500, "surface_ts": None}, True),  # rows without both times pass
        "too_close": ({"end_ts": PM_B + 7199}, False),
        "too_far": ({"end_ts": PM_B + 14 * 86400 + 1}, False),
        "rules": ({"rules_hash": "not-accepted"}, False),
        "uncovered": ({"model_covered": 0}, False),
        "touched": ({"model_note": "touched"}, False),
    }
    for name, (patch, ok) in cases.items():
        r = {**base, **patch}
        assert db.pm_eligible(r, acc) is ok and P.eligible(r, rule, acc) is ok, name
    # book filters: less than $200 at the ask, ask outside [0.02; 0.98]
    assert [s["side"] for s in db.pm_sides(base, acc) if s["edge"] >= 0.05] == ["no"]
    assert not [s for s in db.pm_sides({**base, "no_ask_usd": 199.0}, acc) if s["side"] == "no"]
    assert not [s for s in db.pm_sides({**base, "no_ask": 0.985}, acc) if s["side"] == "no"]


def test_pm_edge_rr_and_size_math():
    _, rows = _pm_rows()
    acc = db.pm_accepted_hashes(rows)
    base = _pm_base(rows)
    s = next(x for x in db.pm_sides(base, acc) if x["side"] == "no")
    cost = 0.79 + 0.07 * 0.79 * 0.21  # ask + fee bound 0.07 * p (1 - p)
    assert s["ask"] == 0.79 and s["cost"] == pytest.approx(cost)
    assert s["rr"] == pytest.approx((1 - cost) / cost) and s["rr"] < 2
    assert s["shares"] == 124 and s["stake"] == pytest.approx(124 * cost) and s["payout"] == 124.0
    assert s["edge"] == pytest.approx(s["p_win"] - cost)
    # NO wins with 1 - the larger YES reading: the less favourable of k = 1 and k = 0.92
    assert s["p_win"] == pytest.approx(min(s["p_k1"], s["p_k092"])) and s["p_k1"] == pytest.approx(1 - base["model_prob"])
    # a fee-free cheap side: 0.25 -> R:R 3, 400 shares for $100, payout $400
    row = {**base, "fee_rate": 0.0, "yes_ask": 0.25, "yes_ask_usd": 500.0}
    y = next(x for x in db.pm_sides(row, acc) if x["side"] == "yes")
    assert (y["cost"], y["rr"], y["shares"], y["stake"], y["payout"]) == (0.25, 3.0, 400, 100.0, 400.0)


def test_pm_tab_renders_the_real_snapshot(tmp_path):
    from dataclasses import replace

    from tradedesk.analytics import pm_gap_paper as P

    cols, rows = _pm_rows()
    p = _pm_db(tmp_path / "s.sqlite", rows, cols)
    data, err = db.load_pm_gap(p)
    assert err is None and data["ts"] == PM_B and {r["ts"] for r in data["rows"]} == {PM_B}
    # the resolution texts are read from any row of the latest snapshot's markets
    latest = [r for r in rows if r["ts"] == PM_B]
    ids = {r["market_id"] for r in latest}
    acc = P.accepted_rule_hashes(rows)
    assert db.pm_accepted_hashes(data["text_rows"] + data["rows"]) == P.accepted_rule_hashes([r for r in rows if r["market_id"] in ids])
    now = float(PM_B + 600)
    v = db.pm_gap_view(data, now)
    ref_pass = sorted((s for r in latest for s in P.entry_signals(r, P.EntryRule(), acc)), key=lambda s: -s["edge"])
    ref_near = [s for r in latest for s in P.entry_signals(r, replace(P.EntryRule(), threshold=0.03), acc) if s["edge"] < 0.05]
    assert [(s["market_id"], s["side"]) for s in v["pass"]] == [(s["market_id"], s["side"]) for s in ref_pass]
    assert [(s["market_id"], s["side"]) for s in v["pass"]] == [("5690024", "no"), ("5690001", "no")]
    assert len(v["near"]) == len(ref_near)
    assert v["n_rows"] == len(latest) and v["n_eligible"] == sum(P.eligible(r, P.EntryRule(), acc) for r in latest)
    page = db.render_polymarket(data, None, now, p)
    for text in (
        "aria-current=page>Polymarket",
        "Проходять поріг (≥ 5 п.п.)",
        "href='https://polymarket.com/event/bitcoin-above-on-october-21-2026'",
        "Will the price of Bitcoin be above $84,000 on October 21?",
        "<b>NO</b>",
        "<td class='num'>0.790</td>",
        "124 шт · ставка $99.40",
        "виплата $124",
        "нижче правила 5 власника",
        "R:R нижче 2 (правило 5 власника): 2 з 2.",
        f"боків {len(ref_near)} · нижче порогу реєстрації, не сигнал</span>",
        "ризик-нейтральні",
        "≈ 23.02.2027",
        "власні угоди на тих самих тонких ринках можуть зсунути книги",
        "правило 2 (сумарний ризик ≤ $300) і в денний стоп правила 4",
        # a workable record: journal_add with the market id (plan_review scores exchange candles only)
        "journal_add: symbol PM:&lt;market_id&gt;:&lt;YES|NO&gt;",
        "stop 0.001, теги idea:polymarket-vs-options-forward і pm:&lt;market_id&gt;",
        "journal_close з exit 1 (виграш) або 0.001 (програш)",
        "plan_add тут не підходить",
        "<code>PM:5690024:NO</code>",
        "pm:5690024</span>",
        "не перевірено: колектор ще не пише book_ts",
        "10 хв тому",
        "4.5 год",  # 16 769 s - 600 s to the end
    ):
        assert text in page, text
    assert page.index("bitcoin-above") < page.index("ethereum-above")  # sorted by net edge
    assert "старший за 2 год" not in page and "<script" not in page and "це не сигнали" not in page
    assert "на тест вона не впливає" not in page and "через plan_add з тегом" not in page
    snap, asof = _snap()
    assert "href='/polymarket'" in db.render_brief(snap, None, asof)  # the tab is in the shared nav


def test_pm_tab_near_table_on_the_earlier_snapshot(tmp_path):
    cols, rows = _pm_rows()
    a = 1792563645  # the earlier snapshot: nothing passes 5 pp, two sides are at 3-5 pp
    data, err = db.load_pm_gap(_pm_db(tmp_path / "a.sqlite", [r for r in rows if r["ts"] <= a], cols))
    assert err is None and data["ts"] == a
    v = db.pm_gap_view(data, float(a + 600))
    assert not v["pass"] and [(s["market_id"], s["side"]) for s in v["near"]] == [("6002443", "yes"), ("5690024", "no")]
    yes = v["near"][0]
    assert yes["rr"] >= 2 and v["near"][1]["rr"] < 2
    page = db.render_polymarket(data, None, float(a + 600))
    assert (
        "Зараз жоден бік не проходить поріг 5 п.п." in page
        and f"<h2>Близько (3–5 п.п.){db._info('pm_near')}</h2><span class='fs'>боків 2 · нижче порогу реєстрації, не сигнал</span>" in page
    )
    assert "Will Ethereum dip to $2,350 on October 21?" in page and "<b>YES</b>" in page
    assert page.count("нижче правила 5 власника") == 1  # only the expensive NO side is flagged


def test_pm_tab_with_the_sync_columns_stale_and_ended(tmp_path):
    cols, rows = _pm_rows()
    for r in rows:
        r.update(book_ts=r["ts"] + 5, surface_ts=r["ts"] + 40, model_forward=None)
    rows.append({**_pm_base(rows, "5690001"), "market_id": "skewed", "surface_ts": PM_B + 70})
    p = _pm_db(tmp_path / "s.sqlite", rows, cols, extra_cols=("book_ts", "surface_ts", "model_forward"), upto=None)
    data, err = db.load_pm_gap(p)
    assert err is None and data["rows"][0]["book_ts"] is not None
    v = db.pm_gap_view(data, float(PM_B + 600))
    assert [s["market_id"] for s in v["pass"]] == ["5690024", "5690001"]  # the copy read 65 s apart is left out
    page = db.render_polymarket(data, None, float(PM_B + 600))
    assert "не перевірено" not in page and "<code>PM:5690024:NO</code>" in page and "це не сигнали" not in page
    # a snapshot older than 2 h: the rows stay, collapsed and labelled as stale, not as signals
    stale = db.render_polymarket(data, None, float(PM_B + 2 * 3600 + 60))
    assert "старший за 2 год" in stale
    assert (
        "<details class='near' id='pm-stale'><summary>Ціни застарілі (знімок старший за 2 год): це не сигнали · рядків 2</summary>" in stale
    )
    assert "боків 0 · нижче порогу реєстрації, не сигнал · ціни застарілі</span>" in stale
    # the horizon is also checked from NOW: 1.5 h before the end both passing sides are dropped and counted
    for now in (PM_END - 1.5 * 3600, PM_END - 2 * 3600 + 1, float(PM_END)):
        v = db.pm_gap_view(data, now)
        assert not v["pass"] and v["n_short"] >= 2, now
    page = db.render_polymarket(data, None, PM_END - 1.5 * 3600)
    assert "ближче ніж за 2 год до кінця (правило там уже не входить), не показано: 2" in page
    assert "<code>PM:5690024:NO</code>" not in page
    assert len(db.pm_gap_view(data, PM_END - 2 * 3600)["pass"]) == 2  # exactly 2 h left: still in


def test_pm_hours_left_format():
    assert [db._hours_left(h) for h in (-0.1, 0.4, 0.6, 1.5, 9.96, 30.2, 72.0)] == [
        "0 хв", "24 хв", "36 хв", "1.5 год", "10.0 год", "30 год", "3.0 дн",
    ]  # fmt: skip


def test_pm_tab_missing_db_table_and_empty_snapshot(tmp_path):
    none = tmp_path / "none.sqlite"
    data, err = db.load_pm_gap(none)
    assert data is None and err == "missing" and not none.exists()  # read-only: nothing is created
    page = db.render_polymarket(data, err, float(PM_B), none)
    assert "Бази ще немає" in page and "aria-current=page>Polymarket" in page and "ризик-нейтральні" in page
    bare = tmp_path / "bare.sqlite"
    con = sqlite3.connect(bare)
    con.execute("CREATE TABLE funding_hist (ts INTEGER)")
    con.close()
    data, err = db.load_pm_gap(bare)
    assert err is None and data["rows"] is None
    assert "Таблиці pm_gap_snapshot у базі ще немає" in db.render_polymarket(data, err, float(PM_B))
    cols, rows = _pm_rows()
    data, err = db.load_pm_gap(_pm_db(tmp_path / "empty.sqlite", [], cols))
    assert err is None and data == {"ts": None, "rows": [], "text_rows": []}
    assert "Знімків ще немає" in db.render_polymarket(data, err, float(PM_B))
    junk = tmp_path / "junk.sqlite"
    junk.write_bytes(b"not a database at all" * 100)
    data, err = db.load_pm_gap(junk)
    assert data is None and err.startswith("unreadable")
    assert "Базу не вдалося прочитати" in db.render_polymarket(data, err, float(PM_B))
    # an odd row is skipped and counted, the page still renders
    bad = {"ts": PM_B, "rows": [{**_pm_base(rows), "end_ts": "x"}], "text_rows": rows}
    assert db.pm_gap_view(bad, float(PM_B))["n_bad"] == 1
    assert "несподіваним форматом пропущено: 1" in db.render_polymarket(bad, None, float(PM_B))


def test_pm_tab_page_reads_the_store_read_only(tmp_path, monkeypatch):
    cols, rows = _pm_rows()
    p = _pm_db(tmp_path / "s.sqlite", rows, cols)
    seen = {}
    real_connect = sqlite3.connect

    def spy(database, *a, **k):
        con = real_connect(database, *a, **k)
        seen.update(uri=database, kw=k)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            con.execute("DELETE FROM pm_gap_snapshot")
        return con

    monkeypatch.setattr(db.sqlite3, "connect", spy)
    monkeypatch.setattr(db, "PM_DB", p)
    page = db.polymarket_page(now=float(PM_B + 60))
    assert seen["uri"].endswith("?mode=ro") and seen["kw"].get("uri") is True
    assert "Проходять поріг" in page and "bitcoin-above-on-october-21-2026" in page


def test_pm_tab_escapes_question_and_slug(tmp_path):
    cols, rows = _pm_rows()
    for r in rows:
        if r["market_id"] == "5690024":
            r["question"] = "<script>alert(1)</script> above?"
            r["event_slug"] = "x' onmouseover='alert(2)"
    p = _pm_db(tmp_path / "s.sqlite", rows, cols)
    page = db.render_polymarket(*db.load_pm_gap(p), float(PM_B + 600), path=tmp_path / "<i>.sqlite")
    for raw in ("<script>alert", "onmouseover='alert", "<i>.sqlite"):
        assert raw not in page, raw
    assert "&lt;script&gt;alert(1)&lt;/script&gt; above?" in page
    assert "href='https://polymarket.com/event/x%27%20onmouseover%3D%27alert%282%29'" in page


# ---------------------------------------------------------------- help icons and trade-lean highlights


def test_help_keys_used_by_the_pages_all_exist():
    src = (Path(__file__).resolve().parents[1] / "scripts" / "dashboard.py").read_text()
    import re

    used = set(re.findall(r"help=\"(\w+)\"", src)) | set(re.findall(r"_h2\([^)]*?, '(\w+)'", src))
    used |= set(re.findall(r"\"(\w+)\", block_\w+\)", src)) - {""}
    used |= set(re.findall(r"_info\('(\w+)'\)", src))
    missing = {k for k in used if k not in db.HELP}
    assert not missing, missing
    for title, what, read, trade in db.HELP.values():
        assert title and what and read and trade


def test_info_icon_is_escaped_static_text_and_unknown_key_is_empty(monkeypatch):
    html_ = db._info("dvol")
    assert html_.startswith("<span class='info' tabindex='0' role='button'")
    # an ACT key: what it is, then «low → do», «high → do» (owner, 28.10) instead of the read / trade lines
    assert "DVOL" in html_ and "<i>Низький (до 30-го перцентиля)</i> → купувати опціони дешевше" in html_ and "Для угоди:" not in html_
    # a key without ACT (none left since item 278) keeps the long form, escaped
    monkeypatch.setitem(db.HELP, "x_no_act", ("T", "what", "read <b>", "trade"))
    assert "Для угоди: trade" in db._info("x_no_act") and "read &lt;b&gt;" in db._info("x_no_act")
    assert set(db.ACT) <= set(db.HELP) and all(all(x) for x in db.ACT.values())
    assert db._info("no-such-key") == ""
    tile = db._tile("K", "1", "s", help="iv", tone="good", badge="a<b")
    assert "class='tile t-good'" in tile and "a&lt;b" in tile and "class='info'" in tile


def test_vol_lean_thresholds():
    assert db.vol_lean(0.1, None)[0][0] == "good"
    assert db.vol_lean(0.5, None)[0][0] == ""
    assert db.vol_lean(0.9, None)[0][0] == "bad"
    assert db.vol_lean(None, -0.01)[0][0] == "good"
    assert db.vol_lean(None, 0.05)[0][0] == ""
    assert db.vol_lean(None, 0.12)[0][0] == "bad"
    assert db.vol_lean(None, None) == []
    assert db._flip("good") == "bad" and db._flip("warn") == "warn"


def test_brief_has_help_icons_conditions_and_howto():
    snap, asof = _snap()
    page = db.render_brief(snap, None, asof + 300)
    assert page.count("class='info' tabindex='0'") >= 8
    assert "class='howto'" in page
    assert "Купувати чи продавати опціони зараз" in page
    assert "<h3>Купувати опціони</h3>" in page and "<h3>Продавати опціони</h3>" in page
    assert "class='pcsum'" in page
    # buyer and seller read the price of volatility with opposite tones
    buy, sell = db.market_lean(snap)
    assert [db._flip(t) for t, _ in buy[:1]] == [t for t, _ in sell[:1]]


def test_page_wrappers_add_the_tooltip_script(monkeypatch):
    monkeypatch.setattr(db, "SNAPSHOT_PATH", SNAP_FIXTURE)
    for page in (db.brief_page(), db.options_page("")):
        assert page.count("<script>") >= 1 and "querySelectorAll('.info')" in page
        assert page.endswith("</body></html>")
    assert db.with_help("<body>x</body>") == f"<body>x<script>{db.HELP_JS}</script></body>"


def test_self_refreshing_tabs_keep_open_sections_and_scroll(tmp_path, monkeypatch):
    # standing improvements, item 15: a JS timer stores open <details> and scrollY in sessionStorage before the reload
    # and restores them; a <noscript> meta refresh with the same period stays as the fallback
    period = {"project": db.REFRESH_S, "brief": db.REFRESH_S, "polymarket": 5 * db.REFRESH_S}
    period |= {f"{t} {a}": db.REFRESH_S for t in ("radar", "flows") for a in ("BTC", "ETH")}
    pages = _all_tab_pages(tmp_path)
    for name, raw in pages.items():
        served = raw if name == "project" else db.with_help(raw)  # render() already wraps itself
        if name in period:
            s = period[name]
            assert f"<meta name='td-refresh' content='{s}'><noscript><meta http-equiv='refresh' content='{s}'></noscript>" in raw, name
            assert raw.count("http-equiv='refresh'") == 1, name  # no bare meta refresh outside <noscript>
            assert served.count("<script>") == 1 and db.KEEP_OPEN_JS in served and db.HELP_JS in served, name
        elif name.startswith("journal"):  # no reload timer, but the «Оновити угоди» form keeps the folds (item 89)
            assert db.REFRESH_MARK not in raw and db.KEEP_MARK in raw and db.KEEP_OPEN_JS in served, name
        else:  # options, demo, positions: no auto-refresh here, so no reload timer either
            assert db.REFRESH_MARK not in raw and db.KEEP_OPEN_JS not in served, name
    for part in ("sessionStorage", "querySelectorAll('details')", "scrollY", "scrollTo(", "location.reload()", "s * 1000"):
        assert part in db.KEEP_OPEN_JS
    # the served pages (wrappers) carry it too, also in their empty states
    monkeypatch.setattr(db, "SNAPSHOT_PATH", SNAP_FIXTURE)
    monkeypatch.setattr(db, "PM_DB", tmp_path / "none.sqlite")
    for page in (db.brief_page(), db.radar_page(""), db.flows_page(""), db.polymarket_page(now=float(PM_B))):
        assert db.KEEP_OPEN_JS in page and "<noscript><meta http-equiv='refresh'" in page and page.endswith("</body></html>")
    assert db.KEEP_OPEN_JS not in db.options_page("")


def _keep_open_keys(page: str) -> list[str]:
    """KEEP_OPEN_JS's `keys()` in Python (no JS runtime here): every <details> keyed by its id, else the id of its
    parent `section.fold`, else its summary's text, plus the occurrence of that key."""
    import html
    import re

    out, n = [], {}
    for m in re.finditer(r"<details([^>]*)>", page):
        own = re.search(r"\bid='([^']*)'", m.group(1))
        parent = re.search(r"<section class='[^']*\bfold\b[^']*' id='([^']+)'>\Z", page[: m.start()])
        sm = re.match(r"<summary[^>]*>(.*?)</summary>", page[m.end() :], re.S)
        text = html.unescape(re.sub(r"<[^>]+>", "", sm.group(1))).strip() if sm else ""
        b = (own and own.group(1)) or (parent and parent.group(1)) or text
        n[b] = n.get(b, 0) + 1
        out.append(f"{b}#{n[b]}")
    return out


def test_keep_open_keys_folds_by_section_id_not_by_live_summary(tmp_path):
    # standing improvements, item 31 (a): a fold's summary line carries live numbers, so keying it by its text
    # closed every opened fold at the first auto-refresh after a new snapshot; folds are keyed by the section id now
    import re

    import test_dashboard_flows as tf

    assert "p.classList.contains('fold') ? p.id" in db.KEEP_OPEN_JS
    assert db.KEEP_OPEN_JS.index("d.id ||") < db.KEEP_OPEN_JS.index("p.id :") < db.KEEP_OPEN_JS.index("sm.textContent")
    pages = _all_tab_pages(tmp_path)
    for name in ("project", "brief", "radar BTC", "radar ETH", "flows BTC", "flows ETH", "polymarket"):  # the self-refreshing ones
        page = pages[name]
        assert db.REFRESH_MARK in page and "<section class='wide fold'>" not in page, name  # no fold without an id
        ids = re.findall(r"<section class='wide fold' id='([^']+)'><details>", page)
        assert ids and len(ids) == len(set(ids)) == page.count("wide fold"), name
        keys = _keep_open_keys(page)
        assert all(f"{i}#1" in keys for i in ids), name
    # the same tab after a new snapshot: other numbers in every summary line, the same keys
    sec = tf.section()
    moved = json.loads(json.dumps(sec))
    s24 = moved["data"]["summary"]["24h"]
    for k in ("price_change", "oi_change", "spot_cvd", "perp_cvd", "liq_long", "liq_short", "funding_annualized_mean"):
        s24[k] = (s24[k] or 0) * 3 + 0.01
    for row in moved["data"]["series"]:
        for k in ("price", "oi_usd", "funding_annualized", "premium_adj"):
            row[k] = (row[k] or 0) * 2 + 0.001
    a = db.render_flows(tf.snap(flow_btc=sec), None, tf.NOW, db.parse_flow_query("asset=BTC"))
    b = db.render_flows(tf.snap(flow_btc=moved), None, tf.NOW, db.parse_flow_query("asset=BTC"))
    fs = re.compile(r"<span class='fs'>(.*?)</span>")
    changed = [x != y for x, y in zip(fs.findall(a), fs.findall(b), strict=True)]
    assert sum(changed) >= 6  # the summary text (the old key) moved ...
    assert _keep_open_keys(a) == _keep_open_keys(b)  # ... the keys did not
    folds = ("now", "totals", "price", "cvd", "oi", "funding", "liq", "premium")
    assert [k for k in _keep_open_keys(a) if k.startswith("f-")] == [f"f-{x}#1" for x in folds]


def test_every_fold_on_every_tab_has_a_stable_unique_id(tmp_path):
    # standing improvements, item 85: a fold without an id was restored by its summary line, which carries live
    # numbers, so a refresh closed it; every fold now has an id (`sid`, else derived from its title)
    import re

    pages = _all_tab_pages(tmp_path)
    (tmp_path / "again").mkdir()
    again = _all_tab_pages(tmp_path / "again")  # a second render: the same ids
    assert db._fold_id("Крива в R і тижневий розбір") == "fold-крива-в-r-і-тижневий-розбір"
    assert db._fold_id("Демо проти бектесту") == "fold-демо-проти-бектесту" and db._fold_id("—") == "fold-x"
    assert "id='p-x'" in db._fold("T", "", "", "", sid="p-x") and "id='fold-t'" in db._fold("T", "", "", "")
    n = 0
    for name, page in pages.items():
        assert "<section class='wide fold'>" not in page, name
        ids = re.findall(r"<section class='wide fold' id='([^']+)'><details>", page)
        assert len(ids) == page.count("wide fold") == len(set(ids)), name
        assert all(re.fullmatch(r"[\w-]+", i) for i in ids), name  # nothing to escape in the attribute
        assert ids == re.findall(r"<section class='wide fold' id='([^']+)'><details>", again[name]), name
        assert all(f"{i}#1" in _keep_open_keys(page) for i in ids), name  # the keep-open key is the id, not the summary
        n += len(ids)
    assert n > 40
    for name in ("journal", "demo"):  # the folds that used to have no id
        assert "id='fold-" in pages[name], name
    # the state-saving script is on every self-refreshing tab, keyed by the section id
    for name in ("project", "brief", "radar BTC", "flows BTC", "polymarket"):
        served = pages[name] if name == "project" else db.with_help(pages[name])
        assert db.KEEP_OPEN_JS in served and "sessionStorage" in served and "p.classList.contains('fold') ? p.id" in served, name


def test_journal_refresh_pages_keep_open_folds(tmp_path, monkeypatch):
    # standing improvements, item 89: the page the «Оновити угоди» POST redirects to (GET /journal) reloaded itself by
    # a bare location.replace every 4 s while the run lasted, so the journal's folds closed; it now uses KEEP_OPEN_JS
    import re

    p = _journal_db(tmp_path / "j.sqlite", _sample_journal(), _sample_rec())
    now = float(T0 + 10 * 86400)
    status = tmp_path / "refresh.json"
    monkeypatch.setattr(db, "JOURNAL_DB", p)
    monkeypatch.setattr(db, "LIVE_PATH", tmp_path / "no-live.json")
    monkeypatch.setattr(db, "REFRESH_STATUS", status)
    served = {}
    for state, st in (
        ("idle", None),
        ("running", {"state": "running", "started": now - 5, "venues": {"bybit": {"ok": True}}}),
        ("done", {"state": "done", "started": now - 60, "finished": now - 30, "venues": {"bybit": {"ok": True, "added": 2}}}),
    ):
        if st is not None:
            status.write_text(json.dumps(st), encoding="utf-8")
        served[state] = db.journal_page("", now=now)
    s = db.REFRESH_POLL_S
    for state, page in served.items():
        # one script (tooltips + KEEP_OPEN_JS) on every state, and the form saves the folds before its POST
        assert page.count("<script>") == 1 and db.KEEP_OPEN_JS in page and db.HELP_JS in page, state
        assert "<form method='post' action='/journal/refresh' class='jr' data-keep='/journal'>" in page, state
        assert "location.replace" not in page and page.endswith("</body></html>"), state
    # only the running page reloads itself (JS timer + <noscript> fallback); the others restore, never reload
    assert f"<meta name='td-refresh' content='{s}'><noscript><meta http-equiv='refresh' content='{s}'></noscript>" in served["running"]
    assert db.REFRESH_MARK not in served["idle"] and db.REFRESH_MARK not in served["done"]
    # the same stable fold ids in every state, and they are the keys the script restores by
    ids = {k: re.findall(r"<section class='wide fold' id='([^']+)'><details>", v) for k, v in served.items()}
    assert ids["idle"] and ids["idle"] == ids["running"] == ids["done"]
    assert all(i.startswith("fold-") for i in ids["running"])
    assert all(f"{i}#1" in _keep_open_keys(served["running"]) for i in ids["running"])
    # the script: restore first, then the submit hook (keyed by data-keep), and the timer only with the meta
    js = db.KEEP_OPEN_JS
    assert js.index("st.open") < js.index("addEventListener('submit'") < js.index("if (!m) return") < js.index("setTimeout(")
    assert "getAttribute('data-keep')" in js and "save('td-keep:' + t)" in js and "save(k); location.reload()" in js
    # «Демо» has no refresh button and is not reloaded by it: nothing to keep there
    import test_dashboard_demo as td

    monkeypatch.setattr(db, "DEMO_DB", td._filled(tmp_path, td.NOW))
    monkeypatch.setattr(db, "DEMO_VS_BT_FLAG", tmp_path / "no-flag")
    monkeypatch.setattr(db, "DEMO_VS_BT_JSON", tmp_path / "no-vs-bt.json")
    demo = db.demo_page(now=td.NOW / 1000)
    assert "id='fold-" in demo and db.KEEP_MARK not in demo and "/journal/refresh" not in demo


def test_auto_refresh_keeps_live_counted_sections_tapped_note_and_tab(tmp_path):
    # standing improvements, item 114: a <details> outside a fold was keyed by its summary text, and three of them carry
    # a live count («Усі серії (N)», «Примітки … : N», «Ціни застарілі … рядків N»), so a new snapshot closed them at
    # the next minute's reload; they have stable ids now. The «i» note tapped open and the tab survive the reload too.
    import html
    import re

    import test_dashboard_flows as tf
    import test_dashboard_health as th

    pages = {k: v for k, v in _all_tab_pages(tmp_path).items() if db.REFRESH_MARK in v}
    assert set(pages) == {"project", "brief", "radar BTC", "radar ETH", "flows BTC", "flows ETH", "polymarket"}
    for name, h in (("project ok", th._pm_db(tmp_path / "ok.sqlite")), ("project bad", th._pm_db(tmp_path / "gap.sqlite", range(30, 50)))):
        pages[name] = th._page(db.load_collector_health(h, th.NOW, th.PM))
    cols, rows = _pm_rows()
    data = db.load_pm_gap(_pm_db(tmp_path / "pm-stale.sqlite", rows, cols))
    pages["polymarket stale"] = db.render_polymarket(*data, float(PM_B + 2 * 3600 + 60))
    for name, ids in (
        ("project ok", ["p-series"]),
        ("project bad", ["p-series"]),
        ("flows BTC", ["flow-notes"]),
        ("polymarket stale", ["pm-stale"]),
    ):
        assert all(f"{i}#1" in _keep_open_keys(pages[name]) for i in ids), name
    # every <details> still keyed by its summary text says no number there: only static labels («Детально · Радар»)
    for name, page in pages.items():
        own = set(re.findall(r"<details[^>]*\bid='([^']+)'", page)) | set(re.findall(r"<section class='wide fold' id='([^']+)'>", page))
        texts = [k for k in _keep_open_keys(page) if k.rsplit("#", 1)[0] not in own]
        assert texts and not [k for k in texts if re.search(r"\d", k.rsplit("#", 1)[0])], (name, texts)
    # the same tab after a new snapshot (other numbers, fewer notes): the same keys and the same «i» labels
    sec = tf.section()
    moved = json.loads(json.dumps(sec))
    moved["warnings"] = moved["warnings"][:2]
    moved["data"]["summary"]["24h"]["price_change"] = 0.123
    a = db.render_flows(tf.snap(flow_btc=sec), None, tf.NOW, db.parse_flow_query("asset=BTC"))
    b = db.render_flows(tf.snap(flow_btc=moved), None, tf.NOW, db.parse_flow_query("asset=BTC"))
    assert f"(англ.): {len(sec['warnings'])}<" in a and "(англ.): 2<" in b and len(sec["warnings"]) != 2
    assert _keep_open_keys(a) == _keep_open_keys(b)
    label = re.compile(r"<span class='info' tabindex='0' role='button' aria-label='([^']*)'>")
    assert label.findall(a) and label.findall(a) == label.findall(b)
    titles = {html.escape(f"Пояснення: {h[0]}", quote=True) for h in db.HELP.values()}
    for page in pages.values():  # the note's key is its static HELP title, never data
        assert set(label.findall(page)) <= titles
    js = db.KEEP_OPEN_JS
    for part in ("getAttribute('aria-label')", "document.activeElement", "contains('open')", "tip: tip", "focus({ preventScroll: true })"):
        assert part in js, part
    assert js.index("scrollTo(0") < js.index("preventScroll")  # the note reopens where the reader was, not scrolled to
    # the tab is the URL: the reload keeps path and query, and the stored state is keyed by both
    assert "'td-keep:' + location.pathname + location.search" in js and "location.reload()" in js
    assert "location.href" not in js and "location.replace" not in js and "location.assign" not in js
    for name, cur in (("brief", "<a href='/brief' aria-current=page>"), ("project", "<a href='/' aria-current=page>")):
        assert cur in pages[name], name
    for name, cur in (("radar BTC", "Радар"), ("flows ETH", "Потоки"), ("polymarket", "Polymarket")):
        assert f"<details class='more cur'><summary>Детально · {cur}</summary>" in pages[name], name


def _all_tab_pages(tmp_path) -> dict[str, str]:
    """Every tab rendered from real fixtures, including the empty states that have their own headings."""
    snap, asof = _snap()
    no_chain = json.loads(json.dumps(snap))
    no_chain["sections"].pop("chain")
    pages = {"project": db.render(_project_snap()), "brief": db.render_brief(snap, None, asof + 300)}
    for q in ("", "s=short_strangle", "s=iron_condor"):
        pages[f"options {q}"] = db.render_options(snap, None, asof + 300, db.parse_options_query(q))
    pages["options no chain"] = db.render_options(no_chain, None, asof + 300)
    rsnap, t = _radar_snap()
    for asset in ("BTC", "ETH"):
        pages[f"radar {asset}"] = db.render_radar(rsnap, None, t + 300, db.parse_radar_query(f"asset={asset}"))
    import test_dashboard_flows as tf

    fsnap = tf.snap(flow_btc=tf.section(), flow_eth=tf.section(("coinalyze", "coinbase")))
    for asset in ("BTC", "ETH"):
        pages[f"flows {asset}"] = db.render_flows(fsnap, None, tf.NOW, db.parse_flow_query(f"asset={asset}"))
    p = _journal_db(tmp_path / "j.sqlite", _sample_journal(), _sample_rec())
    con = sqlite3.connect(p)
    con.executemany(f"INSERT INTO trade_plan ({P_COLS}) VALUES ({','.join('?' * 15)})", _sample_plans())
    con.executemany(f"INSERT INTO forecast_log ({F_COLS}) VALUES ({','.join('?' * 19)})", _sample_forecasts())
    con.commit()
    con.close()
    pages["journal"] = db.render_journal(*db.load_journal(p), float(T0 + 10 * 86400))
    pages["journal empty"] = db.render_journal(*db.load_journal(_journal_db(tmp_path / "e.sqlite", [], [])), float(T0))
    pages["journal rv30"] = db.render_journal(*db.load_journal(_fc_rv_db(tmp_path / "rv.sqlite")), float(FC_E2 + 86400))
    cols, rows = _pm_rows()
    pages["polymarket"] = db.render_polymarket(*db.load_pm_gap(_pm_db(tmp_path / "pm.sqlite", rows, cols)), float(PM_B + 600))
    import test_dashboard_demo as td

    demo = db.load_demo(td._filled(tmp_path, td.NOW))
    pages["demo"] = db.render_demo(*demo, td.NOW / 1000, vs_bt_on=False)
    pages["demo vs bt"] = db.render_demo(*demo, td.NOW / 1000, vs_bt_on=True, vs_bt=(td._vs_bt_doc(td.NOW - 3_600_000), None))
    pages["demo empty"] = db.render_demo(*db.load_demo(td._store(tmp_path / "de.sqlite")), td.NOW / 1000)
    import test_dashboard_positions as tp

    pages["positions"] = db.render_positions(tp._payload(), None, tp.NOW)
    pages["positions empty"] = db.render_positions(None, "missing", tp.NOW)
    import test_dashboard_liquidity as tl

    pages.update(tl.pages())
    return pages


def test_every_heading_and_tile_on_every_tab_has_a_help_note(tmp_path):
    import re

    icon = "<span class='info' tabindex='0' role='button'"
    pages = _all_tab_pages(tmp_path)
    n_heads = n_tiles = 0
    for name, page in pages.items():
        heads = re.findall(r"<h2>(.*?)</h2>", page, re.S)
        assert heads, name
        for h in heads:  # _info() gives '' for a key missing from HELP, so this also checks the key exists
            assert icon in h, (name, h[:80])
        tiles = re.findall(r"<div class='tile[^']*'><span class='k'>(.*?)<span class='v'>", page, re.S)
        for k in tiles:
            assert icon in k, (name, k[:80])
        n_heads, n_tiles = n_heads + len(heads), n_tiles + len(tiles)
        assert "Знімок не вдалося показати" not in page and "Блок не вдалося показати" not in page, name
    # the headings asked for by the owner (22.10), each with its icon
    for name, title in (
        ("project", "Черга"),
        ("project", "Питання агентів до тебе"),
        ("options ", "Позиція"),
        ("options no chain", "Конструктор"),
        ("journal", "Відкриті зараз"),
        ("journal", "Статистика"),
        ("journal", "Угоди"),
        ("journal empty", "Мої угоди"),
        ("journal", "Журнал прогнозів"),
        ("journal empty", "Журнал прогнозів"),
        ("polymarket", "Проходять поріг (≥ 5 п.п.)"),
        ("demo", "R за сетапом"),
        ("demo empty", "Відмови guard за причинами"),
    ):
        assert f"<h2>{title}{icon}" in pages[name], (name, title)
    assert "Чистий edge" + icon in pages["polymarket"] and "R:R" + icon in pages["polymarket"]
    assert n_heads >= 60 and n_tiles >= 40, (n_heads, n_tiles)  # the regexes really matched the pages
    # every note is static text from HELP: what it is, how to read it, what it means for a trade
    for key, (title, what, read, trade) in db.HELP.items():
        assert title and what and read and trade, key


# docs/design/PANEL.md rule 3: «i» notes still in the long «what / how to read / for a trade» form, or whose «what it
# is» line is longer than RULE3_WHAT_MAX characters (standing improvements, item 262). Empty since item 278 (BACKLOG
# 6.54 closed): a new note must not join it.
RULE3_WHAT_MAX = 120
RULE3_TODO: frozenset[str] = frozenset()


def test_rule3_todo_is_empty():
    """Item 278: every «i» note of the panel follows docs/design/PANEL.md rule 3; nothing is left to rewrite."""
    assert RULE3_TODO == frozenset()


def test_info_notes_are_at_most_four_short_lines():
    """Item 262 (docs/design/PANEL.md rule 3): an «i» note is the title, one «what it is» line, «low → do» and
    «high → do»: four short lines, no bare definition."""
    import html
    import re

    long_ = {k for k, h in db.HELP.items() if k not in db.ACT or len(h[1]) > RULE3_WHAT_MAX}
    assert long_ == RULE3_TODO, ("new long notes", sorted(long_ - RULE3_TODO), "fixed, drop from RULE3_TODO", sorted(RULE3_TODO - long_))
    for key in set(db.HELP) - RULE3_TODO:
        tip = db._info(key).split("role='tooltip'>", 1)[1]
        lines = re.findall(r"<b>(.*?)</b>", tip) + re.findall(r"<span[^>]*>(.*?)</span>", tip)  # no nested spans
        lines = [html.unescape(re.sub(r"<[^>]+>", "", x)) for x in lines]
        assert len(lines) == 4 and "Для угоди:" not in tip, (key, lines)
        assert all(0 < len(x) <= RULE3_WHAT_MAX for x in lines), (key, [len(x) for x in lines])
    # the four longest notes of «Мої угоди» before item 262 are short instructions now
    for key in ("j_rules", "rules_week", "j_review", "j_weeks"):
        assert "<span class='do'><i>" in db._info(key) and "порада" not in db._info(key), key


# docs/design/PANEL.md rule 2: HELP keys of tiles still without the «what to do» line under them, on any tab of
# _all_tab_pages (standing improvements, item 294: «Ринок» done; item 295: «Демо» and the journal / «Середній R» tiles
# of «Мої угоди»; item 297: the forecast journal, plans and paper recommendations; item 298: «Опціони проти RV30» and
# the three «Звірка з бектестом» tiles, whose pages «journal rv30» / «demo vs bt» joined _all_tab_pages; none left). Like RULE3_TODO, the
# list must match the fact both ways: a new tile without an action line, or a fixed one still listed, fails the test.
RULE2_MAX_WORDS = 8
RULE2_TODO = frozenset()


def test_rule2_tiles_have_a_short_action_line_except_the_listed(tmp_path):
    """Item 294 (docs/design/PANEL.md rule 2): under every tile an action line of at most RULE2_MAX_WORDS words; the
    tiles not done yet are RULE2_TODO by their HELP key (found by the tile's exact «i» note, so shared titles such as
    «Funding» do not mix keys up)."""
    import html
    import re

    note = {db._info(k): k for k in db.HELP}
    assert len(note) == len(db.HELP)  # every note's HTML is its own
    tile = re.compile(r"<div class='tile[^']*'><span class='k'>(.*?)<span class='v'>(.*?)</div>", re.S)
    rows = []
    for name, page in _all_tab_pages(tmp_path).items():
        for k, rest in tile.findall(page):
            keys = [key for h, key in note.items() if h in k]
            assert len(keys) == 1, (name, k[:80])
            a = re.search(r"<span class='act'>([^<]*)</span>\Z", rest)
            rows.append((name, keys[0], html.unescape(a.group(1)) if a else None))
    assert len(rows) >= 100 and len({k for _, k, _ in rows}) >= 40  # the regex really matched the pages
    missing = {k for _, k, a in rows if a is None}
    assert missing == RULE2_TODO, ("tiles without an action line", sorted(missing - RULE2_TODO), "done, drop", sorted(RULE2_TODO - missing))
    for name, key, a in rows:
        if a is not None:
            words = [w for w in a.split() if re.search(r"\w", w)]
            assert 0 < len(words) <= RULE2_MAX_WORDS, (name, key, a)
    assert not [r for r in rows if r[0].startswith("brief") and r[2] is None]  # «Ринок»: every tile
    seen = {(n, k) for n, k, _ in rows}  # item 298: the last two keys are on the guarded pages now
    assert ("journal rv30", "fc_rv") in seen and sum(1 for n, k, _ in rows if (n, k) == ("demo vs bt", "demo_vs_bt_total")) == 3


def _visible_text(html_part: str) -> str:
    """The text a reader sees without opening anything: «i» notes (rule 3's, opened on a tap) and scripts dropped."""
    import html
    import re

    x = re.sub(r"<script>.*?</script>", "", html_part, flags=re.S)
    x = re.sub(r"<span class='tip' role='tooltip'>.*?</span></span>", "", x, flags=re.S)
    return html.unescape(re.sub(r"<[^>]+>", "", x))


# docs/design/PANEL.md rule 4 (standing improvements, item 302): the summary line of a folded section (`_fold`) shows
# its main number or a status, not just what the section is about. A summary passes with a headline number or a
# status word. RULE4_TODO: HELP keys of folds whose summary is still a description, with why it is not a text fix;
# like RULE2_TODO, it must match the fact both ways.
# «спокій: / ризик: / подія: / нагода:» are the labels of «Головне сьогодні» (HELP["key"]); «не виконується» is the
# risk rule's verdict in «Чи вкладається в ризик». Item 331: whole words only («нема» is not found in «немає»,
# «збій» not in «незбійний»), so the stem «застаріл» became its forms.
RULE4_STATUS = ("немає", "нема", "вимкнено", "збій", "помилка", "порожньо", "невідомо", "чекає", "не виконується")
RULE4_STATUS += ("застарілі", "застаріла", "застарілий", "застаріло", "спокій:", "ризик:", "подія:", "нагода:")
RULE4_TODO: dict[str, str] = {}  # item 303: the four «Мої угоди» folds got summary functions (rules_week_line & co.)
# Item 331: digits that are not a headline number, removed before looking for one: ISO dates and weeks, dd.mm[.yyyy]
# dates (a valid day and month, not followed by a unit, so «12.82 млрд» and «15.10 %» stay numbers), clock times,
# years, ids where a letter leads the digits (Q4, S3, v10, RV30, Q-1) and the delta labels of the smile (10Δ).
# A number with a unit glued after it (80k, 58.6k) still counts. Durations («24 год», «120 днів») count: a known limit.
_RULE4_NOT_NUMBER = re.compile(
    r"\d{4}-\d{2}-\d{2}|\d{4}-W\d{1,2}"
    r"|(?<![\d.,])(?:0[1-9]|[12]\d|3[01])\.(?:0[1-9]|1[0-2])(?:\.\d{4})?(?![\d.,])(?!\s*(?:%|[kKMB]\b|млн|млрд|тис|вп|б\.п))"
    r"|(?<![\d:])(?:[01]?\d|2[0-3]):[0-5]\d(?![\d:])"
    r"|(?<![\d.,])(?:19|20)\d{2}(?![\d.,])"
    r"|(?<!\w)[^\W\d_]+-?\d\w*"
    r"|\d+Δ"
)
_RULE4_STATUS_RE = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(w) for w in RULE4_STATUS) + r")(?!\w)")


def _rule4_has_number(text: str) -> bool:
    """A headline number left in ``text`` once dates, times, years and ids are dropped."""
    return re.search(r"\d", _RULE4_NOT_NUMBER.sub(" ", text)) is not None


def _rule4_has_status(text: str) -> bool:
    return _RULE4_STATUS_RE.search(text.lower()) is not None


@pytest.mark.parametrize(
    "text",
    [
        "свіжі 1 з 1 таблиць",
        "диск 11 % · пам'ять 8 % · бекап 1 год тому",
        "найімовірніше 80k – 85k — 22 % (ціна страховки)",
        "80k – 85k",  # a number with a glued unit
        "OI 12.82 млрд $",  # a decimal that is not a valid dd.mm
        "15.10 % за тиждень",  # a valid dd.mm followed by % is a decimal
        "81 093 · −3.0 % за тиждень (18.10 проти 11.10)",
        "S3 v3, 13 з 30",
        "Oct 2026 FOMC 28.10 20:00, через 8 дн",
        "за добу здано 11 з 12 · останній 17.10 08:31 — здано",
    ],
)
def test_rule4_headline_number_counts(text):
    assert _rule4_has_number(text), text


@pytest.mark.parametrize(
    "text",
    [
        "останній 17.10 08:31 — здано",  # a date and a time
        "останній 17.10 12:00 — Owner's decisions",
        "Oct 2026 FOMC 28.10 20:00",  # a year, a date, a time
        "вердикт не раніше 23.02.2027",
        "звіт за Q4",
        "сетап S3 v10",  # ids
        "питання Q-1",
        "тиждень 2025-W42 · 2025-10-18",
        "10Δ P · ATM · 10Δ C (18.10)",
        "RV30 і DVOL",
        "огляд ринку",  # no digits at all
    ],
)
def test_rule4_dates_times_and_ids_are_not_a_headline_number(text):
    assert not _rule4_has_number(text), text


def test_rule4_status_words_are_whole_words():
    for text in ("даних немає", "нема даних", "збій", "дані застарілі", "ризик: захист", "правило ризику не виконується"):
        assert _rule4_has_status(text), text
    for text in ("помилкові входи", "незбійний", "застарілість", "ризики й нагоди", "немаєш", "очікує", "очевидно"):
        assert not _rule4_has_status(text), text
    assert _rule4_has_status("Немає даних")  # case does not matter
    assert not _rule4_has_status("ризик захист")  # «ризик:» is the label with its colon, not the word


def test_rule4_fold_summaries_carry_a_number_or_status_except_the_listed(tmp_path):
    """Item 302 (docs/design/PANEL.md rule 4): every `_fold` on every tab of _all_tab_pages has a non-empty one-line
    summary in its <summary>, other than its title, with a headline number or a RULE4_STATUS word (item 331: see
    _rule4_has_number / _rule4_has_status); the folds not done yet are RULE4_TODO by their HELP key (found by the
    heading's exact «i» note, as in the rule 2 test)."""
    note = {db._info(k): k for k in db.HELP}
    fold = re.compile(
        r"<section class='wide fold' id='[^']+'><details><summary><h2>(.*?)</h2><span class='fs'>(.*?)</span></summary>", re.S
    )
    rows = []
    for name, page in _all_tab_pages(tmp_path).items():
        found = fold.findall(page)
        assert len(found) == page.count("<section class='wide fold'"), name  # every fold matched, none skipped
        for head, summ in found:
            keys = [key for h, key in note.items() if h in head]
            assert len(keys) == 1, (name, head[:80])
            rows.append((name, keys[0], _visible_text(head).strip(), summ, _visible_text(summ).strip()))
    assert len(rows) >= 100 and len({k for _, k, _, _, _ in rows}) >= 40  # the regex really matched the pages
    bad = set()
    for name, key, title, raw, text in rows:
        assert text and "\n" not in text and "<br" not in raw and "<p" not in raw, (name, key, raw)  # one line
        if text == title or not (_rule4_has_number(text) or _rule4_has_status(text)):
            bad.add(key)
    assert bad == set(RULE4_TODO), (
        "folds without a number or status",
        sorted(bad - set(RULE4_TODO)),
        "done, drop",
        sorted(set(RULE4_TODO) - bad),
    )
    assert all(RULE4_TODO.values())


def test_rule4_journal_fold_summaries_count_the_blocks_rows(tmp_path):
    """Item 303: the summaries of «Порушення правил за тиждень», «Паперові рекомендації», «Плани угод» and «Журнал
    прогнозів» are computed from the block's own rows; no table / no rows give a status word; an odd row gives «збій»
    instead of raising; every line is escaped one-line text."""
    rows = _rules_rows()
    weeks = db.rules_weekly(rows, datetime(2025, 10, 25, tzinfo=UTC).timestamp())
    assert [(w["week"], w["n_trades"], w["n_violating"]) for w in weeks][0] == ("2025-W42", 11, 4)
    in_w42 = datetime(2025, 10, 18, 12, tzinfo=UTC).timestamp()  # Saturday of 2025-W42
    assert db.rules_week_line(rows, in_w42) == "цього тижня порушили 4 з 11 угод, P&amp;L −$607 · за весь журнал 9 з 23"
    later = datetime(2026, 1, 10, tzinfo=UTC).timestamp()
    assert db.rules_week_line(rows, later) == "цього тижня угод немає · за весь журнал 9 з 23"
    assert db.rules_week_line(None, later) == "таблиці journal немає" and db.rules_week_line([], later) == "угод немає"
    assert db.rules_week_line([{"symbol": "BTCUSDT"}], later) == "угод з часом відкриття немає"

    data, _ = db.load_journal(_journal_db(tmp_path / "r.sqlite", _sample_journal(), _sample_rec()))
    # one settled chain trade (+2 % of spot) and one open; the manual trade is outside the method's group
    assert db.rec_paper_line(data["rec_paper"]) == "метод: розраховано 1, середнє +2.00 % спота, відкритих 1 · усього 3"
    assert db.rec_paper_line([{"source": "method", "status": "open"}]) == "метод: розраховано 0, відкритих 1 · усього 1"
    assert db.rec_paper_line(None) == "таблиці rec_paper немає" and db.rec_paper_line([]) == "рекомендацій ще немає"

    data, _ = db.load_journal(_plan_db(tmp_path / "p.sqlite", _sample_plans()))
    assert db.plans_line(data["trade_plan"]) == "вхід 5 · чекати 1 · пропустити 1 · розв&#x27;язано 5 з 7"  # shadow plan out
    assert db.plans_line([{"verdict": "<b>", "status": "open"}]) == "вхід 0 · чекати 0 · пропустити 0 · інше 1 · розв&#x27;язано 0 з 1"
    assert db.plans_line(None) == "таблиці trade_plan немає" and db.plans_line([]) == "планів ще немає"

    data, _ = db.load_journal(_fc_db(tmp_path / "f.sqlite", _sample_forecasts()))
    nearest = db._day(FC_E3)
    assert db.forecasts_line(data["forecast_log"]) == f"розраховано 32 з 40 · відкритих 8, найближча експірація {nearest}"
    assert db.forecasts_line([{"status": "open", "expiry_ts": "abc"}]) == "розраховано 0 з 1 · відкритих 1"  # no date: none named
    assert db.forecasts_line(None) == "таблиці forecast_log немає" and db.forecasts_line([]) == "прогнозів ще немає"

    # a corrupt row (not a dict, as a broken loader could pass) never raises: the status word, the body explains
    for line in (db.rules_week_line([None], later), db.rec_paper_line([None]), db.plans_line([None]), db.forecasts_line([None])):
        assert line == db.SUMMARY_FAILED and "збій" in line
    assert db.plans_line("x") == db.SUMMARY_FAILED  # not even a list of rows

    # the journal page carries them in the folds' summary lines
    page = db.render_journal(*db.load_journal(tmp_path / "f.sqlite"), float(T0))
    assert f"<span class='fs'>розраховано 32 з 40 · відкритих 8, найближча експірація {nearest}</span>" in page
    assert "<span class='fs'>угод немає</span>" in page and "<span class='fs'>планів ще немає</span>" in page


# docs/design/PANEL.md rule 5 (item 302): each caveat once per page and never in a tile. The patterns are the
# phrases and their variants as written in scripts/dashboard.py; «відхилено» alone is a verdict status on «Проєкт»,
# so only the «tested and rejected» forms count. Text in «i» notes is rule 3's and is not counted.
RULE5_CAVEATS = {
    "risk-neutral": r"ризик-нейтральн",
    "not a forecast": r"\bне прогноз\b",
    "not advice": r"\bне\s+(?:інвестиційна\s+)?порад",
    "past result": r"не гарантує майбутнього",
    "tested and rejected": r"перевірено(?:\s+18\.10)?\s+[йі]\s+відхилено|\bH1\s+відхилено|відхилено\s+18\.10|18\.10\s+відхилено",
}
RULE5_TODO: frozenset[tuple[str, str]] = frozenset()  # (page, caveat) pairs still repeated; none left


def test_rule5_caveats_once_per_page_and_not_in_tiles(tmp_path):
    """Item 302 (docs/design/PANEL.md rule 5): no caveat phrase of RULE5_CAVEATS is said twice on a page of
    _all_tab_pages or inside a number tile."""
    import re

    pats = {k: re.compile(p, re.I) for k, p in RULE5_CAVEATS.items()}
    tile = re.compile(r"<div class='tile[^']*'><span class='k'>.*?</div>", re.S)
    twice, seen, n_tiles = set(), {k: 0 for k in pats}, 0
    for name, page in _all_tab_pages(tmp_path).items():
        text = _visible_text(page)
        for k, p in pats.items():
            n = len(p.findall(text))
            seen[k] += n
            if n > 1:
                twice.add((name, k))
        for t in tile.findall(page):
            n_tiles += 1
            in_tile = [k for k, p in pats.items() if p.search(_visible_text(t))]
            assert not in_tile, (name, in_tile, _visible_text(t)[:120])
    assert twice == RULE5_TODO, ("caveats said twice", sorted(twice - RULE5_TODO), "done, drop", sorted(RULE5_TODO - twice))
    assert all(n >= 3 for n in seen.values()) and n_tiles >= 100, (seen, n_tiles)  # the patterns really matched


# docs/design/PANEL.md rule 6 (standing improvements, item 397): what needs action comes first and stays open. Per page
# of _all_tab_pages, the blocks that carry the action: LEAD is the «what now / what to do» lead, where every tab puts a
# high-impact event within 48 h (brief_lead, radar_lead, flow_lead, opt_lead_html, live_lead), a stalled collector or a
# service down (system_lead, live_lead), guard halting entries (demo_lead) and the nearest stop / expiry / liquidation
# (live_lead); the rest are <h2> titles: open positions, violated rules, the owner's questions, collector health. Each
# must sit in <main> before its first <details> (so never under a `_fold`), and the lead before any heading. The
# journal's «Порушення правил за тиждень» stays folded on purpose: it reviews closed trades (ACT: «знайди, яке правило
# ламаєш»), nothing to do on an open one; its count is in the fold's summary line (rule 4). RULE6_TODO: pages still
# breaking the rule, with the reason; like RULE2_TODO, it must match the fact both ways.
RULE6_LEAD = "LEAD"
_RULE6_OPTIONS = (RULE6_LEAD, "Правила власника перед угодою")
_RULE6_DEMO = (RULE6_LEAD, "Відкриті позиції", "Порушені правила guard · 7 днів")
RULE6_ACTION: dict[str, tuple[str, ...]] = {
    "project": (RULE6_LEAD, "Агенти зараз", "Питання агентів до тебе", "Здоров'я колекторів"),
    "project bad health": (RULE6_LEAD, "Здоров'я колекторів"),
    "brief": (RULE6_LEAD,),
    "brief event 48h": (RULE6_LEAD,),
    "options ": _RULE6_OPTIONS,
    "options s=short_strangle": _RULE6_OPTIONS,
    "options s=iron_condor": _RULE6_OPTIONS,
    "options no chain": ("Конструктор",),  # no chain, no trade: the block says why
    "radar BTC": (RULE6_LEAD,),
    "radar ETH": (RULE6_LEAD,),
    "flows BTC": (RULE6_LEAD,),
    "flows ETH": (RULE6_LEAD,),
    "journal": ("Відкриті зараз",),
    "journal empty": ("Мої угоди",),  # no trades yet: the empty state is the first block
    "journal rv30": ("Мої угоди",),
    "polymarket": (RULE6_LEAD, "Проходять поріг (≥ 5 п.п.)"),
    "demo": _RULE6_DEMO,
    "demo vs bt": _RULE6_DEMO,
    "demo empty": _RULE6_DEMO,
    "positions": (RULE6_LEAD, "Відкриті позиції"),
    "positions empty": ("Позиції",),  # no positions file: the block says why
    "liquidity": (RULE6_LEAD, "Ринок і розмір"),
    "liquidity wait": (RULE6_LEAD, "Ринок і розмір"),
    "liquidity down": (RULE6_LEAD, "Ринок і розмір"),
}
RULE6_TODO: dict[str, str] = {}


def _rule6_problems(page: str, marks: tuple[str, ...]) -> list[str]:
    """What of ``marks`` is not first and open on ``page``: missing, under a <details>, after it, or a lead below a
    heading."""
    main = page[page.find("<main") :] if "<main" in page else page[page.find("</nav>") :]
    first_details = main.find("<details")
    first_details = len(main) if first_details < 0 else first_details
    out = []
    for m in marks:
        at = main.find("<div class='lead'>" if m == RULE6_LEAD else f"<h2>{db._e(m)}<span class='info'")
        if at < 0:
            out.append(f"{m}: not found")
        elif at > first_details:
            out.append(f"{m}: after the first <details>")
        elif m == RULE6_LEAD and "<h2>" in main[:at]:
            out.append(f"{m}: below a heading")
    return out


def test_rule6_action_first_and_open_except_the_listed(tmp_path):
    """Item 397 (docs/design/PANEL.md rule 6): on every page of _all_tab_pages, plus an event within 48 h on «Ринок» and
    a collector needing attention on «Система», the blocks of RULE6_ACTION come before any <details> of <main>."""
    import test_dashboard_health as th

    pages = _all_tab_pages(tmp_path)
    snap, asof = _snap()
    ev = json.loads(json.dumps(snap))
    ev["sections"]["events"]["data"]["high_impact_within_48h"] = True
    pages["brief event 48h"] = db.render_brief(ev, None, asof + 300)
    pages["project bad health"] = th._page(db.load_collector_health(th._pm_db(tmp_path / "gap.sqlite", range(30, 50)), th.NOW, th.PM))
    assert set(pages) == set(RULE6_ACTION), (
        "classify the page",
        sorted(set(pages) - set(RULE6_ACTION)),
        sorted(set(RULE6_ACTION) - set(pages)),
    )
    bad = {name: p for name, page in pages.items() if (p := _rule6_problems(page, RULE6_ACTION[name]))}
    assert set(bad) == set(RULE6_TODO), ("action not first or folded", bad, "done, drop", sorted(set(RULE6_TODO) - set(bad)))
    assert all(RULE6_TODO.values())
    # the variants really show the action: the event in the lead, the series needing attention open
    assert "<span class='chip risk'>подія</span>" in pages["brief event 48h"]
    assert "Потребують уваги" in pages["project bad health"] and "<details id='p-series' open>" in pages["project bad health"]
    # the guard catches a folded action block and one moved below a <details>
    folded = pages["demo"].replace(
        f"<section class='wide'>{db._h2('Відкриті позиції', 'demo_open_pos')}",
        "<section class='wide'><details>" + db._h2("Відкриті позиції", "demo_open_pos"),
        1,
    )
    assert _rule6_problems(folded, _RULE6_DEMO) == [
        "Відкриті позиції: after the first <details>",
        "Порушені правила guard · 7 днів: after the first <details>",
    ]
    assert _rule6_problems(pages["brief"].replace("<div class='lead'>", "<h2>x</h2><div class='lead'>", 1), (RULE6_LEAD,)) == [
        "LEAD: below a heading"
    ]
    assert _rule6_problems(pages["journal"], ("Порушення правил за тиждень",)) == ["Порушення правил за тиждень: after the first <details>"]


def test_fc_rv_and_demo_vs_bt_action_lines_on_their_notes_thresholds(tmp_path):
    """Item 298 (docs/design/PANEL.md rule 2): «Опціони проти RV30» and the three «Звірка з бектестом» tiles. The only
    cut-offs are the notes' 30 expiry dates (FC_MIN_EXPIRIES) and 30 decided trades (DEMO_MIN_N, the badges), the
    95 % CI strictly above / below 0 (ACT["fc_rv"], ACT["demo_vs_bt_total"]'s «Різниця R далеко від 0») and
    ACT["demo_vs_bt"]'s «Збігів більшість» (a share above one half)."""
    import html
    import re

    import test_dashboard_demo as td
    from tradedesk.analytics import demo_vs_backtest as dvb

    f, n = db.FC_MIN_EXPIRIES, db.DEMO_MIN_N
    assert f == 30 and "поки 95 % ДІ містить 0, різниці не видно" in db.ACT["fc_rv"][1] and f"від {f} дат" in db.ACT["fc_rv"][3]
    assert n == dvb.MIN_TRADES == 30 and db.ACT["demo_vs_bt_total"][0] == f"Менше {n} звірених"
    assert db.ACT["demo_vs_bt_total"][2] == "Різниця R далеко від 0" and db.ACT["demo_vs_bt"][2] == "Збігів більшість"
    lines = []

    def got(x: str) -> str:
        lines.append(x)
        return x

    # «Опціони проти RV30»: a CI touching 0 contains it; a side is a conclusion only from 30 dates
    assert got(db.fc_rv_act(None, f)) == "ДІ — від 2 дат: висновку нема"
    same = "ДІ містить 0: різниці не видно"
    assert db.fc_rv_act([-0.1, 0.1], f) == db.fc_rv_act([-0.1, 0.0], f) == got(db.fc_rv_act([0.0, 0.1], f)) == same
    assert got(db.fc_rv_act([-0.1, -0.001], f - 1)) == "опціони точніші; перевір від 30 дат"
    assert got(db.fc_rv_act([-0.1, -0.001], f)) == "опціони точніші: на RV30 не спирайся"
    assert got(db.fc_rv_act([0.001, 0.1], f - 1)) == "історія точніша; перевір від 30 дат"
    assert got(db.fc_rv_act([0.001, 0.1], f)) == "опціони хиблять з розміром руху: розбери з Claude"
    # «Звірено угод», «Збіг з бектестом», «Різниця R»
    assert got(db.demo_vs_bt_n_act(True)) == "замало для висновку: чекай"
    assert got(db.demo_vs_bt_n_act(False)) == "читай частку збігів і різницю R"
    assert got(db.demo_vs_bt_match_act(None, True, n)) == "звірених ще немає: чекай"
    assert got(db.demo_vs_bt_match_act(0.9, True, n)) == "до 30 звірених — ще не висновок"
    assert got(db.demo_vs_bt_match_act(0.5, False, n)) == "бектесту сетапу не вір: розбери з Claude"
    assert got(db.demo_vs_bt_match_act(0.5001, False, n)) == "бектест описує демо: дивись різницю R"
    assert got(db.demo_vs_bt_r_act([0.001, 0.2], True, n)) == "до 30 звірених — ще не висновок"
    no_ci = "ДІ ще нема: мало угод з обома R"
    assert db.demo_vs_bt_r_act(None, False, n) == db.demo_vs_bt_r_act(["x", 1.0], False, n) == no_ci
    assert got(db.demo_vs_bt_r_act([1.0], False, n)) == no_ci
    same = "ДІ містить 0: розбіжності R не видно"
    assert db.demo_vs_bt_r_act([-0.2, 0.0], False, n) == got(db.demo_vs_bt_r_act([0.0, 0.2], False, n)) == same
    off = "демо торгує інакше: розбери з Claude"
    assert db.demo_vs_bt_r_act([-0.2, -0.001], False, n) == got(db.demo_vs_bt_r_act([0.001, 0.2], False, n)) == off
    for x in lines:
        assert 0 < len([w for w in x.split() if re.search(r"\w", w)]) <= RULE2_MAX_WORDS, x

    def act(page: str, key: str) -> list[str]:
        found = re.findall(re.escape(db._info(key)) + r"</span><span class='v'>.*?<span class='act'>([^<]*)</span></div>", page, re.S)
        return [html.unescape(x) for x in found]

    # on the tiles: the RV30 sample (2 expiry dates) ...
    data, _ = db.load_journal(_fc_rv_db(tmp_path / "rv.sqlite"))
    c = db.fc_compare(data["forecast_log"])
    assert c["n_dates"] == 2 and act(db.block_forecasts(data["forecast_log"]), "fc_rv") == [db.fc_rv_act(c["ci95"], 2)]
    # ... and the replay file with 29 / 30 decided trades, all matched, R diff ≈ +0.15 (its CI above 0)
    for k, want in (
        (n - 1, ["замало для висновку: чекай"] + ["до 30 звірених — ще не висновок"] * 2),
        (n, ["читай частку збігів і різницю R", "бектест описує демо: дивись різницю R", off]),
    ):
        rows = [
            dvb.Replay(str(i), "S/USDT:USDT", "S3", "4h", "long", 0, 0, "match", r_demo=1.0, r_demo_bt=1.1 + 0.1 * (i % 2), r_bt=1.0, r_diff=0.1 + 0.1 * (i % 2))
            for i in range(k)
        ]  # fmt: skip
        doc = {**td._vs_bt_doc(td.NOW), "summary": dvb.summary(rows)}
        assert act(db.block_demo_vs_bt([], True, doc, None, td.NOW / 1000), "demo_vs_bt_total") == want, k


def test_demo_and_journal_action_lines_on_their_notes_thresholds():
    """Item 295 (docs/design/PANEL.md rule 2): the «Демо» and journal tiles' action lines. The only cut-offs are the
    notes' 30 trades (JR_SMALL_SAMPLE = DEMO_MIN_N), rule 1's $100, the sign as each tile colours it (_signed_cls, the
    expectancy tile's exp < 0), _demo_vs0's CI against 0, the «За правилами» counts and a guard halt within 7 days."""
    import re

    n = db.JR_SMALL_SAMPLE
    assert n == db.DEMO_MIN_N == 30 and f"(≥ {n})" in db.HELP["r"][3] and f"до {n} закритих угод" in db.ACT["drawdown"][1]
    assert f"≤ {db._usd(db.RULES_DEPOSIT * db.RULES_RISK_PCT / 100.0)} (правило 1)" in db.ACT["j_open"][3]
    assert db.j_trades_act(n - 1) == "опис, не висновок: розмір не міняй" and db.j_trades_act(n) == "суди за середнім на угоду й R"
    # «Частка в плюсі» (item 311): «тримай стоп» only for a high share (≥ JR_HIGH_WINRATE, named in ACT) with exp < 0
    h = db.JR_HIGH_WINRATE
    assert h == 0.5 and f"<i>Низька (до {100 * h:.0f} %)</i>" in db._info("j_winrate")
    assert f"<i>Від {100 * h:.0f} %, а середнє нижче 0</i>" in db._info("j_winrate")
    assert db.j_winrate_act(h, -0.01) == db.j_winrate_act(1.0, -0.01) == "середнє нижче 0: тримай стоп, дай плюсу дійти"
    assert db.j_winrate_act(h - 0.01, -0.01) == db.j_winrate_act(0.0, -0.01) == "низька частка й мінус: дивись середнє на угоду"
    assert db.j_winrate_act(h, 0.0) == db.j_winrate_act(h, None) == "частка сама мало каже: дивись середнє"
    assert db.j_winrate_act(h - 0.01, 0.0) == db.j_winrate_act(0.0, None) == "середнє не в мінусі: низька частка не біда"
    assert db.j_winrate_act(None, -0.01) == db.j_winrate_act(None, 0.0) == "частка невідома: дивись середнє на угоду"
    # P&L: the tile's own colour, _signed_cls's ±0.005 edge
    assert db.j_pnl_act(-0.005, n) == "мінус: зменш розмір там, де він найбільший"
    assert db.j_pnl_act(-0.0049, n) == db.j_pnl_act(0.0049, n) == db.j_pnl_act(None, n) == "у нулі: суди за середнім і R"
    assert db.j_pnl_act(0.005, n - 1) == "плюс, але до 30 угод — не доказ"
    assert db.j_pnl_act(0.005, n) == "плюс: систему суди за середнім і R"
    assert db.j_expectancy_act(-0.001, n) == "менший розмір, суворіші правила входу"
    assert db.j_expectancy_act(0.0, n - 1) == "до 30 угод не перевага: розмір не збільшуй"
    assert db.j_expectancy_act(0.0, n) == "не нижче 0 на 30+ угодах: тримай правила"
    assert db.r_mean_act(None, 0) == "угод з R немає: висновку ще нема"
    assert db.r_mean_act(-0.005, 99) == "переглянь стопи й цілі, розмір не збільшуй"
    assert db.r_mean_act(-0.0049, 99) == db.r_mean_act(0.0049, 99) == "переваги не видно: розмір не збільшуй"
    assert db.r_mean_act(0.005, n - 1) == "до 30 угод з R — не доказ" and db.r_mean_act(0.005, n) == "вище 0 на 30+ угодах: ознака переваги"
    assert db.drawdown_act(0.0, 99) == "просадки ще не було: розмір не міняй"
    assert db.drawdown_act(0.01, n - 1) == "до 30 угод не показова: розмір не міняй"
    assert db.drawdown_act(0.01, n) == "тримай розмір, з яким переживеш її знову"
    assert db.j_open_act(0) == "нічого робити не треба" and db.j_open_act(1) == "перевір ризик кожної ≤ $100 і строк"
    c = {"n_violated": 0, "n_unknown": 0, "n_approx": 0}
    assert db.j_rules_act(c) == "порушень немає: тримай правила далі"
    assert db.j_rules_act({**c, "n_approx": 1}) == "записуй час відкриття: правило 4 наближене"
    assert db.j_rules_act({**c, "n_approx": 1, "n_unknown": 1}) == "записуй стоп і ціль у /trade"
    assert db.j_rules_act({"n_violated": 1, "n_unknown": 1, "n_approx": 1}) == "знайди в тижневому звіті, яке правило ламаєш"
    assert db.demo_setup_act(n - 1, "ok") == "замало угод: ризик на сетапі не збільшуй"
    assert db.demo_setup_act(n, "ok") == "ДІ вище 0: звір із поточною версією"
    assert db.demo_setup_act(n, "bad") == "ДІ нижче 0: ризик не збільшуй"
    assert db.demo_setup_act(n, "") == "переваги не видно: ризик не збільшуй"
    assert db.demo_refused_act(0, False) == "відмов немає: нічого не роби"
    assert db.demo_refused_act(1, False) == "дивись найчастішу причину в таблиці нижче"
    assert db.demo_refused_act(1, True) == "був kill-switch чи ліміт: перевір позиції"
    assert db.demo_skipped_act(0) == "пропусків немає: нічого не роби" and db.demo_skipped_act(1) == "чи даремно — покажуть тіньові плани"

    def act(page: str, key: str) -> list[str]:
        return re.findall(re.escape(db._info(key)) + r"</span><span class='v'>.*?<span class='act'>([^<]*)</span></div>", page, re.S)

    # on the tiles: a losing first trade (red edge, «система поки в мінусі») and one open trade
    tiles = db.block_journal_tiles([{"status": "closed", "pnl": -5.0, "closed_ts": 1.0, "outcome": "loss", "r_multiple": -1.0}], 1, 2.0)
    assert "система поки в мінусі" in tiles
    for key, line in (
        ("j_expectancy", "менший розмір, суворіші правила входу"),
        ("j_trades", "опис, не висновок: розмір не міняй"),
        ("j_pnl", "мінус: зменш розмір там, де він найбільший"),
        ("j_winrate", "низька частка й мінус: дивись середнє на угоду"),
        ("r", "переглянь стопи й цілі, розмір не збільшуй"),
        ("drawdown", "до 30 угод не показова: розмір не міняй"),
        ("j_open", "перевір ризик кожної ≤ $100 і строк"),
    ):
        assert act(tiles, key) == [line], key
    assert len(act(tiles, "j_rules")) == 1
    # two small wins and one big loss: a high share (2 of 3) with a negative average is the note's «тримай стоп»
    rows = [{"status": "closed", "pnl": p, "closed_ts": 1.0, "outcome": o} for p, o in ((1.0, "win"), (1.0, "win"), (-10.0, "loss"))]
    assert act(db.block_journal_tiles(rows, 0, 2.0), "j_winrate") == ["середнє нижче 0: тримай стоп, дай плюсу дійти"]
    # a setup with 30 trades with R and its CI above 0, the others without trades (the yellow «замало» badge)
    trades = [{"setup": "zz", "status": "closed", "r_multiple": 1.0 + (i % 2), "pnl_usd": 10.0} for i in range(n)]
    page = db.block_demo_setups(trades)
    got = act(page, "demo_setup")
    assert got[-1] == "ДІ вище 0: звір із поточною версією" and set(got[:-1]) == {"замало угод: ризик на сетапі не збільшуй"}
    assert page.count("<span class='sig warn'>замало для висновку") == len(got) - 1
    # a kill-switch refusal 6 days ago halts the line; 8 days ago it is history and the table is the pointer
    now = 100 * 86400.0
    kill = json.dumps({"violations": ["kill-switch is on"]})
    for days, line in ((6, "був kill-switch чи ліміт: перевір позиції"), (8, "дивись найчастішу причину в таблиці нижче")):
        audit = [{"kind": "refused", "ts": (now - days * 86400) * 1000, "payload": kill}, {"kind": "skipped", "reason": "y"}]
        page = db.block_demo_refusals(audit, now)
        assert act(page, "demo_refused") == [line] and act(page, "demo_skipped") == ["чи даремно — покажуть тіньові плани"], days
    page = db.block_demo_refusals([], now)
    assert act(page, "demo_refused") == ["відмов немає: нічого не роби"]
    assert act(page, "demo_skipped") == ["пропусків немає: нічого не роби"]


def test_mytrades_paper_plans_forecast_action_lines_on_their_notes_thresholds():
    """Item 297 (docs/design/PANEL.md rule 2): the paper recommendations', plans' and forecast journal's tiles. The only
    cut-offs are the notes' H1 sample of 27 (REC_H1_N), 30 plans with R (PLAN_MIN_N), 30 expiry dates
    (FC_MIN_EXPIRIES), Brier 0.25 of «always 50 %» (FC_BRIER_COIN), the plans' 95 % CI against 0 and the sign as
    _signed_cls colours each tile (±0.005)."""
    import html
    import re

    assert RULE2_TODO == frozenset()
    h1, p, f = db.REC_H1_N, db.PLAN_MIN_N, db.FC_MIN_EXPIRIES
    assert h1 == 27 and f"Більше {h1} (стільки в тесті H1)" == db.ACT["rec_n"][2] and f"n = {h1}" in db.REC_CAVEAT
    assert "−0.59 %" in db.ACT["rec_n"][3] and f"(−0.59 %, n = {h1})" in db.HELP["rec_pct"][1]
    assert p == 30 and db.ACT["plan_n"][0] == f"Менше {p} планів з R" and db.ACT["plan_n"][2] == f"Від {p} планів з R"
    assert f == 30 and db.ACT["fc_expiries"][0] == f"Менше {f} дат експірації" and db.ACT["fc_expiries"][2] == f"Від {f} дат"
    assert db.FC_BRIER_COIN == 0.5**2 and db.ACT["fc_brier"][0] == "Нижче 0.25" and db.ACT["fc_brier"][2] == "0.25 і вище"
    lines = []

    def got(x: str) -> str:
        lines.append(x)
        return x

    # paper recommendations
    assert got(db.rec_n_act(h1)) == "мало: висновку не роби, чекай експірацій"
    assert got(db.rec_n_act(h1 + 1)) == "звір «Середнє, % спота» з −0.59 % тесту"
    assert got(db.rec_win_act(-0.005)) == "середнє в мінусі: за методом не торгуй"
    assert db.rec_win_act(-0.0049) == db.rec_win_act(0.005) == got(db.rec_win_act(None)) == "суди за «Середнє, % спота», не за часткою"
    assert got(db.rec_pct_act(-0.005)) == "у мінусі, як у тесті H1: не торгуй"
    assert db.rec_pct_act(-0.0049) == db.rec_pct_act(0.0049) == got(db.rec_pct_act(None)) == "у нулі: переваги не видно, не торгуй"
    assert got(db.rec_pct_act(0.005)) == "плюс на папері — шум: угод не відкривай"
    assert got(db.rec_r_worst_act(None)) == "R немає: висновку нема"
    assert got(db.rec_r_worst_act(-0.005)) == "на папері втрачає ризик: не торгуй"
    assert db.rec_r_worst_act(-0.0049) == got(db.rec_r_worst_act(0.0049)) == "переваги не видно: не торгуй"
    assert got(db.rec_r_worst_act(0.005)) == "звір із «Середнє, % спота», угод не відкривай"
    assert got(db.rec_pnl_act(-0.005)) == "мінус у доларах: суди за «Середнє, % спота»"
    assert db.rec_pnl_act(-0.0049) == got(db.rec_pnl_act(0.0049)) == "у нулі: суди за «Середнє, % спота»"
    assert got(db.rec_pnl_act(0.005)) == "папір, не гроші: за методом не торгуй"
    # plans
    assert got(db.plan_n_act(p - 1)) == "до 30 планів з R — висновку не роби"
    assert got(db.plan_n_act(p)) == "дивись «Середній R» і «Проти 0»"
    assert got(db.plan_win_act(None)) == "планів з R немає: висновку нема"
    assert got(db.plan_win_act(-0.005)) == "середній R нижче 0: переглянь ціль чи стоп"
    assert db.plan_win_act(-0.0049) == got(db.plan_win_act(0.005)) == "середній R не нижче 0: частка не біда"
    assert got(db.plans_act(None, 99)) == "ДІ ще нема: чекай планів з R"
    no_edge = "переваги не видно: за планами не торгуй"
    assert db.plans_act([-0.3, -0.1], 99) == db.plans_act([-0.1, 0.2], 99) == got(db.plans_act([0.0, 0.2], 99)) == no_edge
    assert got(db.plans_act([0.001, 0.2], p - 1)) == "до 30 планів з R — ще описово"
    assert got(db.plans_act([0.001, 0.2], p)) == "розбери з Claude, звідки перевага"
    o = dict.fromkeys(db.PLAN_OUTCOMES, 0)
    assert got(db.plan_exits_act(o)) == "виходів ще немає: підправляти нічого"
    assert got(db.plan_exits_act({**o, "target": 1, "expired": 1, "not_filled": 1})) == "вхід надто далеко: став ближче"
    assert got(db.plan_exits_act({**o, "stop": 1, "expired": 1})) == "ціль далеко для строку: ближча чи довший строк"
    assert (
        got(db.plan_exits_act({**o, "target": 1, "stop": 1, "expired": 1, "not_filled": 1}))
        == "здебільшого ціль / стоп: вхід і строк не міняй"
    )
    # forecast journal
    assert got(db.fc_n_act(f - 1)) == "чекай: висновок — від 30 дат" and got(db.fc_n_act(f)) == "не вибірка: дивись плитку «Експірацій»"
    assert got(db.fc_expiries_act(f - 1)) == "висновку немає: чекай 30 дат експірації"
    assert got(db.fc_expiries_act(f)) == "читай еталони й калібрування"
    assert got(db.fc_brier_act(None, f)) == "оцінки немає: висновку нема"
    assert got(db.fc_brier_act(0.25, f)) == "не краще за «завжди 50 %»: не спирайся"
    assert got(db.fc_brier_act(0.2499, f - 1)) == "краще за 50 %; висновок — від 30 дат"
    assert got(db.fc_brier_act(0.2499, f)) == "краще за 50 %: звір з еталонами поруч"
    for fn in (db.fc_ref_act, db.fc_clim_act):
        assert got(fn(None, f)) == "еталона немає: висновку нема"
    assert got(db.fc_ref_act(-0.005, f)) == "гірші за наївну оцінку: не спирайся"
    assert db.fc_ref_act(-0.0049, f) == got(db.fc_ref_act(0.0049, f)) == "як наївна оцінка: переваги не видно"
    assert got(db.fc_ref_act(0.005, f - 1)) == "точніші, але висновок — від 30 дат"
    assert got(db.fc_ref_act(0.005, f)) == "точніші, та це ще не перевага для угоди"
    assert got(db.fc_clim_act(-0.005, f)) == "еталон суворий: нічого не міняй"
    assert db.fc_clim_act(-0.0049, f) == got(db.fc_clim_act(0.0049, f)) == "як частота заднім числом: нічого не міняй"
    assert got(db.fc_clim_act(0.005, f - 1)) == "точніші за частоту; висновок — від 30 дат"
    assert got(db.fc_clim_act(0.005, f)) == "точніші за частоту; угоду перевіряй окремо"
    for x in lines:  # every line, also those the test pages do not show
        assert 0 < len([w for w in x.split() if re.search(r"\w", w)]) <= RULE2_MAX_WORDS, x

    def act(page: str, key: str) -> list[str]:
        found = re.findall(re.escape(db._info(key)) + r"</span><span class='v'>.*?<span class='act'>([^<]*)</span></div>", page, re.S)
        return [html.unescape(x) for x in found]

    def check(page: str, want: dict) -> None:
        for key, line in want.items():
            assert act(page, key) == [line], key

    # paper recommendations: one losing trade, then 28 winners (more than H1's 27)
    rec = {"source": "method", "status": "settled", "pnl_usd": -5.0, "pnl_pct_spot": -0.01, "r_worst_case": -0.5}
    check(
        db.block_rec_paper([rec]),
        {
            "rec_n": "мало: висновку не роби, чекай експірацій",
            "rec_win": "середнє в мінусі: за методом не торгуй",
            "rec_pct": "у мінусі, як у тесті H1: не торгуй",
            "rec_r_worst": "на папері втрачає ризик: не торгуй",
            "rec_pnl": "мінус у доларах: суди за «Середнє, % спота»",
        },
    )
    win = {**rec, "pnl_usd": 5.0, "pnl_pct_spot": 0.01, "r_worst_case": 0.5}
    check(
        db.block_rec_paper([win] * (h1 + 1)),
        {
            "rec_n": "звір «Середнє, % спота» з −0.59 % тесту",
            "rec_win": "суди за «Середнє, % спота», не за часткою",
            "rec_pct": "плюс на папері — шум: угод не відкривай",
            "rec_r_worst": "звір із «Середнє, % спота», угод не відкривай",
            "rec_pnl": "папір, не гроші: за методом не торгуй",
        },
    )
    # plans: one stop (no CI yet); 30 winners with R and 31 never filled; two expired with the CI across 0
    plan = {"verdict": "enter", "status": "resolved"}
    check(
        db.block_trade_plans([{**plan, "outcome": "stop", "r_result": -1.0}]),
        {
            "plan_n": "до 30 планів з R — висновку не роби",
            "plan_win": "середній R нижче 0: переглянь ціль чи стоп",
            "plans": "ДІ ще нема: чекай планів з R",
            "plan_exits": "здебільшого ціль / стоп: вхід і строк не міняй",
        },
    )
    rows = [{**plan, "outcome": "target", "r_result": 1.0 + i % 2} for i in range(p)] + [{**plan, "outcome": "not_filled"}] * (p + 1)
    check(
        db.block_trade_plans(rows),
        {
            "plan_n": "дивись «Середній R» і «Проти 0»",
            "plan_win": "середній R не нижче 0: частка не біда",
            "plans": "розбери з Claude, звідки перевага",
            "plan_exits": "вхід надто далеко: став ближче",
        },
    )
    page = db.block_trade_plans([{**plan, "outcome": "expired", "r_result": r} for r in (-0.2, 0.1)])
    check(page, {"plans": no_edge, "plan_exits": "ціль далеко для строку: ближча чи довший строк"})
    assert "95 % ДІ містить 0: переваги не видно" in page

    # forecast journal: per expiry date a right and a wrong-side «above spot» forecast against the 50 % reference
    def forecasts(n_dates: int, good: bool) -> list[dict]:
        hi, lo = (0.8, 0.2) if good else (0.2, 0.8)
        e0 = int(datetime(2026, 10, 30, 8, tzinfo=UTC).timestamp())
        base = {"asset": "BTC", "kind": "above_spot", "ref_prob": 0.5, "status": "settled"}
        return [{**base, "expiry_ts": e0 + i * 86400, "prob": q, "outcome": o} for i in range(n_dates) for q, o in ((hi, 1), (lo, 0))]

    check(
        db.block_forecasts(forecasts(f - 1, True)),
        {
            "fc_n": "чекай: висновок — від 30 дат",
            "fc_expiries": "висновку немає: чекай 30 дат експірації",
            "fc_brier": "краще за 50 %; висновок — від 30 дат",
            "fc_ref": "точніші, але висновок — від 30 дат",
            "fc_clim": "точніші за частоту; висновок — від 30 дат",
        },
    )
    check(
        db.block_forecasts(forecasts(f, True)),
        {
            "fc_n": "не вибірка: дивись плитку «Експірацій»",
            "fc_expiries": "читай еталони й калібрування",
            "fc_brier": "краще за 50 %: звір з еталонами поруч",
            "fc_ref": "точніші, та це ще не перевага для угоди",
            "fc_clim": "точніші за частоту; угоду перевіряй окремо",
        },
    )
    check(
        db.block_forecasts(forecasts(f, False)),
        {
            "fc_brier": "не краще за «завжди 50 %»: не спирайся",
            "fc_ref": "гірші за наївну оцінку: не спирайся",
            "fc_clim": "еталон суворий: нічого не міняй",
        },
    )


def test_forecast_info_notes_are_instructions_with_thresholds_from_the_code():
    """Item 264 (docs/design/PANEL.md rules 3 and 5): the five forecast-journal notes say what to do when low or high;
    the 30-date threshold is FC_MIN_EXPIRIES (analytics.forecast_log.MIN_EXPIRIES), Brier 0.25 = always 50 %."""
    from tradedesk.analytics import forecast_log

    assert db.FC_MIN_EXPIRIES == forecast_log.MIN_EXPIRIES == 30
    for key in ("fc", "fc_n", "fc_brier", "fc_clim", "fc_calib"):
        note = db._info(key)
        assert note.count("<span class='do'><i>") == 2 and "Для угоди:" not in note, key
        assert "ризик-нейтральн" not in note and "порада" not in note, key  # rule 5: FC_CAVEAT says it at the bottom
    for key in ("fc", "fc_n", "fc_brier", "fc_clim"):
        assert f"{db.FC_MIN_EXPIRIES} дат" in db._info(key), key
    assert "<i>Нижче 0.25</i>" in db._info("fc_brier") and "<i>0.25 і вище</i>" in db._info("fc_brier")


def test_rest_of_forecast_and_drawdown_notes_are_instructions_with_thresholds_from_the_code():
    """Item 266 (docs/design/PANEL.md rules 3 and 5): the other four forecast notes and the journal drawdown tile say
    what to do when low or high; 30 dates is FC_MIN_EXPIRIES (the «замало для висновку» badge and the RV30 «enough»),
    30 trades is JR_SMALL_SAMPLE (analytics.journal.SMALL_SAMPLE), 0.25 is Brier of «always 50 %»."""
    from tradedesk.analytics import forecast_log, journal

    assert db.FC_MIN_EXPIRIES == forecast_log.MIN_EXPIRIES == 30
    assert db.JR_SMALL_SAMPLE == journal.SMALL_SAMPLE == 30
    for key in ("fc_expiries", "fc_ref", "fc_rv", "fc_weekly", "drawdown"):
        note = db._info(key)
        assert note.count("<span class='do'><i>") == 2 and "Для угоди:" not in note, key
        assert "ризик-нейтральн" not in note and "порада" not in note, key  # rule 5: the caveats say it at the bottom
    for key in ("fc_expiries", "fc_ref", "fc_rv"):
        assert f"{db.FC_MIN_EXPIRIES} дат" in db._info(key), key
    assert f"<i>Менше {db.FC_MIN_EXPIRIES} дат експірації</i>" in db._info("fc_expiries")
    assert "<i>Нижче 0</i>" in db._info("fc_ref") and "<i>Вище 0</i>" in db._info("fc_ref")
    assert "95 % ДІ містить 0" in db._info("fc_rv")  # the tile's CI, forecast_log t(0.975) over expiry dates
    assert "0.25" in db._info("fc_weekly")
    assert f"до {db.JR_SMALL_SAMPLE} закритих угод" in db._info("drawdown")


def test_journal_stats_and_r_curve_notes_are_instructions_with_thresholds_from_the_code():
    """Item 269 (docs/design/PANEL.md rules 3 and 5): the «Статистика» tiles and the R curve of «Мої угоди» say what to
    do when low or high; 30 trades is JR_SMALL_SAMPLE (analytics.journal.SMALL_SAMPLE, the R curve's «замало для
    висновку» chip), 0 is the red edge of «Середнє на угоду»."""
    from tradedesk.analytics import journal

    assert db.JR_SMALL_SAMPLE == journal.SMALL_SAMPLE == 30
    keys = ("j_trades", "j_winrate", "j_pnl", "j_expectancy", "j_rcurve")
    for key in keys:
        note = db._info(key)
        assert note.count("<span class='do'><i>") == 2 and "Для угоди:" not in note, key
        assert "ризик-нейтральн" not in note and "порада" not in note, key  # rule 5: the caveats say it at the bottom
    assert f"<i>Менше {db.JR_SMALL_SAMPLE} закритих угод</i>" in db._info("j_trades")
    for key in ("j_pnl", "j_expectancy"):
        assert f"до {db.JR_SMALL_SAMPLE} закритих угод" in db._info(key), key
    assert f"до {db.JR_SMALL_SAMPLE} угод з R" in db._info("j_rcurve")
    assert "<i>Нижче 0 (червоний край)</i>" in db._info("j_expectancy") and "<i>Вище 0</i>" in db._info("j_expectancy")
    # the red edge of the tile is exactly «below 0»
    tiles = db.block_journal_tiles([{"status": "closed", "pnl": -5.0, "closed_ts": 1.0, "outcome": "loss"}], 0, 2.0)
    assert "система поки в мінусі" in tiles


def test_demo_review_notes_are_instructions_with_thresholds_from_the_code():
    """Item 273 (docs/design/PANEL.md rules 3 and 5): the demo notes behind the 30.11 review say what to do when low or
    high; 30 is DEMO_MIN_N = analytics.demo_vs_backtest.MIN_TRADES, also the per-group min_n of analytics.demo_shadow
    (the «замало для висновку» of the reconciliation and of the shadow plans); guard refusals and skips have no number."""
    import inspect

    from tradedesk.analytics import demo_shadow, demo_vs_backtest

    assert db.DEMO_MIN_N == demo_vs_backtest.MIN_TRADES == 30
    assert inspect.signature(demo_shadow.summary).parameters["min_n"].default == db.DEMO_MIN_N
    keys = ("demo_vs_bt", "demo_not_executed", "demo_refused", "demo_skipped", "demo_recent")
    for key in keys:
        note = db._info(key)
        assert note.count("<span class='do'><i>") == 2 and "Для угоди:" not in note, key
        assert "ризик-нейтральн" not in note and "порада" not in note and "рекомендац" not in note, key  # rule 5
        assert len(db.HELP[key][1]) <= RULE3_WHAT_MAX, key
    for key in ("demo_vs_bt", "demo_not_executed", "demo_skipped", "demo_recent"):
        assert f"{db.DEMO_MIN_N} " in db._info(key), key
    assert f"<i>Збігів мало (від {db.DEMO_MIN_N} звірених)</i>" in db._info("demo_vs_bt")
    assert f"до {db.DEMO_MIN_N} звірених угод" in db._info("demo_vs_bt")
    assert f"від {db.DEMO_MIN_N} планів з R у групі" in db._info("demo_not_executed")
    assert "<i>Мало</i>" in db._info("demo_refused") and "<i>Багато</i>" in db._info("demo_refused")
    assert not any(ch.isdigit() for ch in "".join(db.ACT["demo_refused"]))  # no threshold in the code, so none here
    # the «Відмов guard» / «Не відібрано» tiles carry these notes
    tiles = db.block_demo_refusals([{"kind": "refused", "reason": "x"}, {"kind": "skipped", "reason": "y"}], 2.0)
    assert db._info("demo_refused") in tiles and db._info("demo_skipped") in tiles


def test_paper_rec_and_demo_open_notes_are_instructions_with_thresholds_from_the_code():
    """Item 275 (docs/design/PANEL.md rules 3 and 5): the paper-recommendation notes and the open demo positions say
    what to do when low or high; 0 is the red / green edge of _signed_cls, 27 trades and −0.59 % are the H1 test of
    REC_CAVEAT; rec_paper has no minimum sample in the code, so «Мало розрахованих» has no number."""
    keys = ("demo_open_pos", "rec", "rec_n", "rec_pct", "rec_pnl")
    for key in keys:
        note = db._info(key)
        assert note.count("<span class='do'><i>") == 2 and "Для угоди:" not in note, key
        assert "ризик-нейтральн" not in note and "порада" not in note and "відхилено" not in note, key  # rule 5
        assert len(db.HELP[key][1]) <= RULE3_WHAT_MAX, key
    # the H1 numbers quoted in the notes are the ones of the block's caveat (the verification report of 18.10)
    assert "−0.59 %" in db.REC_CAVEAT and "n = 27" in db.REC_CAVEAT
    assert "<i>Більше 27 (стільки в тесті H1)</i>" in db._info("rec_n") and "−0.59 %" in db._info("rec_n")
    assert not any(ch.isdigit() for ch in db.ACT["rec_n"][0] + db.ACT["rec_n"][1])  # no sample threshold in the code
    assert "<i>Нижче 0 (червоне)</i>" in db._info("rec_pct") and "<i>Вище 0 (зелене)</i>" in db._info("rec_pct")
    # the red / green edge of the «Середнє, % спота» and «P&L разом» tiles is exactly 0
    assert db._signed_cls(-0.01) == "bad" and db._signed_cls(0.01) == "ok" and db._signed_cls(0.0) == ""
    # the tiles of the block carry these notes
    rows = [{"source": "method", "status": "settled", "pnl_usd": -5.0, "pnl_pct_spot": -0.01, "r_worst_case": -0.5}]
    page = db.block_rec_paper(rows)
    for key in ("rec_n", "rec_pct", "rec_pnl"):
        assert db._info(key) in page, key


def test_journal_open_table_and_plan_notes_are_instructions_with_thresholds_from_the_code():
    """Item 277 (docs/design/PANEL.md rules 3 and 5): «Відкриті зараз», «Угоди» and the plan tiles say what to do when
    low or high; $100 is rule 1 (RULES_DEPOSIT x RULES_RISK_PCT %), 30 closed trades is JR_SMALL_SAMPLE, 30 plans with
    R is PLAN_MIN_N (the «Замало планів» note); the win share and the exits have no threshold in the code."""
    from tradedesk.analytics import journal

    assert db.RULES_DEPOSIT * db.RULES_RISK_PCT / 100 == 100
    assert db.JR_SMALL_SAMPLE == journal.SMALL_SAMPLE == 30
    assert db.PLAN_MIN_N == 30
    keys = ("j_open", "j_table", "plan_exits", "plan_n", "plan_win")
    for key in keys:
        note = db._info(key)
        assert note.count("<span class='do'><i>") == 2 and "Для угоди:" not in note, key
        assert "ризик-нейтральн" not in note and "порада" not in note and "відхилено" not in note, key  # rule 5
        assert len(db.HELP[key][1]) <= RULE3_WHAT_MAX, key
    assert "≤ $100 (правило 1)" in db._info("j_open")
    assert f"<i>До {db.JR_SMALL_SAMPLE} закритих угод</i>" in db._info("j_table")
    assert f"<i>Менше {db.PLAN_MIN_N} планів з R</i>" in db._info("plan_n")
    assert f"<i>Від {db.PLAN_MIN_N} планів з R</i>" in db._info("plan_n")
    for key in ("plan_win", "plan_exits"):  # no threshold in the code, so none here (the 0 of R is the tile's edge)
        assert not any(ch.isdigit() for ch in "".join(db.ACT[key]).replace("вище 0", "").replace("нижче 0", "")), key
    # the plan tiles carry these notes, and «Замало планів» names the same 30
    rows = [{"verdict": "enter", "status": "resolved", "outcome": "stop", "r_result": -1.0}]
    page = db.block_trade_plans(rows)
    for key in ("plan_n", "plan_win", "plan_exits"):
        assert db._info(key) in page, key
    assert f"потрібно ≥ {db.PLAN_MIN_N}" in page and "Замало планів" not in db._info("plan_n")


def test_last_journal_notes_are_instructions_with_thresholds_from_the_code():
    """Item 278 (docs/design/PANEL.md rules 3 and 5): «За джерелом», R, the paper «Середній R (від найгіршого)» and
    «У плюсі», the plans block and «Проти 0» say what to do when low or high; 30 trades is JR_SMALL_SAMPLE, 30 plans
    with R is PLAN_MIN_N, 95 % is plan_stats' t-interval, 0 is the edge of _signed_cls; the paper win share has no
    threshold in the code. The «what it is» line of rules_pre fits RULE3_WHAT_MAX and names rule 1 / 8 constants."""
    from tradedesk.analytics import journal

    assert db.JR_SMALL_SAMPLE == journal.SMALL_SAMPLE == db.PLAN_MIN_N == 30
    for key in ("sources", "r", "rec_r_worst", "rec_win", "plans", "rules_pre"):
        note = db._info(key)
        assert note.count("<span class='do'><i>") == 2 and "Для угоди:" not in note, key
        assert "ризик-нейтральн" not in note and "порада" not in note and "відхилено" not in note, key  # rule 5
        assert len(db.HELP[key][1]) <= RULE3_WHAT_MAX, key
    assert f"<i>До {db.JR_SMALL_SAMPLE} закритих угод у джерела</i>" in db._info("sources")
    assert f"<i>Від {db.JR_SMALL_SAMPLE}, а «Середнє» нижче 0 (червоне)</i>" in db._info("sources")
    assert f"до {db.JR_SMALL_SAMPLE} угод з R" in db._info("r")
    assert f"до {db.PLAN_MIN_N} планів з R" in db._info("plans") and "<i>95 % ДІ вище 0</i>" in db._info("plans")
    assert "<i>Нижче 0 (−1 — втрачено весь ризик)</i>" in db._info("rec_r_worst")
    assert not any(ch.isdigit() for ch in "".join(db.ACT["rec_win"]))  # no threshold in the code, so none here
    # rules_pre: 1 % is rule 1 and rule 8's premium, «< 1 добу» / «1–3» are rule 8's 24 h / 72 h
    assert db.RULES_RISK_PCT == db.RULES_PREMIUM_PCT == 1.0
    assert db.RULES_BUY_BAN_HOURS == 24 and db.RULES_BUY_COND_HOURS == 72
    assert "≤ 1 % депозиту" in db.HELP["rules_pre"][1] and "за 1–3 — з 8а–8в" in db.HELP["rules_pre"][1]
    # the red edge of «Середнє» in the sources table is _signed_cls (exactly below 0)
    groups = {"bybit": [{"status": "closed", "pnl": -5.0, "closed_ts": 1.0, "outcome": "loss"}]}
    assert "class='num bad'" in db.block_journal_sources(groups)
    # the tiles and the folds carry these notes
    rows = [{"source": "method", "status": "settled", "pnl_usd": -5.0, "pnl_pct_spot": -0.01, "r_worst_case": -0.5}]
    page = db.block_rec_paper(rows)
    for key in ("rec_win", "rec_r_worst", "r"):
        assert db._info(key) in page, key
    plans = db.block_trade_plans([{"verdict": "enter", "status": "resolved", "outcome": "stop", "r_result": -1.0}])
    assert db._info("plans") in plans and db._info("r") in plans
    assert db._info("sources") in db._fold("За джерелом", "sources", "", "")


def test_journal_page_says_not_advice_once_at_the_bottom(tmp_path):
    """Item 262 (docs/design/PANEL.md rule 5): «не порада» was in the rules tile, the R-curve block and the forecast
    note as well as in the page's caveat; now only the caveat at the bottom says it."""
    import re

    pages = _all_tab_pages(tmp_path)
    tips = re.compile(r"<span class='tip' role='tooltip'>.*?</span></span>", re.S)
    for name in ("journal", "journal empty"):
        body = tips.sub("", pages[name])
        hits = [m.start() for m in re.finditer(r"(?i)не (інвестиційна )?порад", body)]
        assert len(hits) == 1 and hits[0] > body.index("<b>Застереження</b>"), (name, len(hits))


def test_options_pros_and_cons_for_buyer_and_seller():
    snap, asof = _snap()
    page = db.render_options(snap, None, asof + 300, db.parse_options_query(""))
    assert "За і проти цієї угоди" in page and "class='pcsum'" in page
    assert "Для прибутку BTC має пройти щонайменше" in page
    assert "Час забирає" in page and "сплаченої премії щодня" in page
    sell = db.render_options(snap, None, asof + 300, db.parse_options_query("s=short_strangle"))
    assert "Збиток необмежений" in sell and "Час працює на тебе" in sell
    assert "class='tile t-bad'" in sell  # unbounded max loss


def test_position_pros_cons_risk_fit_and_required_move():
    fit_ok = {"unbounded": False, "fits": True, "loss": 80.0, "budget": 100.0, "qmax": 0.2}
    fit_big = {"unbounded": False, "fits": False, "loss": 300.0, "budget": 100.0, "qmax": 0.03}
    legs = [{"kind": "call", "side": "long", "strike": 100.0, "size": 1.0, "entry_premium": 5.0}]
    G = {"delta": 0.5, "gamma": 0.0, "vega": 1.0, "theta": -0.5}
    ext = {"max_loss": -5.0, "max_profit": None}
    near = db.position_pros_cons(legs, 100.0, 30 / 365, 0.5, -5.0, [105.0], G, ext, fit_ok, {})
    assert near[0][0] == "good" and near[1][0] == "good"  # 5 % needed vs 1σ ≈ 14 %
    assert near[2][0] == "bad" and "10.0 % сплаченої премії щодня" in near[2][1]
    far = db.position_pros_cons(legs, 100.0, 30 / 365, 0.5, -5.0, [130.0], G, ext, fit_big, {})
    assert far[0][0] == "bad" and "під нього — до 0.03 BTC" in far[0][1]
    assert far[1][0] == "bad"  # 30 % needed vs ≈ 14 %


# ---------------------------------------------------------------- «Радар» tab (the snapshot's radar section)

# archive rows of 11.10 and 18.10, daily DVOL and Binance closes, fetched 2026-10-22 from this server (see test_radar.py)
RADAR_INPUTS = Path(__file__).resolve().parent / "fixtures" / "radar_snapshot_inputs_2026-10-22.json"
AT_1810 = datetime(2026, 10, 18, 21, tzinfo=UTC)  # 18.10 is the newest due archive day


def _radar_section(at: datetime, keep: set[str] | None = None) -> dict:
    """The snapshot's `radar` section as `collector.assistant_snapshot.build_radar` writes it, from the real inputs;
    `keep` limits the archive rows to these days. JSON round trip, as the dashboard reads it from the file."""
    from tradedesk.analytics.macro_calendar import build_macro_calendar
    from tradedesk.analytics.radar import METHOD, radar_view
    from tradedesk.tools.macro import _load_seed

    d = json.loads(RADAR_INPUTS.read_text())
    ms = at.timestamp() * 1000
    events = build_macro_calendar([], _load_seed(), at, 400)["events"]
    assets = {}
    for asset in ("BTC", "ETH"):
        rows = [r for r in d["rows"][asset].values() if keep is None or r["day"] in keep]
        dvol = [tuple(x) for x in d["dvol"][asset] if x[0] <= ms]
        closes = [tuple(x) for x in d["closes"][asset] if x[0] <= ms]
        assets[asset] = radar_view(asset, rows, dvol, closes, events, at)
    sec = {"ok": True, "data": {"method": METHOD, "event_kinds": [], "assets": assets}, "missing": [], "warnings": []}
    return json.loads(json.dumps(sec))


def _radar_snap(at: datetime = AT_1810, keep: set[str] | None = None) -> tuple[dict, float]:
    snap, _ = _snap()
    snap["sections"]["radar"] = _radar_section(at, keep)
    snap["asof_utc"] = at.strftime("%Y-%m-%dT%H:%M:%SZ")
    return snap, at.timestamp()


def test_radar_tab_renders_the_real_section():
    snap, t = _radar_snap()
    v = snap["sections"]["radar"]["data"]["assets"]["BTC"]
    assert v["missing"] == []
    page = db.render_radar(snap, None, t + 300, db.parse_radar_query("asset=BTC"))
    for text in (
        "aria-current=page>Радар",
        "href='/radar?asset=BTC' aria-current=page>BTC",
        "href='/radar?asset=ETH'>ETH",
        "1 · Ціна",
        "2 · ATM IV за строками",
        "3 · IV Rank за рік",
        "4 · IV проти реального руху",
        "5 · Скью 25Δ · 30 днів",
        "Усмішка на 30 днів",
        "6 · Форвардна вола між експіраціями і події",
        "81 093",  # the card's «Підсумки 18.10»
        "83 565",
        db._pc(v["price"]["change"] * 100),
        "<span class='chip ev'>гарячий тиждень</span> <b class='num'>30.10–06.11</b>: 42.1 %",  # the US midterms window
        "Не інвестиційна порада",
        "відхилено (H1)",
        "5 хв тому",
    ):
        assert text in page, text
    for k in ("7", "30", "90", "180"):
        assert f"{v['atm']['now'][k] * 100:.1f} %" in page and f"{v['atm']['week'][k] * 100:.1f} %" in page, k
    assert db._dvp(v["atm"]["change"]["7"]) in page
    assert f"{v['iv_rank']['now']['rank'] * 100:.1f} %" in page and f"{v['iv_rank']['week']['rank'] * 100:.1f} %" in page
    assert db._lvp(v["skew"]["now"]["put_skew_25"]) in page and db._dvp(v["skew"]["change"]["put_skew_25"]) in page
    assert db._lvp(v["skew"]["now"]["rr_25"]).startswith("−")  # RR < 0: puts over calls
    far = [w for w in v["forward_vol"]["windows"] if w["to_days"] > db.RADAR_FWD_DAYS]
    assert (
        far and f"не показано, як у макеті: {len(far)}." in page and db._dd(far[0]["from_utc"]) + "–" not in page
    )  # the mock-up's horizon
    # the forward-vol chart: three one-day windows grey, the midterms week amber, the events as labelled lines
    assert page.count("fill:var(--line);stroke:var(--mut)") == 3 and page.count("fill:var(--warn);stroke:var(--warn)") == 1
    assert ">Вибори 03.11</text>" in page and ">FOMC 28.10</text>" in page and ">25.12</text>" in page
    assert db._vp(v["iv_vs_rv"]["rv30"]) in page and db._dvp(v["iv_vs_rv"]["premium_rv30"]) in page
    assert f"<td class='r num'>{v['smile']['now']['10P'] * 100:.1f}</td>" in page
    hot = [w for w in v["forward_vol"]["windows"] if w["hot"]]
    assert len(hot) == 1 and _between(page, "6 · Форвардна вола", "</section>").count("chip ev'>гарячий тиждень</span>") == 1
    assert [e["kind"] for e in hot[0]["events"]] == ["election"] and db._e(db._clean(hot[0]["events"][0]["title"], 60)) in page
    assert page.count("<svg") == 6  # year price, ATM term, IV Rank dial, year DVOL, smile, forward vol (skew history: 2 days)
    assert "Історії скью ще мало: 2 дн. в архіві поверхні" in page
    assert "Блок не вдалося" not in page and "немає даних" not in page and "<script" not in page
    eth = db.render_radar(snap, None, t + 300, db.parse_radar_query("asset=eth"))
    e = snap["sections"]["radar"]["data"]["assets"]["ETH"]
    assert "2 363" in eth and "href='/radar?asset=ETH' aria-current=page>ETH" in eth
    assert f"{e['atm']['now']['7'] * 100:.1f} %" in eth  # the card's front inversion: 52.0 %
    assert "href='/radar'" in db.render_brief(snap, None, t)  # the tab is in the shared nav


def _between(page: str, start: str, end: str) -> str:
    i = page.index(start)
    return page[i : page.index(end, i)]


def test_radar_tab_situation_and_deal_blocks_on_the_real_section():
    snap, t = _radar_snap()
    v = snap["sections"]["radar"]["data"]["assets"]["BTC"]
    page = db.render_radar(snap, None, t + 300, db.parse_radar_query("asset=BTC"))
    # «Поточна ситуація» comes first, «Що це означає для угод» last
    assert page.index("Поточна ситуація") < page.index("1 · Ціна") < page.index("Що це означає для угод")
    now = _between(page, "Поточна ситуація", "</section>")
    assert now.count("<li>") == 5
    for text in (
        "<span class='chip calm'>ціна</span><span>BTC −3.0 % за тиждень: 81 093 проти 83 565 (18.10 проти 11.10, 19:00 UTC).",
        "<span class='chip ev'>вола</span><span>IV змінилась по-різному: 7 дн +1.9 вп, 30 дн +1.6 вп, 90 дн −0.3 вп",
        "структура висхідна: 7 днів нижче 30 на 2.9 вп.",
        f"<span class='chip opp'>IV Rank</span><span>IV Rank {v['iv_rank']['now']['rank'] * 100:.1f} % (тиждень тому "
        f"{v['iv_rank']['week']['rank'] * 100:.1f} %)",
        "річного діапазону DVOL 33.6–82.6 % (DVOL 18.10)",
        "<span class='chip risk'>скью</span><span>Put skew 2.2 вп → 2.6 вп, RR −2.4 вп → −3.7 вп: захист від падіння подорожчав",
        "<span class='chip ev'>події</span><span>Найдорожчий тиждень — 30.10–06.11: форвардна вола 42.1 % проти медіани 36.5 %; "
        "на нього припадає: US midterm elections 2026 (election day) 03.11",
    ):
        assert text in now, text
    deal = _between(page, "Що це означає для угод", "</section>")
    call = db._b76(v["price"]["now"], v["price"]["now"], 30 / 365, v["atm"]["now"]["30"], True)
    for text in (
        "<b>Опціони дешеві відносно року</b> (IV Rank 10.7 %), але це не сигнал купувати",
        "Куплена волатильність з хеджем у нас програвала (−1.18 % спота за угоду [−1.81; −0.48])",
        "опціони <b>не дешеві</b>: IV 30 днів 37.0 % проти реалізованої 31.6 % за 30 днів",
        "Ринок закладає підвищений рух на <b>30.10–06.11</b> (US midterm elections 2026 (election day))",
        "Захист від падіння подорожчав за тиждень (put skew +0.5 вп, RR −1.4 вп): пути дорожчають відносно ATM",
        "Правило макета, нами не перевірено.",
        f"коштує ≈ {db._usd(call)} за 1 BTC",
        f"тож $100 — це ≈ {db._nf(100 / call, 3)} BTC",
    ):
        assert text in deal, text
    # the page-wide caveat (rules not signals, H1 rejected, risk-neutral) is once at the bottom (docs/design/PANEL.md rule 5)
    caveat = page[page.index("<b>Застереження</b>") :]
    assert "відхилено (H1)" in caveat and "ризик-нейтральні" in caveat and "Не інвестиційна порада" in caveat
    assert "H1" not in deal and "ризик-нейтральн" not in deal
    assert "Фронт дорожчий за місяць" not in deal  # BTC's front is upward-sloping on 18.10
    assert "пут-спред дешевший за голий пут" not in deal and "+1.43" not in deal  # review 22.10, p. 1-2
    eth = db.render_radar(snap, None, t + 300, db.parse_radar_query("asset=ETH"))
    now = _between(eth, "Поточна ситуація", "</section>")
    assert "<span class='chip risk'>вола</span>" in now and "інверсія фронту: 7 днів дорожчі за 30" in now
    assert "Жоден тиждень до 100 днів не виділяється" in now and "ETH −6.6 % за тиждень" in now
    deal = _between(eth, "Що це означає для угод", "</section>")
    assert "Фронт дорожчий за місяць (7 днів 52.0 %" in deal and "Ринок закладає підвищений рух" not in deal
    assert "лот 0.01 BTC" not in deal and " ETH. Спред" in deal


def test_radar_deal_quotes_h2_only_in_the_tested_percentile_regime():
    """Review 22.10, p. 1: H2 tested the DVOL 365-day percentile ≥ 0.80, not IV Rank > 0.6."""
    snap, t = _radar_snap()
    now = snap["sections"]["radar"]["data"]["assets"]["BTC"]["iv_rank"]["now"]
    pages = {}
    for p in (0.75, 0.85, None):
        now["rank"], now["percentile"] = 0.7, p
        page = db.render_radar(snap, None, t + 300, db.parse_radar_query("asset=BTC"))
        pages[p] = _between(page, "Що це означає для угод", "</section>")
    hi = pages[0.85]
    assert "(IV Rank 70.0 %, перцентиль DVOL 85 % за рік)" in hi and "«перцентиль DVOL ≥ 80 % за рік»" in hi
    assert "+1.43 % спота [−0.13; +3.45], але це описово (n = 16" in hi and "+0.09 % [−0.49; +0.88]" in hi
    for p, shown in ((0.75, "75 %"), (None, "—")):
        d = pages[p]
        assert "+1.43" not in d and "n = 16" not in d, p
        assert "(IV Rank 70.0 %), але перевірений режим (перцентиль DVOL ≥ 80 % за рік) не настав" in d, p
        assert f"зараз перцентиль {shown}. Загалом продаж ATM-стреддлу" in d and "+0.09 % [−0.49; +0.88]" in d, p


def test_radar_situation_range_needs_both_ends_and_fwd_chart_survives_past_windows():
    """Review 22.10, p. 4-5: a null DVOL max drops the range; windows ending at or before the row's day draw nothing."""
    snap, _ = _radar_snap()
    a = snap["sections"]["radar"]["data"]["assets"]["BTC"]
    a["iv_rank"]["now"]["max"] = None
    line = next(t for _, lab, t in db.radar_situation(a, "BTC") if lab == "IV Rank")
    assert "річного діапазону DVOL (DVOL 18.10)" in line and "–0.0 %" not in line
    assert db.fwd_vol_svg([{"fwd": 0.4, "to_days": 0.0, "days": 7.0}, {"fwd": 0.4, "to_days": -3.0, "days": 7.0}]) == ""


def test_radar_tab_situation_and_deal_blocks_with_null_fields():
    snap, t = _radar_snap(keep={"2026-10-18"})  # no row a week earlier
    page = db.render_radar(snap, None, t + 60)
    now = _between(page, "Поточна ситуація", "</section>")
    assert "BTC 81 093 (18.10, 19:00 UTC); порівняти з тижнем тому нема з чим." in now
    assert "IV змінилась" not in now and "Структура висхідна: 7 днів нижче 30" in now
    assert "Put skew — → 2.6 вп, RR — → −3.7 вп: порівняти з тижнем тому нема з чим." in now
    assert "Захист від падіння подорожчав" not in _between(page, "Що це означає для угод", "</section>")
    empty, t = _radar_snap(keep=set())  # the archive job is off: only DVOL-based fields
    page = db.render_radar(empty, None, t + 60)
    now = _between(page, "Поточна ситуація", "</section>")
    assert now.count("<li>") == 1 and "IV Rank" in now
    deal = _between(page, "Що це означає для угод", "</section>")
    assert "IV Rank" in deal and "правилом 8: ризик" not in deal and "Відносно реального руху" not in deal
    a = empty["sections"]["radar"]["data"]["assets"]["BTC"]
    for k in list(a):
        a[k] = None
    page = db.render_radar(empty, None, t + 60)
    assert "Поточну ситуацію скласти нема з чого" in page and "Даних для висновків у секції радару немає" in page
    assert "відхилено (H1)" in page and "Блок не вдалося" not in page
    # no radar section: neither block is drawn
    snap, asof = _snap()
    page = db.render_radar(snap, None, asof + 60)
    assert "Секції «радар» у знімку ще немає" in page and "Поточна ситуація" not in page and "Що це означає для угод" not in page


def test_radar_tab_shows_each_blocks_own_week_dates():
    """Card review 22.10, p. 4: the surface compares archive rows, IV Rank daily DVOL closes; the dates differ."""
    at = datetime(2026, 10, 21, 19, 30, tzinfo=UTC)  # newest due day 20.10 -> the 18.10 row is «now»; DVOL runs to 21.10
    snap, t = _radar_snap(at)
    v = snap["sections"]["radar"]["data"]["assets"]["BTC"]
    assert (v["surface"]["now_day"], v["surface"]["week_day"]) == ("2026-10-18", "2026-10-11")
    assert (v["iv_rank"]["now"]["day"], v["iv_rank"]["week"]["day"]) == ("2026-10-21", "2026-10-14")
    page = db.render_radar(snap, None, t + 60)
    assert "<b>18.10</b> 19:00 UTC проти <b>11.10</b>" in page and "(денний DVOL): <b>21.10</b> проти <b>14.10</b>" in page
    assert "DVOL 21.10: IV Rank" in page and "Тиждень тому (DVOL 14.10, пунктир)" in page
    assert "Зараз · 18.10" in page and "Тиждень тому · 11.10" in page and "(18.10, 19:00 UTC), тиждень тому" in page


def test_radar_tab_null_fields_show_their_reasons():
    snap, t = _radar_snap(keep={"2026-10-18"})  # no row a week earlier
    page = db.render_radar(snap, None, t + 60)
    assert "немає даних «поверхня тиждень тому»: no radar archive row for 2026-10-11" in page
    assert "81 093" in page and "Блок не вдалося" not in page and page.endswith("</body></html>")
    empty, t = _radar_snap(keep=set())  # the archive job is off
    page = db.render_radar(empty, None, t + 60)
    assert "Архіву поверхні BTC ще немає" in page and "немає даних «поверхня зараз»: no radar archive row from" in page
    assert "Ціни з архіву поверхні немає" in page and "Форвардної воли немає" in page
    assert page.count("<svg") == 3  # the IV Rank dial and the year DVOL and price charts do not need the archive
    assert "Історії скью ще немає" in page and "немає даних «скью за рік»: no radar archive skew from" in page
    sec = empty["sections"]["radar"]
    sec["missing"] = [
        {"field": "radar:ohlcv:BTC", "provider": "ccxt:binance", "reason": "error", "detail": "btc timeout"},
        {"field": "radar:ohlcv:ETH", "provider": "ccxt:binance", "reason": "error", "detail": "eth timeout"},
        {"field": "radar:events_seed", "provider": "tradedesk", "reason": "data_unavailable", "detail": "no seed"},
    ]
    sec["data"]["assets"]["BTC"]["iv_vs_rv"] = {"iv30": None, "rv30": None, "rv7": None}
    page = db.render_radar(empty, None, t + 60)
    assert "btc timeout" in page and "no seed" in page and "eth timeout" not in page
    assert "Ні IV, ні реалізованої волатильності в знімку немає" in page


def test_radar_tab_missing_section_snapshot_and_malformed(tmp_path, monkeypatch):
    snap, asof = _snap()  # the 20.10 fixture predates the radar section
    page = db.render_radar(snap, None, asof + 60)
    assert "Секції «радар» у знімку ще немає" in page and "aria-current=page>Радар" in page
    monkeypatch.setattr(db, "SNAPSHOT_PATH", tmp_path / "none.json")
    assert "Знімка асистента ще немає" in db.radar_page("asset=ETH", now=asof)
    monkeypatch.setattr(db, "SNAPSHOT_PATH", SNAP_FIXTURE)
    page = db.radar_page("")
    assert "querySelectorAll('.info')" in page and page.endswith("</body></html>")
    snap["sections"]["radar"] = {"ok": False, "data": None, "missing": [{"detail": "radar: KeyError: x"}], "warnings": []}
    page = db.render_radar(snap, None, asof + 60)
    assert "Даних BTC у секції радару немає" in page and "radar: KeyError: x" in page
    snap["sections"]["radar"] = {
        "ok": True,
        "data": {
            "assets": {
                "BTC": {
                    "surface": [],
                    "price": "x",
                    "atm": {"now": {"7": "a", "30": float("nan")}, "week": None},
                    "iv_rank": {"now": {"rank": 5}, "week": 3},
                    "iv_vs_rv": {"iv30": True, "rv30": -1},
                    "skew": {"now": [], "week": {"rr_25": "z"}},
                    "smile": {"now": {"ATM": 0.4}},
                    "forward_vol": {"windows": [1, None, {"fwd": "x", "events": [5, {"ts_utc": "bad"}]}], "median_weekly": "m"},
                    "missing": "z",
                }
            }
        },
        "missing": {"x": 1},
    }
    page = db.render_radar(snap, None, asof + 60)
    assert "1 · Ціна" in page and page.endswith("</body></html>") and "Знімок не вдалося показати" not in page
    assert "Поточна ситуація" in page and "Що це означає для угод" in page
    assert db.parse_radar_query("asset=eth") == {"asset": "ETH"}
    assert db.parse_radar_query("asset=%3Cx%3E") == {"asset": "BTC"} and db.parse_radar_query("") == {"asset": "BTC"}


def _full_year(asset: str = "BTC") -> dict:
    """`year_series` of a backfilled year: the real 11.10 / 18.10 archive rows alternating over 365 days, the real DVOL
    and Binance closes (JSON round trip, as the dashboard reads it)."""
    from tradedesk.analytics.radar import year_series

    d = json.loads(RADAR_INPUTS.read_text())
    src = [d["rows"][asset]["2026-10-11"], d["rows"][asset]["2026-10-18"]]
    end = datetime(2026, 10, 18, tzinfo=UTC)
    rows = [dict(src[(i + 1) % 2], day=(end - timedelta(days=i)).strftime("%Y-%m-%d")) for i in range(365)]
    ms = AT_1810.timestamp() * 1000
    dvol = [tuple(x) for x in d["dvol"][asset] if x[0] <= ms]
    closes = [tuple(x) for x in d["closes"][asset] if x[0] <= ms]
    return json.loads(json.dumps(year_series(rows, dvol, closes, AT_1810, lambda f, r: None)))


def test_radar_year_charts_on_a_backfilled_year():
    snap, t = _radar_snap()
    a = snap["sections"]["radar"]["data"]["assets"]["BTC"]
    a["year"] = _full_year()
    page = db.render_radar(snap, None, t + 60)
    price = _between(page, "1 · Ціна", "</section>")
    assert price.count("<svg") == 1 and 'aria-label="BTC: ціна за рік"' in price
    assert "Ціна за рік: денні закриття Binance BTC/USDT за днями UTC, 25.07.26–18.10.26, 86 з 365 днів" in price
    assert ">80k</text>" in price and ">сер</text>" in price  # price ticks and month labels
    rank = _between(page, "3 · IV Rank за рік", "</section>")
    assert rank.count("<svg") == 2 and 'aria-label="DVOL за рік"' in rank  # the dial and the year chart
    assert "DVOL за рік, 19.10.25–18.10.26: зараз 38.8 %, діапазон 33.6 % … 82.6 %" in rank and "з 365 днів" not in rank
    assert ">мін 33.6 %</text>" in rank and ">макс 82.6 %</text>" in rank and ">Rank 20 %</text>" in rank
    hist = _between(page, "Скью за рік", "</section>")
    assert hist.count("<svg") == 1 and hist.count("<path") == 2 and "медіана за 7 днів, вп" in hist
    assert "Архів поверхні 19.10.25–18.10.26, строк 30 днів" in hist and "з 365 днів" not in hist
    assert 'stroke:var(--mut)"/><text' in hist  # the zero line is drawn: RR is below zero
    assert page.count("<svg") == 7 and "Блок не вдалося" not in page and "немає даних" not in page


def test_radar_rolling_median_and_year_grid():
    N = None
    # from day 7 the 7-day window holds only 3.0, 2.0 (then 2.0, 9.0): fewer than 3 values
    assert db.rolling_median([1.0, N, 3.0, 2.0, N, N, N, N, N, 9.0], w=7, min_n=3) == [N, N, N, 2.0, 2.0, 2.0, 2.0, N, N, N]
    assert db.rolling_median([1.0, 4.0, 2.0, 8.0], w=3, min_n=2) == [None, 2.5, 2.0, 4.0]
    assert db._year_grid({"start": "2026-02-30", "values": [1]}, "values") is None  # not a date
    assert db._year_grid({"start": "2026-10-01", "values": "x"}, "values") is None
    start, (vals,) = db._year_grid({"start": "2026-10-01", "values": [1, "a", None, True, float("nan")] * 100}, "values")
    assert start.day == 1 and len(vals) == db.RADAR_YEAR_MAX_DAYS and vals[:5] == [1.0, None, None, None, None]
    assert db.year_svg(start, [([None, 1.0], "")], "x", db._vol_tick) == ""  # one point: no chart


def test_radar_year_charts_null_short_and_malformed():
    snap, t = _radar_snap()
    a = snap["sections"]["radar"]["data"]["assets"]["BTC"]
    a["year"] = None  # a snapshot from before this slice: blocks render as before
    page = db.render_radar(snap, None, t + 60)
    assert page.count("<svg") == 4 and "Історії скью ще немає" in page and "Блок не вдалося" not in page
    a["year"] = {
        "price": {"start": "2026-10-17", "values": [80000.0, None]},  # one point
        "dvol": {"start": "<b>x</b>", "values": [0.4, 0.5]},  # malformed start: no chart
        "skew": {"start": "2026-10-01", "put_skew_25": [0.02] * 25, "rr_25": "z"},
    }
    a["missing"] = [{"field": "year_dvol", "reason": "<script>x</script>"}]
    page = db.render_radar(snap, None, t + 60)
    assert page.count("<svg") == 4 and "Історії скью ще немає" in page and "Блок не вдалося" not in page
    assert "немає даних «DVOL за рік»: &lt;script&gt;x&lt;/script&gt;" in page and "<script" not in page and "<b>x" not in page
    a["year"]["skew"] = {"start": "2026-10-01", "put_skew_25": [0.02] * 10 + [None] * 20, "rr_25": [None] * 30}
    page = db.render_radar(snap, None, t + 60)
    assert "Історії скью ще мало: 10 дн. в архіві поверхні; графік — від 20 днів" in page


def test_radar_tab_escapes_hostile_strings_from_the_snapshot():
    snap, t = _radar_snap()
    sec = snap["sections"]["radar"]
    a = sec["data"]["assets"]["BTC"]
    hot = next(w for w in a["forward_vol"]["windows"] if w["hot"])
    hot["events"][0]["title"] = "<script>alert(1)</script>"
    a["forward_vol"]["windows"][0].update(fwd=None, reason="<img src=x onerror=alert(2)>", from_utc="<b>x</b>")
    a["missing"] = [{"field": "rv7", "reason": "<iframe src=//x.example>"}, {"field": "<svg onload=alert(3)>", "reason": "r"}]
    a["surface"]["week_day"] = "<u>w</u>"
    a["iv_rank"]["now"]["day"] = "<i>d</i>"
    sec["missing"] = [{"field": "radar:dvol:BTC", "detail": "<b>evil</b>"}]
    page = db.render_radar(snap, None, t + 60)
    for raw in ("<script", "<img", "<iframe", "<b>evil", "<b>x", "<u>w", "<i>d", "<svg onload"):
        assert raw not in page, raw
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page and "&lt;img src=x" in page and "&lt;iframe" in page
    assert "&lt;b&gt;evil" in page
    # the same title in the lead, «Поточна ситуація», «Що це означає для угод» and the chart's event notes, escaped each time
    assert page.count("&lt;script&gt;alert(1)&lt;/script&gt;") == 4 and ">Вибори 03.11</text>" in page
    hot["events"][0]["kind"] = "<x>"  # an unknown kind: the chart labels it with the (escaped) title
    page = db.render_radar(snap, None, t + 60)
    assert "&lt;script&gt;alert( 03.11</text>" in page and "<script" not in page  # cut to 14 characters


# ---------------------------------------------------------------- the owner's rules (stdlib copies of analytics.rules_check)


def _rules_rows() -> list[dict]:
    """Journal rows shaped as the imports and journal_add write them (tests/test_rules_check.py, by hand)."""
    import test_rules_check as trc

    rows = trc._day_stop_rows() + trc._option_rows()
    rows += [
        {**r, "id": 100 + r["id"], "opened_ts": r["opened_ts"] + 7 * 86400, "closed_ts": r["closed_ts"] and r["closed_ts"] + 7 * 86400}
        for r in trc._alt_rows()
    ]
    rows += [
        trc._t(201, "BTCUSDT", "long", trc.D + 30 * H, trc.D + 31 * H, 20.0, "[]", size=0.01, entry=80000.0, stop=79000.0, target=82000.0),
        trc._t(202, "BTCUSDT", "long", trc.D + 32 * H, trc.D + 33 * H, 50.0, "[]", size=0.2, entry=80000.0, stop=79000.0, target=81000.0),
    ]
    return rows


def _same(mine, ref) -> None:
    """Exact on everything but floats (approx): the copies do the same arithmetic in the same order."""
    if isinstance(ref, dict):
        assert isinstance(mine, dict) and mine.keys() == ref.keys()
        for k in ref:
            _same(mine[k], ref[k])
    elif isinstance(ref, list):
        assert isinstance(mine, list) and len(mine) == len(ref)
        for a, b in zip(mine, ref, strict=True):
            _same(a, b)
    elif isinstance(ref, float):
        assert mine == pytest.approx(ref, abs=1e-9)
    else:
        assert mine == ref


def test_rules_copies_match_the_analytics_reference():
    from tradedesk.analytics import rules_check as rc

    exp = datetime(2026, 11, 27, 8, tzinfo=UTC).timestamp()
    ctx = (  # rule 8 in the 1-3 day zone: spot, RV30, thesis, target
        (None, None, None, None),
        (83215.0, 0.35, "long vol into CPI", 90000.0),
        (83215.0, 0.20, "", 90000.0),
        (83215.0, 0.60, "x", None),
    )
    for strat in db.OPT_STRATEGIES:
        for qty in (0.01, 0.03, 0.1):
            _, legs = _legs(strat, qty)
            for dep in (10_000.0, 30_000.0, 0.0):
                for days in (37.46, 3.0, 2.0, 1.0, 0.5):
                    now = exp - days * 86400
                    for spot, rv, th, tg in ctx:
                        _same(
                            db.rules_pre_trade(legs, now, exp, dep, spot, rv, th, tg),
                            rc.pre_trade_option(legs, now_ts=now, expiry_ts=exp, deposit_usd=dep, spot=spot, rv=rv, thesis=th, target=tg),
                        )
            _same(db.rules_pre_trade(legs, exp, None), rc.pre_trade_option(legs, now_ts=exp, expiry_ts=None))
    for spot in (60000.0, 74090.0, 80000.0, 95000.0):  # breakeven moves on both sides, and past a breakeven
        _, legs = _legs("long_strangle", 0.1)
        assert db.rules_breakeven_move(legs, spot) == pytest.approx(rc.breakeven_move(legs, spot), abs=1e-12)
    for h in (0.0, 23.9, 24.0, 50.0, 72.0, 72.1):
        assert db.rules_buy_zone(h) == rc.buy_zone(h)
    for th, tg in (("a", 1.0), ("", 1.0), ("a", None), (None, None), ("a", 0.0)):
        assert db.rules_thesis_check(th, tg) == rc.thesis_check(th, tg)
    for side in ("long", "short", None):
        for stop in (None, 95.0, 100.0, 105.0):
            for tg in (None, 90.0, 100.0, 110.0):
                assert db.rules_wrong_side(side, 100.0, stop, tg) == rc.wrong_side(side, 100.0, stop, tg), (side, stop, tg)
    assert db.RULES_IMPORT_THESIS_PLACEHOLDER == rc.IMPORT_THESIS_PLACEHOLDER
    for th in ("імпорт з Bybit: теза не записана", "CPI: up", "", None, 5):
        for tags in (["bybit", "import", "option"], ["option"], []):
            assert db.rules_owner_thesis(th, tags) == rc.owner_thesis(th, tags), (th, tags)
    for side in ("long", "short", None, "buy"):  # rule 7, one recorded stop move, and a trade's moves
        for old in (None, 0.0, 95.0, 100.0, float("nan"), True):
            for new in (None, 90.0, 100.0, 105.0):
                assert db.rules_stop_move_status(side, old, new) == rc.stop_move_status(side, old, new), (side, old, new)
        for ms in (
            None,
            [],
            "[]",
            [{"old_stop": 100.0, "new_stop": 90.0}],
            [{"old_stop": None, "new_stop": 90.0}, 5],
            [{"old_stop": 100.0, "new_stop": 95.0}, {"old_stop": 95.0, "new_stop": 90.0}],  # the first from the journal's stop
        ):
            for entry in (None, 0.0, 95.0, 100.0, 105.0, float("nan")):  # the journal stop 100 on either side of the entry
                for opt in (False, True):
                    assert db.rules_stop_moves_status(side, ms, entry, opt) == rc.stop_moves_status(side, ms, entry=entry, option=opt), (
                        side,
                        ms,
                        entry,
                        opt,
                    )
                if isinstance(ms, list) and side in ("long", "short"):
                    ds = [m for m in ms if isinstance(m, dict)]
                    assert db.rules_stop_move_statuses(side, ds, entry) == rc.stop_move_statuses(side, ds, entry), (side, ms, entry)
    import test_rules_check as trc

    rows = _rules_rows()
    now = datetime(2025, 10, 25, tzinfo=UTC).timestamp()
    hip3 = [
        {**r, "id": 400 + r["id"], "opened_ts": r["opened_ts"] + 14 * 86400, "closed_ts": r["closed_ts"] + 14 * 86400}
        for r in trc._hip3_rows()
    ]
    own = trc._t(
        501, "BTC-17OCT25-110000-C", "long", trc.D + 5 * 86400 + 8 * H, trc.D + 6 * 86400, 5.0, '["option"]', size=0.1, entry=500.0
    )
    imp = {**own, "tags": trc.BYBIT_OPT, "target": 115000.0}
    rule8 = [
        trc._odte_row(),
        {**own, "thesis": "CPI: up past 112k", "target": 115000.0},
        {**own, "id": 502, "thesis": "no target"},
        {**imp, "id": 503, "thesis": "імпорт з Bybit: теза не записана"},  # the importer's placeholder: no thesis
        {**imp, "id": 504, "thesis": "CPI: up past 112k"},  # the owner's thesis written later on an import
    ]
    for dep in (10_000.0, 5_000.0):
        for rs in (
            rows,
            rows + hip3,
            rows + rule8,
            rows + trc._wrong_side_rows(),
            trc._pause_rows(),
            trc._alt_notional_rows(),
            trc._alt_notional_lower_rows(),
            trc._alt_notional_bound_rows(),
            trc._alt_notional_rows() + [{**r, "id": 600 + r["id"]} for r in trc._alt_notional_lower_rows()],
            trc._averaging_rows(),  # rules 6 and 7, apart from RULES
            rows + [{**r, "id": 700 + r["id"], "thesis": "funding skew" if r["id"] % 2 else None} for r in trc._averaging_rows()],
            trc._stop_move_rows(),  # rule 7's stop half (moves recorded by /movestop)
            rows + [{**r, "id": 800 + r["id"]} for r in trc._stop_move_rows()],
        ):
            _same(db.rules_trade_checks(rs, now, dep), rc.trade_checks(rs, now_ts=now, deposit_usd=dep))
            _same(db.rules_weekly(rs, now, dep), rc.weekly_violations(rs, now_ts=now, deposit_usd=dep))
            _same(db.rules_day_stops(rs, dep), rc.day_stops(rs, deposit_usd=dep))
            _same(db.rules_pauses(rs, dep), rc.pauses(rs, deposit_usd=dep))
            _same(db.rules_compliance(rs, now, dep), rc.compliance_summary(rs, now_ts=now, deposit_usd=dep))
    at_now, rs = trc._at_now_rows()  # an alt long opened at now_ts itself
    _same(db.rules_trade_checks(rs, at_now), rc.trade_checks(rs, now_ts=at_now))
    _same(db.rules_compliance(rs, at_now), rc.compliance_summary(rs, now_ts=at_now))
    _same(db.rules_compliance([], now), rc.compliance_summary([], now_ts=now))
    assert db.RULES_MIN_CHECKED == rc.MIN_CHECKED
    assert db.RULES_ALT_NOTIONAL_DEPOSITS == rc.ALT_NOTIONAL_DEPOSITS and db.RULES_NUMS == rc.RULES
    assert (db.RULES_BIG_LOSS_PCT, db.RULES_PAUSE_HOURS) == (rc.BIG_LOSS_PCT, rc.PAUSE_HOURS)
    assert any(c["pause"] for c in db.rules_trade_checks(trc._pause_rows(), now))  # the pause rows do reach a pause
    assert len(db.rules_weekly(rows, now)) == 3 and db.rules_weekly([], now) == []
    assert db.rules_is_hip3("xyz:TSLA") and not db.rules_is_hip3("SOL/USDT:USDT")
    for sym in (
        "BTC-31OCT26-90000-C",
        "ETH-3OCT25-4000-P-USDT",
        "BTC-31FEB26-1-C",
        "SOL/USDT:USDT",
        "1000PEPEUSDT",
        "kPEPE",
        "KPEPE",
        "PEPE2USDT",
        "KAVAUSDT",
        "1INCHUSDT",
        "1MBABYDOGEUSDT",
        "10000SATSUSDT",
        "SHIB1000USDT",
        "PUMPFUNUSDT",
        "SOL-PERP",
        "HYPE",
        "xyz:TSLA",
        None,
    ):
        assert db.rules_option_expiry_ts(sym) == rc.option_expiry_ts(sym) and db.rules_base_asset(sym) == rc.base_asset(sym), sym


def test_options_tab_shows_the_owners_rules_for_the_structure():
    snap, asof = _snap()
    page = db.render_options(snap, None, asof + 300, db.parse_options_query(""))
    rules = _between(page, "Правила власника перед угодою", "</section>")
    # 0.1 BTC of the 25Δ strangle: $291 paid, also the max loss; 37.5 days to the 27.11 expiry
    for text in (
        "Ризик ≤ 1 % депозиту ($100)",
        "Макс. збиток на експірацію $291 — у 2.9 раза більше за ліміт.",
        "Премія ≤ 1 % депозиту ($100)",
        "Платиш $291 — у 2.9 раза більше за ліміт.",
        "Час до експірації: &lt; 24 год — ні; 1–3 доби — з умовами",
        "<span class='chip opp'>виконано</span></td><td>До експірації 37.5 дн. Понад 3 доби — лише ліміт премії.",
    ):
        assert text in rules, text
    assert "8а · Теза" not in rules  # the three checks only show in the 1-3 day zone
    assert rules.count("<span class='chip risk'>порушено</span>") == 2
    # 0.03 BTC fits; a $30 000 deposit lifts both limits to $300
    small = _between(db.render_options(snap, None, asof + 300, db.parse_options_query("qty=0.03")), "Правила власника", "</section>")
    assert "chip risk" not in small and small.count("chip opp") == 3 and "Платиш $87." in small
    assert "Премія ≤ 1 % депозиту ($300)" in db.render_options(snap, None, asof + 300, db.parse_options_query("dep=30000"))
    # a sale: unbounded loss breaks rule 1, rule 8 does not apply
    sale = _between(db.render_options(snap, None, asof + 300, db.parse_options_query("s=short_strangle")), "Правила власника", "</section>")
    assert "Збиток на експірацію необмежений" in sale and sale.count("<span class='chip calm'>не стосується</span>") == 2
    # under 24 h before the expiry buying is against rule 8 whatever the reasons
    odte = db.render_options(snap, None, datetime(2026, 11, 26, 20, tzinfo=UTC).timestamp(), db.parse_options_query("qty=0.01"))
    assert "<span class='chip risk'>порушено</span></td><td>До експірації 12 год: менше доби — не купувати ніколи." in odte
    # three days before: the conditional zone, three checks as rows of their own; no thesis in the form -> violated
    t3 = datetime(2026, 11, 24, 8, tzinfo=UTC).timestamp()
    late = _between(db.render_options(snap, None, t3, db.parse_options_query("qty=0.01")), "Правила власника", "</section>")
    assert (
        "<span class='chip risk'>порушено</span></td><td>До експірації 72 год: 1–3 доби — лише коли виконано всі три умови нижче." in late
    )
    # near the 24 h and 72 h boundaries the shown time never contradicts the status (critic, 22.10)
    exp = datetime(2026, 11, 27, 8, tzinfo=UTC).timestamp()
    for hours, chip, text in (
        (23.5, "risk", "До експірації 23.5 год: менше доби"),
        (23.99, "risk", "До експірації 23.9 год: менше доби"),
        (24.0, "risk", "До експірації 24 год: 1–3 доби"),  # no thesis in the form
        (72.0, "risk", "До експірації 72 год: 1–3 доби"),
        (72.5, "opp", "До експірації 72.5 год. Понад 3 доби"),
        (72.01, "opp", "До експірації 72.1 год. Понад 3 доби"),
        (95.0, "opp", "До експірації 95 год. Понад 3 доби"),
    ):
        edge = db.render_options(snap, None, exp - hours * 3600, db.parse_options_query("qty=0.01"))
        assert f"<span class='chip {chip}'>{'порушено' if chip == 'risk' else 'виконано'}</span></td><td>{text}" in edge, hours
    assert "8а · Теза і ціль записані</td><td><span class='chip risk'>порушено</span></td><td>Немає тези й цілі" in late
    # the snapshot's RV30 (vrp.current.rv_30d = 31.8 %) reaches (b) and (c): values and states, not only the row names
    # (critic, 22.10); 1 sigma over 3 days = 0.318 x sqrt(3/365) = 2.9 %, the IV cap 1.2 x 31.8 % = 38.1 %
    assert snap["sections"]["vrp"]["data"]["current"]["rv_30d"] == pytest.approx(0.318, abs=5e-4)
    for text in (
        "8б · Рух до беззбитку ≤ 1σ за реалізованою волою</td><td><span class='chip risk'>порушено</span></td><td>"
        "До беззбитку 11.0 % від форварду; 1σ за RV30 до експірації — 2.9 %.",
        "8в · IV ≤ 1.2 × реалізованої</td><td><span class='chip opp'>виконано</span></td><td>"
        "IV куплених ніг до 38.0 %; межа 38.1 % (1.2 × RV30 31.8 %).",
    ):
        assert text in late, text
    # without RV30 in the snapshot both checks cannot be told, and the page says so
    snap_no_rv, _ = _snap()
    del snap_no_rv["sections"]["vrp"]["data"]["current"]["rv_30d"]
    no_rv = _between(db.render_options(snap_no_rv, None, t3, db.parse_options_query("qty=0.01")), "Правила власника", "</section>")
    for text in (
        "8б · Рух до беззбитку ≤ 1σ за реалізованою волою</td><td><span class='chip calm'>невідомо</span></td><td>"
        "Спот чи реалізована вола (RV30) невідомі.",
        "8в · IV ≤ 1.2 × реалізованої</td><td><span class='chip calm'>невідомо</span></td><td>IV опціону чи RV30 невідомі.",
    ):
        assert text in no_rv, text
    # the thesis and the target from the form satisfy (a); the page shows them back, escaped
    q = "qty=0.01&thesis=%3Cb%3ECPI%3C%2Fb%3E+up&target=90000"
    page = db.render_options(snap, None, t3, db.parse_options_query(q))
    assert "value='&lt;b&gt;CPI&lt;/b&gt; up'" in page and "<b>CPI" not in page and "value='90000'" in page
    ok = _between(page, "Правила власника", "</section>")
    assert "8а · Теза і ціль записані</td><td><span class='chip opp'>виконано</span>" in ok
    # the field sits in single quotes: a quote in the thesis must not break out of the value attribute (critic, 22.10)
    q = "qty=0.01&thesis=%27+onfocus%3Dalert(1)+x%3D%27&target=90000"
    page = db.render_options(snap, None, t3, db.parse_options_query(q))
    assert "value='&#x27; onfocus=alert(1) x=&#x27;'" in page
    assert "' onfocus" not in page and "onfocus=alert(1) x='" not in page


NEAR_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "assistant_chain_near_2026-10-23.json"


def _snap_near() -> tuple[dict, float]:
    """The 20.10 snapshot plus the real `chain_near` section of 23.10 (Deribit 24OCT26, 1.33 days), stamped 23.10."""
    snap, _ = _snap()
    near = json.loads(NEAR_FIXTURE.read_text(encoding="utf-8"))
    snap["sections"]["chain_near"] = near["section"]
    snap["expiries"]["near"] = near["near"]
    snap["asof_utc"] = near["section"]["asof_utc"]
    return snap, db.parse_utc(snap["asof_utc"]).timestamp()


def test_options_nearer_expiry_reaches_rule_8_conditional_zone():
    from tradedesk.analytics import rules_check as rc

    snap, asof = _snap_near()
    now = asof + 300
    page = db.render_options(snap, None, now, db.parse_options_query("exp=near&qty=0.01"))
    assert "Конструктор · BTC, експірація 24.10 · 1.3 дн · форвард 81 123" in page and "не вдалося" not in page
    # both expiries in the select, the near one chosen; the hidden field remembers it for the strike reset
    assert "<option value='near' selected>найближча · 24.10 · 1.3 дн</option>" in page
    assert "<option value='month'>місячна · 27.11 · 37.5 дн</option>" in page and "name='cexp' value='near'" in page
    # 31.8 h to the delivery: the conditional zone, so the thesis and target fields and rows 8a-8c show up
    assert "name='thesis'" in page and "name='target'" in page and "До експірації 1–3 доби: за правилом 8" in page
    assert "type='range' id='hzn' name='hzn' min='0' max='1' step='1' value='1'" in page  # the slider fits 1.3 days
    rules = _between(page, "Правила власника перед угодою", "</section>")
    assert "До експірації 31.7 год: 1–3 доби" in rules
    assert "8а · Теза і ціль записані</td><td><span class='chip risk'>порушено</span></td><td>Немає тези й цілі" in rules
    # 8b / 8c: the same statuses and numbers as analytics.rules_check on these legs, RV30 from the snapshot (31.8 %)
    ch = db.option_chain(snap, "near")
    assert ch["which"] == "near" and ch["expiry"] == "24OCT26"
    legs, err = db.option_legs(ch, "long_strangle", db.default_strikes(ch, "long_strangle"), 0.01)
    assert err is None
    exp = datetime(2026, 10, 24, 8, tzinfo=UTC).timestamp()
    rv = snap["sections"]["vrp"]["data"]["current"]["rv_30d"]
    ref = {c["key"]: c for c in rc.pre_trade_option(legs, now_ts=now, expiry_ts=exp, deposit_usd=10_000.0, spot=ch["F"], rv=rv)}
    assert ref["days_to_expiry"]["zone"] == "1_3_days" and ref["thesis"]["status"] == "violated"
    chip = {"ok": "<span class='chip opp'>виконано</span>", "violated": "<span class='chip risk'>порушено</span>"}
    be, ivr = ref["breakeven_move"], ref["iv_vs_rv"]
    assert f"{chip[be['status']]}</td><td>До беззбитку {db._nf(be['value'] * 100, 1)} % від форварду; 1σ за RV30 до експірації — " in rules
    assert f"{db._nf(be['limit'] * 100, 1)} %." in rules
    assert f"8в · IV ≤ 1.2 × реалізованої</td><td>{chip[ivr['status']]}</td><td>IV куплених ніг до {db._vp(ivr['value'])}" in rules
    assert "1.2 × RV30 31.8 %" in rules
    # the month chain stays the default: far from expiry, so no thesis fields
    month = db.render_options(snap, None, now, db.parse_options_query("qty=0.01"))
    assert "<option value='month' selected>" in month and "name='thesis'" not in month and "8а · Теза" not in month
    # under 24 h (the snapshot got old) the near chain is a plain «never buy», the fields are gone again
    late = db.render_options(snap, None, exp - 12 * 3600, db.parse_options_query("exp=near&qty=0.01"))
    assert "name='thesis'" not in late and "До експірації 12 год: менше доби — не купувати ніколи." in late


def test_options_nearer_expiry_missing_chain_falls_back_to_the_month():
    snap, asof = _snap()  # the 20.10 snapshot was written before `chain_near` existed
    page = db.render_options(snap, None, asof, db.parse_options_query("exp=near"))
    assert "Конструктор · BTC, експірація 27.11" in page and "Платиш премію" in page
    assert "Ланцюжка експірації «найближча» у знімку немає (старий знімок чи збій колектора): показано «місячна»." in page
    assert "<option value='month' selected>" in page and "value='near'" not in page and "name='thesis'" not in page
    assert "name='cexp' value='month'" in page
    assert "немає даних «ланцюжок опціонів (найближча експірація)»: секції немає в знімку" in page
    # a failed section: its reason is shown; the month view alone does not nag about it
    snap["sections"]["chain_near"] = {"ok": False, "data": None, "missing": [{"detail": "no suitable expiry"}], "warnings": []}
    assert "no suitable expiry" in db.render_options(snap, None, asof, db.parse_options_query("exp=near"))
    assert "no suitable expiry" not in db.render_options(snap, None, asof, db.parse_options_query(""))
    # neither chain: an explained empty state with both reasons
    snap["sections"]["chain"] = {"ok": False, "data": None, "missing": [{"detail": "deribit_option_chain: timeout"}], "warnings": []}
    page = db.render_options(snap, None, asof, db.parse_options_query("exp=near"))
    assert "Ланцюжка опціонів у знімку немає" in page and "no suitable expiry" in page and "deribit_option_chain: timeout" in page
    # switching the expiry resets the strikes; unknown values fall back to the month
    assert db.parse_options_query("exp=near&cexp=month&kput=77000")["keep_strikes"] is False
    assert db.parse_options_query("exp=near&cexp=near&kput=77000")["keep_strikes"] is True
    assert db.parse_options_query("kput=77000")["keep_strikes"] is True and db.parse_options_query("exp=<script>")["exp"] == "month"
    assert db.option_chain(snap, "<script>") is None  # unknown key -> the (here missing) month chain


def _snap_all() -> tuple[dict, float]:
    """`_snap_near` plus a `chains` section: the near and month chains under their tokens, a December copy of the month
    chain (same strikes, 28 days later: only the plumbing is tested) and a 23OCT26 weekly delivered the same morning."""
    snap, asof = _snap_near()
    month, near = snap["sections"]["chain"]["data"], snap["sections"]["chain_near"]["data"]
    by = {
        "23OCT26": {**near, "expiry": "23OCT26", "days": 0.33},
        "24OCT26": near,
        "27NOV26": month,
        "25DEC26": {**month, "expiry": "25DEC26", "days": month["days"] + 28},
    }
    snap["sections"]["chains"] = {"ok": True, "data": {"by_expiry": by}, "missing": [], "warnings": []}
    return snap, asof


def test_options_lists_every_snapshot_expiry():
    snap, asof = _snap_all()
    page = db.render_options(snap, None, asof + 300, db.parse_options_query(""))
    sel = _between(page, "<select id='exp' name='exp'>", "</select>")
    # nearest first; near and month keep their keys and are not listed twice under their tokens
    assert sel == (
        "<select id='exp' name='exp'>"
        "<option value='23OCT26'>тижнева · 23.10 · 0.3 дн</option>"
        "<option value='near'>найближча · 24.10 · 1.3 дн</option>"
        "<option value='month' selected>місячна · 27.11 · 37.5 дн</option>"
        "<option value='25DEC26'>квартальна · 25.12 · 65.5 дн</option>"
    )
    # a token from the list: its chain, remembered for the strike reset
    dec = db.render_options(snap, None, asof + 300, db.parse_options_query("exp=25DEC26&qty=0.01"))
    assert "Конструктор · BTC, експірація 25.12 · 65.5 дн" in dec and "name='cexp' value='25DEC26'" in dec
    assert "<option value='25DEC26' selected>" in dec and "не вдалося" not in dec
    # after its delivery the weekly drops out of the list
    later = db.render_options(snap, None, datetime(2026, 10, 23, 9, tzinfo=UTC).timestamp(), db.parse_options_query(""))
    assert "value='23OCT26'" not in later and "value='25DEC26'" in later
    # a token the snapshot has no chain for: the month, with a note naming both
    miss = db.render_options(snap, None, asof + 300, db.parse_options_query("exp=26MAR27"))
    assert "Ланцюжка експірації «квартальна 26MAR27» у знімку немає (старий знімок чи збій колектора): показано «місячна»." in miss
    assert db.parse_options_query("exp=25DEC26")["exp"] == "25DEC26" and db.parse_options_query("exp=25dec26")["exp"] == "month"
    assert [db._exp_kind(t) for t in ("24OCT26", "6NOV26", "30OCT26", "25DEC26", "x")] == ["денна", "тижнева", "місячна", "квартальна", "—"]
    # a failed `chains` section: the two own chains still work, its reason shows only for a token
    snap["sections"]["chains"] = {
        "ok": False,
        "data": None,
        "missing": [{"detail": "no expiries in the ATM term structure"}],
        "warnings": [],
    }
    page = db.render_options(snap, None, asof + 300, db.parse_options_query(""))
    assert "value='near'" in page and "value='25DEC26'" not in page and "no expiries" not in page
    assert "no expiries in the ATM term structure" in db.render_options(snap, None, asof + 300, db.parse_options_query("exp=25DEC26"))


def _rules_db(path: Path, rows: list[dict]) -> Path:
    from tradedesk.store.schema import MIGRATIONS

    con = sqlite3.connect(path)
    con.execute("PRAGMA synchronous=OFF")  # a throwaway file: no fsync per DDL statement
    for v in sorted(MIGRATIONS):
        for sql in MIGRATIONS[v]:
            con.execute(sql)
    cols = ("opened_ts", "closed_ts", "symbol", "side", "size", "entry", "stop", "target", "tags", "status", "pnl")
    con.executemany(
        f"INSERT INTO journal ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})", [tuple(r[c] for c in cols) for r in rows]
    )
    con.commit()
    con.close()
    return path


def test_journal_tab_shows_weekly_rule_violations(tmp_path):
    import test_rules_check as trc

    rows = _rules_rows()
    # an airdrop and a paper row opened after the 10.10 stop: not real trades, not judged
    rows += [
        trc._t(301, "HYPE", "long", trc.D + 15 * H, trc.D + 16 * H, 500.0, '["hyperliquid", "import", "perp", "airdrop"]'),
        trc._t(302, "SOL", "long", trc.D + 15 * H, trc.D + 16 * H, -5.0, '["pp-paper", "carry"]'),
    ]
    now = datetime(2025, 10, 25, tzinfo=UTC).timestamp()
    page = db.render_journal(*db.load_journal(_rules_db(tmp_path / "r.sqlite", rows)), now)
    block = _between(page, "Порушення правил за тиждень", "</section>")
    assert block.index("2025-W42") < block.index("2025-W41") < block.index("2025-W40")  # newest first
    w42 = _between(block, "2025-W42", "</tr>")
    # the alt longs of _alt_rows a week later + the late 3-day option buy (−$9): ADA, WIF (rule 2), WIF, AVAX (rule 4)
    # and the option (rule 8) for sure; Bybit LINK (+$3) only on its close time: shown apart
    for text in ("<span class='bad'>2 з 7</span> <span class='mut'>· невідомо 1</span>", "макс. одночасно 4", "стоп-днів 1",
                 "<span class='bad'>2 з 10</span>", "+ наближено 1 (за часом закриття)",
                 "&lt; 24 год 0 · 1–3 доби без умов 1 · дорогих 0",
                 "<td class='num'>4<br><span class='mut'>+ наближено 1</span></td>",
                 "<td class='num bad'>−$607<br><span class='mut'>наближені +$3</span></td>"):  # fmt: skip
        assert text in w42, text
    # 17.10 closes about −$1 800: a big-loss day, its 48 h pause holds no trade
    assert "днів ≤ −2 % 1 · у 48 год перерви 0" in w42 and "48 год перерви" not in _between(block, "2025-W41", "</tr>")
    w41 = _between(block, "2025-W41", "</tr>")
    # 10.10 in closing order: +30, −50, +15, −20 (the 1.8-day option buy), −50 at 09:00 = 2 losses in a row: the day
    # stops at 09:00, so SOL short (−30, opened 09:30) and DOGE (+40) broke rule 4, Bybit XRP (−20) only on its close
    # time; the option broke rule 8; journal_add: risk $200 and R:R 1 (+50) broke rules 1 and 5. 11 trades, 4 of them
    # broke a rule for sure: −30+40−20+50; XRP apart
    for text in (
        "<td class='num'>11</td>",
        "<span class='bad'>1 з 4</span> <span class='mut'>· невідомо 7</span>",
        "<span class='ok'>0 з 2</span> <span class='mut'>· невідомо 1</span>",
        "<span class='bad'>2 з 10</span>",
        "<span class='bad'>1 з 2</span> <span class='mut'>· невідомо 6</span>",
        "<span class='bad'>1 з 1</span> <span class='mut'>· невідомо 1</span>",
        "<td class='num'>4<br><span class='mut'>+ наближено 1</span></td>",
        "<td class='num ok'>+$40<br><span class='mut'>наближені −$20</span></td>",
    ):
        assert text in w41, text
    assert "дорогих 1" in _between(block, "2025-W40", "</tr>")
    # the airdrop and the paper row are left out: 11 + 11 + 1 real trades; exact −607 + 40 + 30 (the $150 put, rules 1
    # and 8); approximate +3 − 20
    assert "За весь журнал: хоч одне правило точно порушили 9 угод з 23, їхній P&amp;L разом −$537." in block
    assert "Ще 2 угод — лише наближене порушення правила 4" in block and "їхній P&amp;L −$17;" in block
    assert "4 · денний стоп" in block
    # empty journal, no journal table
    p = _journal_db(tmp_path / "e.sqlite", [], [])
    assert "Угод ще немає: звіт порушень з&#x27;явиться з першою угодою." in db.render_journal(*db.load_journal(p), now)
    bare = tmp_path / "bare.sqlite"
    sqlite3.connect(bare).execute("CREATE TABLE funding_hist (ts INTEGER)").connection.close()
    assert "Таблиці journal у базі ще немає: перевіряти нема що." in db.render_journal(*db.load_journal(bare), now)


def test_journal_weekly_block_shows_rule_7_stop_moves_and_the_loader_attaches_them(tmp_path):
    import test_rules_check as trc

    rows = trc._stop_move_rows()
    now = trc.D + 20 * H
    block = db.block_rules_week(rows, now)
    row = _between(block, "2025-W41", "</tr>")
    # SOL 31 (long, 170 -> 160) and ETH 33 (long, 3900 -> 3850) moved away, SOL 32 (short) tightened: 3 judged
    assert "<span class='bad'>стоп відсунуто 2 з 3</span> <span class='mut'>· P&amp;L −$40</span>" in row
    # SOL 35 (no stop before its move) and SOL 37 (a journal stop above the entry of a long) are unknown, as is BTC 34
    assert (
        "Правило 7, стоп не відсувати — відсунули в 2 з 3 угод із записаним /movestop, невідомо (без записаних переносів "
        "або не оцінити) 3." in block
    )
    assert "«Стоп не відсувати» — лише за переносами, які власник записав командою /movestop" in block
    assert "будь-яке послаблення, навіть стопу, що вже в зоні прибутку" in block
    assert "перший перенос, коли стоп у журналі не на збитковому боці від входу" in block
    assert "Переноси, скасовані /movestop ID undo, не враховано." in block
    assert (
        "«Стоп відсунуто» — лише за переносами, записаними /movestop (будь-яке послаблення, навіть стопу в плюсі)"
        in (db.HELP["rules_week"][2])
    )
    # without any recorded move the cell shows nothing for the stop half; «unknown» is never «виконано»
    plain = [{k: v for k, v in r.items() if k != "stop_moves"} for r in rows]
    assert "стоп відсунуто" not in _between(db.block_rules_week(plain, now), "2025-W41", "</tr>")
    # the loader reads table journal_stop_moves (schema v47) read-only and attaches the moves to their rows in
    # recording order (id, not ts: the clock stepped back before the second one), voided moves left out
    p = _journal_db(tmp_path / "m.sqlite", [_jrow(0, "SOLUSDT", "long", '["telegram"]', "open", None, None)], None)
    con = sqlite3.connect(p)
    con.executemany(
        "INSERT INTO journal_stop_moves (journal_id, ts, old_stop, new_stop, void) VALUES (?, ?, ?, ?, ?)",
        [(1, 200, 170.0, 165.0, 0), (1, 100, 165.0, 1600.0, 1), (1, 150, 165.0, 160.0, 0), (2, 100, 1.0, 2.0, 0)],
    )
    con.commit()
    con.close()
    before = p.read_bytes()
    got, err = db.load_journal(p)
    assert err is None and p.read_bytes() == before
    (j,) = got["journal"]
    assert j["stop_moves"] == [{"ts": 200, "old_stop": 170.0, "new_stop": 165.0}, {"ts": 150, "old_stop": 165.0, "new_stop": 160.0}]
    # a store before v47 (no such table) reads as before: no key, so the stop half is unknown
    old = _journal_db(tmp_path / "o.sqlite", [_jrow(0, "SOLUSDT", "long", '["telegram"]', "open", None, None)], None, range(47))
    assert "stop_moves" not in db.load_journal(old)[0]["journal"][0]


def test_journal_weekly_block_shows_rules_6_and_7_apart():
    import test_rules_check as trc

    pepe = {**trc._t(20, "PEPE", "long", trc.D + 4 * H, trc.D + 5 * H, 3.0, trc.TG), "thesis": "листинг на Upbit"}
    rows = trc._averaging_rows() + [pepe]
    now = trc.D + 20 * H
    block = db.block_rules_week(rows, now)
    for head in db.RULES_WEEK_EXTRA_HEAD:
        assert f"<th>{head}</th>" in block
    (w,) = db.rules_weekly(rows, now)
    row = _between(block, "2025-W41", "</tr>")
    # rule 6: alt longs SOL 1-4, DOGE 7-8, XRP 9-11 and PEPE; only PEPE has a thesis; DOGE 7 and XRP 9 are imports
    assert "<td class='num'>9 з 10<br><span class='mut'>з них імпорт 2</span></td>" in row
    # rule 7: SOL 2 and AVAX 6 averaged (−$20, −$3), SOL 3 added above the open entries; 7 unknown
    # the P&L is the add-on rows' only; the journal ids of the rows averaged into are shown in opening order (AVAX 6
    # into 5 at 01:00, SOL 2 into 1 at 02:00)
    assert (
        "<span class='bad'>2 з 3</span> <span class='mut'>· невідомо 7</span><br><span class='mut'>P&amp;L доливок −$23</span>"
        "<br><span class='mut'>#6 у #5; #2 у #1</span>"
    ) in row
    # «Порушили» keeps its meaning: neither averaging trade broke one of rules 1-5, 8
    assert f"<td class='num'>{w['n_violating']}</td>" in row or f"<td class='num'>{w['n_violating']}<br>" in row
    assert "Окремо (не в «Порушили»): правило 7, усереднення — порушили 2 з 3 перевірених, невідомо 7; правило 6 — " in block
    assert "лонгів в альтах без записаної тези 9 з 10 (попередження, не порушення)." in block
    assert "6 і 7 — окремими колонками" in block and "Доливки всередині однієї імпортованої угоди не видно" in block
    # what rules 6 and 7 rest on (review 05.12, remarks 1-3), in the note and in the help
    for text in (
        "опціони й символи HIP-3 не враховано, тож число не повне",
        "Відкритою вважається угода, не закрита в журналі (/close)",
        "дає хибне «порушено», тож у клітинці видно id рядків журналу",
        "«P&amp;L доливок» — закритий P&amp;L лише рядків-доливок, а не позиції, в яку доливали.",
    ):
        assert text in block, text
    help7 = db.HELP["rules_week"][2]
    assert "опціони й HIP-3 не враховано" in help7 and "Відкрита для правила 7 — не закрита в журналі (/close)" in help7
    assert "«P&L доливок» — P&L лише рядків-доливок" in help7
    # a late /close does not clear a past «порушено» (review 05.12 of item 566, remark 1): the note and the help say so
    # and name the only way to set the real close time; neither suggests that closing the row fixes the past
    for text in (block, help7):
        assert "Пізнє /close" in text and "минулих «порушено» не знімає" in text, text
        assert "часом закриття стає мить команди" in text
        assert "journal_close з closed_ts, поки рядок ще відкритий" in text
        assert "/cancel" not in text
    assert "лише перші 5 пар тижня і до 3 рядків у парі, решта — «ще N» і «+N»" in block and "(до 5 пар)" in help7
    # a /trade row left open in the journal (the position long closed on the venue): a later cheaper add-on is
    # «порушено», and the cell names both journal rows
    stale = [
        trc._t(41, "SOLUSDT", "long", trc.D - 30 * 86400, None, None, trc.TG, entry=200.0, status="open"),
        trc._t(42, "SOL", "long", trc.D, trc.D + H, -4.0, trc.TG, entry=150.0),
    ]
    assert "P&amp;L доливок −$4</span><br><span class='mut'>#42 у #41</span>" in _between(
        db.block_rules_week(stale, now), "2025-W41", "</tr>"
    )
    # closing the forgotten row late (as /close does: closed_ts = the command's time, after the add-on) keeps it
    late = [{**stale[0], "status": "closed", "closed_ts": int(trc.D + 10 * 86400), "exit": 160.0, "pnl": -40.0}, stale[1]]
    assert "P&amp;L доливок −$4</span><br><span class='mut'>#42 у #41</span>" in _between(
        db.block_rules_week(late, now + 10 * 86400), "2025-W41", "</tr>"
    )
    odd = db.block_rules_week([{**stale[0], "id": "<b>41"}, stale[1]], now)  # ids are journal integers; escaped anyway
    assert "#42 у #&lt;b&gt;41" in odd and "<b>41" not in odd
    many = [trc._t(50, "SOL", "long", trc.D - H, None, None, trc.TG, entry=200.0, status="open")] + [
        trc._t(50 + i, "SOL", "long", trc.D + i * H, None, None, trc.TG, entry=200.0 - i, status="open") for i in range(1, 8)
    ]
    cell = _between(db.block_rules_week(many, now), "2025-W41", "</tr>")
    assert "#51 у #50; #52 у #50, #51;" in cell and "; ще 2</span>" in cell and "#56 у" not in cell
    # within a pair at most 3 rows, oldest first (the forgotten one stays visible), the rest as «+N»
    assert "#53 у #50, #51, #52; #54 у #50, #51, #52 +1; #55 у #50, #51, #52 +2; ще 2</span>" in cell
    quiet = db.block_rules_week([trc._t(1, "BTCUSDT", "short", trc.D, trc.D + H, 1.0, trc.TG, entry=90000.0)], now)
    assert "<td class='num'><span class='mut'>—</span></td><td class='num'><span class='mut'>—</span></td>" in quiet


def test_journal_tile_share_of_trades_by_the_rules(tmp_path):
    import test_rules_check as trc

    rows = _rules_rows()
    rows += [  # an airdrop and a paper row: not real trades, left out as in the weekly block
        trc._t(301, "HYPE", "long", trc.D + 15 * H, trc.D + 16 * H, 500.0, '["hyperliquid", "import", "perp", "airdrop"]'),
        trc._t(302, "SOL", "long", trc.D + 15 * H, trc.D + 16 * H, -5.0, '["demo-paper", "bybit-demo", "auto"]'),
    ]
    now = datetime(2025, 10, 25, tzinfo=UTC).timestamp()
    page = db.render_journal(*db.load_journal(_rules_db(tmp_path / "r.sqlite", rows)), now)
    tile = _between(page, f"За правилами{db._info('j_rules')}", "</div>")
    # 23 real trades as in «Порушення правил за тиждень»: 9 broke a rule for sure, 2 only the approximate rule 4,
    # 11 cannot be told (imports carry no stop) and one journal_add trade with a stop and a 2R target held every rule
    for text in (
        "<span class='v'>10 %</span>",
        "1 з 10 перевірених без жодного порушення · порушили 9",
        "невідомо 11 (бракує стопу, цілі чи часу відкриття — не «за правилами», поза часткою)",
        "лише наближене правило 4: 2 (поза часткою)",
        "усього 23 угод. Угода без стопу стає перевіреною лише через порушення, тож частка занижена",
        "<span class='sig warn'>замало для висновку</span>",
    ):
        assert text in tile, text
    assert "порада" not in tile.replace(db._info("j_rules"), "")  # the caveat is at the page's bottom (item 262)
    assert "class='tile t-warn'" in page
    # 30 checked trades: no «too few» badge (30 journal_add trades with a stop and a 2R target, a day apart)
    kw = {"size": 0.01, "entry": 80000.0, "stop": 79000.0, "target": 82000.0}
    good = [trc._t(i, "BTCUSDT", "long", trc.D + i * 86400, trc.D + i * 86400 + H, 20.0, "[]", **kw) for i in range(1, 31)]
    tile = db.tile_rules_compliance(good, trc.D + 40 * 86400).replace(db._info("j_rules"), "")
    assert "<span class='v'>100 %</span>" in tile and "30 з 30 перевірених" in tile and "замало" not in tile
    assert "невідомо 0" in tile and "наближене" not in tile and "порушили" not in tile and "t-warn" not in tile
    assert "занижена" not in tile  # every trade checked: no bias note
    # only imports without a stop: nothing checked -> a dash, not 0 %, and the tile is still there with its note
    imp = [trc._t(1, "ETHUSDT", "short", trc.D, trc.D + H, 5.0, trc.BINANCE)]
    tile = db.tile_rules_compliance(imp, now)
    assert "<span class='v'>—</span>" in tile and "0 з 0 перевірених" in tile and "невідомо 1" in tile
    # no trade with an opening time, an odd row: an explanation, never an exception
    assert "немає угод з часом відкриття" in db.tile_rules_compliance([{"status": "closed", "opened_ts": None}], now)
    assert "не вдалося порахувати" in db.tile_rules_compliance([None], now)
    # open trades only: the tile shows under the «no closed trades» note
    opened = [trc._t(1, "BTCUSDT", "long", trc.D, None, None, "[]", size=0.01, entry=80000.0, stop=79000.0, target=82000.0, status="open")]
    page = db.render_journal(*db.load_journal(_rules_db(tmp_path / "o.sqlite", opened)), now)
    assert "Закритих реальних угод ще немає." in page and f"За правилами{db._info('j_rules')}" in page
    # empty journal or no journal table: the «Мої угоди» empty state explains it, no tile
    p = _journal_db(tmp_path / "e.sqlite", [], [])
    page = db.render_journal(*db.load_journal(p), now)
    assert "Угод ще немає." in page and "За правилами" not in page
    bare = tmp_path / "bare.sqlite"
    sqlite3.connect(bare).execute("CREATE TABLE funding_hist (ts INTEGER)").connection.close()
    page = db.render_journal(*db.load_journal(bare), now)
    assert "Таблиці journal у базі ще немає" in page and "За правилами" not in page


def test_access_by_key_link_then_cookie(tmp_path):
    key = db.dashboard_key(tmp_path / "d.env", create=True)
    assert key and db.dashboard_key(tmp_path / "d.env") == key
    assert oct((tmp_path / "d.env").stat().st_mode & 0o777) == "0o600"
    proxied = [("Host", "tradedesk.x.ts.net"), ("X-Forwarded-For", "1.2.3.4")]
    assert db.access("127.0.0.1", [("Host", "127.0.0.1:8090")], "", key) == "ok"  # server scripts, SSH tunnel
    assert db.access("127.0.0.1", proxied, "", key) == "deny"
    assert db.access("127.0.0.1", [("Tailscale-Funnel-Request", "?1")], "", key) == "deny"
    assert db.access("10.0.0.5", [], "", key) == "deny"
    assert db.access("127.0.0.1", proxied, "k=wrong", key) == "deny"
    assert db.access("127.0.0.1", proxied, f"asset=ETH&k={key}", key) == "set"
    assert db.access("127.0.0.1", [*proxied, ("Cookie", f"a=1; td_key={key}")], "", key) == "ok"
    assert db.access("127.0.0.1", [*proxied, ("Cookie", "td_key=nope")], "", key) == "deny"
    assert db.access("127.0.0.1", [*proxied, ("Cookie", 'td_key="')], "", key) == "deny"
    assert db.access("127.0.0.1", proxied, "k=", None) == "deny"  # no key file: proxied requests never pass


@pytest.mark.parametrize("host", ["127.0.0.1:8090", "127.0.0.1", "localhost:8090", "LocalHost", "[::1]:8090", "[::1]"])
def test_access_loopback_host_allowed(host):
    # standing improvements, item 575: the SSH tunnel and local scripts name the loopback in Host
    assert db.access("127.0.0.1", [("Host", host)], "", None) == "ok"
    assert db.access("::1", [("Host", f" {host} ")], "", None) == "ok"


def test_access_loopback_without_host_passes():
    assert db.access("127.0.0.1", [], "", None) == "ok"  # HTTP/1.0 local scripts send no Host


@pytest.mark.parametrize(
    "host",
    [
        "evil.example:8090",
        "evil.example",
        "127.0.0.1.evil.example",
        "localhost.evil.example:8090",
        "evil@127.0.0.1:8090",
        "127.0.0.1:80x",
        "::1",  # unbracketed IPv6 is not a valid Host
        "[::1]evil",
        "",
    ],
)
def test_access_loopback_foreign_host_denied(tmp_path, host):
    # DNS rebinding: a foreign name resolved to 127.0.0.1 is no longer trusted as loopback
    key = db.dashboard_key(tmp_path / "d.env", create=True)
    assert db.access("127.0.0.1", [("Host", host)], "", key) == "deny"
    assert db.access("127.0.0.1", [("Host", host)], "", None) == "deny"
    # the key path is unchanged: the right cookie (or the link) still admits it
    assert db.access("127.0.0.1", [("Host", host), ("Cookie", f"td_key={key}")], "", key) == "ok"
    assert db.access("127.0.0.1", [("Host", host)], f"k={key}", key) == "set"


def test_access_every_host_header_must_be_loopback():
    assert db.access("127.0.0.1", [("Host", "127.0.0.1:8090"), ("Host", "evil.example")], "", None) == "deny"


def test_handler_get_foreign_host_denied():
    import http.client
    import threading
    from http.server import ThreadingHTTPServer

    srv = ThreadingHTTPServer(("127.0.0.1", 0), db._Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        conn.request("GET", "/status.json", headers={"Host": "evil.example:8090"})
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status == 401
    finally:
        srv.shutdown()
        srv.server_close()


def _post_refresh(monkeypatch, headers: dict[str, str]) -> tuple[int, str, list]:
    """POST /journal/refresh to a real _Handler on loopback; returns (status, content type, refresh starts)."""
    import http.client
    import threading
    from http.server import ThreadingHTTPServer

    started: list = []
    monkeypatch.setattr(db, "start_journal_refresh", lambda *a, **k: started.append(1) or "started")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), db._Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        conn.request("POST", "/journal/refresh", body=b"", headers=headers)
        resp = conn.getresponse()
        resp.read()
        conn.close()
        return resp.status, resp.getheader("Content-Type") or "", started
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize(
    "hdr",
    [
        {"Origin": "https://evil.example"},
        {"Referer": "https://evil.example/page"},
        {"Origin": "null", "Referer": "https://evil.example/"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Origin": "null", "Sec-Fetch-Site": "same-site"},
    ],
)
def test_journal_refresh_post_rejects_cross_origin(monkeypatch, hdr):
    # standing improvements, item 574: Origin/Referer of another host -> 403 JSON and no refresh starts
    code, ctype, started = _post_refresh(monkeypatch, hdr)
    assert (code, started) == (403, []) and ctype.startswith("application/json")


def test_journal_refresh_post_same_origin_still_works(monkeypatch):
    host = "127.0.0.1:8090"  # the SSH tunnel
    for hdr in (
        {},  # local scripts / curl over loopback send no Origin
        {"Origin": f"http://{host}"},
        {"Referer": f"http://{host}/journal"},
        {"Origin": "null", "Sec-Fetch-Site": "same-origin"},  # our pages: Referrer-Policy no-referrer
    ):
        code, _, started = _post_refresh(monkeypatch, {"Host": host, **hdr})
        assert (code, started) == (303, [1]), hdr


def test_journal_refresh_post_foreign_host(monkeypatch):
    # standing improvements, item 575: DNS rebinding over loopback -> 401, no refresh; the key cookie still works
    code, _, started = _post_refresh(monkeypatch, {"Host": "evil.example:8090"})
    assert (code, started) == (401, [])
    monkeypatch.setattr(db._State, "key", "k" * 32)
    code, _, started = _post_refresh(monkeypatch, {"Host": "evil.example:8090", "Cookie": f"td_key={'k' * 32}"})
    assert (code, started) == (303, [1])


def test_same_origin_behind_proxy():
    proxied = [("Host", "127.0.0.1:8090"), ("X-Forwarded-Host", "tradedesk.x.ts.net")]
    assert db.same_origin([*proxied, ("Origin", "https://tradedesk.x.ts.net")])
    assert db.same_origin([("Host", "tradedesk.x.ts.net"), ("Origin", "https://TradeDesk.x.ts.net")])
    assert not db.same_origin([*proxied, ("Origin", "https://evil.example")])
    assert not db.same_origin([("Host", "127.0.0.1:8090"), ("Referer", "http://[::1")])  # unparsable -> reject
    assert not db.same_origin([("Origin", "https://tradedesk.x.ts.net")])  # no Host to compare with


def test_brand_adds_tab_icon_and_header_mark():
    page = "<!doctype html><html><head><meta charset='utf-8'></head><body><header><h1>Бриф</h1></header><header><h1>x</h1></header></body></html>"
    out = db.brand(page)
    assert out.count("rel='icon' type='image/svg+xml'") == 1
    assert "rel='apple-touch-icon' href='/apple-touch-icon.png'" in out
    assert out.count("<header><h1><img src='data:image/svg+xml,") == 1  # only the first title gets the mark
    assert "'" not in out.split("href='data:image/svg+xml,", 1)[1].split("'", 1)[0]  # the quoted SVG cannot break the attribute


def test_brand_without_logo_file_leaves_page(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "BRAND", tmp_path)
    assert db.brand("<head></head><header><h1>a</h1>") == "<head></head><header><h1>a</h1>"


def test_icon_files_exist_for_public_routes():
    for name in db.ICONS.values():
        data = (db.BRAND / name).read_bytes()
        assert data[:8] == b"\x89PNG\r\n\x1a\n"


def test_loopback_pass_needs_the_same_os_user(tmp_path):
    """Break-in test 06.12: the agents' OS user (tdagent) must not get the keyless loopback pass."""
    key = "k" * 32
    loop = [("Host", "127.0.0.1:8090")]
    assert db.access("127.0.0.1", loop, "", key, same_user=False) == "deny"
    assert db.access("127.0.0.1", loop, f"k={key}", key, same_user=False) == "set"  # the key still works
    table = tmp_path / "tcp"
    table.write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        "   0: 0100007F:1F9A 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1002        0 11 1\n"
        "   1: 0100007F:1F9A 0100007F:D431 01 00000000:00000000 00:00000000 00000000  1002        0 12 1\n"
        "   2: 0100007F:D431 0100007F:1F9A 01 00000000:00000000 00:00000000 00000000  1003        0 13 1\n"
    )
    assert db.loopback_peer_uid(0xD431, 8090, (str(table),)) == 1003  # the client end, not the server's own socket
    assert db.loopback_peer_uid(0xD432, 8090, (str(table),)) is None
    assert db.loopback_peer_uid(0xD431, 8090, (str(tmp_path / "missing"),)) is None


def test_handler_headers_hide_version_and_forbid_framing():
    assert "Python" not in db._Handler.server_version + db._Handler.sys_version
    src = Path(db.__file__).read_text(encoding="utf-8")
    assert "frame-ancestors 'none'" in src and 'path.lstrip("/\\\\")' in src
