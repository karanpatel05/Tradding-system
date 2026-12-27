"""What a bad line in the settings does: it never stops the app from starting.

A setting is bad when its line is empty, invalid, out of range, not a finite number, or names
the setting but can't be read (``NAME: 5``). It then takes its default (``ASSUMED`` lists the
exceptions), its NAME is reported (never its value), and its own strategy opens nothing new.
Closes, stops, settlement and Kill go on. ``account_mode.entries_block_reason`` is what the
runners ask; docs/architecture/overview.md has the whole rule.

The account keys, the broker address and the database are not repaired here: they keep their own
checks, which refuse to trade. A settings file that can't be read at all starts the app as an
observer (main.py): without it there is no login and no key.

Only ``app.config`` uses the parsing below; nothing here imports the app."""
from __future__ import annotations

import io
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

QQQ, XSP = "qqq_credit_spread", "xsp_iron_fly"
CAPS = {"qqq_spread_max_spreads": QQQ, "xsp_fly_max_flies": XSP}
_PREFIX = {"qqq_spread_": QQQ, "xsp_fly_": XSP}

# Named, but they block nothing: no strategy trades on them.
_NAMED_ONLY = re.compile(
    r"sanity_\w+|xover_\w+|ema_\w+|watchlist|history_cache_\w+|max_strategies|"
    r"scan_interval_seconds|asyncio_slow_callback_ms|trade_stream_shadow|app_name|environment|"
    r"app_secret_key|allowed_hosts|cors_origins|market_archive_symbols|frontend_dist|"
    r"tt_account_number|qqq_spread_live_dir|xsp_fly_stop_trigger|xsp_fly_settlement_trueup_since")
# Text settings: never replaced, a line that can't be read is only skipped.
_IS_TEXT = re.compile(r"tt_\w+|apca_\w+|database_url|environment|app_secret_key|allowed_hosts|"
                      r"cors_origins|history_cache_dir|market_archive_symbols|frontend_dist|"
                      r"watchlist|ema_\w+|xover_\w+_et|xover_\w+_interval|qqq_spread_live_dir|"
                      r"xsp_fly_mode|xsp_fly_entry_time|xsp_fly_stop_trigger|"
                      r"xsp_fly_settlement_trueup_since|app_name")
# Settings removed on 2026-12-27: a line left for one of them is ignored, however it looks.
_RETIRED = re.compile(r"EMA_\w+|XOVER_\w+|VIX_WAIT_POLL_SECONDS")

_INF = math.inf
# name: (lowest, highest, is the lowest itself refused). The strategies' own validate() has the
# same limits; the uppers are far above any sensible value.
_RANGE: dict[str, tuple[float, float, bool]] = {
    "qqq_spread_max_spreads": (0, _INF, False),
    "qqq_spread_max_contracts": (0, _INF, False),
    # The spread is $1 wide, and 0 would offer that risk for no credit at all.
    "qqq_spread_min_credit": (0.01, 1, False),
    # Together: the grace always outlasts a re-price, so waiting for the fund can't eat the whole
    # entry window. Also how often a held spread is checked for a pin.
    "qqq_spread_reprice_seconds": (1, 60, False),
    "qqq_spread_grace_minutes": (2, 270, False),             # 10:30 to 15:00, when entries end
    "qqq_spread_final_close_seconds": (0, 3599, True),
    "qqq_spread_close_deadline_seconds": (0, 3599, True),
    "qqq_spread_improve_cents": (0, 2, False),
    "qqq_spread_pin_band": (0, 1, False),
    "xsp_fly_max_flies": (0, _INF, False),
    "xsp_fly_wing_width": (0, _INF, True),
    "xsp_fly_stop_mult": (1, _INF, True),
    "xsp_fly_capital_per_fly": (0, _INF, True),
    "xsp_fly_starting_equity": (0, _INF, True),
    "xsp_fly_max_daily_loss_per_contract": (0, _INF, True),
    "xsp_fly_max_leg_spread": (0, 10, True),
    "xsp_fly_max_quote_age": (0, 300, True),
    "xsp_fly_min_minutes_to_close": (0, _INF, False),
    "xsp_fly_entry_fill_cutoff_before_close": (0, _INF, False),
    "xsp_fly_recenter_distance": (0, _INF, False),
    "xsp_fly_recenter_confirm_seconds": (0, _INF, False),
    "xsp_fly_recenter_cooldown_seconds": (0, _INF, False),
    "xsp_fly_entry_walk_fraction": (0, 0.999999, False),
    "xsp_fly_entry_walk_seconds": (0, 60, False),
    "xsp_fly_entry_grace_seconds": (5, 19800, False),        # 0 never enters: a wake-up is late
    "xsp_fly_fees_per_contract": (0, 5, False),
    "xsp_fly_broker_stop_offset": (0, _INF, False),
}
# Where the default would drop a protection or a limit, or where the reader should know which way it went.
ASSUMED: dict[str, tuple[object, str]] = {
    "xsp_fly_flatten_on_daily_loss": (True, "treated as on"),
    "qqq_spread_hold_to_expiry": (True, "treated as hold to expiry"),
    # Never read as "not set", which means no cap in paper mode.
    "qqq_spread_max_spreads": (0, "treated as 0"),
    "xsp_fly_max_flies": (0, "treated as 0"),
}


