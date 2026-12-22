"""Normalised market snapshot shared by every feed (synthetic, live, Nautilus)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .polymarket import Outcome


@dataclass
class Snapshot:
    ts: float                 # unix seconds
    btc_price: float          # reference price (perp/spot last trade)
    taker_buy_vol: float      # BTC bought by takers since previous snapshot
    taker_sell_vol: float     # BTC sold by takers since previous snapshot
    bid_depth: float          # BTC resting on bids within top levels
    ask_depth: float          # BTC resting on asks within top levels
    funding_rate: float       # current perp funding rate (per 8h)
    open_interest: float      # perp open interest (BTC)
    long_liqs: float = 0.0    # USD of long liquidations since previous snapshot
    short_liqs: float = 0.0   # USD of short liquidations since previous snapshot
    # Polymarket Up/Down quotes for the active window
    up_bid: float | None = None
    up_ask: float | None = None
    down_bid: float | None = None
    down_ask: float | None = None
    quote_ts: float | None = None
    strike: float | None = None  # explicit "price to beat" override; normally derived from Chainlink
    # Chainlink BTC/USD reports (unix_secs, price) received since the previous snapshot.
    # Polymarket resolves Up/Down markets on this stream, not on the exchange price above.
    ref_ticks: list[tuple[float, float]] | None = None
    # Live feed only
    price_ts: float | None = None        # when btc_price was last updated (None = this snapshot)
    outcomes: list[Outcome] | None = None  # official Polymarket results since the previous snapshot
    taker_fee_rate: float | None = None  # the active market's published fee rate
    ref_price: float | None = None  # filled by BotCore: latest Chainlink price as of this snapshot
