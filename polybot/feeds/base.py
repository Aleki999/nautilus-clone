"""Normalised market snapshot shared by every feed (synthetic, live, Nautilus)."""

from __future__ import annotations

from dataclasses import dataclass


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
    strike: float | None = None  # "price to beat" = BTC price at window open
