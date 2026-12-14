"""Market-microstructure feature engineering.

A `FeatureState` is fed one `Snapshot` per second and can produce a feature vector at any
moment. Features (as in the video): order flow, order-book imbalance, funding, open-interest
momentum, liquidations, plus price/volatility context and the Polymarket-implied probability.
"""

from __future__ import annotations

from collections import deque
import math

import numpy as np

from .feeds.base import Snapshot

FEATURE_NAMES = [
    "ret_10s", "ret_30s", "ret_60s", "ret_since_open",
    "vol_60s", "dist_strike_z", "time_left_frac",
    "ofi_10s", "ofi_30s", "ofi_60s",
    "book_imb", "book_imb_chg_30s",
    "funding", "funding_chg_60s",
    "oi_mom_60s", "oi_mom_180s",
    "liq_imb_60s",
    "fair_up", "mkt_up_mid", "mkt_minus_fair", "up_spread",
    "basis_bps", "locked_frac", "settle_vs_ref_bps",
]


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _digital(expected: float, strike: float, vol_per_sec: float, eff_secs: float) -> float:
    if eff_secs <= 1e-9:
        return 1.0 if expected >= strike else 0.0
    return _norm_cdf(math.log(expected / strike) / (max(vol_per_sec, 1e-6) * math.sqrt(eff_secs)))


def digital_fair_up(price: float, strike: float, vol_per_sec: float, secs_left: float) -> float:
    """Driftless probability that price finishes >= strike (digital option fair value)."""
    if secs_left <= 0:
        return 1.0 if price >= strike else 0.0
    sigma = max(vol_per_sec, 1e-6) * math.sqrt(secs_left)
    return _norm_cdf(math.log(price / strike) / sigma)


class FeatureState:
    def __init__(self, maxlen: int = 400):
        self.buf: deque[Snapshot] = deque(maxlen=maxlen)

    def update(self, s: Snapshot) -> None:
        self.buf.append(s)

    def __len__(self) -> int:
        return len(self.buf)

    @property
    def last(self) -> Snapshot | None:
        return self.buf[-1] if self.buf else None

    # -- helpers ---------------------------------------------------------------
    def _ago(self, secs: int) -> Snapshot:
        idx = max(0, len(self.buf) - 1 - secs)
        return self.buf[idx]

    def _tail(self, secs: int) -> list[Snapshot]:
        n = len(self.buf)
        return [self.buf[i] for i in range(max(0, n - secs), n)]

    def _ofi(self, secs: int) -> float:
        t = self._tail(secs)
        b = sum(x.taker_buy_vol for x in t)
        s = sum(x.taker_sell_vol for x in t)
        return (b - s) / (b + s) if b + s > 0 else 0.0

    @staticmethod
    def _book_imb(s: Snapshot) -> float:
        d = s.bid_depth + s.ask_depth
        return (s.bid_depth - s.ask_depth) / d if d > 0 else 0.0

    def vol_per_sec(self, secs: int = 60) -> float:
        prices = np.array([x.btc_price for x in self._tail(secs + 1)])
        if len(prices) < 3:
            return 1e-4
        r = np.diff(np.log(prices))
        return float(max(r.std(), 1e-6))

    def ready(self, min_len: int = 60) -> bool:
        return len(self.buf) >= min_len

    def vector(self, strike: float, secs_left: float, window_len: int = 300,
               settle_est: float | None = None, eff_secs: float | None = None,
               locked_frac: float = 0.0) -> np.ndarray:
        """`settle_est` / `eff_secs` / `locked_frac` come from the ResolutionRule: the expected
        settlement value, its remaining variance in seconds of price variance, and the share of
        it already fixed (TWAP). Without them this is the spot rule: settle = ref, eff = secs_left."""
        s = self.last
        assert s is not None
        p = s.btc_price
        # distance to strike is measured on the resolution price (Chainlink), not the exchange
        ref = s.ref_price or p
        est = settle_est if settle_est is not None else ref
        eff = eff_secs if eff_secs is not None else secs_left
        vol = self.vol_per_sec(60)
        fair = _digital(est, strike, vol, eff)
        if s.up_bid is not None and s.up_ask is not None:
            mid = 0.5 * (s.up_bid + s.up_ask)
            spread = s.up_ask - s.up_bid
        else:
            mid, spread = fair, 0.0
        liq = self._tail(60)
        ll = sum(x.long_liqs for x in liq)
        sl = sum(x.short_liqs for x in liq)
        oi60, oi180 = self._ago(60).open_interest, self._ago(180).open_interest
        f = {
            "ret_10s": math.log(p / self._ago(10).btc_price),
            "ret_30s": math.log(p / self._ago(30).btc_price),
            "ret_60s": math.log(p / self._ago(60).btc_price),
            "ret_since_open": math.log(est / strike),
            "vol_60s": vol,
            "dist_strike_z": math.log(est / strike) / (vol * math.sqrt(max(eff, 1.0))),
            "time_left_frac": secs_left / window_len,
            "ofi_10s": self._ofi(10),
            "ofi_30s": self._ofi(30),
            "ofi_60s": self._ofi(60),
            "book_imb": self._book_imb(s),
            "book_imb_chg_30s": self._book_imb(s) - self._book_imb(self._ago(30)),
            "funding": s.funding_rate * 1e4,  # in bps
            "funding_chg_60s": (s.funding_rate - self._ago(60).funding_rate) * 1e4,
            "oi_mom_60s": (s.open_interest / oi60 - 1.0) if oi60 else 0.0,
            "oi_mom_180s": (s.open_interest / oi180 - 1.0) if oi180 else 0.0,
            "liq_imb_60s": (sl - ll) / (sl + ll) if sl + ll > 0 else 0.0,
            "fair_up": fair,
            "mkt_up_mid": mid,
            "mkt_minus_fair": mid - fair,
            "up_spread": spread,
            "basis_bps": (ref / p - 1.0) * 1e4,  # Chainlink vs exchange
            "locked_frac": locked_frac,
            "settle_vs_ref_bps": (est / ref - 1.0) * 1e4,  # TWAP lag behind the live price
        }
        return np.array([f[k] for k in FEATURE_NAMES], dtype=float)

    def as_dict(self, vec: np.ndarray) -> dict[str, float]:
        return dict(zip(FEATURE_NAMES, vec.tolist()))
