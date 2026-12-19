"""Only synthetic accounts and local transports are used here."""

from decimal import Decimal

import httpx
import pytest

from perpetui.cli import build_parser
from perpetui.config import create_account_client, load_config
from perpetui.errors import CredentialsError, ExchangeError
from perpetui.exchanges.factory import create_client_factory
from perpetui.exchanges.rest import PROVIDERS
from perpetui.exchanges.rest.bybit import Bybit

ADDRESS = "dydx1" + "a" * 38


@pytest.mark.parametrize("key", PROVIDERS)
async def test_public_and_demo_ignore_credentials(key, monkeypatch):
    cls = PROVIDERS[key]
    monkeypatch.setenv(key.upper() + "_" + cls.fields[0], "invalid")
    for flag in ("--public", "--demo"):
        args = build_parser().parse_args(["--exchange", key, flag])
        client = create_client_factory(args)(key)
        try:
            assert client.exchange == cls.exchange
            assert client.default_symbol == client.normalize_symbol("BTC")
            rows = (await client.positions()).items
            if flag == "--public":
                assert not client.authenticated and not rows and not client.auth
            else:
                assert rows and rows[0].symbol == client.normalize_symbol("ETH")
        finally:
            await client.close()


@pytest.mark.parametrize("key", PROVIDERS)
async def test_positions_are_read_only_and_normalized(key, monkeypatch):
    cls = PROVIDERS[key]
    values = {
        "API_SEED": "33" * 32,
        "ADDRESS": ADDRESS,
        "USER": "0x" + "11" * 20,
        "AGENT_KEY": "0x" + "22" * 32,
    }
    for field in cls.fields:
        monkeypatch.setenv(key.upper() + "_TEST_" + field, values.get(field, "synthetic"))

    def handler(request):
        assert request.method == "GET"
        assert "synthetic" not in str(request.url)
        path = request.url.path
        if key == "extended":
            assert request.headers["X-Api-Key"] == "synthetic"
            data = {
                "status": "OK",
                "data": [
                    dict(
                        market="BTC-USD",
                        size="0.2",
                        side="SHORT",
                        openPrice="100",
                        markPrice="90",
                        unrealisedPnl="2",
                        leverage="2.5",
                    )
                ],
            }
        elif key == "variational":
            assert str(request.url) == "https://api.omni.variational.io/v1/positions"
            assert request.headers["x-variational-signature"]
            data = {
                "results": [dict(symbol="BTC-PERP", size="-.2", entry_price="100", mark_price="90")]
            }
        elif key == "dydx":
            if path.endswith("/perpetualMarkets"):
                data = {"markets": {"BTC-USD": {"oraclePrice": "90"}}}
            else:
                assert path == f"/v4/addresses/{ADDRESS}/subaccountNumber/0"
                data = {
                    "subaccount": {
                        "openPerpetualPositions": {
                            "BTC-USD": dict(size="-0.2", entryPrice="100", side="SHORT")
                        }
                    }
                }
        elif key == "bybit":
            assert request.headers["X-BAPI-SIGN"]
            data = {
                "retCode": 0,
                "result": {
                    "list": [
                        dict(
                            symbol="BTCUSDT",
                            size=".2",
                            avgPrice="100",
                            side="Sell",
                            markPrice="90",
                            liqPrice="",
                            leverage="",
                            positionIM="",
                        )
                    ]
                },
            }
        elif key in ("binance", "aster"):
            assert path == "/fapi/v3/positionRisk"
            assert request.url.params["signature"]
            if key == "aster":
                assert len(request.url.params["signature"]) == 132
                assert values["AGENT_KEY"] not in str(request.url)
            else:
                assert request.headers["X-MBX-APIKEY"] == "synthetic"
            data = [
                dict(symbol="BTCUSDT", positionAmt="-.2", entryPrice="100", markPrice="90"),
                dict(symbol="ETHUSDT", positionAmt="0"),
            ]
        elif key == "okx":
            if path.endswith("/instruments"):
                assert "OK-ACCESS-KEY" not in request.headers
                row = dict(instId="BTC-USDT-SWAP", state="live", ctValCcy="BTC", ctVal=".01")
            else:
                assert request.headers["OK-ACCESS-SIGN"]
                row = dict(
                    instId="BTC-USDT-SWAP",
                    pos="20",
                    posSide="short",
                    avgPx="100",
                    markPx="90",
                    mgnMode="cross",
                )
            data = {"code": "0", "data": [row]}
        elif path.endswith("/contracts"):
            assert "KEY" not in request.headers
            data = [dict(name="BTC_USDT", in_delisting=False, quanto_multiplier="0.001")]
        else:
            assert request.headers["SIGN"]
            data = [
                dict(
                    contract="BTC_USDT", size=-200, entry_price="100", mark_price="90", leverage="0"
                )
            ]
        return httpx.Response(200, json=data)

    client = cls("test", transport=httpx.MockTransport(handler))
    try:
        (p,) = (await client.positions()).items
        assert p.symbol == client.default_symbol and p.side == "SHORT"
        assert p.base_size == Decimal(".2") and p.pnl == 2
        assert p.margin is None and p.roe is None and p.liquidation is None
        if key == "extended":
            assert p.leverage == Decimal("2.5")
    finally:
        await client.close()


