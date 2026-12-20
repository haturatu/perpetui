"""USDT perpetuals sharing the Binance futures wire format."""

import asyncio
import hmac
import re
import time
from urllib.parse import urlencode

from perpetui.domain.models import StopOrder, number
from perpetui.exchanges.rest.base import RestClient


class Binance(RestClient):
    exchange = "Binance"
    url = "https://fapi.binance.com"
    market_path = "/fapi/v1"

    async def list_symbols(self):
        rows = (await self.get(self.market_path + "/exchangeInfo"))["symbols"]
        return [
            self.normalize_symbol(r["symbol"])
            for r in rows
            if r["quoteAsset"] == "USDT"
            and r["contractType"] == "PERPETUAL"
            and r["status"] == "TRADING"
        ]

    async def bars(self, symbol, interval, before, limit):
        params = {"symbol": symbol.replace("_", ""), "interval": interval, "limit": limit}
        if before:
            params["endTime"] = before * 1000 - 1
        rows = await self.get(self.market_path + "/klines", params)
        return [(r[0] // 1000, *r[1:6]) for r in rows]

    async def ticker(self, symbol):
        params = {"symbol": symbol.replace("_", "")}
        r, mark = await asyncio.gather(
            self.get(self.market_path + "/ticker/24hr", params),
            self.get(self.market_path + "/premiumIndex", params),
        )
        return (
            r["lastPrice"],
            mark["markPrice"],
            r["priceChangePercent"],
            r["highPrice"],
            r["lowPrice"],
            r["quoteVolume"],
        )

    def signed(self):
        params = {"timestamp": time.time_ns() // 1000000}
        params["signature"] = hmac.new(
            self.auth["API_SECRET"].encode(), urlencode(params).encode(), "sha256"
        ).hexdigest()
        return params, {"X-MBX-APIKEY": self.auth["API_KEY"]}

    orders_path = "/fapi/v1/openAlgoOrders"

    async def stop_orders(self, positions):
        rows = await self.get(self.orders_path, *self.signed())
        orders = []
        for r in rows:
            if r.get("orderType", r.get("type")) not in {"STOP", "STOP_MARKET"} or not r[
                "symbol"
            ].endswith("USDT"):
                continue
            hedge = r.get("positionSide", "BOTH")
            if hedge == "BOTH":
                if not (r.get("reduceOnly") or r.get("closePosition")):
                    continue
            elif (hedge, r["side"]) not in {("LONG", "SELL"), ("SHORT", "BUY")}:
                continue
            orders.append(
                StopOrder.closing(
                    self.normalize_symbol(r["symbol"]),
                    r["side"],
                    r.get("triggerPrice", r.get("stopPrice")),
                )
            )
        return orders

    async def open_positions(self):
        rows = await self.get("/fapi/v3/positionRisk", *self.signed())
        return [
            self.position(
                r["symbol"],
                r["positionAmt"],
                r["entryPrice"],
                mark=r["markPrice"],
                pnl=r.get("unRealizedProfit"),
                liq=r.get("liquidationPrice"),
                leverage=r.get("leverage"),
                margin=r.get("positionInitialMargin")
                or (r.get("isolatedMargin") if r.get("marginType") == "isolated" else None),
                mode=r.get("marginType"),
            )
            for r in rows
            if r["symbol"].endswith("USDT") and number(r["positionAmt"])
        ]


class Aster(Binance):
    exchange = "Aster"
    url = "https://fapi.asterdex.com"
    market_path = "/fapi/v3"
    orders_path = "/fapi/v3/openOrders"
    fields = ("USER", "AGENT_KEY")

    def signed(self):
        from eth_account import Account
        from eth_account.messages import encode_typed_data
        from eth_keys.exceptions import ValidationError

        try:
            agent = Account.from_key(self.auth["AGENT_KEY"])
        except (ValidationError, ValueError, OverflowError):
            raise ValueError("Invalid agent key") from None
        user = self.auth["USER"]
        if not re.fullmatch(r"0x[a-fA-F0-9]{40}", user) or agent.address.lower() == user.lower():
            raise ValueError("Use a dedicated API wallet")
        params = {"nonce": time.time_ns() // 1000, "user": user, "signer": agent.address}
        message = encode_typed_data(
            domain_data={
                "name": "AsterSignTransaction",
                "version": "1",
                "chainId": 1666,
                "verifyingContract": "0x" + "00" * 20,
            },
            message_types={"Message": [{"name": "msg", "type": "string"}]},
            message_data={"msg": urlencode(params)},
        )
        params["signature"] = "0x" + bytes(agent.sign_message(message).signature).hex()
        return params, {}
