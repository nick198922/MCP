# Quant expertise file

Maintained by the quant itself: at the end of each run, append new verified facts and fix wrong ones, and keep this file at 150 lines or fewer. The code wins over this file. If they disagree, trust the code and correct the line here.

Seeded 2026-12-06 by Claude from 1093 critic reviews and the verify scripts (BACKLOG «З розбору IndyDevDan»: experiment; judged by `scripts/agent_tool_calls.py quant` after 5 runs). Paths are relative to the repo root, and `rt` comes from `_, rt = build_server()` (`tradedesk.server`, used by `scripts/verify_carry_alts.py`).

## 1. Data sources (what to call)

- Binance USDT-M candles, deep history, including delisted symbols: `rt.binance_vision.um_klines_monthly(sym, interval, y, m)` and `um_klines_daily(sym, interval, "YYYY-MM-DD")` in `src/tradedesk/providers/binance_vision.py`. Use the monthly files for old history and the daily files for the current month.
  - Spot has `spot_klines_monthly` and `spot_klines_daily`. 1d of all 697 spot `<BASE>USDT` pairs (delisted too) to 2026-11 is cached in `~/.cache/tradedesk-agents/xs_anchor_spot/k1d/<SYM>/<YYYY-MM>.json` (`scripts/verify_xs_anchor_spot.py`, filters in `analytics/xs_anchor_spot.py`). Spot `<BASE>USDT` pairs do not extend cross-sectional history: before 2021 fewer than 50 USDT coins a week have median turnover ≥ 5 M and 300 days (median 2/9/20 in 2018/19/20), and in 2023 and 2026 USDT turnover moved to FDUSD/USDC pairs; With BTC- and BUSD-quoted pairs too (1d to 2021-10 in `~/.cache/tradedesk-agents/weekend_idio_spot/k1d/`, USD via BTCUSDT close; `scripts/verify_weekend_idio_spot.py`, 09.12) and only 30 days of age: weeks with ≥ 50 coins at ≥ 5 M USD are 4 in 2018-01/02, 2 in 2018-05 and 43 in 2021, none in 2019-20 (median 11/23), so spot does not extend any ≥ 50-coin panel before 2021. Ticker reuse (LUNA 2022) and redenominations (COCOS 2021-01) break the run in `run_starts` (gap > 7 d or jump > 5x). Its k1d files are JSON lists: `cmn.needs_fetch` treats only `{…}` as whole, so list caches need a local check (`month_cached` there). Its `panel.json` stores weekly returns (never aggregated, 07.12): a registration on it must say so.
  - Taker-buy volume has `um_klines_taker_monthly` and `spot_klines_taker_monthly`; symbol lists come from `um_symbols()` and `spot_symbols()`. Cached 5m bars of BTC/ETH/SOL/BNB/XRP/DOGE: `~/.cache/tradedesk-agents/nyse_open_absorption/k5m/` (2021-01…2026-11, base and quote volume, `{"rows"}`; `find_entry` there reproduces 2 170 POC / 1 298 edge entries); `session_stop_hunt/k5m/` has OHLC only, to 2026-09. BTC/ETH/SOL intraday 2023-01…2026-11 in `savage_confluence/` (`scripts/verify_savage_confluence.py`, 08.12): `taker/` 5m `[open_ms, quote_vol, taker_buy_quote]`, `metrics/` `[create_ms, count_long_short_ratio]` per day, `depth/` ±1 % ask dominance in 288 five-minute buckets per day (`n` valid snapshots, `v` mean); full fetch 18 min (bookDepth ≈ 6 s per symbol-month at 12 parallel).