def _is_time(value: str) -> bool:
    try:
        hh, mm = value.strip().split(":")[:2]
        return 0 <= int(hh) <= 23 and 0 <= int(mm) <= 59
    except ValueError:
        return False


_TEXT = {"app_name": lambda v: bool(v.strip()), "xsp_fly_entry_time": _is_time,
         "xsp_fly_mode": lambda v: v == "alpaca_paper"}


def is_bad(name: str, annotation, raw) -> bool:
    """Whether ``raw`` can't be used for this setting. The leftover order switch has its own
    rule (config), and any other text is fine as it is."""
    if name == "enable_live_orders":
        return False
    if annotation is str:
        return name in _TEXT and not (isinstance(raw, str) and _TEXT[name](raw))
    try:
        value = TypeAdapter(annotation).validate_python(raw)
    except ValidationError:
        return True
    if isinstance(value, float) and not math.isfinite(value):
        return True
    if name in _RANGE and value is not None:
        low, high, open_low = _RANGE[name]
        return not (low <= value <= high) or (open_low and value == low)
    return False


# The only numbers that can each be in range and still not fit together (tests pin that).
PAIRS = {QQQ: ("qqq_spread_final_close_seconds", "qqq_spread_close_deadline_seconds"),
         XSP: ("xsp_fly_entry_time", "xsp_fly_entry_fill_cutoff_before_close")}


def fitted(key: str, build, settings):
    """``build(settings)``, and the settings that had to give way for its ``validate()`` to pass.
    Only the pair that doesn't fit takes its defaults: the other numbers may protect an open
    position (XSP's daily loss limit, its stop offset). Should that ever not be enough, all of the
    strategy's numbers do. Its on/off settings always stay."""
    from types import SimpleNamespace
    params = build(settings)
    if not params.validate():
        return params, ()
    fields = type(settings).model_fields
    prefix = next(p for p, k in _PREFIX.items() if k == key)
    numbers = tuple(n for n, f in fields.items() if n.startswith(prefix)
                    and (n in _TEXT or f.annotation in (int, float)))
    for names in (PAIRS[key], numbers):
        params = build(SimpleNamespace(**{n: f.default if n in names else getattr(settings, n)
                                          for n, f in fields.items()}))
        if not params.validate():
            break
    return params, names


def repairable(name: str, annotation) -> bool:
    """Other text (keys, addresses, the database) is never replaced: its own checks decide."""
    return annotation is not str or name in _TEXT


def assumed(name: str, default) -> object:
    return ASSUMED[name][0] if name in ASSUMED else default


def owners(name: str) -> tuple[str, ...]:
    """The strategies a bad setting keeps from opening anything new."""
    if _NAMED_ONLY.fullmatch(name):
        return ()
    for prefix, key in _PREFIX.items():
        if name.startswith(prefix):
            return (key,)
    return (QQQ, XSP)                       # keys, broker address, database, data login


def used(name: str) -> str:
    """What the app does instead of the bad line, in words."""
    if name in ASSUMED:
        return ASSUMED[name][1]
    if name in _TEXT or not _IS_TEXT.fullmatch(name):
        return "default used"
    return "line ignored"


# --- the file's lines ------------------------------------------------------------------------
@dataclass
class FileCheck:
    names: set[str] = field(default_factory=set)       # settings whose own line can't be read
    lines: list[int] = field(default_factory=list)     # unreadable lines tied to no setting
    unreadable: str | None = None                      # why the whole file can't be read


_NAME = re.compile(r"\s*(?:export\s+)?['\"]?([A-Za-z_][A-Za-z0-9_]*)")


def read_file(path, known: set[str]) -> FileCheck:
    """The lines python-dotenv skips without a word. Never keeps or logs a line's text."""
    from dotenv.parser import parse_stream
    out = FileCheck()
    if not path or not (Path(path).is_file() or Path(path).is_fifo()):
        return out
    try:
        content = Path(path).read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        out.unreadable = "the settings file is not valid text (UTF-8)"
        return out
    except OSError as exc:
        out.unreadable = f"the settings file can't be opened ({type(exc).__name__})"
        return out
    for b in parse_stream(io.StringIO(content)):
        start = b.original.string
        line = b.original.line + start[:len(start) - len(start.lstrip())].count("\n")
        for inner in start.strip().split("\n")[1:]:
            # A quote closed only lines later: the settings in between were swallowed.
            m = _NAME.match(inner)
            if m and m[1].lower() in known and "=" in inner:
                out.names.add(m[1].lower())
        if not (b.error or (b.key and (b.value is None or not b.key.isidentifier()))):
            continue
        m = _NAME.match(start.lstrip("\ufeff"))
        name = m[1] if m else ""
        if name.lower() in known:
            out.names.add(name.lower())
        elif (b.error or b.value is None) and not _RETIRED.fullmatch(name.upper()):
            out.lines.append(line)
    return out


def in_environment(name: str) -> bool:
    """The process environment wins over the file, so the file's line isn't used."""
    return any(k.lower() == name for k in os.environ)
