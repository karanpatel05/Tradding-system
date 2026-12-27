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
from datetime import date
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

QQQ, XSP = "qqq_credit_spread", "xsp_iron_fly"
CAPS = {"qqq_spread_max_spreads": QQQ, "xsp_fly_max_flies": XSP}
_PREFIX = {"qqq_spread_": QQQ, "xsp_fly_": XSP}

# Named, but they block nothing: no strategy prices, sizes or times a trade with them. (The QQQ
# entry guard looks in qqq_spread_live_dir for the outside runner: the default is the right folder.)
_NAMED_ONLY = re.compile(
    r"sanity_\w+|xover_\w+|ema_\w+|watchlist|history_cache_\w+|max_strategies|"
    r"scan_interval_seconds|asyncio_slow_callback_ms|trade_stream_shadow|app_name|environment|"
    r"app_secret_key|allowed_hosts|cors_origins|market_archive_symbols|frontend_dist|"
    r"tt_account_number|qqq_spread_live_dir|xsp_fly_settlement_trueup_since|"
    r"xsp_fly_stop_trigger|xsp_fly_stop_mult|xsp_fly_close_before_settlement")   # fixed in for_xsp
# Settings removed on 2026-12-27: a line left for one of them is ignored, however it looks.
_RETIRED = re.compile(r"EMA_\w+|XOVER_\w+|VIX_WAIT_POLL_SECONDS")

# name: (lowest, highest, is the lowest itself refused). Most lower limits are also in the
# strategies' own validate(). The uppers are far above any sensible value, and always finite: a huge
# number makes date arithmetic raise.
_RANGE: dict[str, tuple[float, float, bool]] = {
    "max_strategies": (0, 100, False),          # the registry builds a placeholder for each
    "qqq_spread_max_spreads": (0, 1_000, False),
    "qqq_spread_max_contracts": (0, 1_000, False),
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
    "xsp_fly_max_flies": (0, 1_000, False),
    "xsp_fly_wing_width": (0, 1_000, True),
    "xsp_fly_stop_mult": (1, 100, True),
    "xsp_fly_capital_per_fly": (0, 10_000_000, True),
    "xsp_fly_starting_equity": (0, 1_000_000_000, True),
    "xsp_fly_max_daily_loss_per_contract": (0, 1_000_000, True),
    "xsp_fly_max_leg_spread": (0, 10, True),
    "xsp_fly_max_quote_age": (0, 300, True),
    "xsp_fly_min_minutes_to_close": (0, 180, False),         # over 195 would skip every half day
    "xsp_fly_entry_fill_cutoff_before_close": (0, 390, False),
    "xsp_fly_recenter_distance": (0, 1_000, False),
    "xsp_fly_recenter_confirm_seconds": (0, 3_600, False),
    "xsp_fly_recenter_cooldown_seconds": (0, 23_400, False),
    "xsp_fly_entry_walk_fraction": (0, 0.999999, False),
    "xsp_fly_entry_walk_seconds": (0, 60, False),
    "xsp_fly_entry_grace_seconds": (5, 19800, False),        # 0 never enters: a wake-up is late
    "xsp_fly_fees_per_contract": (0, 5, False),
    "xsp_fly_broker_stop_offset": (0, 1, False),    # more leaves no valid price: no broker stop
}
# Where the default would drop a protection or a limit, or where the reader should know which way
# it went.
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


def _is_folder(value: str) -> bool:
    try:
        Path(value).expanduser()
        return bool(value.strip())
    except (RuntimeError, ValueError):          # "~nosuchuser/x"
        return False


def _is_date_or_empty(value: str) -> bool:
    try:
        return not value.strip() or bool(date.fromisoformat(value.strip()))
    except ValueError:
        return False