- Binance premium-index and mark-price klines: `um_premium_index_monthly`, `um_premium_index_daily` and `um_mark_price_monthly` in `binance_vision.py`.
- Binance 5-minute OI and long/short archive (`metrics`): `um_metrics_daily(sym, day)`, `um_metrics_ratios_daily` and `parse_metrics_zip`. It is documented in `docs/knowledge/data-sources.md`, including a `create_time` semantics change around 2024-03-04 and empty top-trader columns in most files from 2022.
- Binance depth archive: `um_book_depth_daily`. Daily features of the top-200 are cached in `~/.cache/tradedesk-agents/market_makers_depth/depth/<SYM>/<YYYY-MM>.json` (`n_snap`, `d1`/`d2` mean AND `d1_med`/`d2_med` median, ±1/±2 % only, no ±0.2 %): 2023-01…2024-04 and 2024-09…2026-09; 2024-05…08 missing (count 06.12, `docs/verification/2026-12-06-oi-depth-fragility-count.md`). BTC/ETH ±1 % for every day 2023-01…2026-12-06 (the archive does have 2024-05…09), with both sides and quality fields (`hours`, `n_thin`), is in `~/.cache/tradedesk-agents/book_delta_multiday/depth/`. Trap: one side of the book is near zero for days on both symbols (2025-10-10…15, 2026-09-03…09; ETH also 2025-10-29…12-01), and `n_snap` does not show it: drop days by `n_thin` (`snapshot_quality` in `src/tradedesk/analytics/book_delta.py`). `universe.json` there: point-in-time top-200, 648 members.
- Metrics coverage without downloading: `list_dir(f"data/futures/um/daily/metrics/{s}/", max_pages=20)` per symbol (max 2 287 dates, BTC). Files come at ≈ 20/s per process (the Vision rate limit is per process); a second process walking the list backwards (`fetch --reverse` in `scripts/verify_oi_depth_fragility.py`) doubles it. `Fetcher.one` checks `exists` for all jobs at start, so both processes keep refetching after they cross: watch the file count and stop them (`pkill` is denied, the 2 h background timeout ends them). Daily OI of top-200 2023-01…2026-09 (t and t+1 of every depth day) is cached in `~/.cache/tradedesk-agents/oi_depth_fragility/metrics/` (234 417 files, `oi_day_summary` records); loaders `Joint`, `OI` there.
- Date-series CI helpers: `mean_ci_wider` (wider of circular block bootstrap and Newey-West), `circular_block_indices`, `group_sides`, `expanding_top_flag` in `src/tradedesk/analytics/oi_depth_fragility.py`.
- Live Binance candles in a window: `rt.binance_futures.klines_range(sym, interval, start_ms, end_ms, max_pages=4)` in `providers/binance_futures.py`. It pages 1500 bars per request (`KLINES_PAGE`). `premium_index_klines_range` works the same way.
- Binance OI and long/short, recent only: `rt.binance_futures.open_interest_hist(sym, period, limit)` and `long_short_account_ratio`; the `openInterestHist` 1d row at D+1 00:00 = archive OI at the end of D (−0.2 % on 2026-12-05), the row at D 00:00 is the start of D.
- Other exchanges' candles, funding and OI, through ccxt in `providers/exchanges.py`:
  - `rt.exchanges.ohlcv(ex, sym, tf, limit, since_ms, until_ms)`. Pass `until_ms` or Bybit returns the latest bars instead of paging.
  - `funding_rate_history_range(ex, sym, since_ms, until_ms, max_pages=60)` returns `{"rows", "complete", "truncated", "dropped_rows"}`. Check `complete` before using the series.
  - `funding_rate_history` is the single-page version, `funding_intervals(ex)` gives the venue's interval list, and `open_interest(ex, sym)` is a snapshot only.
  - `public_get(ex, endpoint, params)` reaches raw `*PublicGet*` endpoints (`docs/ARCHITECTURE.md`).
- Hyperliquid: `rt.hyperliquid.funding_history_range(coin, start_ms, end_ms)` is hourly, 500 rows per call, and returns `{"rows", "complete"}`. Also `candles(coin, interval, start_ms, end_ms)`, `asset_contexts()`, `leaderboard()` and `clearinghouse_state(user)`.
- Coinalyze (needs a key): `rt.coinalyze.liquidation_history`, `open_interest_history`, `funding_rate_history` and `long_short_ratio_history` (`symbol, interval, start, end`). Symbols look like `BTCUSDT_PERP.A` (Binance) and `.6` (Bybit); funding comes in percent, so divide by 100.
  - The live DB table `coinalyze_history` already holds daily BTC/ETH `oi_usd`, `funding` and `long_short`. Bar semantics are in `docs/knowledge/data-sources.md`: `long_short` is a snapshot at the START of the bar's day, so use row D+1 for "end of day D".
