"""Synthetic BTC perp + Polymarket Up/Down market generator, for offline simulation & tests.

A hidden AR(1) drift moves BTC. Order flow, book imbalance, OI and liquidations are noisy
readings of that drift; the simulated Polymarket market maker prices Up/Down from the driftless
digital fair value (plus noise and a short lag). So there is a real, but small and noisy,
edge for a model to find - the same structure the strategy hunts for in live markets.
This is NOT real market data; results on it only prove the plumbing works.
"""

from __future__ import annotations

from collections import deque
import math

import numpy as np

from ..resolution import ResolutionRule, digital_prob
from .base import Snapshot
from .chainlink import ChainlinkPriceBook


class SyntheticMarket:
    def __init__(self, seed: int = 7, start_ts: int = 1_765_699_200, price: float = 100_000.0,
                 sigma: float = 9e-5, window_secs: int = 300, rule: ResolutionRule | None = None):
        self.rule = rule or ResolutionRule()
        self.rng = np.random.default_rng(seed)
        self.ts = start_ts
        self.price = price
        self.sigma = sigma
        self.mu = 0.0
        self.funding = 1e-4
        self.oi = 80_000.0
        self.window_secs = window_secs
        self.basis = 0.0  # Chainlink vs exchange, relative
        self.chainlink = ChainlinkPriceBook()
        self.chainlink.add(start_ts - 60, price)
        self.hist = deque([price] * 61, maxlen=61)

    def __iter__(self):
        return self

    def __next__(self) -> Snapshot:
        r = self.rng
        sig = self.sigma
        # hidden drift: persistent, mean-reverting
        self.mu = 0.995 * self.mu + 0.0032 * sig * r.standard_normal()
        drift_z = self.mu / (0.03 * sig)  # ~N(0,1)

        # order flow & book are noisy views of the drift
        base = r.gamma(2.0, 4.0)
        imb = np.clip(0.35 * math.tanh(0.6 * drift_z) + 0.35 * r.standard_normal(), -0.95, 0.95)
        buy, sell = base * (1 + imb) / 2, base * (1 - imb) / 2
        depth = r.gamma(3.0, 15.0)
        bimb = np.clip(0.25 * math.tanh(0.6 * drift_z) + 0.3 * r.standard_normal(), -0.9, 0.9)
        bid_d, ask_d = depth * (1 + bimb), depth * (1 - bimb)

        # liquidation cascades occasionally add a jump in the drift's direction
        long_liq = short_liq = 0.0
        jump = 0.0
        if r.random() < 0.01:
            size = r.gamma(2.0, 50_000)
            if drift_z + r.standard_normal() > 0:
                short_liq, jump = size, +2 * sig
            else:
                long_liq, jump = size, -2 * sig

        self.price *= math.exp(self.mu + sig * r.standard_normal() + jump)
        self.funding += 2e-7 * r.standard_normal() + 1e-8 * drift_z
        self.oi *= math.exp(2e-4 * r.standard_normal() + 3e-5 * abs(drift_z))
        self.ts += 1

        self.hist.append(self.price)

        # Chainlink BTC/USD: aggregated price with a small wandering basis to this exchange,
        # reported ~once a second with sub-second lag and the occasional missed report
        self.basis = 0.98 * self.basis + 0.4e-4 * r.standard_normal()
        ref_ticks = []
        if r.random() < 0.9:
            ref_ticks.append((self.ts - 0.8 * r.random(), self.price * (1 + self.basis)))
            self.chainlink.extend(ref_ticks)

        # market maker: driftless fair value on the resolution price, from a lagged view, plus noise
        prices = np.array(self.hist)
        vol = max(np.diff(np.log(prices)).std(), 1e-6)
        secs_left = self.window_secs - (self.ts % self.window_secs)
        start = self.ts - (self.ts % self.window_secs)
        strike = self.rule.boundary_price(self.chainlink, start)
        # the market maker knows the resolution rule, but sees the book 2 s late
        lag_t = self.ts - 2
        est, eff, _ = self.rule.estimate(self.chainlink, lag_t, start + self.window_secs,
                                         self.chainlink.price_at(lag_t))
        fair = digital_prob(est, strike, vol, eff)
        mid = float(np.clip(fair + 0.02 * r.standard_normal(), 0.01, 0.99))
        half = 0.005 + 0.005 * r.random()
        up_bid = round(max(0.001, mid - half), 3)
        up_ask = round(min(0.999, mid + half), 3)
        down_bid = round(max(0.001, 1 - up_ask), 3)
        down_ask = round(min(0.999, 1 - up_bid), 3)

        return Snapshot(
            ts=float(self.ts), btc_price=self.price, taker_buy_vol=buy, taker_sell_vol=sell,
            bid_depth=bid_d, ask_depth=ask_d, funding_rate=self.funding, open_interest=self.oi,
            long_liqs=long_liq, short_liqs=short_liq, up_bid=up_bid, up_ask=up_ask,
            down_bid=down_bid, down_ask=down_ask, quote_ts=float(self.ts), ref_ticks=ref_ticks,
        )
