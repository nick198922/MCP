Бюджет: ≤ 150 рядків і ≤ 20 КБ (`wc -c`); факти однієї картки — у картку

# Quant expertise file

Kept by the quant: add verified facts, fix wrong ones; the code wins. `rt` = `_, rt = build_server()` (`tradedesk.server`). Savage notes: `docs/library/savage-streams/quant-methods.md`; text before the 29.12 cut: `git show e57ee4c8:docs/agents/expertise/quant.md`. Cache paths are under `~/.cache/tradedesk-agents/`.

## 1. Data sources

- Binance UM history incl. delisted: `rt.binance_vision.um_klines_monthly/daily`, `um_premium_index_*`, `um_mark_price_monthly`, taker `um_klines_taker_monthly`, spot `spot_klines_*`, `um_symbols()`/`spot_symbols()` (`providers/binance_vision.py`). Monthly files for old history, daily for the current month; yesterday's daily file 404s, D+2 works.
- Spot `<BASE>USDT` (and BTC/BUSD pairs) do not extend any ≥ 50-coin panel before 2021 (`scripts/verify_xs_anchor_spot.py`, `verify_weekend_idio_spot.py`). `run_starts` breaks a run on gap > 7 d or jump > 5x (LUNA, COCOS); list-JSON caches need a local check (`month_cached`): `needs_fetch` treats only `{…}` as whole.
- Cached bars: 5m BTC/ETH/SOL/BNB/XRP/DOGE 2021-01…2026-11 `nyse_open_absorption/k5m/`; BTC/ETH/SOL 1m 2021-01…2026-11 `nyse_dump/k1m/um_<SYM>_<YYYY-MM>.npy`; BTC/ETH/SOL taker, metrics, depth 2023-01…2026-11 `savage_confluence/`.
- Savage item 7 daily recon: copy the latest `savage-daily/recon_<MMDD>_<phase>.py` (detector `/var/lib/tradedesk-mcp/savage_detector/{factors,minutes}.csv`, `savage/public-live.jsonl`, `trades-extracted.jsonl` (rewritten often, check `uploaded`), 1m Binance via `ex._call(... publicGetKlines)`, consumed walls from `book_wall_event` in the read-only sqlite); run `uv run --project <clone> python <script>`. Detector phases: `pre_open` ≈14:26, `session` 16:02, `evening` 21:05 UTC.
- Metrics archive (5m OI, L/S): `um_metrics_daily`, `parse_metrics_zip`; semantics in `docs/knowledge/data-sources.md`. Trap (22.12): archive republished 10–12.2026, new files are snapshot-at-`create_time` → `observation_times(lag_ms=0)`; old caches (`oi_liquidation_flush/metrics`) are two-regime: never mix.
- Vision files ≈ 20/s per process; a second `fetch --reverse` process doubles it, but both refetch after crossing (watch the file count). Coverage without download: `list_dir(f"data/futures/um/daily/metrics/{s}/", max_pages=20)`. Daily OI top-200 2023-01…2026-09: `oi_depth_fragility/metrics/` (`Joint`, `OI`).
- Depth archive `um_book_depth_daily`: top-200 ±1/±2 % in `market_makers_depth/depth/` (2024-05…08 missing), BTC/ETH every day in `book_delta_multiday/depth/`. Trap: one book side ≈ 0 for days (2025-10-10…15, 2026-09-03…09), `n_snap` hides it: drop by `n_thin` (`analytics/book_delta.snapshot_quality`).
- Live Binance: `rt.binance_futures.klines_range(sym, tf, start_ms, end_ms, max_pages)` (1500 bars/page), `premium_index_klines_range`; `open_interest_hist` 1d row at D+1 00:00 = OI at the end of D.
- ccxt (`providers/exchanges.py`): `rt.exchanges.ohlcv(ex, sym, tf, limit, since_ms, until_ms)`, pass `until_ms` or Bybit returns the latest bars; `funding_rate_history_range` → check `complete`/`truncated`; `open_interest` is a snapshot; `public_get(ex, endpoint, params)` for raw endpoints.
- Bybit delisted: `rt.bybit_public.trading_symbols()`/`trading_days(sym)`; `publicGetV5MarketKline` / `publicGetV5MarketFundingHistory` still answer for delisted symbols (ccxt `ohlcv` does not). Drop stock tokens with `post_listing_midage.is_tradfi_base`, map re-ticks with `BYBIT_BINANCE_ALIASES`; no interval column → `funding_interval_cut.infer_interval_rows`. Funding of all 1 069 Bybit USDT perps 2021-10…2026-12: `funding_cut_pool/bybit_funding/<SYM>.json`.
- Hyperliquid `funding_history_range` (hourly, 500/call, `complete`), `candles`, `clearinghouse_state`. Coinalyze (key): funding in percent, symbols `BTCUSDT_PERP.A`/`.6`; DB `coinalyze_history.long_short` is a snapshot at the START of the day (use row D+1).
- Deribit: `volatility_index_data` (resolution 60/3600/43200/86400 s); expired options only on `rt.deribit_history` (≤ 1000 trades/call, `iv` in percent, premium in BTC); `tradingview_chart_data` covers expired futures; `delivery_prices` is not on the history host.
- Polymarket: `events_all`/`iter_events`, `price_history_range` (seconds; `fidelity` minutes); closed `touch` markets can vanish. On-chain: `rt.etherscan`, `rt.mempool`, `rt.defillama`, `rt.coingecko`.
- `liquidations` (from ≈ 17.10, `ts` s, `side` buy = short liquidated): USD only via `analytics/liq_map_calibration.clean_liquidation_rows` (raw BTCUSD_PERP 28.11–05.12 $93.5 bn vs $0.19 bn); Bybit/OKX 17–28.10 wrong; `LIKE '%BTC%'` catches BTCDOM/dated/ETHFI: use `PERPS` in `scripts/verify_liq_map_calibration.py`.
  - Clean Binance only from 29.11, uniform Bybit + OKX from 29.10; Bybit `price` = bankruptcy price.
