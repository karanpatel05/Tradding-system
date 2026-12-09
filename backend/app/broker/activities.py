"""Read-only Alpaca account activities (FILL, FEE, ...) for the shared paper account.

GET /v2/account/activities only, through the normal client (paper base URL, observer
safe: reads are never refused). Paged with Alpaca's page_token, oldest first. Used to
book Alpaca's actual fees the day after they are charged (they post the next day, under
the trade date) and to let operators and TRADING MONITOR inspect them through
``GET /api/account/activities`` without calling Alpaca directly.
"""
from __future__ import annotations

import re
from datetime import date

from app.broker import alpaca_client as ac

PAGE_SIZE = 100
MAX_PAGES = 200
# Never echoed by the app endpoint.
_PRIVATE = ("account_id", "account_number")


class ActivitiesIncomplete(ac.AlpacaError):
    """The activities could not be read in full: callers must not act on a partial list."""

    def __init__(self, message: str):
        super().__init__(0, message)


async def account_activities(types: tuple[str, ...] = ("FILL", "FEE"), *,
                             on: date | None = None, after: date | None = None,
                             until: date | None = None) -> list[dict]:
    """Every activity of ``types`` for one effective date (``on``) or a date window
    (``after``/``until``, inclusive), oldest first. Raises AlpacaError/httpx errors or
    ActivitiesIncomplete; never returns a partial list."""
    params: dict = {"activity_types": ",".join(types), "direction": "asc",
                    "page_size": PAGE_SIZE}
    if on is not None:
        params["date"] = on.isoformat()
    if after is not None:
        params["after"] = after.isoformat()
    if until is not None:
        params["until"] = until.isoformat()
    out: dict[tuple, dict] = {}
    seen_tokens: set[str] = set()
    for _ in range(MAX_PAGES):
        page = await ac.request("GET", "/v2/account/activities", params=params)
        if not isinstance(page, list):
            raise ActivitiesIncomplete("account activities reply is not a list")
        for row in page:
            if not isinstance(row, dict) or not row.get("id"):
                raise ActivitiesIncomplete("an account activity has no id")
            out[(row.get("activity_type"), row["id"])] = row
        if len(page) < PAGE_SIZE:
            return list(out.values())
        token = str(page[-1]["id"])
        if token in seen_tokens:
            raise ActivitiesIncomplete("account activity paging repeated a page")
        seen_tokens.add(token)
        params["page_token"] = token
    raise ActivitiesIncomplete(f"account activities exceed {MAX_PAGES} pages")


_ACCOUNT_IN_TEXT = re.compile(r"\bby\s+\S+", re.IGNORECASE)


def redact(text):
    """Alpaca's daily fee descriptions end "... by <account number>": drop it."""
    return _ACCOUNT_IN_TEXT.sub("by <account>", text) if isinstance(text, str) else text


def public(row: dict) -> dict:
    """An activity row without account identifiers (fields or text), safe to serve,
    store or log."""
    return {k: (redact(v) if k == "description" else v)
            for k, v in row.items() if k not in _PRIVATE}
