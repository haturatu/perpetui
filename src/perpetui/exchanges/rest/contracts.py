"""Convert linear swap contracts to base units before portfolio aggregation."""

import asyncio
import base64
import hashlib
import hmac
import time
from datetime import UTC, datetime
from urllib.parse import urlencode

from perpetui.domain.intervals import INTERVAL_SECONDS
from perpetui.domain.models import StopOrder, number
from perpetui.exchanges.rest.base import RestClient


class Contracts(RestClient):
    async def sizes(self, required=()):
        sizes = getattr(self, "_sizes", {})
        if not sizes or any(s not in sizes for s in required):
            sizes = await self.load_sizes()
            self._sizes = sizes
        return sizes

    async def list_symbols(self):
        return [self.normalize_symbol(s) for s in await self.sizes()]


class Okx(Contracts):
    exchange = "OKX"
    url = "https://www.okx.com"
    fields = ("API_KEY", "API_SECRET", "PASSPHRASE")

    async def data(self, path, params, private=False):
        path = "/api/v5/" + path
        headers = {}
        if private:
            ts = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            payload = ts + "GET" + path + "?" + urlencode(params)
            signature = hmac.digest(self.auth["API_SECRET"].encode(), payload.encode(), "sha256")
            headers = {
                "OK-ACCESS-KEY": self.auth["API_KEY"],
                "OK-ACCESS-SIGN": base64.b64encode(signature).decode(),
                "OK-ACCESS-TIMESTAMP": ts,
                "OK-ACCESS-PASSPHRASE": self.auth["PASSPHRASE"],
            }
        response = await self.get(path, params, headers)
        if response["code"] != "0":
            raise ValueError
        return response["data"]

    async def load_sizes(self):
        rows = await self.data("public/instruments", {"instType": "SWAP"})
        return {
            r["instId"]: number(r["ctVal"]) * number(r.get("ctMult") or 1)
            for r in rows
            if r["instId"].endswith("-USDT-SWAP")
            and r["state"] == "live"
            and r["ctValCcy"] == r["instId"].split("-")[0]
        }

    async def bars(self, symbol, interval, before, limit):
        unit = {"1h": "1H", "4h": "4H", "1d": "1Dutc"}.get(interval, interval)
        params = {
            "instId": symbol.replace("_", "-") + "-SWAP",
            "bar": unit,
            "limit": min(limit, 100) if before else limit,
        }
        if before:
            params["after"] = before * 1000
        rows = await self.data("market/history-candles" if before else "market/candles", params)
        return [(int(r[0]) // 1000, *r[1:5], r[6]) for r in rows]

    async def ticker(self, symbol):
        params = {"instId": symbol.replace("_", "-") + "-SWAP"}
        ticks, marks = await asyncio.gather(
            self.data("market/ticker", params),
            self.data("public/mark-price", {"instType": "SWAP", **params}),
        )
        r = ticks[0]
        change = (number(r["last"]) / number(r["open24h"]) - 1) * 100
        return (
            r["last"],
            marks[0]["markPx"],
            change,
            r["high24h"],
            r["low24h"],
            number(r["volCcy24h"]) * number(r["last"]),
        )

    async def stop_orders(self, positions):
        orders = []
        for kind in ("conditional", "oco"):
            params = {"instType": "SWAP", "ordType": kind, "limit": 100}
            while True:
                rows = await self.data("trade/orders-algo-pending", params, True)
                for r in rows:
                    if r["instId"].endswith("-USDT-SWAP") and r.get("slTriggerPx"):
                        orders.append(
                            StopOrder.closing(
                                self.normalize_symbol(r["instId"]), r["side"], r["slTriggerPx"]
                            )
                        )
                if len(rows) < 100:
                    break
                after = rows[-1]["algoId"]
                if after == params.get("after"):
                    raise ValueError
                params["after"] = after
        return orders

    async def open_positions(self):
        rows = [
            r
            for r in await self.data("account/positions", {"instType": "SWAP"}, True)
            if r["instId"].endswith("-USDT-SWAP") and number(r["pos"])
        ]
        if not rows:
            return []
        sizes = await self.sizes(r["instId"] for r in rows)
        return [
            self.position(
                r["instId"],
                number(r["pos"]) * sizes[r["instId"]],
                r["avgPx"],
                side=None if r["posSide"] == "net" else r["posSide"].upper(),
                mark=r["markPx"],
                pnl=r.get("upl"),
                liq=r.get("liqPx"),
                leverage=r.get("lever"),
                margin=r.get("margin") or r.get("imr"),
                mode=r["mgnMode"],
            )
            for r in rows
        ]


class Gate(Contracts):
    exchange = "Gate"
    url = "https://api.gateio.ws"
    path = "/api/v4/futures/usdt/"

    async def load_sizes(self):
        rows = await self.get(self.path + "contracts")
        return {
            r["name"]: number(r["quanto_multiplier"])
            for r in rows
            if not r["in_delisting"] and r["name"].endswith("_USDT")
        }

    async def bars(self, symbol, interval, before, limit):
        params = {"contract": symbol, "interval": interval}
        if before:
            params.update({"from": before - INTERVAL_SECONDS[interval] * limit, "to": before - 1})
        else:
            params["limit"] = limit
        rows = await self.get(self.path + "candlesticks", params)
        size = (await self.sizes([symbol]))[symbol]
        return [(int(r["t"]), r["o"], r["h"], r["l"], r["c"], number(r["v"]) * size) for r in rows]

    async def ticker(self, symbol):
        r = (await self.get(self.path + "tickers", {"contract": symbol}))[0]
        return (
            r["last"],
            r["mark_price"],
            r["change_percentage"],
            r["high_24h"],
            r["low_24h"],
            r["volume_24h_quote"],
        )

    async def private_pages(self, endpoint, filters):
        path = self.path + endpoint
        rows = []
        while True:
            params = {**filters, "limit": 100, "offset": len(rows)}
            ts = str(int(time.time()))
            payload = "\n".join(
                ["GET", path, urlencode(params), hashlib.sha512(b"").hexdigest(), ts]
            )
            signature = hmac.new(
                self.auth["API_SECRET"].encode(), payload.encode(), "sha512"
            ).hexdigest()
            page = await self.get(
                path, params, {"KEY": self.auth["API_KEY"], "Timestamp": ts, "SIGN": signature}
            )
            if not isinstance(page, list) or (page and rows and page[0] == rows[0]):
                raise ValueError
            rows.extend(page)
            if len(page) < 100:
                break
        return rows

    async def stop_orders(self, positions):
        orders = []
        for r in await self.private_pages("price_orders", {"status": "open"}):
            initial, trigger = r["initial"], r["trigger"]
            side = {"close_long": "LONG", "close_short": "SHORT"}.get(initial.get("auto_size"))
            if not side:
                side = {"close-long-order": "LONG", "close-short-order": "SHORT"}.get(
                    r.get("order_type")
                )
            if not side and (initial.get("reduce_only") or initial.get("close")):
                size = number(initial["size"])
                side = "LONG" if size < 0 else "SHORT" if size > 0 else None
            if (side, int(trigger["rule"])) in {("LONG", 2), ("SHORT", 1)}:
                orders.append(StopOrder(initial["contract"], side, number(trigger["price"])))
        return orders

    async def open_positions(self):
        rows = await self.private_pages("positions", {"holding": "true"})
        rows = [r for r in rows if number(r["size"])]
        if not rows:
            return []
        sizes = await self.sizes(r["contract"] for r in rows)
        return [
            self.position(
                r["contract"],
                number(r["size"]) * sizes[r["contract"]],
                r["entry_price"],
                mark=r["mark_price"],
                pnl=r.get("unrealised_pnl"),
                liq=r.get("liq_price"),
                leverage=r.get("leverage"),
                margin=r.get("margin"),
                mode=r.get("pos_margin_mode")
                or ("Cross" if not number(r["leverage"]) else "Isolated"),
            )
            for r in rows
        ]