- Prod DB `/var/lib/tradedesk-mcp/tradedesk.sqlite`: only `connect_ro`/`open_ro` (`scripts/common_helpers.py`); schema `store/schema.py`, `ts` in s except `ohlcv_hist.ts` ms; `funding_hist` / `atm_term` / `basis_hist` from mid-10.2026.
  - `Store.init()` writes: attach a `mode=ro` connection (`open_store_ro`); `trader_positions_as_of` only from 2026-11-25 15:21; `ohlcv_hist` was empty on 06.12 (fetch candles from providers).
- Book walls (`book_wall_event` ms, `book_depth_minute` s; `binance` = spot, `binanceusdm` = perp; from ≈ 2026-11-24): written only at close (size/reason are future data), walls < 5 s (`MIN_LIFE_MS`) not stored, open walls lost at a restart.
  - `gaps` > 0 in ~6.7 % of minutes is the planned 900 s reconnect. Judge coverage by `book_depth_minute` rows.
- `demo_trade`: venue `bybit-demo` (fetch candles from `bybit`); `closed_ts` = sync time before 05.12; `r_multiple` uses fill risk, planned levels are `exec_audit` kind `signal` (`analytics/planned_r.py`); position overlap `analytics/concurrent_bets.py`.
- CoinGlass: `/home/tradedesk/private/data/coinglass/` (borrow `interest_rate` is % PER DAY, ETF flows ms at 00:00 UTC). Channel-watch provenance = git author `tradedesk channel watch`; `docs/calls/calls.csv` starts with `#` lines.

## 2. Pagination, caching, pacing