- Deribit options and DVOL:
  - `rt.deribit.volatility_index_data(cur, start_ms, end_ms, resolution)`. Resolution must be 60, 3600, 43200 or 86400 seconds.
  - Old option trades: `rt.deribit_history.last_trades_by_currency_and_time` and `last_trades_by_instrument_and_time` (history host, at most 1000 trades per call, `iv` in percent, premiums in BTC). The history host is the only one with expired instruments.
  - Also `delivery_prices(index, offset, count)` (not on the history host), `tradingview_chart_data(instr, start_ms, end_ms, "1D")` (works on both hosts, including expired futures) and `funding_rate_history` (hourly, 744 records or fewer per request).
- Bybit options: `src/tradedesk/analytics/bybit_options.py`. Black-76 and smile code is in `analytics/` (see `docs/ARCHITECTURE.md`).
- Polymarket:
  - Resolved or closed events: `rt.polymarket.events_all(filters)` or the generator `iter_events(filters)` (used in `scripts/verify_pm_sports_step0.py`).
  - Price history: `price_history_range(token_id, start_ts, end_ts, fidelity)` takes seconds, and `fidelity` is in minutes.
  - Also `trades(...)`, `leaderboard()` and `positions(user)`.
  - Closed `touch` markets can vanish from listings (`docs/knowledge/data-sources.md`).
- On-chain:
  - Ethereum and EVM chains: `rt.etherscan.*` (balances, `transactions`, `erc20_view`; needs a key); Bitcoin: `rt.mempool.*`.
  - DeFi: `rt.defillama` (`chain_tvl`, `fees_overview`, `dex_overview`, `stablecoin_chart_all`, `yield_chart`); supply and market data: `rt.coingecko.coins_markets`.
  - Polymarket on The Graph: see `docs/knowledge/data-sources.md`, H1 section.
- Liquidations: live table `liquidations` (collector, since about 2026-10-17). Columns are `ts` in seconds, `venue`, `symbol`, `side` (taker side: buy means a short was liquidated), `qty`, `price` and `notional_usd`.
  - Bybit and OKX rows from 17-28 Oct are wrong (`docs/knowledge/data-sources.md`); old windows are not cleaned by `_retention_sweep` (`src/tradedesk/collector/scheduler.py`).
- Live SQLite `/var/lib/tradedesk-mcp/tradedesk.sqlite`. It is the production DB, so open it with `connect_ro(path)` or `open_ro(path)` from `scripts/common_helpers.py` (`mode=ro`); never write to it.
  - Schema: `src/tradedesk/store/schema.py`. Timestamps are seconds except `ohlcv_hist.ts`, which is ms.
  - `funding_hist`: PK (ts, venue, base), only BTC and ETH on 5 venues, since mid-Oct 2026, kept 365 days. It has `rate_per_interval`, `interval_hours` and `annualized`.
  - `atm_term` (Deribit ATM IV, rr25, fly25, forward by expiry) and `basis_hist`: about 365k rows each since mid-Oct 2026, kept 365 days.
  - `coinalyze_history`: BTC/ETH daily since 2022-10-30, never pruned.
  - `option_leg_snapshot`: daily BTC/ETH legs, with `strike`, `spot`, `forward` and `tau_days`.
  - `trader_snapshot`: HL/Polymarket top-trader snapshots.
  - `demo_trade`: demo-account journal. Its `closed_ts` is the sync time, not the stop time (`exit_ts` often empty): never write "closed in the same minute" from it (critic B 07.12).
  - Demo-vs-passport gate counts (S38/S39/S14/S3...): `scripts/verify_s38_demo_vs_passport.py --stage smoke --setup S --cutoff T --seen-cutoff T0` prints exact closed n, seen/new, turnover, no R (~20 s); rerun with the old cutoff to confirm the reviewed sample is unchanged. S14 got its first 1d demo trades after 02.12. `--stage run` prints ~250 lines (do not re-read); it also writes `~/.cache/tradedesk-agents/s38-demo-vs-passport/<out-tag>.txt` and `<out-tag>_rows.json` (`rows[]` with `timeframe`, `side`, `signal_ts`, `closed_ts`, `turnover_group`, `r_demo`): slice that with a one-line `uv run python -c` for breakdowns. Turnover `unknown` = entry day equals the cutoff day (daily candle not closed yet).
  - `ohlcv_hist` exists in the schema but had 0 rows on 2026-12-06, so fetch candles from the providers above.
