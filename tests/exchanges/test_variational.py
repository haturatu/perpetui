import asyncio
from decimal import Decimal

import httpx
import pytest

from perpetui.errors import ExchangeError
from perpetui.exchanges.rest.variational import Variational, signed_headers
from perpetui.ui.widgets.chart_plot import build_chart


def test_omni_offline_signing_vector():
    # https://docs.variational.io/api-specification/authentication
    headers = signed_headers(
        "33" * 32, 1790000000123, "/v1/orders?limit=10&symbol=BTC-PERP", "test"
    )
    assert headers["x-variational-signature"] == (
        "0x9f0fd3388c95fcd9ee6e581a03a4757fbd4aeec8cb103731b98e9800e5f9e73a"
        "e9c35db7ce6d8df1918a6a3257dd308999f3c695af1670b7d21372b7bf3b600b"
    )


async def test_mark_samples_share_stats_and_do_not_invent_history(monkeypatch):
    calls = []

    def handler(request):
        assert request.url.path == "/metadata/v2/stats"
        assert "x-variational-key" not in request.headers
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "listings": [
                    {"contract_type": "swap", "ticker": "BTC-SWAP"},
                    {
                        "contract_type": "perpetual",
                        "ticker": "BTC-PERP",
                        "mark_price": str(100 + len(calls)),
                        "volume_24h": "424.5",
                    },
                ]
            },
        )

    client = Variational(public=True, transport=httpx.MockTransport(handler))
    try:
        monkeypatch.setattr("perpetui.exchanges.rest.variational.time.time", lambda: 121)
        names, first = await asyncio.gather(client.symbols(), client.market("BTC-PERP", "1m"))
        assert names == ["BTC_USDC"] and len(calls) == 1
        assert first.change is None and first.candles[0].volume is None
        assert first.amount == Decimal("424.5") and build_chart(first, None, 80, 18).plain
        assert await client.history("BTC", "1m", 120) == []
        client._expires = 0
        second = await client.market("BTC", "1m")
        assert second.candles[0].open == 101 and second.candles[0].close == 102
        monkeypatch.setattr("perpetui.exchanges.rest.variational.time.time", lambda: 300)
        third = await client.market("BTC", "1m")
        assert [c.time for c in third.candles] == [120, 300]
    finally:
        await client.close()


async def test_rate_limit_pauses_requests():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, json={"retry_after_seconds": 90})

    client = Variational(public=True, transport=httpx.MockTransport(handler))
    try:
        for _ in range(2):
            with pytest.raises(ExchangeError):
                await client.symbols()
        assert len(calls) == 1
    finally:
        await client.close()
