"""SPY and XSP 0DTE iron fly parameters (env-driven via Settings, prefix ``XSP_FLY_``;
both flies read the same settings).

The strategy rules (entry time, wing width, 1.5x per-leg stop, hold to settlement) are
fixed by the spec; everything else here is execution hygiene or a risk limit.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import time


def _hhmm(s: str) -> time:
    hh, mm = s.strip().split(":")[:2]
    return time(int(hh), int(mm))


@dataclass(frozen=True)
class IronFlyParams:
    # --- strategy rules (spec; do not add variations) ---
    ticker: str = "SPY"
    entry_time: time = time(9, 45)          # ET
    wing_width: float = 10.0                # index points
    stop_mult: float = 1.5                  # per short leg, x its entry fill
    capital_per_fly: float = 5000.0         # 1 fly per this much equity
    starting_equity: float = 5000.0         # equity = this + the strategy's realized P&L
    close_before_settlement: bool = False
    flatten_minutes_before_close: float = 2.0   # 15:58 on a 16:00 close

    # --- risk limits / circuit breakers ---
    max_daily_loss_per_contract: float = 1000.0  # $ per fly sized that day; halts entries
    flatten_on_daily_loss: bool = False
    max_leg_spread: float = 0.15            # index points, any leg at entry
    max_quote_age: float = 5.0              # seconds, underlying spot at entry
    min_minutes_to_close: float = 240.0     # skips half days (195 min left at 09:45)
    entry_grace_seconds: float = 120.0      # guards re-checked this long, then skip/missed

    # --- execution ---
    mode: str = "alpaca_paper"              # the only trading mode; "live" is refused
    multiplier: int = 100
    tick: float = 0.01
    fees_per_contract: float = 1.00         # $ per contract per fill (open or close)
    limit_through: float = 0.05             # marketable-limit offset through the touch
    # Entry (ADR-0010, user decision 2026-12-08): every try is priced from the CURRENT mid,
    # conceding entry_reprice_step per try up to max_entry_concession (0.00, 0.05, 0.10,
    # 0.10, ...). Each try rests entry_window_seconds; an unfilled try is cancelled and
    # confirmed terminal before the next is sent (one combo at a time).
    entry_reprice_step: float = 0.05        # combo credit concession per try
    entry_reprice_seconds: float = 0.0      # pause between tries (cancel-confirm gates them)
    max_entry_concession: float = 0.10      # max credit given up vs the live mid, points
    entry_window_seconds: float = 1.0       # how long each try rests at Alpaca
    entry_max_tries: int = 20               # then skip the day (~25-35 s; <=120 Alpaca requests)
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
    # the live strategies (XSP, and the archived SPY) turn it on from settings
    # (XSP_FLY_BROKER_STOPS). Prices are on the underlying's option tick (XSP: nickels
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
    # A confirmed stop (the ask at/over the stop level on a fresh, two-sided, sane quote,
    # with no broker-stop fill) closes with a MARKET buy_to_close instead of the capped
    # limit. On a stubby quote it falls back to the capped limit (never pays a stub).
    # Off by default here; SPY turns it on from settings (XSP_FLY_STOP_CLOSE_MARKET). XSP
    # never does (for_xsp): its take-over is always the capped, stepped limit.
    stop_close_market: bool = False

    def validate(self) -> list[str]:
        errs = []
        if self.ticker not in ("SPY", "XSP"):
            errs.append("unsupported iron fly underlying (SPY or XSP only)")
        if (self.ticker == "SPY" and self.close_before_settlement
                and not 30 <= self.flatten_minutes_before_close < self.min_minutes_to_close):
            errs.append("SPY pre-close mode requires at least 30 minutes to exit")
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
        if self.entry_window_seconds <= 0 or self.entry_max_tries < 1:
            errs.append("entry_window_seconds must be > 0 and entry_max_tries >= 1")
        if self.prime_seconds_before < 0 or self.prime_strike_band < 0:
            errs.append("prime_seconds_before and prime_strike_band must be >= 0")
        if self.mode not in ("alpaca_paper", "live"):
            errs.append("mode must be 'alpaca_paper' (or 'live', which is refused)")
        return errs

    @classmethod
    def for_spy(cls, settings=None, *, pre_expiry_close: bool = False):
        """Hold live SPY to broker expiry. Archived option-print replays use pre-close orders."""
        legacy = cls.from_settings(settings)
        return replace(legacy, ticker="SPY", close_before_settlement=pre_expiry_close,
                       flatten_minutes_before_close=30.0,
                       # XSP_FLY_FEES_PER_CONTRACT is XSP's index-option estimate (0.61,
                       # ADR-0012); SPY's ETF options keep their own unchanged figure.
                       fees_per_contract=IronFlyParams.fees_per_contract,
                       stop_mult=legacy.stop_mult if pre_expiry_close else 1.5,
                       stop_trigger=legacy.stop_trigger if pre_expiry_close else "ask",
                       # Archived replays have no broker to hold a resting stop.
                       broker_stops=legacy.broker_stops and not pre_expiry_close,
                       stop_close_market=legacy.stop_close_market and not pre_expiry_close)

    @classmethod
    def for_xsp(cls, settings=None):
        """Live XSP (cash-settled, European, PM-settled): hold surviving legs to the 4:00 pm
        cash settlement at intrinsic. Same 1.5x ask stop with the stub-quote guard.
        Broker-side stop-limit per short from the settings (XSP_FLY_BROKER_STOPS, on by
        default), priced on XSP's tick ($0.01 under $3.00, $0.05 from $3.00) with the limit
        never above the stop-close cap. A skipped, gapped or rejected stop always closes
        with the app's capped, stepped limit, never a market order: stop_close_market is
        forced off whatever XSP_FLY_STOP_CLOSE_MARKET says."""
        legacy = cls.from_settings(settings)
        return replace(legacy, ticker="XSP", close_before_settlement=False,
                       stop_mult=1.5, stop_trigger="ask", broker_stops=legacy.broker_stops,
                       stop_close_market=False)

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
            entry_grace_seconds=s.xsp_fly_entry_grace_seconds,
            mode=s.xsp_fly_mode,
            fees_per_contract=s.xsp_fly_fees_per_contract,
            stop_trigger=s.xsp_fly_stop_trigger,
            broker_stops=s.xsp_fly_broker_stops,
            broker_stop_offset=s.xsp_fly_broker_stop_offset,
            stop_close_market=s.xsp_fly_stop_close_market,
        )
