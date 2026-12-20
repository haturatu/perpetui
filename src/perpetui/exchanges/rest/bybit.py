import hmac
import time
from urllib.parse import urlencode

from perpetui.domain.models import StopOrder, number
from perpetui.exchanges.rest.base import RestClient


class Bybit(RestClient):
    exchange = "Bybit"
    url = "https://api.bybit.com/v5"

    async def result(self, path, params, private=False):
        headers = {}
        if private:
            ts = str(time.time_ns() // 1000000)
            key = self.auth["API_KEY"]
            payload = ts + key + "5000" + urlencode(params)
            headers = {
                "X-BAPI-API-KEY": key,
                "X-BAPI-TIMESTAMP": ts,
                "X-BAPI-RECV-WINDOW": "5000",
                "X-BAPI-SIGN": hmac.new(
                    self.auth["API_SECRET"].encode(), payload.encode(), "sha256"
                ).hexdigest(),
            }
        data = await self.get(path, params, headers)
        if data["retCode"] != 0:
            raise ValueError
        return data["result"]

    async def pages(self, path, private=False):
        params = {"category": "linear", "limit": 200 if private else 1000}
        if path == "/order/realtime":
            params["limit"] = 50
        if private:
            params["settleCoin"] = "USDT"
        rows = []
        seen = set()
        while True:
            result = await self.result(path, params, private)
            rows.extend(result["list"])
            cursor = result.get("nextPageCursor")
            if not cursor:
                return rows
            if cursor in seen:
                raise ValueError
            seen.add(cursor)
            params["cursor"] = cursor

    async def list_symbols(self):
        return [
            self.normalize_symbol(r["symbol"])
            for r in await self.pages("/market/instruments-info")
            if r["contractType"] == "LinearPerpetual"
            and r["settleCoin"] == "USDT"
            and r["status"] == "Trading"
        ]

    async def bars(self, symbol, interval, before, limit):
        unit = {"1h": "60", "4h": "240", "1d": "D"}.get(interval, interval.rstrip("m"))
        params = {
            "category": "linear",
            "symbol": symbol.replace("_", ""),
            "interval": unit,
            "limit": limit,
        }
        if before:
            params["end"] = before * 1000 - 1
        rows = (await self.result("/market/kline", params))["list"]
        return [(int(r[0]) // 1000, *r[1:6]) for r in rows]

    async def ticker(self, symbol):
        r = (
            await self.result(
                "/market/tickers", {"category": "linear", "symbol": symbol.replace("_", "")}
            )
        )["list"][0]
        return (
            r["lastPrice"],
            r["markPrice"],
            number(r["price24hPcnt"]) * 100,
            r["highPrice24h"],
            r["lowPrice24h"],
            r["turnover24h"],
        )

    async def stop_orders(self, positions):
        rows = await self.pages("/order/realtime", True)
        return [
            StopOrder.closing(self.normalize_symbol(r["symbol"]), r["side"], r["triggerPrice"])
            for r in rows
            if r.get("orderStatus") == "Untriggered"
            and r["symbol"].endswith("USDT")
            and (
                r.get("stopOrderType") in {"StopLoss", "PartialStopLoss"}
                or (
                    r.get("stopOrderType") == "Stop"
                    and r.get("reduceOnly")
                    and (r["side"], int(r["triggerDirection"])) in {("Buy", 1), ("Sell", 2)}
                )
            )
        ]

    async def open_positions(self):
        return [
            self.position(
                r["symbol"],
                r["size"],
                r["avgPrice"],
                side={"Buy": "LONG", "Sell": "SHORT"}[r["side"]],
                mark=r["markPrice"],
                pnl=r.get("unrealisedPnl"),
                liq=r.get("liqPrice"),
                leverage=r.get("leverage"),
                margin=r.get("positionIM"),
                stop=r.get("stopLoss"),
            )
            for r in await self.pages("/position/list", True)
            if number(r["size"]) and r["symbol"].endswith("USDT")
        ]
