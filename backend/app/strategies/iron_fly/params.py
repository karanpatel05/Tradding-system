"""XSP 0DTE iron fly parameters (env-driven via Settings, prefix ``XSP_FLY_``).

The strategy rules (entry time, wing width, 1.5x per-leg stop, hold to settlement) are
fixed by the spec; everything else here is execution hygiene or a risk limit.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
from datetime import date, datetime, time, timedelta


def _hhmm(s: str) -> time:
    hh, mm = s.strip().split(":")[:2]
    return time(int(hh), int(mm))


@dataclass(frozen=True)
class IronFlyParams:
    # --- strategy rules (spec; do not add variations) ---
    ticker: str = "XSP"
    entry_time: time = time(9, 45)          # ET
    wing_width: float = 10.0                # index points
    stop_mult: float = 1.5                  # per short leg, x its entry fill
    capital_per_fly: float = 3000.0         # 1 fly per this much equity (2026-12-22; was 5000)
    starting_equity: float = 5000.0         # equity = this + the strategy's realized P&L
    close_before_settlement: bool = False
    flatten_minutes_before_close: float = 2.0   # 15:58 on a 16:00 close

    # --- risk limits / circuit breakers ---
    max_daily_loss_per_contract: float = 1000.0  # $ per fly sized that day; halts entries
    flatten_on_daily_loss: bool = False
    max_leg_spread: float = 0.15            # index points, any leg at entry
    max_quote_age: float = 5.0              # seconds, underlying spot at entry
    min_minutes_to_close: float = 60.0      # ADR-0018: half days (195 min at 09:45) trade
    # A worker first started later than this after entry_time records the day as missed.
    # At the signal, bad data (a missing/stale quote or spot, a wide leg, a stub) is
    # re-checked every second until entry_fill_cutoff, never skipped (user 2026-12-15);
    # past this it alerts once. Only an unreadable fund snapshot skips at this point.
    entry_grace_seconds: float = 120.0

    # --- execution ---
    mode: str = "alpaca_paper"              # the only trading mode; "live" is refused
    multiplier: int = 100
    tick: float = 0.01
    fees_per_contract: float = 1.00         # $ per contract per fill (open or close)
    limit_through: float = 0.05             # marketable-limit offset through the touch
    # Entry (user 2026-12-10, floor removed 2026-12-15: "No floor at all"): each try is
    # priced at the FRESH natural credit of the 4-leg fly (short bids - long asks;
    # "natural"), with no floor; entry_min_credit (unset by default) is an optional
    # minimum that can only raise it. Re-read every entry_window_seconds and resent
    # only when that moves the limit by >= 1 cent, until every sized fly fills or
    # entry_fill_cutoff (15:00 ET); same quantity as sized at the signal; every order is
    # a complete 4-leg fly. entry_price_basis "mid" restores the 12-08 rule (exact fresh
    # mid, rounded up; with the optional concession ladder below, all off by default).
    entry_price_basis: str = "natural"
    entry_min_credit: float | None = None
    # Stub guard (user 2026-12-10; never skips since 2026-12-15): a natural credit more
    # than entry_max_natural_gap below the mid is never sold at. At the signal: no order,
    # re-read every second until clean (alerted once after entry_stub_wait_seconds), else
    # the day ends unfilled at entry_fill_cutoff. On every later try: the resting order
    # keeps resting and the book is re-read next second. 0.20: above every gap on record (<= 0.13 on
    # the 10-fly days, 0.18 on the 1-lot 11-25), under the 0.30 that four legs each just
    # inside max_leg_spread (0.15) could reach.
    entry_max_natural_gap: float = 0.20
    entry_stub_wait_seconds: float = 10.0
    entry_mid_tries: int = 0
    entry_reprice_step: float = 0.0
    entry_reprice_seconds: float = 0.0      # pause between refreshes (none)
    max_entry_concession: float = 0.0
    entry_window_seconds: float = 1.0       # refresh cadence: read quotes + the order
    entry_max_tries: int | None = None      # None: no cap; entry_fill_cutoff bounds it
    entry_fill_cutoff: time = time(15, 0)   # ET: stop trying to fill the entry (ceiling)
    # ADR-0018: and never later than this many minutes before the session's close, so
    # the cutoff is min(15:00, close - 30) = 15:00 on a normal day, 12:30 on a half day.
    entry_fill_cutoff_before_close: float = 30.0
    # Re-centering (user 2026-12-15, ADR-0019): while the entry is unfilled and nothing has
    # filled, move the fly to the strike nearest the live spot once spot has been at least
    # recenter_distance from the body for recenter_confirm_seconds, at most once every
    # recenter_cooldown_seconds. Same qty, same wing width; frozen at the first fill.
    # recenter_distance 0 = off.
    recenter_distance: float = 1.0
    recenter_confirm_seconds: float = 3.0
    recenter_cooldown_seconds: float = 30.0
    # The 15 s walk (user 2026-12-15, ADR-0021): each try's limit = live natural +
    # round_down(entry_walk_fraction x live gap x max(0, 1 - t/entry_walk_seconds)), t =
    # seconds since the fly's first order (after any waits; restarts on a re-center;
    # partial fills keep the clock). From t = entry_walk_seconds on, the natural rule.
    # Either 0 = the natural rule from the first order.
    entry_walk_fraction: float = 0.5
    entry_walk_seconds: float = 15.0
    # Settlement true-up (user 2026-12-18): days settled before the true-up existed are
    # trued up only from this date (None: only days the runner marked provisional).
    settlement_trueup_since: date | None = None
    rate_limit_backoff_seconds: float = 2.0 # after a 429 on a resend
    entry_legged_attempts: int = 7          # marketable tries per leg (no-combo executors)
    # Completing an unpaired entry leg in-process (user 2026-12-08): completion_mid_tries
    # at the fresh mid (1 s each), then marketable for up to completion_marketable_seconds;
    # still unpaired -> unwind the excess and halt with an alert.
    completion_mid_tries: int = 5
    completion_marketable_seconds: float = 60.0
    # While the entry chases its unfilled remainder, the flies already filled are protected
    # by the entry loop itself: a stop touch, the daily-loss limit, or their quotes stale this
    # long ends the chase and hands them to the normal stops (stop levels, broker stops,
    # app monitoring).
    entry_chase_stale_seconds: float = 5.0
    # The end-of-day Alpaca fill check: an unreadable broker is retried this many more
    # times, this far apart, before the day is reported unverified (alert only).
    eod_check_retries: int = 3
    eod_check_retry_seconds: float = 15.0
    # The app's own stop close at the fresh mid every second until filled, no cap (user
    # 2026-12-08; XSP only, set by for_xsp). Single legs at/above $3.00 round up to the
    # next nickel. Emergency exits (kill switch, flattens) stay marketable.
    stop_close_at_mid: bool = False
    # Optional drift guard: stop if the live mid falls this far below the signal's mid.
    # OFF (None) by user decision 2026-12-08 ("No guard"): tries follow the live mid
    # wherever it goes. Sizing and max loss stay as fixed at the signal.
    entry_max_drift: float | None = None
    entry_quote_wait_seconds: float = 0.25  # stale/missing leg quote: wait, not a try
    # Quote priming: this long before entry_time, look up the chain, subscribe the spot,
    # then (once a fresh spot arrives) the body +-prime_strike_band strikes and the wings
    # +-prime_strike_band, so 09:45 doesn't wait for the first quotes. 0 = off.
    prime_seconds_before: float = 60.0
    prime_spot_wait_seconds: float = 30.0
    prime_strike_band: int = 2
    monitor_interval: float = 1.0           # stop-monitor cadence, seconds
    stop_trigger: str = "ask"               # "ask" (buy-to-close price) | "mark"
    close_retry_seconds: float = 1.0
    feed_stale_alert_seconds: float = 30.0
    # Stop trigger quote guard (2026-11-25 stub-quote stop): a stop acts only on a fresh,
    # two-sided, sane quote, confirmed by a second qualifying quote >= stop_confirm_seconds
    # later; the stop close limit is capped near the mid and steps up per attempt.
    stop_max_quote_age: float = 5.0         # seconds
    stop_max_spread_abs: float = 0.50       # index points
    stop_max_spread_pct: float = 0.25       # of the mid
    stop_confirm_seconds: float = 1.0
    stop_close_cap_abs: float = 0.30
    stop_close_cap_pct: float = 0.10
    stop_held_alert_seconds: float = 30.0   # alert once when a stop is held back this long
    stop_held_near_fraction: float = 0.80   # stale-quote alert only if last price >= 80% of stop
    feed_quiet_max_move: float = 0.0025     # underlying move (fraction) since a quote = "not quiet"
    # XSP cash settlement: wait this long after the close before reading the settlement
    # value, and keep retrying it until the timeout (then a later start settles it).
    settlement_delay_seconds: float = 60.0
    settlement_timeout_minutes: float = 60.0
    # Broker-side stops: right after the entry fills, one Alpaca buy_to_close
    # STOP-LIMIT DAY order per short leg, triggered broker_stop_offset below its stop
    # level, limit at the stop level + max(stop_close_cap_abs, stop_close_cap_pct x level). The app's own stop stands down while it rests and takes over if it is
    # rejected/cancelled/expired, or if the app's stop condition has held for
    # broker_stop_backstop_seconds without the broker stop firing. Off by default here;
    # the live strategy turns it on from settings (XSP_FLY_BROKER_STOPS). Prices are on the underlying's option tick (XSP: nickels
    # from $3.00); see IronFlyRunner._broker_stop_prices.
    broker_stops: bool = False
    broker_stop_offset: float = 0.10        # $ below the stop level
    broker_stop_poll_seconds: float = 5.0   # how often a resting stop is read back
    # After the close, keep reading a still-working (DAY) broker stop until Alpaca reports
    # it terminal (it expired at 16:00:10 on 2026-12-08), for up to this long: before the
    # cash-settlement read at close + settlement_delay_seconds.
    broker_stop_close_wait_seconds: float = 50.0
    # Extra wait beyond the app's own stop confirmation (stop_confirm_seconds) before
    # the app takes over from a resting broker stop. 0 = the app acts exactly when it
    # would without broker stops.
    broker_stop_backstop_seconds: float = 0.0
    # Stub-offer guard: a stub offer can trigger the stop-limit on a move that never
    # happened (the limit stops it paying the stub, but the leg would close early).
    # While the short's quote near the trigger is stubby (wide or one-sided), the broker
    # stop is paused (cancelled) and the app's guarded stop handles the leg; it is
    # re-placed once the quote has been healthy this long.
    broker_stop_resume_seconds: float = 3.0
    # A stop POST whose result is unknown (5xx / transport error) never halts the fly:
    # the app's own stop keeps the leg while the order is looked up by its client id
    # every broker_stop_lookup_poll_seconds. Found = adopted; not found for
    # broker_stop_lookup_seconds = treated as not placed; a new stop (new client id) is
    # placed no sooner than broker_stop_retry_seconds after the unknown result, and only
    # once the lookup says the old one doesn't exist and no app order rests on the leg.
    broker_stop_lookup_seconds: float = 10.0
    broker_stop_lookup_poll_seconds: float = 2.0
    broker_stop_retry_seconds: float = 30.0

    def validate(self) -> list[str]:
        errs = []
        if self.ticker != "XSP":
            errs.append("unsupported iron fly underlying (XSP only; SPY was removed, ADR-0013)")
        if self.wing_width <= 0:
            errs.append("wing_width must be > 0")
        if self.stop_mult <= 1:
            errs.append("stop_mult must be > 1")
        if self.capital_per_fly <= 0:
            errs.append("capital_per_fly must be > 0")
        if self.starting_equity <= 0:
            errs.append("starting_equity must be > 0")
        if self.max_daily_loss_per_contract <= 0:
            errs.append("max_daily_loss_per_contract must be > 0")
        if self.stop_trigger not in ("ask", "mark"):
            errs.append("stop_trigger must be 'ask' or 'mark'")
        if self.broker_stop_offset < 0:
            errs.append("broker_stop_offset must be >= 0")
        if not 0 <= self.max_entry_concession <= 1:
            errs.append("max_entry_concession must be between 0 and 1")
        if self.entry_reprice_step < 0 or self.entry_reprice_seconds < 0:
            errs.append("entry_reprice_step and entry_reprice_seconds must be >= 0")
        if self.entry_window_seconds <= 0 or (self.entry_max_tries is not None
                                              and self.entry_max_tries < 1):
            errs.append("entry_window_seconds must be > 0 and entry_max_tries >= 1")
        if self.entry_mid_tries < 0:
            errs.append("entry_mid_tries must be >= 0")
        if self.entry_price_basis not in ("natural", "mid"):
            errs.append("entry_price_basis must be 'natural' or 'mid'")
        if self.entry_min_credit is not None and self.entry_min_credit < 0:
            errs.append("entry_min_credit must be >= 0")
        if self.entry_max_natural_gap <= 0 or self.entry_stub_wait_seconds < 0:
            errs.append("entry_max_natural_gap must be > 0 and entry_stub_wait_seconds >= 0")
        if (self.recenter_distance < 0 or self.recenter_confirm_seconds < 0
                or self.recenter_cooldown_seconds < 0):
            errs.append("recenter_distance, recenter_confirm_seconds and "
                        "recenter_cooldown_seconds must be >= 0")
        if not (0 <= self.entry_walk_fraction < 1 and math.isfinite(self.entry_walk_seconds)
                and 0 <= self.entry_walk_seconds <= 60):
            errs.append("entry_walk_fraction must be in [0, 1) and entry_walk_seconds in "
                        "[0, 60]")
        if self.entry_fill_cutoff_before_close < 0 or self.min_minutes_to_close < 0:
            errs.append("entry_fill_cutoff_before_close and min_minutes_to_close must be >= 0")
        # On the shortest session (a 13:00 half day) the cutoff must still be after entry.
        half = datetime.combine(date(2000, 1, 3), time(13, 0))
        start = datetime.combine(date(2000, 1, 3), self.entry_time)
        if (half - timedelta(minutes=self.entry_fill_cutoff_before_close)) <= start:
            errs.append("entry_fill_cutoff_before_close puts a half day's entry cutoff at or "
                        "before entry_time")
        if self.prime_seconds_before < 0 or self.prime_strike_band < 0:
            errs.append("prime_seconds_before and prime_strike_band must be >= 0")
        if self.mode not in ("alpaca_paper", "live"):
            errs.append("mode must be 'alpaca_paper' (or 'live', which is refused)")
        return errs

    @classmethod
    def for_xsp(cls, settings=None):
        """Live XSP (cash-settled, European, PM-settled): hold surviving legs to the 4:00 pm
        cash settlement at intrinsic. Same 1.5x ask stop with the stub-quote guard.
        Broker-side stop-limit per short from the settings (XSP_FLY_BROKER_STOPS, on by
        default), priced on XSP's tick ($0.01 under $3.00, $0.05 from $3.00) with the limit
        never above the stop-close cap. A skipped, gapped or rejected stop is closed by the
        app at the fresh mid (stop_close_at_mid), never a market order."""
        from app import settings_check
        if settings is None:
            from app.config import get_settings
            settings = get_settings()
        # Always usable, so an open fly is managed whatever the settings say: numbers that don't
        # fit together give way to their defaults (``unfit_settings``: no new entry).
        return settings_check.fitted(settings_check.XSP, cls._xsp, settings)[0]

    @classmethod
    def unfit_settings(cls) -> tuple[str, ...]:
        """The settings that gave way because they don't fit together."""
        from app import settings_check
        from app.config import get_settings
        return settings_check.fitted(settings_check.XSP, cls._xsp, get_settings())[1]

    @classmethod
    def _xsp(cls, settings) -> "IronFlyParams":
        legacy = cls.from_settings(settings)
        return replace(legacy, ticker="XSP", close_before_settlement=False,
                       stop_close_at_mid=True,
                       stop_mult=1.5, stop_trigger="ask", broker_stops=legacy.broker_stops)

    @classmethod
    def from_settings(cls, s=None) -> "IronFlyParams":
        if s is None:
            from app.config import get_settings
            s = get_settings()
        return cls(
            entry_time=_hhmm(s.xsp_fly_entry_time),
            wing_width=s.xsp_fly_wing_width,
            stop_mult=s.xsp_fly_stop_mult,
            capital_per_fly=s.xsp_fly_capital_per_fly,
            close_before_settlement=s.xsp_fly_close_before_settlement,
            starting_equity=s.xsp_fly_starting_equity,
            max_daily_loss_per_contract=s.xsp_fly_max_daily_loss_per_contract,
            flatten_on_daily_loss=s.xsp_fly_flatten_on_daily_loss,
            max_leg_spread=s.xsp_fly_max_leg_spread,
            max_quote_age=s.xsp_fly_max_quote_age,
            min_minutes_to_close=s.xsp_fly_min_minutes_to_close,
            entry_fill_cutoff_before_close=s.xsp_fly_entry_fill_cutoff_before_close,
            recenter_distance=s.xsp_fly_recenter_distance,
            recenter_confirm_seconds=s.xsp_fly_recenter_confirm_seconds,
            recenter_cooldown_seconds=s.xsp_fly_recenter_cooldown_seconds,
            entry_walk_fraction=s.xsp_fly_entry_walk_fraction,
            entry_walk_seconds=s.xsp_fly_entry_walk_seconds,
            settlement_trueup_since=_since(s.xsp_fly_settlement_trueup_since),
            entry_grace_seconds=s.xsp_fly_entry_grace_seconds,
            mode=s.xsp_fly_mode,
            fees_per_contract=s.xsp_fly_fees_per_contract,
            stop_trigger=s.xsp_fly_stop_trigger,
            broker_stops=s.xsp_fly_broker_stops,
            broker_stop_offset=s.xsp_fly_broker_stop_offset,
        )


def _since(value: str) -> date | None:
    """XSP_FLY_SETTLEMENT_TRUEUP_SINCE: an ISO date, or "" (off). An invalid value
    disables the back-fill (logged) instead of breaking the strategy's startup."""
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        import logging
        logging.getLogger("trading.iron_fly").error(
            "XSP_FLY_SETTLEMENT_TRUEUP_SINCE is not an ISO date; back-fill off")
        return None