async def test_config_resolves_address_subaccount_and_account_prefix(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(f"""[[accounts]]
id="dex"
exchange="dydx"
wallet_address="{ADDRESS}"
subaccount=5

[[accounts]]
id="gate"
exchange="gateio"
account="watch"
""")
    monkeypatch.setenv("GATE_WATCH_API_KEY", "example")
    monkeypatch.setenv("GATE_WATCH_API_SECRET", "example")
    args = build_parser().parse_args([])
    dex, gate = [create_account_client(args, a) for a in load_config(path).accounts]
    assert dex.address == ADDRESS and dex.subaccount == 5
    assert gate.authenticated and gate.exchange == "Gate"
    await dex.close()
    await gate.close()


async def test_history_is_sorted_deduplicated_and_exclusive():
    def handler(request):
        assert request.url.params["end"] == "299999"
        rows = [[str(t * 1000), "10", "12", "9", "11", "5"] for t in (300, 240, 240, 180)]
        return httpx.Response(200, json={"retCode": 0, "result": {"list": rows}})

    client = Bybit(public=True, transport=httpx.MockTransport(handler))
    assert [r.time for r in await client.history("BTC", "1m", 300)] == [180, 240]
    await client.close()


async def test_private_error_does_not_expose_request_or_response(monkeypatch):
    monkeypatch.setenv("BYBIT_X_API_KEY", "sensitive")
    monkeypatch.delenv("BYBIT_X_API_SECRET", raising=False)
    with pytest.raises(CredentialsError, match="BYBIT_X_API_SECRET"):
        Bybit("x")
    monkeypatch.setenv("BYBIT_X_API_SECRET", "sensitive")
    client = Bybit(
        "x", transport=httpx.MockTransport(lambda req: httpx.Response(403, text="sensitive"))
    )
    with pytest.raises(ExchangeError) as error:
        await client.positions()
    assert str(error.value) == "Bybit positions unavailable (HTTP 403)"
    await client.close()


async def test_bybit_hedge_sides_survive_pagination(monkeypatch):
    monkeypatch.setenv("BYBIT_API_KEY", "test")
    monkeypatch.setenv("BYBIT_API_SECRET", "test")

    def handler(request):
        cursor = request.url.params.get("cursor")
        row = dict(
            symbol="BTCUSDT",
            size="1",
            avgPrice="90",
            side="Sell" if cursor else "Buy",
            markPrice="91",
        )
        return httpx.Response(
            200,
            json={
                "retCode": 0,
                "result": {"list": [row], "nextPageCursor": "" if cursor else "a=b"},
            },
        )

    client = Bybit(transport=httpx.MockTransport(handler))
    try:
        long, short = (await client.positions()).items
        assert long.id != short.id and long.pnl == 1 and short.pnl == -1
    finally:
        await client.close()


async def test_aster_rejects_main_wallet_before_sending(monkeypatch):
    from eth_account import Account

    agent = Account.create()
    monkeypatch.setenv("ASTER_USER", agent.address)
    monkeypatch.setenv("ASTER_AGENT_KEY", agent.key.hex())
    client = PROVIDERS["aster"](
        transport=httpx.MockTransport(lambda req: pytest.fail("sent request"))
    )
    try:
        with pytest.raises(ExchangeError):
            await client.positions()
    finally:
        await client.close()
