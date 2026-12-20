"""Shared read-only transport and conversion for polling providers."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import AsyncIterator
from decimal import Decimal
from functools import wraps

import httpx

from perpetui import __version__
from perpetui.domain.intervals import INTERVAL_SECONDS
from perpetui.domain.models import (
    Candle,
    Market,
    MarketEvent,
    Position,
    Positions,
    PositionsEvent,
    number,
    optional_number,
)
from perpetui.errors import CredentialsError, ExchangeError
from perpetui.i18n import _


def snapshot(method):
    """Keep provider payloads, account URLs and signatures out of the UI and logs."""

    @wraps(method)
    async def wrapped(self, *args, **kwargs):
        try:
            return await method(self, *args, **kwargs)
        except (
            httpx.HTTPError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
            ArithmeticError,
            OSError,
        ) as exc:
            status = (
                f" (HTTP {exc.response.status_code})"
                if isinstance(exc, httpx.HTTPStatusError)
                else ""
            )
            raise ExchangeError(f"{self.exchange} {method.__name__} unavailable{status}") from None

    return wrapped


class RestClient:
    exchange: str
    url: str
    quote = "USDT"
    fields = ("API_KEY", "API_SECRET")
    intervals = tuple(i for i in INTERVAL_SECONDS if i != "1w")
    quantity_label = "Size"
    streaming = position_streaming = False

    def __init__(self, alias=None, *, public=False, timeout=10, transport=None):
        if alias and not re.fullmatch(r"[A-Za-z0-9_-]+", alias):
            raise CredentialsError("Invalid account alias")
        prefix = (
            self.exchange.upper() + "_" + (alias.upper().replace("-", "_") + "_" if alias else "")
        )
        self.auth = {} if public else {key: os.getenv(prefix + key, "") for key in self.fields}
        self.authenticated = bool(self.auth and all(self.auth.values()))
        if not public and not self.authenticated and (alias or any(self.auth.values())):
            raise CredentialsError(
                "Missing " + ", ".join(prefix + k for k, v in self.auth.items() if not v)
            )
        self.public_hint = "Public market mode · configure " + prefix + self.fields[0]
        self.label = (alias or self.exchange) if self.authenticated else _("public")
        self.default_symbol = self.normalize_symbol("BTC")
        self.http = httpx.AsyncClient(
            base_url=self.url,
            timeout=timeout,
            transport=transport,
            headers={"User-Agent": f"perpetui/{__version__}"},
        )

    def normalize_symbol(self, value):
        symbol = value.strip().upper().replace("/", "_").replace("-", "_")
        symbol = symbol.removesuffix("_SWAP")
        if symbol.endswith(self.quote) and len(symbol) > len(self.quote):
            symbol = symbol.removesuffix(self.quote).removesuffix("_")
        if not re.fullmatch(r"[\w.]+", symbol):
            raise ValueError("Invalid market symbol")
        return symbol + "_" + self.quote

    async def get(self, path, params=None, headers=None):
        response = await self.http.get(path, params=params, headers=headers)
        response.raise_for_status()
        return response.json()

    @snapshot
    async def symbols(self):
        return sorted(set(await self.list_symbols()))

    @snapshot
    async def positions(self):
        if not self.authenticated:
            return Positions([])
        items = await self.open_positions()
        if len({item.id for item in items}) != len(items):
            raise ValueError("Duplicate position in snapshot")
        return Positions(items)

    @snapshot
    async def history(self, symbol, interval, before, limit=500):
        if interval not in self.intervals:
            raise ValueError("Invalid interval")
        limit = min(300, max(1, limit))
        rows = await self.bars(self.normalize_symbol(symbol), interval, before, limit)
        candles = {}
        for ts, *values in rows:
            bar = Candle(int(ts), *map(number, values))
            if (
                bar.low <= 0
                or bar.low > min(bar.open, bar.close)
                or bar.high < max(bar.open, bar.close)
                or bar.volume < 0
            ):
                raise ValueError("Invalid candle")
            if before is None or bar.time < before:
                candles[bar.time] = bar
        return sorted(candles.values(), key=lambda c: c.time)[-limit:]

    @snapshot
    async def market(self, symbol, interval):
        symbol = self.normalize_symbol(symbol)
        candles, stats = await asyncio.gather(
            self.history(symbol, interval, None, 160), self.ticker(symbol)
        )
        if not candles:
            raise ValueError("No candles")
        last, mark, change, high, low, volume = stats
        return Market(
            symbol,
            interval,
            candles,
            number(last or candles[-1].close),
            number(mark),
            number(change),
            optional_number(high),
            optional_number(low),
            number(volume),
        )

    def position(
        self,
        symbol,
        size,
        entry,
        *,
        side=None,
        mark=None,
        pnl=None,
        liq=None,
        leverage=None,
        margin=None,
        mode=None,
        settlement=None,
        stop=None,
    ):
        size = number(size)
        symbol = self.normalize_symbol(symbol)
        side = side or ("LONG" if size > 0 else "SHORT")
        if side not in ("LONG", "SHORT") or not size or number(entry) <= 0:
            raise ValueError("Invalid position")
        return Position(
            id=f"{symbol}:{side}",
            symbol=symbol,
            side=side,
            contracts=abs(size),
            entry=number(entry),
            liquidation=optional_number(liq) or None,
            leverage=optional_number(leverage) or None,
            margin=optional_number(margin),
            margin_mode=mode or "—",
            mark=optional_number(mark),
            contract_size=Decimal(1),
            settlement=settlement or self.quote,
            reported_pnl=optional_number(pnl),
            stop_prices=(trigger,) if (trigger := optional_number(stop)) and trigger > 0 else (),
        )

    async def stream_market(self, seed: Market) -> AsyncIterator[MarketEvent]:
        yield MarketEvent("live", seed)

    async def stream_positions(self) -> AsyncIterator[PositionsEvent]:
        yield PositionsEvent("live", await self.positions())

    async def close(self):
        await self.http.aclose()