- X-traders card (`docs/ideas/IDEA-20261113-x-traders.md`, item 5): blocked since 25.11 (no open 4b specs; KX-6, DOC-5, BCX-3 forward only). Before any batch, check for 2026-11 in `done_months` with Grep on `docs/library/courses/x-*/state.json` and the git log of the four `docs/library/LIB-*-x-*.md` profiles; the card is huge, so Grep `^- \[ \] 5\.` and read only its sub-bullets. Item 2 («заклики») is blocked the same way (all four `done_months` end 2026-10 as of 09.12): check in one call with `uv run python -I ~/.cache/tradedesk-agents/tmp/x_archive_status.py ~/private/library/courses` (not in `scripts/`; Glob of `docs/library/courses/x-*/state.json` finds nothing through the symlink, Read/Grep of the exact path works).
- Library items made by the channel watcher: provenance is the git author `tradedesk channel watch` (`git log --author=channel.watch --diff-filter=A -- docs/library/`), not the «Джерело» field (some DataHawks items lack the «автоматичне стеження» marker); `docs/calls/calls.csv` starts with `#` comment lines, skip them before `csv.DictReader` (`docs/verification/2026-12-06-channel-watch-yield.md`).

## 2. Pagination, caching, pacing (reuse, do not rewrite)

- Cache location: `~/.cache/tradedesk-agents/<slug>/`, passed with `--cache-dir` (for example `scripts/verify_liquidation_flush.py`). The pattern is one JSON file per (symbol, month or day), so a rerun resumes.
- Parallel fetch with a per-file cache: `Fetcher(rt, cache, workers=16).many(label, jobs)` in `scripts/verify_liquidation_flush.py`. It writes via `path.with_suffix(".tmp")`: two processes on one cache (e.g. `fetch --reverse`) race on the same `.tmp` and one dies with `FileNotFoundError`; use a PID in the tmp name, and prove completeness by a coverage check, not by "identical files" (review `docs/reviews/2026-12-06-oi-depth-fragility.md`, item 6).
  - `jobs` is a list of `(Path, async callable)`.
  - Writes are atomic (temp file then rename).
  - `data_unavailable` is cached as `null`; other `ProviderError`s are left uncached and retried on rerun.
  - It prints progress with an ETA.
- Cache validity check: `needs_fetch(path)` in `scripts/common_helpers.py` is True for a missing, damaged or error-record file. Other helpers there: `read_json`, `write_json`, `rss_mb`, `backup_db` and `has_table`.
- Retry with a pause for ccxt-style calls: `paced(go, pause, tries=6)` in `scripts/verify_carry_alts.py`. It sleeps 30 s × attempt on failure. The Polymarket scripts have `_retry(coro_fn, what, tries=5)` (for example `scripts/verify_pm_touch.py`).
- Funding pages (`FUNDING_PAGE` in `exchanges.py`): Binance 1000, Bybit 200, OKX 100, default 500.
  - Bybit is walked backward from `endTime`, because ccxt otherwise drops older rows.
  - A short page does not mean the history ended, unless you pass `trust_short_page=True`.
  - Always read `complete` and `truncated` in the returned dict.
- Binance Vision S3 listing: `list_dir(prefix, max_pages=50)` truncates silently after `max_pages`, with no flag (the loop just ends). Count the results against an expectation.
- Rate limits (`src/tradedesk/runtime.py`, requests per second):
  - Binance futures 20, Bybit 20, Binance Vision files 20, S3 listing 5
  - Hyperliquid 5 (stats 1), Polymarket gamma 5, clob 5, data 3
  - Deribit `RATE_PER_SECOND = 0.8` (burst 4), `deribit_history` 5
  - Coinalyze 40/60, mempool 1, Coinbase 3
  - These limits are enforced by `core.http.Http`, so call providers and never use raw `httpx`.
