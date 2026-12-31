"""Runtime settings, read from environment variables (see .env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    http_timeout: float = 10.0
    http_retries: int = 2
    # Seconds before the first retry (Http doubles it per attempt; ccxt calls wait it times the attempt). Not read from
    # the environment: the test Runtime sets 0 so retried failures cost no wall time.
    http_retry_backoff: float = 0.4
    # Multiplies every cache TTL. 0 disables caching (useful in tests / debugging).
    cache_scale: float = 1.0
    # Transport used by `tradedesk-mcp` (stdio for local, streamable-http for a server).
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = 8000
    # Optional keys; a provider without its key reports `missing: config` instead of failing.
    coinalyze_api_key: str | None = None
    coingecko_api_key: str | None = None
    coingecko_plan: str = "demo"  # "demo" or "pro"
    # The Graph gateway (providers/thegraph.py; research scripts, no tool). The key lives in ~/.config/tradedesk/onchain.env,
    # which the MCP service does not load: a script reads it there and passes it in. The Polymarket P&L subgraph id is
    # not pinned in code (read it off Graph Explorer).
    graph_api_key: str | None = field(default=None, repr=False)
    graph_pnl_subgraph_id: str | None = None
    # Etherscan V2 (providers/etherscan.py, onchain_* tools). The free key lives in ~/.config/tradedesk/onchain.env; the MCP
    # service reads only its own environment, so without ETHERSCAN_API_KEY there the tools answer `missing: config`.
    etherscan_api_key: str | None = field(default=None, repr=False)
    # Local SQLite history (Phase 2). Empty string disables the store entirely.
    db_path: str = "data/tradedesk.sqlite"
    collector_enabled: bool = False
    # Collection cadences in seconds.
    collect_atm_term_seconds: int = 300
    collect_funding_seconds: int = 3600
    collect_basis_seconds: int = 300
    retention_atm_term_days: int = 365
    retention_funding_days: int = 365
    retention_basis_days: int = 365
    retention_seconds: int = 86_400  # how often to run the retention sweep
    # Comma-separated bearer tokens for the streamable-http transport. Empty = auth disabled.
    http_bearer_tokens: str = ""
    # Liquidations collector (WebSocket)
    collect_liquidations_enabled: bool = False
    # Comma-separated subset of binance,bybit,okx (Bybit side and OKX contract sizes fixed 2026-10-28).
    collect_liquidations_venues: str = "binance,bybit,okx"
    collect_liquidations_window_seconds: int = 60
    collect_liquidations_restart_seconds: int = 5
    collect_liquidations_bybit_symbols: str = "BTCUSDT,ETHUSDT,SOLUSDT"
    collect_liquidations_okx_inst_type: str = "SWAP"
    # Order-book walls collector (WebSocket; collector/book_walls.py, IDEA-20261114-book-walls item 1): one job per venue
    # (binance = USD-M depth diffs + aggTrades, bybit = linear orderbook.1000 + trades, binance_spot = spot depth diffs +
    # aggTrades, coinbase = Advanced Trade level2 + market_trades of BTC-USD / ETH-USD, okx_spot = books + trades of
    # BTC-USDT / ETH-USDT, bybit_spot = spot orderbook.1000 + trades) stores closed walls and a depth row per symbol and
    # minute. Each run holds the streams for `_window_seconds`; the book and the open walls carry over to the next run (a
    # reconnect is a gap). Off by default.
    collect_book_walls_enabled: bool = False
    collect_book_walls_venues: str = "binance,bybit,binance_spot,coinbase,okx_spot,bybit_spot"
    collect_book_walls_symbols: str = "BTCUSDT,ETHUSDT"  # bases need a coin minimum in analytics.book_walls.MIN_QTY
    collect_book_walls_window_seconds: int = 900
    collect_book_walls_restart_seconds: int = 2
    # Days of the minute open-walls snapshot (table book_wall_open, ~2-8 MB a day) kept by the retention sweep, by ts;
    # 0 = never pruned (item 635 of the standing card). Closed walls and depth rows are not touched.
    retention_book_wall_open_days: int = 0
    # Historical OHLCV collector
    collect_ohlcv_hist_enabled: bool = False
    collect_ohlcv_hist_markets: str = ""  # "venue:symbol:timeframe,..."
    collect_ohlcv_hist_seconds: int = 3600
    collect_ohlcv_hist_backfill_days: int = 365
    retention_ohlcv_hist_days: int = 0  # 0 = never prune ohlcv_hist
    # Daily CoinGecko supply snapshot (top `pages` x 250 coins by market cap); on whenever the collector is.
    collect_supply_enabled: bool = True
    collect_supply_seconds: int = 86_400
    collect_supply_pages: int = 4
    # Extra CoinGecko ids added to the daily snapshot (perp coins outside the top pages); "" = deploy/coingecko_extra_ids.txt
    collect_supply_extra_ids_path: str = ""
    # Strong traders' public accounts (Hyperliquid leaderboard + positions, Polymarket leaderboard + positions).
    collect_traders_enabled: bool = True
    collect_traders_seconds: int = 86_400  # leaderboards
    collect_traders_positions_seconds: int = 3_600
    traders_top_n: int = 100  # watched per venue and per ranking (month PnL, all-time PnL)
    traders_min_account_usd: float = 500_000.0  # Hyperliquid accounts stored in the daily snapshot
    traders_pm_pages: int = 10  # Polymarket leaderboard pages of 50 per ranking
    # Forward paper engine for the two carry strategies (docs/ideas/IDEA-20261017-forward-paper-carry.md): bookkeeping only.
    # Off by default; the job polls and runs one cycle after each 8h funding payment.
    paper_carry_enabled: bool = False
    paper_carry_seconds: int = 600
    # New entries of carry A: stopped by kill criterion (b) (owner decision 2026-11-11, carry_paper_engine.ENTRIES_STOPPED);
    # held A positions still close by their exit rule. Off by default; 1 re-opens A's entries. B is stopped too (2026-12-29), with no setting.
    paper_carry_a_entries_enabled: bool = False
    # Assistant snapshot (docs/ideas/IDEA-20261018-assistant.md): one JSON file for the dashboard, read-only data. Off by default.
    # Empty path = <directory of db_path>/assistant/snapshot.json.
    assistant_snapshot_enabled: bool = False
    assistant_snapshot_seconds: int = 600
    assistant_snapshot_path: str = ""
    # Polymarket <-> Deribit options gap collector (docs/ideas/IDEA-20261017-polymarket-vs-options-forward.md). Off by default.
    pm_gap_enabled: bool = False
    pm_gap_seconds: int = 3600
    # Paper recommendation journal (same card): once a day after 09:00 UTC the job records the method's pick as a paper trade
    # (source 'method') and writes <directory of db_path>/assistant/paper_state.json. Off by default.
    assistant_paper_enabled: bool = False
    assistant_paper_seconds: int = 3600
    assistant_paper_deposit_usd: float = 10_000.0
    assistant_paper_risk_pct: float = 1.0
    # Trade-plan scoring (tools/trade_plan.py): the job resolves the assistant's open plans on candles. Off by default.
    plan_resolve_enabled: bool = False
    plan_resolve_seconds: int = 3600
    # Forecast journal (tools/forecast_log.py): once a day after 09:00 UTC the job records the risk-neutral range forecasts
    # of BTC and ETH and settles the matured ones at the Deribit delivery price. Off by default.
    forecast_log_enabled: bool = False
    forecast_log_seconds: int = 3600
    # Radar archive (collector/radar_archive.py): after 20:00 UTC (60 min lag) the job stores the Deribit surface of BTC and ETH at
    # 19:00 UTC (table radar_surface) and fills missing days of the last week. Off by default.
    collect_radar_enabled: bool = False
    collect_radar_seconds: int = 3600
    # Deribit <-> Bybit daily option quotes (collector/option_xvenue.py, IDEA-20261023-bybit-deribit-daily-option-dislocation-
    # forward): hourly (this cadence), nearest expiry 2-20 h away, ATM +- 3 strikes; plus ATM +- 2 every minute for 30 min after
    # a registered (ATM +- 1) crossing (the job ticks every 60 s). Off by default (switch on only after the threshold is registered, card
    # condition 3). Retention like atm_term / funding_hist / basis_hist.
    collect_option_xvenue_enabled: bool = False
    collect_option_xvenue_seconds: int = 3600
    retention_option_xvenue_days: int = 365
    # Coinalyze daily history of BTC/ETH perps (collector/coinalyze_history.py): OI in USD, funding, long/short ratio,
    # long/short liquidations in USD.
    # Needs COINALYZE_API_KEY (no key: the job does nothing). Backfills at most 120 days per series per run, from
    # `backfill_days` ago (values below 1 count as 1: only new days; never older than the retention window when one is
    # set, so the sweep and the backfill do not chase each other). Retention 0 = never pruned: the table is tiny
    # (2 symbols x 4 series x 365 ~ 2.9k rows a year per venue) and years of daily history are the point of it.
    collect_coinalyze_history_enabled: bool = False
    # Comma-separated venues from the verified whitelist (analytics/liquidations_agg.EXCHANGE_CODES): 'binance' ('.A',
    # default) and 'bybit' ('.6', USDT perps). Each venue adds 2 symbols x 3 series = 6 requests per run at most.
    collect_coinalyze_history_venues: str = "binance"
    collect_coinalyze_history_seconds: int = 3600
    collect_coinalyze_history_backfill_days: int = 1460
    retention_coinalyze_history_days: int = 0
    # Binance TradFi perps best bid/ask + mark/index every minute (collector/tradfi_spread.py; IDEA-20261024-tradfi-perp-
    # offhours-reopen, early cost check). Two all-symbol requests a tick (weight 15), ~200 rows a minute (~0.3 M a day).
    # Off by default: switch on only after the critic approves. Retention like option_xvenue.
    collect_tradfi_spread_enabled: bool = False
    collect_tradfi_spread_seconds: int = 60
    retention_tradfi_spread_days: int = 365
    # Hyperliquid OI-cap state (collector/hl_oi_cap.py; IDEA-20261028-hl-oi-cap-state-forward, step 0): one snapshot per UTC
    # hour of perpsAtOpenInterestCap + metaAndAssetCtxs (2 requests). The job ticks every `_seconds` and fetches only while
    # the current hour has no snapshot, so restarts and a failed attempt do not lose the hour. No retention: forward-only
    # history (~180 listed perps, ~4.3k rows a day). Off by default.
    collect_hl_oi_cap_enabled: bool = False
    collect_hl_oi_cap_seconds: int = 600
    # Hyperliquid HIP-4 daily binaries (collector/hip4.py; IDEA-20261029-hip4-btc-daily-binary-vs-deribit, step 1): every
    # `_seconds` both books of each recurring priceBinary 1d series, the underlying's mark and the Deribit digital (BTC,
    # ETH), plus the underlying's 05:50 UTC 1m candle once a day. ~4 rows a run, no retention (forward-only). Off by default.
    collect_hip4_enabled: bool = False
    collect_hip4_seconds: int = 1800
    # Binance margin borrow / repay of the trailing 24 h (collector/margin_borrow.py): one snapshot per UTC hour of every
    # margin asset (1 request to the website's undocumented endpoint, which keeps no history). Ticks every `_seconds`,
    # fetches only while the current hour has no snapshot. ~510 rows an hour, ~0.6 MB a day; retention 0 = never pruned.
    # Off by default.
    collect_margin_borrow_enabled: bool = False
    collect_margin_borrow_seconds: int = 600
    retention_margin_borrow_days: int = 0
    # Live scanner on those snapshots (collector/margin_signal.py, table margin_signal_event, tool margin_borrow_events):
    # alts with borrow : repay >= 3 and net >= $100k, then the short's result 1 / 3 / 7 days later from Binance spot 1m
    # bars. No request in a tick without a new event or a due price. Needs the margin_borrow job. Off by default.
    collect_margin_signal_enabled: bool = False
    collect_margin_signal_seconds: int = 600
    # Hourly flow snapshot (collector/flow_snapshot.py; IDEA-20261028-market-flow-reader, step 2): book depth +-0.1/0.5/1 %,
    # OI, funding and long/short of BTC/ETH on Binance/Bybit/OKX (spot + perp) and Hyperliquid, ~40 requests an hour, 14
    # rows. Ticks every `_seconds`, fetches only the keys the current hour lacks. No retention (forward-only history).
    collect_flow_snapshot_enabled: bool = False
    collect_flow_snapshot_seconds: int = 600
    # Daily cycle regime journal (collector/cycle_regime_log.py; IDEA-20261028-btc-cycle-regime-gauge, step 2): from 00:05
    # UTC one row of BTC's state and components for the day closed at 00:00 (table cycle_regime_log); missing days of the
    # last week are filled. Ticks every `_seconds`; a tick with nothing due makes no request. Off by default.
    collect_cycle_regime_enabled: bool = False
    collect_cycle_regime_seconds: int = 300
    # CoinGecko trending list (collector/coingecko_trending.py; IDEA-20261028-coingecko-trending-attention-fade-forward,
    # step 0): one snapshot per UTC hour of the free /search/trending coins (1 request). Ticks every `_seconds`, fetches
    # only while the current hour has no snapshot. No retention: forward-only history (~15 rows an hour). Off by default.
    collect_coingecko_trending_enabled: bool = False
    collect_coingecko_trending_seconds: int = 600
    # Weekly Deribit condor legs (collector/option_legs.py; IDEA-20261031-structural-edges-depth item 8d): from 09:00 UTC one
    # snapshot a day of BTC and ETH (book summary + <= 10 tickers per currency) of the nearest Friday expiry. Ticks every
    # `_seconds`; a tick with the day stored makes no request. No retention (20 rows a day). Off by default.
    collect_option_legs_enabled: bool = False
    collect_option_legs_seconds: int = 600
    # Daily CPI snapshot (collector/pm_cpi_snapshot.py; IDEA-20261028-pm-cpi-brackets-vs-nowcast-forward, item 480): every
    # UTC day (weekends included) 15:30-17:00 UTC one row with the Cleveland Fed nowcast files and the books of the open
    # Polymarket CPI brackets (table pm_cpi_snapshot); what is still missing at 17:00 is filled until 21:00 (late = 1).
    # Ticks every `_seconds` (clamped to 300-1800 so the 90 min window always gets several ticks and the day's books
    # attempts outlast a late nowcast file); a tick with nothing
    # due makes no request. No retention (~0.7 MB a weekday with a new file, ~0.1 MB a day whose files are unchanged).
    # Off by default.
    collect_pm_cpi_enabled: bool = False
    collect_pm_cpi_seconds: int = 600
    # Alerts
    alerts_enabled: bool = False
    alerts_rules_path: str = ""
    alerts_seconds: int = 60
    alerts_default_cooldown: int = 1800  # 30 min
    # Provider-health transition alerts (alerts/health.py), checked by the alerts job: a provider is announced bad after
    # `_min_failures` consecutive failed calls and good again after one success; at most one message per provider per
    # `_cooldown` seconds. On by default whenever the alerts job runs.
    alerts_health_enabled: bool = True
    alerts_health_min_failures: int = 3
    alerts_health_cooldown: int = 900  # 15 min
    alerts_health_confirm: int = 600  # a failure is announced only if it lasts 10 min (server network blips)
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_topic_alerts: int | None = None  # forum topic (message_thread_id) for market alerts

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            http_timeout=_float("TRADEDESK_HTTP_TIMEOUT", 10.0),
            http_retries=int(_float("TRADEDESK_HTTP_RETRIES", 2)),
            cache_scale=_float("TRADEDESK_CACHE_SCALE", 1.0),
            transport=os.environ.get("TRADEDESK_TRANSPORT", "stdio"),
            host=os.environ.get("TRADEDESK_HOST", "127.0.0.1"),
            port=int(_float("TRADEDESK_PORT", 8000)),
            coinalyze_api_key=os.environ.get("COINALYZE_API_KEY") or None,
            coingecko_api_key=os.environ.get("COINGECKO_API_KEY") or None,
            coingecko_plan=os.environ.get("COINGECKO_PLAN", "demo").lower(),
            # stripped: a trailing space or \r from an env file would make the header invalid (a `network` error, not `auth`);
            # non-ASCII keys are refused by the provider as `config` (providers/thegraph.key_problem)
            graph_api_key=(os.environ.get("GRAPH_API_KEY") or "").strip() or None,
            graph_pnl_subgraph_id=os.environ.get("TRADEDESK_GRAPH_PNL_SUBGRAPH_ID") or None,
            etherscan_api_key=(os.environ.get("ETHERSCAN_API_KEY") or "").strip() or None,
            db_path=os.environ.get("TRADEDESK_DB_PATH", "data/tradedesk.sqlite"),
            collector_enabled=os.environ.get("TRADEDESK_COLLECTOR_ENABLED", "").lower() in ("1", "true", "yes"),
            collect_atm_term_seconds=int(_float("TRADEDESK_COLLECT_ATM_TERM_SECONDS", 300)),
            collect_funding_seconds=int(_float("TRADEDESK_COLLECT_FUNDING_SECONDS", 3600)),
            collect_basis_seconds=int(_float("TRADEDESK_COLLECT_BASIS_SECONDS", 300)),
            retention_atm_term_days=int(_float("TRADEDESK_RETENTION_ATM_TERM_DAYS", 365)),
            retention_funding_days=int(_float("TRADEDESK_RETENTION_FUNDING_DAYS", 365)),
            retention_basis_days=int(_float("TRADEDESK_RETENTION_BASIS_DAYS", 365)),
            retention_seconds=int(_float("TRADEDESK_RETENTION_SECONDS", 86_400)),
            collect_liquidations_enabled=os.environ.get("TRADEDESK_COLLECT_LIQUIDATIONS_ENABLED", "").lower() in ("1", "true", "yes"),
            collect_liquidations_venues=os.environ.get("TRADEDESK_COLLECT_LIQUIDATIONS_VENUES", "binance,bybit,okx"),
            collect_liquidations_window_seconds=int(_float("TRADEDESK_COLLECT_LIQUIDATIONS_WINDOW_SECONDS", 60)),
            collect_liquidations_restart_seconds=int(_float("TRADEDESK_COLLECT_LIQUIDATIONS_RESTART_SECONDS", 5)),
            collect_liquidations_bybit_symbols=os.environ.get("TRADEDESK_COLLECT_LIQUIDATIONS_BYBIT_SYMBOLS", "BTCUSDT,ETHUSDT,SOLUSDT"),
            collect_liquidations_okx_inst_type=os.environ.get("TRADEDESK_COLLECT_LIQUIDATIONS_OKX_INST_TYPE", "SWAP"),
            collect_book_walls_enabled=os.environ.get("TRADEDESK_COLLECT_BOOK_WALLS_ENABLED", "").lower() in ("1", "true", "yes"),
            collect_book_walls_venues=os.environ.get(
                "TRADEDESK_COLLECT_BOOK_WALLS_VENUES", "binance,bybit,binance_spot,coinbase,okx_spot,bybit_spot"
            ),
            collect_book_walls_symbols=os.environ.get("TRADEDESK_COLLECT_BOOK_WALLS_SYMBOLS", "BTCUSDT,ETHUSDT"),
            collect_book_walls_window_seconds=int(_float("TRADEDESK_COLLECT_BOOK_WALLS_WINDOW_SECONDS", 900)),
            collect_book_walls_restart_seconds=int(_float("TRADEDESK_COLLECT_BOOK_WALLS_RESTART_SECONDS", 2)),
            retention_book_wall_open_days=int(_float("TRADEDESK_RETENTION_BOOK_WALL_OPEN_DAYS", 0)),
            collect_ohlcv_hist_enabled=os.environ.get("TRADEDESK_COLLECT_OHLCV_HIST_ENABLED", "").lower() in ("1", "true", "yes"),
            collect_ohlcv_hist_markets=os.environ.get("TRADEDESK_COLLECT_OHLCV_HIST_MARKETS", ""),
            collect_ohlcv_hist_seconds=int(_float("TRADEDESK_COLLECT_OHLCV_HIST_SECONDS", 3600)),
            collect_ohlcv_hist_backfill_days=int(_float("TRADEDESK_OHLCV_HIST_BACKFILL_DAYS", 365)),
            retention_ohlcv_hist_days=int(_float("TRADEDESK_RETENTION_OHLCV_HIST_DAYS", 0)),
            collect_supply_enabled=os.environ.get("TRADEDESK_COLLECT_SUPPLY_ENABLED", "1").lower() in ("1", "true", "yes"),
            collect_supply_seconds=int(_float("TRADEDESK_COLLECT_SUPPLY_SECONDS", 86_400)),
            collect_supply_pages=int(_float("TRADEDESK_COLLECT_SUPPLY_PAGES", 4)),
            collect_supply_extra_ids_path=os.environ.get("TRADEDESK_COLLECT_SUPPLY_EXTRA_IDS_PATH", ""),
            collect_traders_enabled=os.environ.get("TRADEDESK_COLLECT_TRADERS_ENABLED", "1").lower() in ("1", "true", "yes"),
            collect_traders_seconds=int(_float("TRADEDESK_COLLECT_TRADERS_SECONDS", 86_400)),
            collect_traders_positions_seconds=int(_float("TRADEDESK_COLLECT_TRADERS_POSITIONS_SECONDS", 3_600)),
            traders_top_n=int(_float("TRADEDESK_TRADERS_TOP_N", 100)),
            traders_min_account_usd=_float("TRADEDESK_TRADERS_MIN_ACCOUNT_USD", 500_000.0),
            traders_pm_pages=int(_float("TRADEDESK_TRADERS_PM_PAGES", 10)),
            paper_carry_enabled=os.environ.get("TRADEDESK_PAPER_CARRY_ENABLED", "").lower() in ("1", "true", "yes"),
            paper_carry_seconds=int(_float("TRADEDESK_PAPER_CARRY_SECONDS", 600)),
            paper_carry_a_entries_enabled=os.environ.get("TRADEDESK_PAPER_CARRY_A_ENTRIES_ENABLED", "").lower() in ("1", "true", "yes"),
            assistant_snapshot_enabled=os.environ.get("TRADEDESK_ASSISTANT_SNAPSHOT_ENABLED", "").lower() in ("1", "true", "yes"),
            assistant_snapshot_seconds=int(_float("TRADEDESK_ASSISTANT_SNAPSHOT_SECONDS", 600)),
            assistant_snapshot_path=os.environ.get("TRADEDESK_ASSISTANT_SNAPSHOT_PATH", ""),
            pm_gap_enabled=os.environ.get("TRADEDESK_PM_GAP_ENABLED", "").lower() in ("1", "true", "yes"),
            pm_gap_seconds=int(_float("TRADEDESK_PM_GAP_SECONDS", 3600)),
            assistant_paper_enabled=os.environ.get("TRADEDESK_ASSISTANT_PAPER_ENABLED", "").lower() in ("1", "true", "yes"),
            assistant_paper_seconds=int(_float("TRADEDESK_ASSISTANT_PAPER_SECONDS", 3600)),
            assistant_paper_deposit_usd=_float("TRADEDESK_ASSISTANT_PAPER_DEPOSIT_USD", 10_000.0),
            assistant_paper_risk_pct=_float("TRADEDESK_ASSISTANT_PAPER_RISK_PCT", 1.0),
            # TRADEDESK_PAPER_ prefix: already on the deploy/features.env allow-list (src/tradedesk/features.py)
            plan_resolve_enabled=os.environ.get("TRADEDESK_PAPER_PLAN_RESOLVE_ENABLED", "").lower() in ("1", "true", "yes"),
            plan_resolve_seconds=int(_float("TRADEDESK_PAPER_PLAN_RESOLVE_SECONDS", 3600)),
            forecast_log_enabled=os.environ.get("TRADEDESK_PAPER_FORECAST_LOG_ENABLED", "").lower() in ("1", "true", "yes"),
            forecast_log_seconds=int(_float("TRADEDESK_PAPER_FORECAST_LOG_SECONDS", 3600)),
            collect_radar_enabled=os.environ.get("TRADEDESK_COLLECT_RADAR_ENABLED", "").lower() in ("1", "true", "yes"),
            collect_radar_seconds=int(_float("TRADEDESK_COLLECT_RADAR_SECONDS", 3600)),
            collect_option_xvenue_enabled=os.environ.get("TRADEDESK_COLLECT_OPTION_XVENUE_ENABLED", "").lower() in ("1", "true", "yes"),
            collect_option_xvenue_seconds=int(_float("TRADEDESK_COLLECT_OPTION_XVENUE_SECONDS", 3600)),
            retention_option_xvenue_days=int(_float("TRADEDESK_RETENTION_OPTION_XVENUE_DAYS", 365)),
            collect_coinalyze_history_enabled=os.environ.get("TRADEDESK_COLLECT_COINALYZE_HISTORY_ENABLED", "").lower()
            in ("1", "true", "yes"),
            collect_coinalyze_history_venues=os.environ.get("TRADEDESK_COLLECT_COINALYZE_HISTORY_VENUES", "binance"),
            collect_coinalyze_history_seconds=int(_float("TRADEDESK_COLLECT_COINALYZE_HISTORY_SECONDS", 3600)),
            collect_coinalyze_history_backfill_days=int(_float("TRADEDESK_COLLECT_COINALYZE_HISTORY_BACKFILL_DAYS", 1460)),
            retention_coinalyze_history_days=int(_float("TRADEDESK_RETENTION_COINALYZE_HISTORY_DAYS", 0)),
            collect_tradfi_spread_enabled=os.environ.get("TRADEDESK_COLLECT_TRADFI_SPREAD_ENABLED", "").lower() in ("1", "true", "yes"),
            collect_tradfi_spread_seconds=int(_float("TRADEDESK_COLLECT_TRADFI_SPREAD_SECONDS", 60)),
            retention_tradfi_spread_days=int(_float("TRADEDESK_RETENTION_TRADFI_SPREAD_DAYS", 365)),
            collect_hl_oi_cap_enabled=os.environ.get("TRADEDESK_COLLECT_HL_OI_CAP_ENABLED", "").lower() in ("1", "true", "yes"),
            collect_hl_oi_cap_seconds=int(_float("TRADEDESK_COLLECT_HL_OI_CAP_SECONDS", 600)),
            collect_hip4_enabled=os.environ.get("TRADEDESK_COLLECT_HIP4_ENABLED", "").lower() in ("1", "true", "yes"),
            collect_hip4_seconds=int(_float("TRADEDESK_COLLECT_HIP4_SECONDS", 1800)),
            collect_margin_borrow_enabled=os.environ.get("TRADEDESK_COLLECT_MARGIN_BORROW_ENABLED", "").lower() in ("1", "true", "yes"),
            collect_margin_borrow_seconds=int(_float("TRADEDESK_COLLECT_MARGIN_BORROW_SECONDS", 600)),
            retention_margin_borrow_days=int(_float("TRADEDESK_RETENTION_MARGIN_BORROW_DAYS", 0)),
            collect_margin_signal_enabled=os.environ.get("TRADEDESK_COLLECT_MARGIN_SIGNAL_ENABLED", "").lower() in ("1", "true", "yes"),
            collect_margin_signal_seconds=int(_float("TRADEDESK_COLLECT_MARGIN_SIGNAL_SECONDS", 600)),
            collect_flow_snapshot_enabled=os.environ.get("TRADEDESK_COLLECT_FLOW_SNAPSHOT_ENABLED", "").lower() in ("1", "true", "yes"),
            collect_flow_snapshot_seconds=int(_float("TRADEDESK_COLLECT_FLOW_SNAPSHOT_SECONDS", 600)),
            collect_cycle_regime_enabled=os.environ.get("TRADEDESK_COLLECT_CYCLE_REGIME_ENABLED", "").lower() in ("1", "true", "yes"),
            collect_cycle_regime_seconds=int(_float("TRADEDESK_COLLECT_CYCLE_REGIME_SECONDS", 300)),
            collect_coingecko_trending_enabled=os.environ.get("TRADEDESK_COLLECT_COINGECKO_TRENDING_ENABLED", "").lower()
            in ("1", "true", "yes"),
            collect_coingecko_trending_seconds=int(_float("TRADEDESK_COLLECT_COINGECKO_TRENDING_SECONDS", 600)),
            collect_option_legs_enabled=os.environ.get("TRADEDESK_COLLECT_OPTION_LEGS_ENABLED", "").lower() in ("1", "true", "yes"),
            collect_option_legs_seconds=int(_float("TRADEDESK_COLLECT_OPTION_LEGS_SECONDS", 600)),
            collect_pm_cpi_enabled=os.environ.get("TRADEDESK_COLLECT_PM_CPI_ENABLED", "").lower() in ("1", "true", "yes"),
            collect_pm_cpi_seconds=int(_float("TRADEDESK_COLLECT_PM_CPI_SECONDS", 600)),
            http_bearer_tokens=os.environ.get("TRADEDESK_HTTP_BEARER_TOKENS") or os.environ.get("TRADEDESK_HTTP_BEARER_TOKEN", ""),
            alerts_enabled=os.environ.get("TRADEDESK_ALERTS_ENABLED", "").lower() in ("1", "true", "yes"),
            alerts_rules_path=os.environ.get("TRADEDESK_ALERTS_RULES_PATH", ""),
            alerts_seconds=int(_float("TRADEDESK_ALERTS_SECONDS", 60)),
            alerts_default_cooldown=int(_float("TRADEDESK_ALERTS_DEFAULT_COOLDOWN", 1800)),
            alerts_health_enabled=os.environ.get("TRADEDESK_ALERTS_HEALTH_ENABLED", "1").lower() in ("1", "true", "yes"),
            alerts_health_min_failures=int(_float("TRADEDESK_ALERTS_HEALTH_MIN_FAILURES", 3)),
            alerts_health_cooldown=int(_float("TRADEDESK_ALERTS_HEALTH_COOLDOWN", 900)),
            alerts_health_confirm=int(_float("TRADEDESK_ALERTS_HEALTH_CONFIRM", 600)),
            telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN") or None,
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID") or None,
            telegram_topic_alerts=int(os.environ["TELEGRAM_TOPIC_ALERTS"])
            if os.environ.get("TELEGRAM_TOPIC_ALERTS", "").isdigit()
            else None,
        )
