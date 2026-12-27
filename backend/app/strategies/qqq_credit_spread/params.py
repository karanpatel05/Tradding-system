"""Settings for the in-app QQQ spread (env-driven, see ``app.config``)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class QqqSpreadParams:
    max_contracts: int = 1          # fallback size for tests/replays when no fund source is injected
    min_credit: float = 0.02
    reprice_seconds: float = 15.0
    grace_minutes: int = 10
    final_close_seconds: int = 600
    close_deadline_seconds: int = 300
    # ADR-0022: hold every spread to expiry (no 15:50 close). False here so tests and
    # replays keep the old close by default; production reads the setting (True).
    hold_to_expiry: bool = False
    pin_band: float = 0.15          # a strike within this of the 15:59 close = a pin day
    # Order-status reads inside each reprice window (ADR-0010 step 2): one read after
    # each delay, the last delay repeating until the window ends. Request budget: while
    # one QQQ order works, 4 reads in its first ~1 s then 1 per second - about 18 per
    # 15 s window, at most ~75/min, and only while an entry or close order is working
    # (a few minutes a day). Alpaca's account limit is 200/min, shared with XSP and the
    # UI; a failed read (e.g. 429) drops the rest of the window to the slowest delay.
    # () reads once per window, at its end (the cadence before step 2).
    poll_steps: tuple[float, ...] = (0.15, 0.3, 0.3, 0.3, 1.0)
    # The final rule (user, 2026-12-08; ADR-0010 "Final rule"): entry and close are
    # priced at the exact FRESH mid (no concession), re-read every hold_seconds. An
    # order is replaced only when the limit moves a cent, and at most once per
    # min_replace_seconds (the Alpaca request budget: a cancel-confirm-resend cycle
    # alone takes ~1 s at 230-500 ms per call). The entry works until
    # entry_deadline (ET) - or the 15:50-style final close on a half day - not 10:40.
    mid_concessions: tuple[float, ...] = (0.0,)
    quick_seconds: float = 1.0
    quick_tries: int = 0
    hold_seconds: float = 1.0
    min_replace_seconds: float = 3.0
    entry_deadline: str = "15:00"
    # The entry's price (user decision 2026-12-10, amending ADR-0010's final rule): every
    # try at the fresh NATURAL credit (short bid - long ask), floored only at min_credit
    # (no floor at the signal's natural since 2026-12-15).
    # "mid" is the earlier exact-mid rule, kept as a setting for rollback. The close
    # keeps the mid rule either way.
    entry_price: str = "natural"
    # Stub guard (user decisions 2026-12-10 and 2026-12-15): the natural must be within
    # stub_gap of the mid. At the signal: re-read every second with no order until it
    # is (a warning after stub_wait_seconds; unfilled at 15:00 if it never clears). On
    # every later try a stubbed read keeps the resting order and re-reads. Never skips.
    stub_gap: float = 0.05
    stub_wait_seconds: float = 10.0
    # Price improvement on the FIRST entry order (the user, 2026-12-15: "+1c for 3 s"):
    # the natural plus this many cents, capped at the highest cent strictly below the
    # mid, when that is above the natural; the first replace (min_replace_seconds, 3 s)
    # goes to the natural as usual. 0 = no improvement (the plain natural rule).
    improve_cents: int = 1
    # ADR-0012: the same-day fee estimate, per option contract per fill (each leg of
    # each entry, close or Alpaca liquidation fill; none on a worthless expiry). The
    # next-day true-up (BACKEND's strategy_fee_actuals) replaces it in the views.
    fees_per_contract: float = 0.04

    @classmethod
    def from_settings(cls) -> "QqqSpreadParams":
        """Always usable: numbers that don't fit together give way to their defaults, so an
        open spread is managed whatever the settings say (``unfit_settings``: no new entry)."""
        from app import settings_check
        from app.config import get_settings
        return settings_check.fitted(settings_check.QQQ, cls._from, get_settings())[0]

    @classmethod
    def unfit_settings(cls) -> tuple[str, ...]:
        """The settings that gave way because they don't fit together."""
        from app import settings_check
        from app.config import get_settings
        return settings_check.fitted(settings_check.QQQ, cls._from, get_settings())[1]

    @classmethod
    def _from(cls, s) -> "QqqSpreadParams":
        return cls(max_contracts=s.qqq_spread_max_contracts,
                   min_credit=s.qqq_spread_min_credit,
                   reprice_seconds=s.qqq_spread_reprice_seconds,
                   grace_minutes=s.qqq_spread_grace_minutes,
                   final_close_seconds=s.qqq_spread_final_close_seconds,
                   close_deadline_seconds=s.qqq_spread_close_deadline_seconds,
                   improve_cents=s.qqq_spread_improve_cents,
                   hold_to_expiry=bool(s.qqq_spread_hold_to_expiry),
                   pin_band=float(s.qqq_spread_pin_band))

    def validate(self) -> list[str]:
        errs = []
        if self.max_contracts < 0:
            errs.append("max_contracts must be >= 0")
        if self.reprice_seconds < 1:
            errs.append("reprice_seconds must be >= 1")
        c = self.mid_concessions
        if not c or any(not 0 <= x <= 0.10 for x in c) or list(c) != sorted(c):
            errs.append("mid_concessions must rise from >= 0 and never exceed 0.10")
        if not 0.5 <= self.quick_seconds <= self.reprice_seconds or self.quick_tries < 0:
            errs.append("need 0.5 <= quick_seconds <= reprice_seconds and quick_tries >= 0")
        try:
            hh, mm = map(int, self.entry_deadline.split(":"))
            if not (10 <= hh <= 15 and 0 <= mm < 60):
                raise ValueError
        except ValueError:
            errs.append("entry_deadline must be HH:MM ET between 10:00 and 15:59")
        if not 0 < self.stub_gap <= 0.5 or not 0 <= self.stub_wait_seconds <= 30:
            errs.append("need 0 < stub_gap <= 0.5 and 0 <= stub_wait_seconds <= 30")
        if not 0 <= int(self.improve_cents) <= 2 or int(self.improve_cents) != self.improve_cents:
            errs.append("improve_cents must be 0, 1 or 2")
        if self.entry_price not in ("natural", "mid"):
            errs.append("entry_price must be 'natural' or 'mid'")
        if not 0 <= self.fees_per_contract <= 1:
            errs.append("fees_per_contract must be between 0 and 1")
        if not 0.5 <= self.hold_seconds <= self.reprice_seconds or self.min_replace_seconds < 0:
            errs.append("need 0.5 <= hold_seconds <= reprice_seconds and min_replace_seconds >= 0")
        if any(not 0.1 <= x <= self.reprice_seconds for x in self.poll_steps):
            errs.append("poll_steps must each be between 0.1 s and reprice_seconds")
        if not 0 < self.close_deadline_seconds < self.final_close_seconds:
            errs.append("need 0 < close_deadline_seconds < final_close_seconds")
        if not 0 <= self.pin_band <= 1:
            errs.append("pin_band must be between 0 and 1")
        if self.final_close_seconds >= 3600:
            errs.append("final_close_seconds must be < 3600")
        return errs