- `Path.home()` inside an agent's `uv run` is NOT `/home/tradedesk`: `~/.cache/tradedesk-agents` resolves, `~/private/...` does not (a default `Path.home() / "private/..."` silently found nothing on 08.12); pass `/home/tradedesk/private/...` as an argument. CoinGlass BTC ETF flows: `/home/tradedesk/private/data/coinglass/etf_flows_bitcoin.json.gz` (`data[]` of `{timestamp` ms at 00:00 UTC of the flow day, `flow_usd}`, from 2024-01-11).
- Memory: at most 3 GB per script. Print `rss_mb()` (or `ru_maxrss`) in progress lines. Analyse the cache file by file, as `load_5m` and `load_1m` in `verify_liquidation_flush.py` do.
- Most reused statistics and analysis helpers (import counts from `scripts/verify_*.py`):
  - `analytics.liquidation_flush.holm`, `cluster_bootstrap_means` and `without_top_days`
  - `analytics.setup_passport.mean_ci(values, clusters)` (cluster bootstrap CI) and `diff_ci`
  - `analytics.per_asset.heterogeneity`, `permutation_q`, `persistence` and `asset_stats` (the per-asset check required by the quant definition)
  - `analytics.dvol_filter.cvar`, `max_drawdown` and `mean_without_top`
  - `analytics.condor_dvol.cluster_bootstrap_diff`, `analytics.option_condor.block_bootstrap_mean` and `analytics.stop_management.cochran_q`
  - `analytics.course_s14_ema` (`Bars`, `resample`, `atr`, `HOUR_MS`); `analytics.funding_spread.normalize_asset` and `analytics.listing_drift.symbol_eligible` (ticker and universe cleaning)
- Demo vs placebo of the same candle (protocol v2): `scripts/verify_demo_vs_placebo.py` (`collect`, `deltas`, `line_v2`) and `analytics/demo_placebo.py` (`verdict_v2`). `scripts/verify_demo_vs_placebo_all.py` groups by (setup, side, timeframe), checks a sample manifest, and has a `fetch` stage that warms the candle cache without printing R: run it twice (2026-12-06: 282 trades ≈ 52 min uncached at pause 0.25 s, 18 Bybit failures on pass 1, 0 on pass 2), then `run` reads only the cache. The placebo horizon (signal + bar + 7 d on 4h) caps the window, so the last week of trades is descriptive only. BTC 1d EMA50 regime: `analytics/btc_ema_regime.py`.
- Reusable step-1 loaders: `scripts/verify_course_s14_ema.py` has `eligible_syms`, `load_1h(cache, data_dir, s)` and `stage_universe`. The 1h data of the top-30 and top-N universe is already cached there, so reuse it.
- pm-cpi stages as `tdagent` (since 06.12, `HOME=/home/tdagent`): `git fetch origin` over SSH fails («Host key verification failed») and the failed fetch truncates `.git/FETCH_HEAD`, so `scripts/pm_cpi_forward.py` then says «no FETCH_HEAD»; `git fetch https://github.com/nick198922/MCP.git +refs/heads/main:refs/remotes/origin/main` works. The T-3 stage still fails: default `--root` `~/.local/state/…` is not writable (`PermissionError … /home/tdagent/.local/state`) and `/var/lib/tradedesk-mcp` is unreadable; the stage must run as `tradedesk` (owner session, 09.12).

## 3. Traps the critic caught repeatedly (one example each)

The critic reviews are in `docs/reviews/` (1093 files, in Ukrainian).
- Registration not committed before the results exist (the most frequent finding; about 200 reviews mention it). Example: `docs/reviews/2026-10-14-liquidation-flush.md`, item 1. Commit the registration and end the step; the full run happens in a later step (`.claude/agents/quant.md`, step 1).
- Lookahead:
  - A daily DVOL close used as a control for a 09:00 entry (`docs/reviews/2026-10-14-put-skew.md`, item 5).
  - Trades after the reference time `t_ref` counted in the entry window (the same file, item 4).
  - A look-ahead test that checks independence from bars after the exit instead of after the entry (`docs/reviews/2026-10-15-listing-drift.md`, item 6).
  - Unclear point timestamps in `/prices-history` (`docs/reviews/2026-10-15-idea-triage-4.md`).