- Cache: `~/.cache/tradedesk-agents/<slug>/` via `--cache-dir`, one JSON per (symbol, month/day). `Fetcher(rt, cache, workers=16).many(label, jobs)` in `scripts/verify_liquidation_flush.py`: atomic, `data_unavailable` → `null`; two processes race on the same `.tmp` (put a PID in it).
- Hand-rolled caches (critic C 27.12): store absence only for `e.reason == "data_unavailable"` (HTTP 404) on days old enough, write atomically (`_atomic_write` in `scripts/verify_savage_entry_factors.py`), treat bad JSON as absent. Version caches when code changes.
- A file one script writes and another reads: format/check marker, temp + `replace`, validated read that never raises (finite floats, |int| < 2**53; deep JSON raises `RecursionError`): `s14_entry_trend.band_file_problem`.
- `needs_fetch`, `read_json`, `write_json`, `rss_mb`, `backup_db`, `has_table` in `scripts/common_helpers.py`; `paced(go, pause, tries=6)` in `scripts/verify_carry_alts.py`; Polymarket `_retry` in `scripts/verify_pm_touch.py`.
- `FUNDING_PAGE`: Binance 1000, Bybit 200, OKX 100, else 500; Bybit walks back from `endTime`; a short page ends history only with `trust_short_page=True`. `list_dir(prefix, max_pages=50)` truncates silently: count against an expectation.
- Rates (`runtime.py`, req/s): Binance futures, Bybit, Vision files 20; S3 listing 5; Hyperliquid 5; Polymarket 5/5/3; Deribit 0.8 (history 5); mempool 1; Coinbase 3. Bybit kline retCode 10006 = rate limit, 10016 = no data for that symbol-day.
- `Path.home()` in agents' `uv run` is `/home/tdagent`: `~/.cache/tradedesk-agents` resolves, `~/private` does not; use `/home/tradedesk/private/...` and raise on an empty dir (`default_coinglass_dir()` in `scripts/verify_savage_margin_class.py`).
- Memory ≤ 3 GB: print `rss_mb()`, analyse file by file (`load_5m`/`load_1m` in `verify_liquidation_flush.py`); silence `logging.getLogger("httpx")`.
- The venv has no pandas, scipy or PIL: read parquet with `pyarrow.parquet`, normal quantiles with `statistics.NormalDist`, images with `uv run --with pillow`. Glob over the whole cache root times out: Glob one subdir.
- The coordinator's «today» can be the Kyiv date while scripts run on UTC `time.time()`: check before expecting next-day rows.
- Spot book history: `scripts/spot_book_fold.py` → `spot_book/<SYM>/<date>/<HH>.json`, fixed `--warm-hours 17 --min-warm-min 960`, ≈ 8–15 s per hour, one process. Warm-up writes no rows (require a non-warm row per minute); shallow source snapshots spoil rows; `--select` overwrites in place: copy with `shutil`.
- Long jobs and per-day caches: killing a `uv run` wrapper can orphan the python child, so run it in its own session and `killpg` on timeout. A hand-rolled per-day cache stores only `e.reason == "data_unavailable"` (HTTP 404) for a day old enough to be published, treats bad JSON as absent, and the final stage must refuse on any cached-absent day (critic C 27.12, `verify_savage_setup_filter.day_record`).
- A foreground run > 600 s goes to background: wait with `scripts/agents_wait.sh 540 <out> '<last line>|Traceback'`. Big stdout (`checkpoint_report.py` ~60 KB) → `--out` file; Bash `grep -o '.{0,300}X'` on long-line docs times out: use the Grep tool.
- Epoch constants via `datetime(..., tzinfo=UTC)` (`1759276800000` is 2025-10-01); naive `.timestamp()` / `fromisoformat` use the server zone (EET).
- Denied here: `cp`, `stat`, `pkill`, `gh pr list`, `git log --format` with `|`. `git fetch` over SSH fails as `tdagent`: use the https URL (`scripts/pm_cpi_forward.py`, card `IDEA-20261028-pm-cpi-brackets-vs-nowcast-forward.md`).

## 3. Helpers and runners to reuse

- Stats: `analytics.liquidation_flush.holm`, `cluster_bootstrap_ci`, `without_top_days`; `setup_passport.mean_ci`/`diff_ci`; `per_asset.heterogeneity`/`permutation_q`/`persistence` (5a); `oi_depth_fragility.mean_ci_wider`; `dvol_filter.cvar`; `stop_management.cochran_q`; `book_walls_p2.stratified_delta*`; `weekend_spot_power.projected_mde`.
- Loaders: `scripts/verify_course_s14_ema.py` (`eligible_syms`, `load_1h`, cached top-N 1h); `analytics.course_s14_ema` (`Bars`, `resample`, `atr`); `funding_spread.normalize_asset`, `listing_drift.symbol_eligible`.
- Demo: `scripts/verify_demo_vs_placebo{,_all}.py` (v2; run `fetch` twice), `verify_s38_demo_vs_passport.py` (`--first-n`, `--seen-cutoff`, `--stage placebo --run-rows`), `verify_demo_signal_days.py`, `verify_s14_1d_branch.py --stage count|band`, `verify_s40_s28_s17_sample_pace.py`; history in `docs/ideas/IDEA-20261030-demo-setups-depth.md`.
- Demo traps: exclude PAXG/XAUT from main rows; `--signal-before` takes EVERY trade before the boundary and refuses while any is open; `--cutoff` never later than run time (`signal_ts` = candle open).
- `sample_pace.reason_category` files the reserve text «its 2 slots and the reserve of 3 are taken» under `other`; use `s3_blocked_signals.fine_category` (also splits own/reserve slots, day/hour caps, account/trade risk). S3 hit 30 closed on 2026-10-29, so it holds no reserve after that. Capacity accounting runner: `scripts/verify_s3_blocked_signals.py` (S3 occupancy spans, demo `_today`/`_at_risk` as of t). Closed 29.12: S3 displaced q = 62/2219 = 0.028 (✓ on the edge; `docs/verification/2026-12-29-s3-blocked-signals.md`). n_stop (cap hit while S3 open) is ~15× n_cf, so never quote n_stop as "displaced".
- The registrations' "row in CHECKPOINT" means `docs/CHECKPOINT-2026-11-30.md`: add a numbered item under the latest «Факти на <date>» section (or an «Перераховано» sub-bullet under an existing item).
- To reuse a runner with another universe, set its module globals (stages read them at call time): `scripts/verify_oi_flush_top100.py`, `verify_weekend_idio_perp2020.py`.

