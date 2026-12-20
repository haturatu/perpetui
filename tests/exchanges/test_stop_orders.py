import json
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from perpetui.domain.models import StopOrder
from perpetui.exchanges.hyperliquid.account import HLAccount
from perpetui.exchanges.hyperliquid.client import HyperliquidClient
from perpetui.exchanges.lighter.account import LighterAccount
from perpetui.exchanges.lighter.client import LighterClient
from perpetui.exchanges.mexc.account import Credentials
from perpetui.exchanges.mexc.client import MEXCClient
from perpetui.exchanges.rest import PROVIDERS


@pytest.mark.parametrize("venue", [*PROVIDERS, "hyperliquid", "mexc", "lighter"])
async def test_only_protective_stops_are_shown(venue, monkeypatch):
    def respond(request):
        path = request.url.path
        if venue == "hyperliquid":
            assert json.loads(request.content)["type"] == "frontendOpenOrders"
            row = dict(coin="BTC", side="A", isTrigger=True, reduceOnly=True, triggerPx="95")
            return httpx.Response(
                200, json=[dict(row, orderType=t) for t in ("Stop Market", "Take Profit Market")]
            )
        assert request.method == "GET"
        if venue == "mexc":
            if path.endswith("/ping"):
                return httpx.Response(200, json={"data": 123456})
            assert path.endswith("/stoporder/open_orders")
            data = {
                "data": [
                    dict(positionId=i, symbol="BTC_USDT", stopLossPrice="95", takeProfitPrice="110")
                    for i in (1, 2)
                ]
            }
        elif venue == "lighter":
            assert request.headers["authorization"] == "sample"
            data = {
                "orders": [
                    dict(market_index=1, is_ask=True, reduce_only=True, type=t, trigger_price="95")
                    for t in ("stop-loss", "take-profit")
                ]
            }
        elif venue == "extended":
            assert path.endswith("/user/orders")
            data = {
                "status": "OK",
                "data": [
                    dict(
                        market="BTC-USD",
                        side="SELL",
                        type="TPSL",
                        stopLoss={"triggerPrice": "95"},
                        takeProfit={"triggerPrice": "105"},
                    )
                ],
            }
        elif venue == "dydx":
            assert request.url.params["status"] == "UNTRIGGERED"
            data = [
                dict(
                    ticker="BTC-USD",
                    side="SELL",
                    status="UNTRIGGERED",
                    type=t,
                    triggerPrice="95",
                    reduceOnly=True,
                )
                for t in ("STOP_MARKET", "TAKE_PROFIT")
            ]
        elif venue == "bybit":
            assert path.endswith("/order/realtime")
            data = {
                "retCode": 0,
                "result": {
                    "list": [
                        dict(
                            symbol="BTCUSDT",
                            side="Sell",
                            orderStatus="Untriggered",
                            triggerPrice="95",
                            stopOrderType=t,
                        )
                        for t in ("StopLoss", "TakeProfit")
                    ]
                },
            }
        elif venue in ("aster", "binance"):
            assert path.endswith("/openOrders" if venue == "aster" else "/openAlgoOrders")
            row = dict(symbol="BTCUSDT", side="SELL", positionSide="BOTH", reduceOnly=True)
            row.update(
                {"type": "STOP", "stopPrice": "95"}
                if venue == "aster"
                else {"orderType": "STOP_MARKET", "triggerPrice": "95"}
            )
            data = [row, dict(row, reduceOnly=False), dict(row, positionSide="SHORT")]
        elif venue == "gate":
            assert path.endswith("/price_orders")
            data = [
                dict(
                    initial={"contract": "BTC_USDT", "auto_size": "close_long"},
                    trigger={"price": "95", "rule": rule},
                )
                for rule in (1, 2)
            ]
        elif venue == "okx":
            assert path.endswith("/orders-algo-pending")
            data = {
                "code": "0",
                "data": [
                    dict(
                        instId="BTC-USDT-SWAP",
                        side="sell",
                        slTriggerPx="95" if request.url.params["ordType"] == "oco" else "",
                    )
                ],
            }
        else:
            assert path == "/v1/orders"
            data = {
                "results": [
                    dict(
                        symbol="BTC-PERP",
                        side="sell",
                        status="untriggered",
                        type=t,
                        trigger_price="95",
                    )
                    for t in ("stop_loss", "take_profit")
                ]
            }
        return httpx.Response(200, json=data)

    transport = httpx.MockTransport(respond)
    if venue == "mexc":
        client = MEXCClient(Credentials("test", "test"), transport=transport)
    elif venue == "hyperliquid":
        client = HyperliquidClient(HLAccount("0x" + "11" * 20), transport=transport)
    elif venue == "lighter":
        monkeypatch.setenv("LIGHTER_AUTH_TOKEN_42", "sample")
        client = LighterClient(LighterAccount(42), transport=transport)
        client._by_id = {1: {"symbol": "BTC"}}
    else:
        cls = PROVIDERS[venue]
        values = {
            "USER": "0x" + "11" * 20,
            "AGENT_KEY": "22" * 32,
            "API_SEED": "33" * 32,
            "ADDRESS": "dydx1" + "a" * 38,
        }
        for key in cls.fields:
            monkeypatch.setenv(venue.upper() + "_" + key, values.get(key, "test"))
        client = cls(transport=transport)
    try:
        held = [SimpleNamespace(id="1", symbol=client.default_symbol, side="LONG")]
        assert await client.stop_orders(held) == [
            StopOrder(client.default_symbol, "LONG", Decimal(95))
        ]
    finally:
        await client.close()
