"""Custom Nautilus data type carrying one second of BTC perp microstructure."""

from nautilus_trader.core.data import Data
from nautilus_trader.model.custom import customdataclass


@customdataclass
class MicroSnapshot(Data):
    btc_price: float = 0.0
    taker_buy_vol: float = 0.0
    taker_sell_vol: float = 0.0
    bid_depth: float = 0.0
    ask_depth: float = 0.0
    funding_rate: float = 0.0
    open_interest: float = 0.0
    long_liqs: float = 0.0
    short_liqs: float = 0.0
    ref_ts: float = 0.0     # Chainlink BTC/USD report time (unix secs), 0 = no report this second
    ref_price: float = 0.0  # Chainlink BTC/USD report price
