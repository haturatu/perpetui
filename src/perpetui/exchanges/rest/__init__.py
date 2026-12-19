from .bybit import Bybit
from .contracts import Gate, Okx
from .dex import Dydx, Extended
from .futures import Aster, Binance

PROVIDERS = {
    cls.exchange.lower(): cls for cls in (Extended, Dydx, Bybit, Binance, Okx, Aster, Gate)
}