- Ratio features: F = ln(OI/depth) = L − G with L = ln(OI/turnover), G = ln(depth/turnover), so controlling both L and G leaves F nothing; test F in two models (L or G as control, intersection-union), as registered in `docs/ideas/IDEA-20261206-oi-depth-fragility.md`. Critic's findings there: a strong partner model (L's residual) is exploratory, never a headline; a lag placebo F_{t−30} under control L_t partly measures −ΔL; an expanding-window "top 20 %" flag on a trending feature fires on 40–50 % of days; with N permutations write p ≤ 1/(N+1).
- Power gate failed (MDE far above the plausible effect). Compute SD, ICC and MDE with clusters before any means. Example: `docs/reviews/2026-10-15-listing-drift.md` (verdict `inconclusive`, MDE 7.25 percentage points against a 5-point gate).
- Clustering and overlap: entries across symbols are synchronous within a day, so cluster by calendar day and show results without the squeeze days (2025-10-10/11). Example: `docs/reviews/2026-10-15-idea-triage-4.md`, item 6.
- Costs and execution not modeled. Fees taken "from memory", no bid/ask spread, a short filled at the mark. Example: `docs/reviews/2026-10-14-dated-basis.md`, item 6. Say whether a return is on notional or on capital. Placebo hours have narrower stops, so more cost in R: print the gross difference next to the net one. An exact stop fill on a coarse synthetic walk shows a false +0.03R (overshoot); use ≥ 300 steps per bar. See also `docs/reviews/2026-10-15-event-day-straddle.md`, item 8.
- Funding holes and intervals: where funding is both signal and P&L, a hole gives a wrong rank and a zero payment. Use the actual interval and check holes first (`docs/reviews/2026-10-15-idea-triage-4.md`, item 5; `docs/knowledge/data-sources.md`, "funding holes").
- Units: an option premium in BTC read as dollars passed rules 1 and 8 (`docs/reviews/2026-10-25-assistant-pretrade-check-tg.md`). Deribit `iv` is in percent, Coinalyze funding in percent, and OI is in base units except for Deribit futures (`docs/ARCHITECTURE.md`).
- Survivorship and universe:
  - Dead or settled perps counted as trading (`docs/reviews/2026-11-02-checkpoint-report.md`).
  - A 30-day turnover filter that removes the new listings the idea relies on (`docs/reviews/2026-10-15-idea-triage-4.md`, item 3).
  - Renames counted as delistings, such as MATIC→POL (`docs/reviews/2026-10-14-liquidation-flush.md`, item 6).
  - TradFi perps contaminate the universe: keep `underlyingType` and `contractType TRADIFI_PERPETUAL` (`scripts/verify_liquidation_flush.py`, `stage_meta`).
- Ticker collisions or wrong scale: a `1000…` prefix handled badly in `normalize_asset` merged different tokens (`docs/reviews/2026-10-15-listing-drift.md`, item 4). Compare price levels across venues.
- Event dates taken from memory, not from the source (`docs/reviews/2026-10-15-event-day-straddle.md`, item 4; `docs/reviews/2026-10-15-idea-triage-polymarket-touch.md`). Planned dates differ from actual ones, for example the US shutdown shifted CPI and NFP in Oct–Nov 2025. NYSE holidays: `tradfi_offhours.NYSE_HOLIDAYS` starts only at 2025-12 and `verify_catalyst_scalp.NYSE_HOLIDAYS` ends at 2026-09; use the union (`HOLIDAYS` in `scripts/verify_nyse_open_absorption.py`).
- Crowd and book factors are mostly price: z of `count_long_short_ratio` (accounts, 30 d) correlates +0.49 with the trade-aligned 24 h return (accounts go long after drops), and ±1 % book tilt follows the last hour's move; always control the price move (stage 0 of `docs/ideas/IDEA-20261208-savage-confluence.md`).
- A selection effect presented as a price move. A +0.078R entry edge was selection, not the first minutes of movement (`docs/reviews/2026-11-02-demo-execution-quality.md`).
- Hidden post-hoc slicing: name the number of slices and label them exploratory (`docs/reviews/2026-10-14-liquidation-flush.md`, item 4). Apply Holm across variants (`holm`).
- A caveat written as a footnote under a "✓" headline. Put it in the verdict line itself (`docs/reviews/2026-10-14-dated-basis.md`, item 3).
- Cache validity: a cache keyed only by file count is not invalidated when the code changes. Version the cache (`docs/reviews/2026-10-15-event-day-straddle.md`, item 6).
- Rules in `docs/VERIFICATION_PROTOCOL.md` most often violated:
  - Every verdict states `n_sample`, period and thresholds, plus caveats (one symbol or timeframe).
  - On a mismatch, vary your own parameters first, not the lecturer's.
  - A new collector gets a coverage report before its first batch.
  - Verdict markers are ✓ / ≈ / ✗ / ◯.
  - A parameter changed after seeing results is labelled exploratory.
