import re
from datetime import UTC, datetime

from perpetui.domain.models import StopOrder, number
from perpetui.errors import CredentialsError
from perpetui.exchanges.rest.base import RestClient


class Extended(RestClient):
    exchange = "Extended"
    url = "https://api.starknet.extended.exchange/api/v1"
    quote = "USD"
    fields = ("API_KEY",)

    async def data(self, path, params=None, headers=None):
        response = await self.get(path, params, headers)
        if response["status"] != "OK":
            raise ValueError
        return response["data"]

    async def list_symbols(self):
        return [
            self.normalize_symbol(r["name"])
            for r in await self.data("/info/markets")
            if r["active"] and r["type"] == "PERPETUAL" and r["name"].endswith("-USD")
        ]

    async def bars(self, symbol, interval, before, limit):
        interval = "P1D" if interval == "1d" else "PT" + interval.upper()
        params = {"interval": interval, "limit": limit}
        if before:
            params["endTime"] = before * 1000 - 1
        rows = await self.data(f"/info/candles/{symbol.replace('_', '-')}/trades", params)
        return [(r["T"] // 1000, r["o"], r["h"], r["l"], r["c"], r["v"]) for r in rows]

    async def ticker(self, symbol):
        r = await self.data(f"/info/markets/{symbol.replace('_', '-')}/stats")
        return (
            r["lastPrice"],
            r["markPrice"],
            number(r["dailyPriceChangePercentage"]) * 100,
            r["dailyHigh"],
            r["dailyLow"],
            r["dailyVolume"],
        )

    async def stop_orders(self, positions):
        rows = await self.data("/user/orders", headers={"X-Api-Key": self.auth["API_KEY"]})
        orders = []
        for r in rows:
            trigger = r.get("trigger") or {}
            if r["type"] == "TPSL":
                value = (r.get("stopLoss") or {}).get("triggerPrice")
            elif (
                r["type"] == "CONDITIONAL"
                and r.get("reduceOnly")
                and (r["side"], trigger.get("direction")) in {("SELL", "DOWN"), ("BUY", "UP")}
            ):
                value = trigger.get("triggerPrice")
            else:
                continue
            if value:
                orders.append(
                    StopOrder.closing(self.normalize_symbol(r["market"]), r["side"], value)
                )
        return orders

    async def open_positions(self):
        rows = await self.data("/user/positions", headers={"X-Api-Key": self.auth["API_KEY"]})
        return [
            self.position(
                r["market"],
                r["size"],
                r["openPrice"],
                side=r["side"],
                mark=r["markPrice"],
                pnl=r.get("unrealisedPnl"),
                liq=r.get("liquidationPrice"),
                leverage=r.get("leverage"),
                margin=r.get("margin"),
                stop=r.get("slTriggerPrice"),
                mode=r.get("marginMode"),
            )
            for r in rows
            if number(r["size"])
        ]


class Dydx(RestClient):
    exchange = "dYdX"
    url = "https://indexer.dydx.trade/v4"
    quote = "USD"
    fields = ("ADDRESS",)
    resolutions = {
        "1m": "1MIN",
        "5m": "5MINS",
        "15m": "15MINS",
        "30m": "30MINS",
        "1h": "1HOUR",
        "4h": "4HOURS",
        "1d": "1DAY",
    }

    def __init__(self, alias=None, *, address=None, subaccount=0, **kwargs):
        super().__init__(None if address else alias, **kwargs)
        self.address = None if kwargs.get("public") else address or self.auth.get("ADDRESS")
        if self.address and not re.fullmatch(r"dydx1[a-z0-9]{38}", self.address):
            raise CredentialsError("Invalid dYdX address")
        self.subaccount = subaccount
        self.authenticated = bool(self.address)
        if self.authenticated:
            self.label = f"{self.address[:9]}… / {subaccount}"

    async def markets(self, params=None):
        return (await self.get("/perpetualMarkets", params))["markets"]

    async def list_symbols(self):
        return [
            self.normalize_symbol(s)
            for s, r in (await self.markets()).items()
            if r["status"] == "ACTIVE"
        ]

    async def bars(self, symbol, interval, before, limit):
        params = {"resolution": self.resolutions[interval], "limit": min(100, limit)}
        if before:
            params["toISO"] = datetime.fromtimestamp(before - 1, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = (await self.get(f"/candles/perpetualMarkets/{symbol.replace('_', '-')}", params))[
            "candles"
        ]
        return [
            (
                int(datetime.fromisoformat(r["startedAt"]).timestamp()),
                r["open"],
                r["high"],
                r["low"],
                r["close"],
                r["baseTokenVolume"],
            )
            for r in rows
        ]

    async def ticker(self, symbol):
        name = symbol.replace("_", "-")
        r = (await self.markets({"ticker": name}))[name]
        mark = number(r["oraclePrice"])
        change = number(r["priceChange24H"])
        return None, mark, change * 100 / (mark - change), None, None, r["volume24H"]

    async def stop_orders(self, positions):
        rows = await self.get(
            "/orders",
            {
                "address": self.address,
                "subaccountNumber": self.subaccount,
                "status": "UNTRIGGERED",
                "limit": 100,
            },
        )
        return [
            StopOrder.closing(self.normalize_symbol(r["ticker"]), r["side"], r["triggerPrice"])
            for r in rows
            if r["type"] in {"STOP_LIMIT", "STOP_MARKET"}
            and r["status"] == "UNTRIGGERED"
            and r.get("reduceOnly")
        ]

    async def open_positions(self):
        account = (await self.get(f"/addresses/{self.address}/subaccountNumber/{self.subaccount}"))[
            "subaccount"
        ]
        rows = account["openPerpetualPositions"]
        if not rows:
            return []
        markets = await self.markets()
        return [
            self.position(
                name,
                r["size"],
                r["entryPrice"],
                side=r["side"],
                mark=markets[name]["oraclePrice"],
                pnl=r.get("unrealizedPnl"),
                settlement="USDC",
            )
            for name, r in rows.items()
            if number(r["size"])
        ]