## 4. Traps the critic caught repeatedly (`docs/reviews/`)

- Registration committed with results (most frequent): separate steps (`docs/reviews/2026-10-14-liquidation-flush.md`, item 1). Run guard: `merge-base --is-ancestor`, `git diff --quiet <reg> HEAD` on code + registration block, refuse an existing result, `open(..., "x")` (`tests/test_verify_savage_new_window.py`). The clean-tree check must cover every module behind the numbers (`git status --porcelain -- src/ scripts/ …`), refuse on a git error, make `--out` mandatory and print HEAD + `allow_dirty` first (`verify_s3_blocked_signals.guard`, review 2026-12-29).
- Capacity counterfactual over many cycles: a per-cycle «one step» re-frees the same slots every cycle and overstates n_cf; carry each admitted key for its setup's holding time (`s3_blocked_signals.admitted_sequential`, review `docs/reviews/2026-12-29-s3-blocked-signals-registration.md`). State «as of t» must not read a row's final status while it is still alive at t (`_slot_at`). The constant holding time must be the MEAN, not the median (Little's law: admissions per freed place = T / E[duration]; demo hold times are right-skewed, mean ≈ 2× median), `hold_times(p="mean")`; median only as sensitivity. Guard `pyproject.toml` / `uv.lock` too (numpy moves bootstrap CIs).
- Re-sent done items with stale names or pointers: first Grep the card's `**DD.MM … квант:` sub-bullets, `git log --oneline -- <card> <script>`, `git branch -r --no-merged origin/main`; if done, one progress line, never a second registration or report.
- Lookahead: daily close as control for an intraday entry (`2026-10-14-put-skew.md`); look-ahead test anchored at exit, not entry (`2026-10-15-listing-drift.md`, item 6); wall data that exist only after close.
- Ratio features: F = ln(OI/depth) = L − G, so controlling L and G leaves F nothing; test F in two models (`IDEA-20261206-oi-depth-fragility.md`). An expanding top-20 % flag on a trending feature fires 40–50 %; with N permutations p ≤ 1/(N+1).
- Power: SD, ICC, MDE with clusters before any mean; gate on the cluster-bootstrap SE of blind controls (grid SD is optimistic: book-walls p2 8.2 → 13.6 bp); MDE at Holm α/m; power from a committed script on frozen files; never «excluded above X» from MDE, quote the CI bound.
- Clustering: synchronous entries → cluster by day, show results without squeeze days (2025-10-10/11).
- Costs: no fees from memory, include bid/ask, no mark fills; say notional or capital. Net R = R − cost·entry/risk, so wider-stop classes look better net: print gross Δ next to net. A coarse synthetic walk fakes +0.03R at the stop (use ≥ 300 steps/bar).
- Funding holes and intervals: check holes first, use the actual interval (`docs/knowledge/data-sources.md`). Units: premium in BTC read as USD; Deribit `iv` and Coinalyze funding in percent; OI in base units except Deribit futures.
- Survivorship: dead perps as trading, turnover filter removing new listings, renames as delistings (MATIC→POL), TradFi perps (`stage_meta` in `scripts/verify_liquidation_flush.py`). Ticker collisions (`1000…` in `normalize_asset`): compare price levels.
- Event dates from memory (shutdown moved CPI/NFP 10–11.2025; `events_seed.json` before 2026-02 approximate); NYSE holidays: union `HOLIDAYS` in `scripts/verify_nyse_open_absorption.py`.
- Crowd and book factors are mostly price (account L/S z corr +0.49 with the 24 h return): control the price move. A selection effect is not a price move (`2026-11-02-demo-execution-quality.md`).
- Hidden slicing: count slices, label exploratory, Holm; keep every exploratory script in the repo. Before claiming a split is new, Grep closed reports.
- Caveat as a footnote under ✓: put it in the verdict line. «Without top-k» on right-skewed R only tests fragility, never a negative sign (`2026-12-21-s3-demo-review-n100.md`).
- A rolling band from ~100 rows is ~3 disjoint windows (print them); a two-bar claim needs the cross tab; probe pure helpers with empty input; write decision rows in one sign orientation.
- Protocol (`docs/VERIFICATION_PROTOCOL.md`): n_sample, period, thresholds, ✓/≈/✗/◯; vary own parameters first; coverage report before a new collector's first batch; collection itself can select the sample.
- Fixtures are verbatim page excerpts (synthetic cases inline, labelled). Before «last trade before DD.MM», query the DB; never copy it from an old report.

## 5. Units and conventions

- IV, rates, funding, basis are decimals; `funding_hist.annualized` is simple. UTC, epochs `_ms`. Black-76 r = 0, T = days/365, Deribit expiry 08:00 UTC. Option probabilities are risk-neutral, GEX a heuristic.
- `analytics/` pure, time as a parameter, a test that data after t do not change results before t; network only via providers. Reports `docs/verification/YYYY-MM-DD-<slug>.md` in Ukrainian + verdict in `docs/knowledge/README.md` and `setups.md`.

## 6. Closed areas (reports in `docs/verification/`)

- Ranges/SFP ✗ (`2026-10-12-doubletop-ranges-sfp.md`, `2026-10-12-sfp-oos-and-15m.md`); London sweep ✗ (`2026-10-16-session-stop-hunt.md`); NYSE-open false move ✗ (`2026-12-07-nyse-open-absorption.md`).
- S14 EMA ✗ (`2026-10-17-course-s14-ema.md`); liquidation bounce ✗ (`2026-10-14-liquidation-flush.md`), OI-confirmed ◯ (`2026-10-24-oi-confirmed-liquidation-flush.md`); top-trader vs crowd, OI-turnover short, token unlock, revenue collapse, downside beta, BTC-shock lag: ✗ (10.2026).
- Profit-search item 2: every blind power-◯ card fails on free data; read the batch/redo lines of `docs/ideas/IDEA-20261111-profit-search.md` first; next reachable path: weekend-idio ≈ 09.2027.
- Market-flow ✗, xs volume/liquidity ✗ (`2026-10-25-xs-volume-liquidity-factors.md`), price-factor panel (`2026-10-18-xs-factor-ic-panel.md`); funding carry small and fading (`2026-10-12-funding-carry*.md`).
- Book imbalance ✗ (`2026-12-07-book-delta-multiday.md`); MM depth ✗; OI/depth fragility ✗ (`2026-12-06-oi-depth-fragility.md`); book walls p2 ✗ (`2026-12-24-book-walls-p2.md`).
- VRP straddle ✗ (`2026-10-18-vrp*`), DVOL IV−RV gap ✓ (`2026-10-13-vrp.md`); options playbook P1–P15 done, item-4 queue empty since 15.11 (card `IDEA-20261114-options-playbook.md`, notes 4.10–4.14); condor 8j: card `IDEA-20261031-structural-edges-depth.md`.
- Demo shorts vs placebo ◯ (`2026-12-06-demo-vs-placebo-all.md`); exit grid ✗; n100 reviews S38, S3 closed (one-shot); S16 and planned-R done (`2026-12-23-s16-independent-bets.md`, `2026-12-22-demo-planned-r-units.md`).
- ◯ on power: event-day straddle, PM threshold, PM touch ladder, listing drift, dated basis, xs-anchor, weekend idio, post-listing midage, funding cut (`2026-12-26-funding-cut-pool-count.md`).
- Savage: four-factor ✗ (`2026-12-08-savage-confluence.md`), item 5 E1 ✗ (`2026-12-27-savage-setup-filter-e1.md`), item 12 pos24 ✗ (`2026-12-28-savage-p12-run-c.md`); his published trades are an upper bound. X-traders items 2/5 blocked: card `IDEA-20261113-x-traders.md`.
