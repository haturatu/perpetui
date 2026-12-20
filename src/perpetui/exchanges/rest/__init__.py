from perpetui.exchanges.rest.bybit import Bybit
from perpetui.exchanges.rest.contracts import Gate, Okx
from perpetui.exchanges.rest.dex import Dydx, Extended
from perpetui.exchanges.rest.futures import Aster, Binance
from perpetui.exchanges.rest.variational import Variational

PROVIDERS = {
    cls.exchange.lower(): cls
    for cls in (Extended, Dydx, Bybit, Binance, Okx, Aster, Gate, Variational)
}
