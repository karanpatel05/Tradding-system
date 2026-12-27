"""Application configuration, loaded from environment / .env.

Design notes
------------
* ``provider_secret`` (the Tastytrade OAuth client secret) is **optional at boot**.
  The app must start and render the auth panel even when it is missing — in that
  case the auth flow reports an "OAuth not configured" state instead of crashing.
* Secrets (provider secret, refresh token, session token) live server-side only
  and are never serialized to any frontend-facing response model.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The backend package root (…/backend). Persistence paths are anchored here so the
# session store, candle cache, and SQLite DB are the SAME files regardless of the
# working directory uvicorn is launched from — otherwise a different CWD silently
# "loses" the saved secret, cached backtests, and trade history.
_BASE_DIR = Path(__file__).resolve().parent.parent


def _settings_path() -> str | None:
    from app.settings_file import env_path
    path = env_path()
    return str(path) if path else None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # The one settings path (app.settings_file, ADR-0008): backend/.env unless
        # APP_ENV_FILE says otherwise (relative to backend/, never the process CWD: the
        # LaunchAgent runs uvicorn from the repo root, which is how saved Tastytrade
        # creds once vanished on every restart). APP_ENV_FILE="" loads no file.
        env_file=_settings_path(),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- App ---
    app_name: str = "Multi-Strategy Trading System"
    environment: str = "development"
    # Secret used to sign the app session cookie. Override in production.
    app_secret_key: str = "dev-insecure-change-me"
    # Extra Host names the server answers to (comma-separated; "*" = any). IP addresses,
    # localhost and *.local always pass; anything else is refused (DNS-rebinding guard,
    # app/auth/host_guard.py). The hosted Docker stack passes its SITE_ADDRESS here.
    allowed_hosts: str = ""
    # Comma-separated list of allowed CORS origins (the Vite dev server by default).
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # --- Database ---
    # Defaults to a local async SQLite file so the app runs with zero infra.
    # docker-compose overrides this with a Postgres URL.
    # A scratch dev DB unless DATABASE_URL names one (ADR-0008 phase 2a): a manual run
    # from the main checkout must never open the live trading.db by default. The live
    # service exports its DATABASE_URL explicitly (scripts/run_live.sh).
    database_url: str = f"sqlite+aiosqlite:///{_BASE_DIR / 'dev.db'}"

    # --- Tastytrade (OAuth personal grant; my.tastytrade.com → API access) ---
    # Sole broker and data source: live quotes/streaming/accounts/orders AND
    # historical bars, all via the Tastytrade SDK. "Authenticated" means the OAuth
    # pair verifies (see app/broker/status.py). Bulk backtests still read cached
    # data_cache/*.
    tt_provider_secret: str = ""     # env TT_PROVIDER_SECRET
    tt_refresh_token: str = ""       # env TT_REFRESH_TOKEN
    tt_account_number: str = ""      # blank -> first account on the login

    # --- Alpaca (status display only; the app never routes orders via Alpaca) ---
    apca_api_key_id: str = ""        # env APCA_API_KEY_ID
    apca_api_secret_key: str = ""    # env APCA_API_SECRET_KEY
    apca_api_base_url: str = "https://paper-api.alpaca.markets"  # env APCA_API_BASE_URL
    # Live mode (ALPACA_ACCOUNT_MODE=live, the process environment only - never here):
    # the most XSP flies / QQQ spreads a day. Unset: 1 in live mode, no cap in paper.
    xsp_fly_max_flies: int | None = None        # env XSP_FLY_MAX_FLIES
    qqq_spread_max_spreads: int | None = None   # env QQQ_SPREAD_MAX_SPREADS
    # Mid sanity guard: reject crossed/wide/jumpy option mids (see marketdata/sanity.py).
    sanity_rel_spread: float = 0.35
    sanity_abs_spread: float = 2.50
    sanity_max_jump_pct: float = 0.50
    sanity_jump_window_seconds: int = 900

    # --- Historical data cache ---
    # Candle history (daily + 5-min) is cached to local disk after the first pull
    # so reopening the strategy page reads from the cache instead of re-hitting the
    # API. The cache dir is git-ignored. TTL controls how stale a cache entry may be
    # before a refetch (a failed refetch falls back to the stale cache).
    history_cache_enabled: bool = True
    history_cache_dir: str = str(_BASE_DIR / "data_cache")
    history_cache_ttl_hours: float = 12.0
    # Equities/ETFs to archive after each regular session. Empty disables the job.
    market_archive_symbols: str = "SPY,QQQ,DIA,IWM,VIXY,NVDA,AAPL,TSLA,MSFT,AMZN"

    # When set (the web/hosted run mode sets FRONTEND_DIST), the API also serves the built
    # React app from this directory at "/" with SPA fallback. Empty in dev (Vite serves UI).
    frontend_dist: str = ""

    vix_wait_poll_seconds: int = 5   # while flat + VIX > entry ceiling, re-check VIX this often

    # --- Engine ---
    max_strategies: int = 5
    # How often (seconds) each active strategy worker re-scans the universe.
    scan_interval_seconds: int = 60

    # --- Leftover of the removed order-routing switch (ADR-0029, for one release) ---
    # Orders always go to the configured Alpaca account; only the armed live service sends
    # them. A line still found here that isn't a clear "true" blocks NEW entries only, with
    # an alert (account_mode.leftover_switch_off, the one reader). PR D removes it.
    enable_live_orders: bool = True

    @field_validator("enable_live_orders", mode="before")
    @classmethod
    def _leftover_never_stops_the_start(cls, value) -> bool:
        """An emptied or mistyped line must not fail the settings: the service would not
        start, and Kill, closes and stops would be gone with it."""
        return value is True or str(value).strip().lower() in ("1", "true", "t", "yes", "y", "on")

    # Log every event-loop callback that runs longer than this many milliseconds
    # (asyncio debug mode's slow-callback warning), so a stalled request shows what held
    # the loop. 0 = off. Debug mode adds some overhead; turn it on to investigate.
    asyncio_slow_callback_ms: float = 0.0
    # ADR-0014 step 2: the trader listens to Alpaca paper's trade_updates stream and logs
    # the app's order events (TRADE_STREAM lines, GET /api/orders/latency "stream"). Log
    # only: it drives no order or booking. OFF by default: SYSTEM MAINTAINENCE turns it on
    # (TRADE_STREAM_SHADOW=true) once the connection-limit probe result is in.
    trade_stream_shadow: bool = False

    # --- QQQ first-hour credit spread (runs OUTSIDE this app) ---
    # Folder of the external live runner (com.karan.spreadlive). Read-only: the app
    # reads its lock + live_state.json to show status and to refuse activation.
    qqq_spread_live_dir: str = str(Path.home() / "live_system_maintenance" / "live")
    # In-app run (orders to Alpaca PAPER only, Tastytrade for data). Mirrors the
    # external runner's defaults (live_strategy.py parse_args), minus its model exit:
    # with hold_to_expiry (ADR-0022, the default) the in-app strategy holds every spread
    # through its expiry; false restores the 15:50 / 15:55 close (after a restart).
    qqq_spread_max_contracts: int = 1            # fixed size for tests/replays only; live sizes come from the fund snapshot
    qqq_spread_min_credit: float = 0.02          # per share; below this, stand down
    qqq_spread_reprice_seconds: float = 15.0
    qqq_spread_grace_minutes: int = 10
    qqq_spread_final_close_seconds: int = 600    # 15:50 ET sweep
    qqq_spread_close_deadline_seconds: int = 300  # aim flat by 15:55 ET
    qqq_spread_improve_cents: int = 1            # first entry order: natural + this, below the mid; 0 = off
    qqq_spread_hold_to_expiry: bool = True       # ADR-0022: no 15:50 close; false = the old close
    qqq_spread_pin_band: float = 0.15            # ADR-0022: a strike within this of the 15:59 close = pin

    # --- 0DTE iron fly: XSP (xsp_iron_fly). IronFlyParams.for_xsp always holds XSP to cash
    # settlement with the 1.5x ask stop and never closes a stop with a market order. (The
    # SPY iron fly was removed from the app, ADR-0013.) ---
    # "alpaca_paper" (the only trading mode): REAL orders and fills on the Alpaca paper
    # account through the app's tagged order path; only the armed live service sends them.
    # "live" is refused. There is no simulated mode.
    xsp_fly_mode: str = "alpaca_paper"
    xsp_fly_entry_time: str = "09:45"            # ET
    xsp_fly_wing_width: float = 10.0             # index points
    xsp_fly_stop_mult: float = 1.5               # per short leg
    xsp_fly_capital_per_fly: float = 3000.0      # the user, 2026-12-22 (was 5000)
    xsp_fly_close_before_settlement: bool = False
    # Sizing: 1 fly per capital_per_fly of equity (min 1 while equity covers one fly's
    # max loss), equity = starting equity + the strategy's cumulative realized P&L.
    xsp_fly_starting_equity: float = 5000.0
    xsp_fly_max_daily_loss_per_contract: float = 1000.0  # $ x flies that day; halts entries
    xsp_fly_flatten_on_daily_loss: bool = False
    xsp_fly_max_leg_spread: float = 0.15         # index points
    xsp_fly_max_quote_age: float = 5.0           # seconds
    # ADR-0018 (user 2026-12-15): XSP trades 13:00 half days. The gate only stops a day
    # with under an hour left at the signal (195 min on a half day passes).
    xsp_fly_min_minutes_to_close: float = 60.0
    # Entry cutoff = min(15:00, close - this): 15:00 on a normal day, 12:30 on a half day.
    xsp_fly_entry_fill_cutoff_before_close: float = 30.0   # minutes
    # ADR-0019 re-centering of an unfilled entry (0 distance = off).
    xsp_fly_recenter_distance: float = 1.0          # index points from the body
    xsp_fly_recenter_confirm_seconds: float = 3.0
    xsp_fly_recenter_cooldown_seconds: float = 30.0
    # ADR-0021: the first order walks from natural + 0.5 x gap down to the natural over
    # 15 s (either 0 = price at the natural from the first order).
    xsp_fly_entry_walk_fraction: float = 0.5
    xsp_fly_entry_walk_seconds: float = 15.0
    # Settlement true-up (user 2026-12-18): also true up days settled before it existed,
    # from this ISO date ("" = only days the runner marked provisional).
    xsp_fly_settlement_trueup_since: str = ""
    xsp_fly_entry_grace_seconds: float = 120.0
    # ADR-0012: the measured actual (alpaca-fees-2026-12-08.md, 12-07 paper FEE rows), the
    # same-day estimate; the next-day reconciler books Alpaca's real fees beside it.
    xsp_fly_fees_per_contract: float = 0.61
    xsp_fly_stop_trigger: str = "ask"            # "ask" | "mark"
    # Broker-side stop per short leg (Alpaca buy_to_close STOP-LIMIT order), placed as
    # soon as the entry fills, triggered this many dollars below the stop level, limit at
    # the stop level + max($0.30, 10%); the app's own stop is the backstop.
    xsp_fly_broker_stops: bool = True
    xsp_fly_broker_stop_offset: float = 0.10

    # --- 9/15 EMA Scalping strategy (strategy_1) ---
    # Signal: EMA9/EMA15 on 5-min candles; ATR(14) for slope/stop scaling.
    ema_fast: int = 9
    ema_slow: int = 15
    ema_atr_length: int = 14
    ema_candle_interval: str = "5m"
    # Slope strength: EMA15 linear-regression slope over N candles must exceed
    # ema_slope_min * ATR (positive for longs, negative for shorts).
    ema_slope_lr_lookback: int = 10
    ema_slope_min: float = 0.20
    # Small lookback used for the daily-scanner trend slope + regime warmup.
    ema_slope_lookback: int = 3
    # Sideways/chop reject: stand down when |EMA9 − EMA15| < this * ATR.
    ema_sideways_min_sep_atr: float = 0.15
    # Entry validation: reject extended entries where |price − EMA15| > this * ATR.
    ema_max_entry_distance_atr: float = 2.0
    # Stop = beyond the entry candle's low/high by this * ATR (buffer). Target 1:2.
    ema_stop_buffer_atr: float = 0.10
    ema_risk_reward: float = 2.0
    # An armed entry trigger expires if not hit within this many bars.
    ema_entry_expiry_bars: int = 3
    # Max new entries per trading day (best-fit selection trades the top setup).
    ema_max_trades_per_day: int = 1
    # Modeled per-side slippage (fraction of price) applied to backtest fills.
    ema_slippage_pct: float = 0.0005
    # Scanner (daily) filters → ranked watchlist.
    ema_watchlist_size: int = 10
    ema_trend_ema_length: int = 50       # longer EMA for the daily momentum gate
    ema_min_atr_pct: float = 0.02        # ATR(14)/price floor (volatility)
    ema_min_rel_volume: float = 2.0      # relative volume floor (today vs avg)
    ema_min_gap_pct: float = 0.02        # |open vs prior close| gap floor
    ema_min_avg_volume: int = 1_000_000  # liquidity floor (avg daily shares)
    ema_min_price: float = 10.0          # liquidity floor (min price)
    # Premarket-volume filter is OPT-IN: standard daily/5m candles don't carry
    # premarket volume, so it's off by default (needs extended-hours data).
    ema_use_premarket_filter: bool = False
    ema_min_premarket_volume: int = 100_000
    # Regime filter: only long when SPY above its EMAs, only short when below.
    ema_regime_filter: bool = True
    ema_regime_symbol: str = "SPY"
    # Session window (US/Eastern, 24h "HH:MM"). Flat by the cutoff, no overnight.
    ema_session_start_et: str = "09:35"
    ema_session_cutoff_et: str = "15:45"

    # --- 9/15 EMA Crossover strategy (stock-only, long + short) ---
    # Configurable watchlist (comma-separated). The strategy operates only on these.
    watchlist: str = "TSLA,NVDA,AMD,PLTR,COIN,MSTR,META,NFLX,AMZN,SMCI"
    # Signal: EMA9/EMA15 crossover on 5-min candles.
    xover_fast: int = 9
    xover_slow: int = 15
    xover_atr_length: int = 14
    xover_candle_interval: str = "5m"
    # Entry confirmation: bar volume > multiplier × average volume over the window.
    xover_vol_avg_window: int = 20
    xover_vol_multiplier: float = 1.5
    # EMA slope sign gate: EMA[i] − EMA[i − slope_lookback] must be > 0 (long) / < 0 (short).
    xover_slope_lookback: int = 3
    # Stop = stop_atr_mult × ATR from entry; target = risk_reward × risk. Configurable.
    xover_stop_atr_mult: float = 1.5
    xover_risk_reward: float = 2.0
    # Higher-timeframe (15m) trend filter: long only when fastHTF>slowHTF. On by default.
    xover_use_htf_filter: bool = True
    xover_htf_interval: str = "15m"
    xover_htf_fast: int = 20
    xover_htf_slow: int = 50
    # Universe filters (eligibility): price floor, liquidity, in-play, volatility.
    xover_min_price: float = 10.0
    xover_min_avg_volume: int = 1_000_000
    xover_min_rel_volume: float = 2.0
    xover_min_atr_pct: float = 0.02
    # RTH session gate (ET). Entries only within [start, cutoff); any open position
    # is force-flat at/after close (no overnight/extended-hours holds). EMAs still
    # compute over all bars — only entries/exits are time-gated (parity-preserving).
    xover_use_rth_filter: bool = True
    xover_session_start_et: str = "09:30"
    xover_session_cutoff_et: str = "15:55"
    xover_session_close_et: str = "16:00"
    # Risk engine (multi-position). Sizing is risk-fractional: shares =
    # floor(equity × risk_per_trade_pct / per-share risk), then capped by the
    # remaining buying-power pool (allocation − Σ open notionals). The portfolio
    # limits gate how many positions / how much aggregate risk / loss is allowed
    # before the worker stands down. ``equity`` = the strategy's capital_allocation.
    xover_risk_per_trade_pct: float = 0.01   # risk 1% of allocation per trade
    xover_max_positions: int = 5             # max concurrent open positions
    xover_max_portfolio_risk_pct: float = 0.05  # max aggregate open risk (5%)
    xover_max_daily_loss_pct: float = 0.03   # halt new entries after a 3% day
    xover_max_trades_per_day: int = 20       # max new entries per trading day

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def watchlist_symbols(self) -> list[str]:
        return [s.strip().upper() for s in self.watchlist.split(",") if s.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
