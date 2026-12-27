"""Record every request the app sends to Alpaca on a made-up day, and compare it with the
saved file: it shows whether a change alters what the app sends to Alpaca. Shared by the
QQQ and XSP days.

A strategy brings its own stand-in Alpaca (an async ``handler(httpx.Request) ->
httpx.Response``); this module sits in front of it, at the HTTP transport:

    rec = Recorder(stand_in)
    rec.install(monkeypatch)
    ... run the day ...
    rec.mark("next morning")
    ... run the morning ...
    rec.check("xsp_entry")

The file is ``tests/recordings/alpaca/<name>.jsonl``: a header line, then one line per
request in the order sent: method, host, path, params and body, every value exactly as
sent (fields sorted by name, which JSON ignores). Headers (the keys) are never saved. A
cycle of identical requests, such as an order polled for hours, is one
``{"repeat": n, "requests": [...]}`` line.

Only two kinds of value are renamed, because they are new on every run: the random end of
the app's client order ids (``tsys-xsp_iron_fly-XSP-<ref-1>``, numbered as they are sent)
and Alpaca's order ids, which take the number of the request that made the order
(``<order-1>`` is ref 1's). Orders the app didn't send in the recording are
``<other-order-1>`` and so on, in the order Alpaca's replies list them. So a request for
the wrong order still shows. Anything else that changes from run to run makes the test
fail; it is never hidden.

Calls that run side by side (``lanes``) stand between ``{"group": 1, "calls": [...]}`` and
``{"group_end": 1}``, so two groups sent as one show.

Left out: the status page's own read (services/alpaca_status.py), since when it runs
depends on the time of day. Any other request to Alpaca that doesn't go through
``alpaca_client`` is recorded and marked ``"client": "direct"``; one to any other host
fails ``check()``. So does a request without the expected keys.

To save files after a change that is meant to alter the requests, run the tests with
RECORD_ALPACA_REQUESTS=1, read the diff, and give the reason in the same PR. CI refuses it.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import os
import re
import sys
import types
from pathlib import Path
from urllib.parse import unquote

import httpx

from app.broker import alpaca_client as ac

FORMAT = 1
FOLDER = Path(__file__).parent / "recordings" / "alpaca"
SAVE_ENV = "RECORD_ALPACA_REQUESTS"
_RANDOM_END = re.compile(r"-([0-9a-f]{8})$")          # order_store.new_ref: exactly 8
_LONGEST_CYCLE = 6
_STATUS_PAGE = "app.services.alpaca_status"
_lane: contextvars.ContextVar[tuple[int, str] | None] = contextvars.ContextVar("alpaca_lane", default=None)
_REAL_CLIENT = httpx.AsyncClient


def _called_from(module: str) -> bool:
    f = sys._getframe(1)
    while f is not None:
        if f.f_globals.get("__name__") == module:
            return True
        f = f.f_back
    return False


class Recorder:
    """``keys``: the made-up key id and secret every request must carry (never saved)."""

    def __init__(self, handler, keys: tuple[str, str] = ("PK", "sk")) -> None:
        self.handler, self.keys = handler, keys
        self.entries: list[dict] = []          # {"mark"} | {"lane", "request"} | group lines
        self._sent: set[str] = set()           # client ids of the orders sent here
        self._calls: dict[int, list[str]] = {}
        self._order_ids: dict[str, str] = {}   # Alpaca's id -> the client id it was sent with
        self._groups = self._running = 0
        self.errors: list[str] = []            # what the stand-in could not answer

    # --- in the app's way -------------------------------------------------------
    def install(self, monkeypatch) -> None:
        """Route the app's HTTP clients here. ``alpaca_client``'s is the one that passes a
        transport of its own; nothing reaches the network from any of them."""
        def factory(*args, **kw):
            kw["transport"] = httpx.MockTransport(self._send if "transport" in kw
                                                  else self._send_direct)
            return _REAL_CLIENT(*args, **kw)
        monkeypatch.setattr(ac.httpx, "AsyncClient", factory)

    async def _send_direct(self, req: httpx.Request) -> httpx.Response:
        if _called_from(_STATUS_PAGE):
            return httpx.Response(503, json={"message": "not part of the recording"})
        return await self._send(req, direct=True)

    async def _send(self, req: httpx.Request, direct: bool = False) -> httpx.Response:
        try:
            return await self._record(req, direct)
        except httpx.TransportError:
            raise                               # the stand-in's lost reply or dead line
        except Exception as exc:
            # The app catches broad errors around its broker calls, so a request the
            # stand-in doesn't know could pass unseen: check() fails on it instead.
            self.errors.append(f"{req.method} {req.url.path}: {exc!r}")
            raise

    async def _record(self, req: httpx.Request, direct: bool) -> httpx.Response:
        assert f".{req.url.host}".endswith(".alpaca.markets"), f"not Alpaca: {req.url.host}"
        keys = tuple(req.headers.get(h) for h in ("APCA-API-KEY-ID", "APCA-API-SECRET-KEY"))
        assert keys == self.keys, "the Alpaca key headers are missing or not the test's keys"
        params: dict[str, str] = {}
        for k, v in req.url.params.multi_items():
            assert k not in params, f"parameter sent twice: {k} ({req.method} {req.url.path})"
            params[k] = v
        body = json.loads(req.content) if req.content else None
        client_id = (body or {}).get("client_order_id") if req.method == "POST" else None
        if client_id:
            self._sent.add(client_id)
        # Saved before the stand-in answers: it may raise (a reply lost after the order
        # landed), and that request was sent all the same.
        self.entries.append({"lane": _lane.get(), "direct": direct, "request": {
            "method": req.method, "host": req.url.host,
            "path": unquote(req.url.raw_path.decode().split("?")[0]),
            "params": params or None, "body": body}})
        res = await self.handler(req)
        if req.url.path.startswith("/v2/orders") and res.content:
            sent = client_id
            self._learn(json.loads(res.content), sent)
        return res

    def _learn(self, data, sent: str | None = None) -> None:
        for o in data if isinstance(data, list) else [data]:
            if isinstance(o, dict) and o.get("id"):
                client_id = sent or o.get("client_order_id") or ""
                if not self._order_ids.get(str(o["id"])):
                    self._order_ids[str(o["id"])] = client_id
                self._learn(o.get("legs") or [])

    def mark(self, what: str) -> None:
        """A named point in the day ("next morning"), for the reader of the file."""
        self.entries.append({"mark": what})

    def lanes(self, monkeypatch, owner, name: str) -> None:
        """Calls to ``owner.name`` run side by side (asyncio.gather), so their requests
        interleave differently on every run. Write each call's requests together, the
        calls sorted by first argument. The order within one call is kept, and so is the
        order of one group of calls after another (Kill buys the shorts back before it
        sells the longs): a call that starts while none is running begins a new group."""
        real = getattr(owner, name)

        async def call(first, *args, **kw):
            if not self._running:
                self._groups += 1
                self._calls[self._groups] = []
                self.entries.append({"group": self._groups})
            self._running += 1
            self._calls[self._groups].append(str(first))
            token = _lane.set((self._groups, str(first)))
            try:
                return await real(first, *args, **kw)
            finally:
                self._running -= 1
                if not self._running:
                    self.entries.append({"group_end": self._groups})
                with contextlib.suppress(ValueError):
                    _lane.reset(token)
        monkeypatch.setattr(owner, name, call)

    # --- the file ---------------------------------------------------------------
    def _ordered(self) -> list[dict]:
        out, block = [], None
        for e in self.entries:
            if "group" in e:
                out.append({"group": e["group"], "calls": sorted(self._calls[e["group"]])})
                block = []
            elif "group_end" in e:
                out += sorted(block, key=lambda x: x["lane"] or (0, ""))   # stable in a lane
                out.append(e)
                block = None
            elif block is not None:
                block.append(e)
            else:
                out.append(e)
        return out + (block or [])

    def _named(self) -> list[dict]:
        refs: dict[str, int] = {}              # client id -> its number
        # Orders the app didn't send in this recording, as Alpaca's replies list them.
        others = {oid: i for i, oid in enumerate(
            (o for o, client_id in self._order_ids.items() if client_id not in self._sent), 1)}

        def text(v: str) -> str:
            if v in self._order_ids:
                sent_with = self._order_ids[v]
                return f"<other-order-{others[v]}>" if v in others else f"<order-{refs[sent_with]}>"
            if v in self._sent or v.startswith(ac.TAG_PREFIX):
                n = refs.setdefault(v, len(refs) + 1)
                if v.startswith(ac.TAG_PREFIX) and (m := _RANDOM_END.search(v)):
                    return f"{v[:m.start(1)]}<ref-{n}>"
            return v

        def walk(v):
            if isinstance(v, str):
                return text(v)
            if isinstance(v, list):
                return [walk(x) for x in v]
            if isinstance(v, dict):
                return {k: walk(v[k]) for k in sorted(v)}
            return v
        out = []
        for e in self._ordered():
            if "request" not in e:
                out.append(e)
                continue
            r = e["request"]
            out.append({"method": r["method"], "host": r["host"],
                        "path": "/".join(text(x) for x in r["path"].split("/")),
                        "params": walk(r["params"]), "body": walk(r["body"]),
                        **({"client": "direct"} if e["direct"] else {})})
        return out

    def render(self, name: str) -> str:
        rows = [{"format": FORMAT, "day": name}, *_folded(self._named())]
        return "".join(json.dumps(r) + "\n" for r in rows)

    def check(self, name: str) -> None:
        """Compare with the saved file (or save it, when asked to)."""
        assert not self.errors, f"{name}: the stand-in Alpaca failed: {'; '.join(self.errors)}"
        now, path = self.render(name), FOLDER / f"{name}.jsonl"
        if os.environ.get(SAVE_ENV) == "1":
            assert not os.environ.get("CI"), f"{SAVE_ENV} is set in CI: nothing may be saved there"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(now)
            return
        assert path.exists(), f"no saved requests for {name}: {path}"
        saved = path.read_text()
        if now != saved:
            raise AssertionError(_difference(name, saved, now))


def pin(monkeypatch, *pins) -> None:
    """Pin whatever else a strategy reads on every run: (owner, "name", value) each, e.g.
    ``(ledger, "_now", clock.now)``."""
    for owner, name, value in pins:
        monkeypatch.setattr(owner, name, value)


def pin_order_layer(monkeypatch, now, advance) -> None:
    """Run ``broker.orders`` on the made-up day: ``now()`` gives its time, ``advance(s)``
    moves it on. On the real clock a past day's orders are refused ("session cutoff"), and
    how often an order is polled depends on the machine."""
    from app.broker import orders

    async def sleep(seconds):
        advance(seconds)
        await asyncio.sleep(0)

    class Asyncio:
        def __getattr__(self, name):
            return sleep if name == "sleep" else getattr(asyncio, name)
    pin(monkeypatch,
        (orders, "time", types.SimpleNamespace(time=lambda: now().timestamp(),
                                               monotonic=lambda: now().timestamp())),
        (orders, "asyncio", Asyncio()))


def _folded(rows: list[dict]) -> list[dict]:
    """Repeated cycles of up to _LONGEST_CYCLE requests, three times or more, as one row."""
    out, i = [], 0
    while i < len(rows):
        best = (0, 0)
        for size in range(1, _LONGEST_CYCLE + 1):
            cycle = rows[i:i + size]
            if len(cycle) < size or any("method" not in r for r in cycle):
                break
            n = 1
            while rows[i + n * size:i + (n + 1) * size] == cycle:
                n += 1
            if n >= 3 and n * size > best[0] * best[1]:
                best = (n, size)
        n, size = best
        if n:
            out.append({"repeat": n, "requests": rows[i:i + size]})
            i += n * size
        else:
            out.append(rows[i])
            i += 1
    return out


def _difference(name: str, saved: str, now: str) -> str:
    a, b = saved.splitlines(), now.splitlines()
    i = next((k for k, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    return (f"{name}: the requests to Alpaca changed at line {i + 1} "
            f"({len(a)} lines saved, {len(b)} now)\n"
            f"  saved: {a[i] if i < len(a) else '(nothing more)'}\n"
            f"  now:   {b[i] if i < len(b) else '(nothing more)'}\n"
            f"If this change is meant, save again with {SAVE_ENV}=1 and give the reason "
            f"in the PR.")