_TEXT = {"xsp_fly_settlement_trueup_since": _is_date_or_empty, "qqq_spread_live_dir": _is_folder, "app_name": lambda v: bool(v.strip()), "xsp_fly_entry_time": _is_time,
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

    def usable(source):
        try:
            params = build(source)
            return None if params.validate() else params
        except Exception:  # noqa: BLE001 - a value that makes the check itself fail doesn't fit
            return None
    if (params := usable(settings)) is not None:
        return params, ()
    fields = type(settings).model_fields
    prefix = next(p for p, k in _PREFIX.items() if k == key)
    numbers = tuple(n for n, f in fields.items() if n.startswith(prefix)
                    and (n in PAIRS[key] or f.annotation in (int, float)))
    for names in (PAIRS[key], numbers):
        source = SimpleNamespace(**{n: f.default if n in names else getattr(settings, n)
                                    for n, f in fields.items()})
        if (params := usable(source)) is not None:
            return params, names
    return build(source), numbers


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


def used(name: str, annotation) -> str:
    """What the app does instead of the bad line, in words."""
    if name in ASSUMED:
        return ASSUMED[name][1]
    return "default used" if repairable(name, annotation) else "line ignored"


# --- the file's lines ------------------------------------------------------------------------
@dataclass
class FileCheck:
    names: set[str] = field(default_factory=set)       # settings whose own line can't be read
    lines: list[int] = field(default_factory=list)     # unreadable lines tied to no setting
    unreadable: str | None = None                      # why the whole file can't be read


# The setting a line names, also behind stray characters ("- NAME=5", a zero-width space). What
# follows must end the name: NAME-OLD and NAME.bak are other names.
_NAME = re.compile(r"[^A-Za-z_=#]*(?:export\s+[^A-Za-z_=#]*)?([A-Za-z_][A-Za-z0-9_]*)(?![\w.\-])")
_NEWLINE = re.compile(r"\r\n|\n|\r")
_INVISIBLE = "\ufeff\u200b\u200c\u200d\u2060 \t\r\n\f\v\u00a0"


def _named(text: str) -> str:
    m = _NAME.match(text)
    return m[1] if m else ""


def read_file(path, known: set[str]) -> FileCheck:
    """The lines python-dotenv skips without a word. Never keeps or logs a line's text.

    The last line that names a setting decides, as for the reader: a readable line below a bad
    one is used, and then nothing is wrong. Text inside another setting's quotes counts only when
    no line of its own sets the name (a quote closed too late swallowed it)."""
    from dotenv.parser import parse_stream
    out = FileCheck()
    if not path or isinstance(path, (list, tuple)) or not Path(path).is_file():
        return out
    try:
        content = Path(path).read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        out.unreadable = "the settings file is not valid text (UTF-8)"
        return out
    except OSError as exc:
        out.unreadable = f"the settings file can't be opened ({type(exc).__name__})"
        return out
    # The reader doesn't know a byte order mark: it loses a setting on that first line, but
    # nothing when the line is blank or a comment.
    bom = content.startswith("\ufeff")
    content = content.removeprefix("\ufeff")
    bad: set[str] = set()
    good: set[str] = set()
    swallowed: set[str] = set()
    for b in parse_stream(io.StringIO(content, newline="")):
        start = b.original.string
        body = start.lstrip()
        line = b.original.line + len(_NEWLINE.findall(start[:len(start) - len(body)]))
        visible = body.lstrip(_INVISIBLE)
        if not visible or visible.startswith("#"):
            continue
        for inner in _NEWLINE.split(body.rstrip())[1:]:
            if "=" in inner and (name := _named(inner).lower()) in known:
                swallowed.add(name)
        name = _named(body).lower()
        lost = bom and line == 1
        if b.key and b.key.isidentifier() and b.key.isascii() and b.value is not None and not lost:
            good.add(b.key.lower())
            bad.discard(b.key.lower())
            continue
        if name in known:
            bad.add(name)
        elif "\x00" in body or ((b.error or b.value is None)
                                and not _RETIRED.fullmatch(name.upper())):
            out.lines.append(line)
    out.names = bad | (swallowed - good)
    return out


def in_environment(name: str) -> bool:
    """The process environment wins over the file, so the file's line isn't used."""
    return any(k.lower() == name for k in os.environ)