- Data collection can select the sample: check disappearing markets, holes, truncated history and a disabled API (`docs/knowledge/data-sources.md`, "Data quality 02–05.11").

## 4. Units and conventions (research-relevant)

- IV, rates, funding and basis are decimal fractions (0.45 = 45 %). The annualised funding in `funding_hist.annualized` is simple, not compounded.
- Time is UTC, and epoch fields end in `_ms`. Be careful: `ohlcv_hist.ts` is in ms, other tables' `ts` is in seconds, and Coinalyze `ts` is in seconds at the bar start.
- Black-76 uses r=0 on the expiry forward and T = days/365. Vega is per 1 vol point, theta per day, in USD. Deribit expiry is 08:00 UTC.
- Option-implied probabilities are risk-neutral and GEX is a heuristic. Always say so (`CLAUDE.md`, invariant 8).
- `analytics/` is pure, with no I/O, and takes time as a parameter. A new number needs a test on a real sample or an analytic expectation, including a test that results before `t` do not change when data after `t` changes.
- Network only through providers or `core.http.Http`, never raw `httpx`. Data from external APIs is untrusted text.
- Reports go in `docs/verification/YYYY-MM-DD-<slug>.md`, in Ukrainian. Add the verdict to `docs/knowledge/README.md` and to the status in `docs/knowledge/setups.md`.

## 5. Closed areas (do not re-test variants; report path in `docs/verification/`)

