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
    # Order-status reads inside each reprice window (ADR-0010 step 2): one read after
    # each delay, the last delay repeating until the window ends. Request budget: while
    # one QQQ order works, 4 reads in its first ~1 s then 1 per second - about 18 per
    # 15 s window, at most ~75/min, and only while an entry or close order is working
    # (a few minutes a day). Alpaca's account limit is 200/min, shared with XSP and the
    # UI; a failed read (e.g. 429) drops the rest of the window to the slowest delay.
    # () reads once per window, at its end (the cadence before step 2).
    poll_steps: tuple[float, ...] = (0.15, 0.3, 0.3, 0.3, 1.0)
    # The mid rule (user decision 2026-12-08, ADR-0010), entry and close alike: try k
    # is priced at the CURRENT mid conceding mid_concessions[k], the last repeating
    # (user decision 2026-12-08: 5 tries at the mid, then 0.01, then hold at 0.02).
    # The first quick_tries tries rest quick_seconds each; later ones hold_seconds,
    # replacing the order at most once per min_replace_seconds (the Alpaca request
    # budget: a cancel-confirm-resend cycle alone takes ~1 s at 230-500 ms per call).
    mid_concessions: tuple[float, ...] = (0.0, 0.0, 0.0, 0.0, 0.0, 0.01, 0.02)
    quick_seconds: float = 1.0
    quick_tries: int = 7            # one 1 s try per step of the schedule
    hold_seconds: float = 1.0
    min_replace_seconds: float = 3.0

    @classmethod
    def from_settings(cls) -> "QqqSpreadParams":
        from app.config import get_settings
        s = get_settings()
        return cls(max_contracts=s.qqq_spread_max_contracts,
                   min_credit=s.qqq_spread_min_credit,
                   reprice_seconds=s.qqq_spread_reprice_seconds,
                   grace_minutes=s.qqq_spread_grace_minutes,
                   final_close_seconds=s.qqq_spread_final_close_seconds,
                   close_deadline_seconds=s.qqq_spread_close_deadline_seconds)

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
        if not 0.5 <= self.hold_seconds <= self.reprice_seconds or self.min_replace_seconds < 0:
            errs.append("need 0.5 <= hold_seconds <= reprice_seconds and min_replace_seconds >= 0")
        if any(not 0.1 <= x <= self.reprice_seconds for x in self.poll_steps):
            errs.append("poll_steps must each be between 0.1 s and reprice_seconds")
        if not 0 < self.close_deadline_seconds < self.final_close_seconds:
            errs.append("need 0 < close_deadline_seconds < final_close_seconds")
        if self.final_close_seconds >= 3600:
            errs.append("final_close_seconds must be < 3600")
        return errs
