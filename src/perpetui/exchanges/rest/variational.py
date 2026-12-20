"""Omni perpetuals. Only sampled mark prices are available from public stats."""

import asyncio
import hashlib
import time
from collections import deque
from dataclasses import replace

from Crypto.Signature import eddsa  # nosec B413

from perpetui.domain.intervals import INTERVAL_SECONDS
from perpetui.domain.models import Candle, Market, StopOrder, number
from perpetui.errors import ExchangeError
from perpetui.exchanges.rest.base import RestClient, snapshot


def signed_headers(seed, timestamp, path="/v1/positions", environment="mainnet"):
    raw = bytes.fromhex(seed.removeprefix("0x"))
    if len(raw) != 32:
        raise ValueError("Expected an Ed25519 seed")
    key = eddsa.import_private_key(raw)
    public = "0x" + key.public_key().export_key(format="raw").hex()
    message = "\n".join(
        (
            "variational-omni-api/v1",
            environment,
            public,
            str(timestamp),
            "GET",
            path,
            hashlib.sha256(b"").hexdigest(),
        )
    )
    signature = eddsa.new(key, "rfc8032").sign(message.encode())
    return {
        "x-variational-key": public,
        "x-request-timestamp-ms": str(timestamp),
        "x-variational-signature": "0x" + signature.hex(),
    }


class Variational(RestClient):
    exchange = "Variational"
    quote = "USDC"
    fields = ("API_SEED",)
    url = "https://omni-client-api.prod.ap-northeast-1.variational.io"
    positions_url = "https://api.omni.variational.io/v1/positions"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._lock = asyncio.Lock()
        self._listings = {}
        self._expires = 0
        self._samples = {}
        self._retry = {}

    def normalize_symbol(self, value):
        return super().normalize_symbol(value.upper().removesuffix("-PERP"))

    async def _read(self, path, headers=None):
        if time.monotonic() < self._retry.get(path, 0):
            raise ExchangeError("Variational request paused after API error")
        response = await self.http.get(path, headers=headers)
        if response.is_error:
            delay = 60
            if response.status_code in (401, 403):
                delay = float("inf")
            self._retry[path] = time.monotonic() + delay
            if response.status_code == 429:
                body = response.json()
                delay = max(
                    delay,
                    float(body.get("retry_after_seconds", 0)),
                    float(body.get("retry_after_ms", 0)) / 1000,
                )
                self._retry[path] = time.monotonic() + delay
            response.raise_for_status()
        return response.json()

    async def listings(self):
        # A single response covers all simultaneous chart panes and symbol search.
        async with self._lock:
            if time.monotonic() >= self._expires:
                data = await self._read("/metadata/v2/stats")
                self._listings = {
                    self.normalize_symbol(r["ticker"]): r
                    for r in data["listings"]
                    if r["contract_type"] == "perpetual"
                }
                self._expires = time.monotonic() + 1.1
            return self._listings

    async def list_symbols(self):
        return list(await self.listings())

    @snapshot
    async def market(self, symbol, interval):
        symbol = self.normalize_symbol(symbol)
        row = (await self.listings())[symbol]
        mark = number(row["mark_price"])
        if mark <= 0 or interval not in self.intervals:
            raise ValueError
        now = int(time.time())
        for unit in self.intervals:
            seconds = INTERVAL_SECONDS[unit]
            start = now - now % seconds
            bars = self._samples.setdefault((symbol, unit), deque(maxlen=500))
            if bars and bars[-1].time == start:
                old = bars[-1]
                bars[-1] = replace(
                    old, high=max(mark, old.high), low=min(mark, old.low), close=mark
                )
            elif not bars or bars[-1].time < start:
                bars.append(Candle(start, mark, mark, mark, mark, None))
        return Market(
            symbol,
            interval,
            list(self._samples[symbol, interval]),
            mark,
            mark,
            None,
            None,
            None,
            number(row["volume_24h"]),
        )

    async def history(self, symbol, interval, before, limit=500):
        bars = self._samples.get((self.normalize_symbol(symbol), interval), ())
        return [bar for bar in bars if bar.time < before][-limit:]

    async def stop_orders(self, positions):
        path = "/v1/orders"
        headers = signed_headers(self.auth["API_SEED"], time.time_ns() // 1000000, path)
        data = await self._read("https://api.omni.variational.io" + path, headers)
        return [
            StopOrder.closing(self.normalize_symbol(r["symbol"]), r["side"], r["trigger_price"])
            for r in data["results"]
            if r["symbol"].endswith("-PERP")
            and r["status"] == "untriggered"
            and (r["type"] == "stop_loss" or (r["type"] == "stop_limit" and r.get("reduce_only")))
        ]

    async def open_positions(self):
        headers = signed_headers(self.auth["API_SEED"], time.time_ns() // 1000000)
        data = await self._read(self.positions_url, headers)
        return [
            self.position(
                r["symbol"],
                r["size"],
                r["entry_price"],
                mark=r["mark_price"],
                pnl=r.get("unrealized_pnl"),
                liq=r.get("liquidation_price"),
                leverage=r.get("leverage"),
                margin=r.get("initial_margin"),
                mode=r.get("margin_mode"),
            )
            for r in data["results"]
            if r["symbol"].endswith("-PERP") and number(r["size"])
        ]