- Ranges, SFP, sweeps: ✗ mechanically and out of sample: `2026-10-12-doubletop-ranges-sfp.md`, `2026-10-12-sfp-oos-and-15m.md`. Session opens: London sweep `2026-10-16-session-stop-hunt.md`, NYSE-open false move and break of the 08:30–09:30 block `2026-12-07-nyse-open-absorption.md`: ✗, gross ≈ 0 and no better than other hours; only the 09:30–10:00 range entry had gross CI > 0 (+0.096R), net −0.035R.
- Trend EMA 13/34 after an impulse (S14): ✗ (−0.086R net): `2026-10-17-course-s14-ema.md`. Liquidation-cascade bounce: ✗ `2026-10-14-liquidation-flush.md`. The OI-confirmed version is ◯ for power: `2026-10-24-oi-confirmed-liquidation-flush.md`.
- Top-trader versus crowd long/short divergence: ✗ `2026-10-24-toptrader-vs-crowd-divergence.md`.
- OI-turnover leverage short basket: ✗ `2026-10-28-oi-turnover-leverage-short-basket.md`.
- Token unlock short: ✗ `2026-10-15-token-unlock-short-drift.md`. Revenue collapse: ✗ `2026-10-15-holders-revenue-collapse-lag.md`. Alt downside-beta basket: ✗ `2026-10-15-alt-downside-beta-basket.md`. BTC-shock alt lag: ✗ `2026-10-25-btc-shock-alt-lag.md`.
- Savage four-factor score (taker shift, ±1 % ask tilt, account L/S, POC break) on the NYSE-open POC trades: ✗ kill criterion, +0.057R per SD [−0.013; +0.123], top third −0.21R net; only the book tilt alone +0.096R/SD (exploratory, < costs 0.19R): `2026-12-08-savage-confluence.md`. Outcomes with factors: `~/.cache/tradedesk-agents/savage_confluence/report_rows.json`.
- Market-flow model (spot/perp CVD, OI, funding, Coinbase premium): ✗ `2026-10-28-market-flow-reader.md`.
- Cross-sectional volume and liquidity factors (Amihud, volume shock): ✗ `2026-10-25-xs-volume-liquidity-factors.md`. The price-factor panel is `2026-10-18-xs-factor-ic-panel.md`.
- BTC perp book imbalance ±1 %, 2 d → next 3 d: ✗ `2026-12-07-book-delta-multiday.md` (+0.13 % [−0.62; +0.86]; corr −0.41 with the same days' return; aggregated spot untested, no history). Order-book liquidity exit ("market makers' depth"): ✗ `2026-10-18-market-makers-depth.md`. OI / depth ±1 % as a next-day range predictor beyond OI / turnover: ✗ `2026-12-06-oi-depth-fragility.md` (depth adds +0.011 < 0.02, all from 2023, ≈ 0 since 2024-10; OI / turnover itself carries +0.095, exploratory and unstable, IS +0.075 → OOS +0.155; a new card must control turnover anomaly t vs 7/30 d, listing age, coin type). `leverage-tail-risk-forecast` was rejected at triage for power, never tested on data.
- VRP hedged-straddle model on real marks: ✗ `2026-10-18-vrp*`; the DVOL IV−RV gap itself is ✓ `2026-10-13-vrp.md`. Options playbook P1–P15: every rule with history tested in card `IDEA-20261114-options-playbook` 4.1–4.9; its item 4 queue has been empty since 15.11 (notes 4.10–4.14). Before any item-4 work, Grep «не перевірено» in `RULES` (`analytics/option_ideas.py`, only P6 human level and P7 hedge) and the end of «Черга для пункту 4» in `docs/knowledge/options-playbook.md`; `git log --oneline -- <paths>` works here, while `--format` with `|` is denied.
- Funding carry (spot-perp, perp-perp, alts): ≈ small and fading, the "+76 %" is not reproducible: `2026-10-12-funding-carry*.md`, `2026-10-13-funding-carry-perp-perp.md`.
- Demo exit grid (A–F, 9 setups, 43 cells, Holm): rejected under the kill criterion (`docs/knowledge/README.md`, row "Сітка виходів").
- Demo shorts vs placebo (S38, S39, S12, S14 to 29.11): all ◯ on power (MDE₈₀ 0.34–0.84R); pooled R demo +0.273 vs a random short on the same candle +0.223, Δ +0.050R [−0.131; +0.238]: demo shorts do not beat a random short taken at the same moments (the same-candle placebo holds regime beta and signal timing together; a random-time baseline is missing, so timing is not separated); 91 % of shorts in one BTC regime, so a regime split on demo data is not testable: `2026-12-06-demo-vs-placebo-all.md`. Rerun S38 at ≈ 35 signal days, others from Feb 2027; the next registration sets the placebo target to each trade's planned R:R (S12 / S14 plan ≈ 3R) and adds a random-time baseline.
- Inconclusive on power (do not repeat without a bigger sample): event-day straddle `2026-10-15-event-day-straddle.md`, Polymarket threshold `2026-10-15-polymarket-threshold-vs-vol-model.md`, Polymarket touch ladder `2026-10-16-polymarket-touch-ladder.md`, new-perp listing drift `2026-10-15-new-perp-listing-drift.md`, dated basis `2026-10-14-dated-basis.md`, xs-anchor nearness (USDT-spot extension too: 240 weeks < 356, 07.12), weekend idio reversal (perp 2020-01..2021-10 measured 09.12 with the card's own universe code: 50 weeks ≥ 50 coins from 2020-11-21, only 6 in 2020-09..12; total 316 → MDE_Holm3 0.0265 > 0.025, + spot fill 322 → 0.0264; needs 38-42 more weekends, recount not before ≈ 09.2027; `scripts/verify_weekend_idio_perp2020.py` reuses `verify_funding_crowding` loaders by setting `fc.FIRST_MONTH/LAST_MONTH` and `vwr.FIRST_SAT/LAST_SAT`; 1d + funding 2020-01..2021-11 of 135 USDT-M symbols in `~/.cache/tradedesk-agents/weekend_idio_perp2020/`, 3.4k files in 3 min; UM 1d and funding archives start 2020-01; recent perp N is 121-158, not 186). Profit-search item 2 batches 1-18 found no reachable card: check its «Прогрес» before searching again. Power projection for weekly-IC panels with uneven N: `analytics/weekend_spot_power.py` (`projected_mde`, var a + 1/(N−1)); its `member_turnover` takes the run start from days < sat (`current_run_start`), since `run_starts` breaks a run on a >5x jump on the day itself, which would leak Saturday's close.
