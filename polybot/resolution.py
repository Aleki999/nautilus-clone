"""How a window's reference price is read from the Chainlink BTC/USD book.

Polymarket's rule: Up if the Chainlink BTC/USD price at window end >= the price at window start.
Two readings of "price at" are supported:

* "twap" (default): a time-weighted average over the `twap_secs` (60) ending at the boundary.
  Polymarket's changelog: 5-minute crypto markets have used the 60 s Chainlink TWAP since
  2026-08-14, for both the opening price and the final price. A tie resolves Up.
* "spot": the latest Chainlink report at or before the boundary (the rule before 2026-08-07).

The same rule is used for the strike, the outcome and the bot's estimate of where the
settlement price will land (which is what makes the TWAP "locked-in" edge visible to the model).
"""

from __future__ import annotations

from dataclasses import dataclass
import math

from .feeds.chainlink import ChainlinkPriceBook

METHODS = ("spot", "twap")


@dataclass(frozen=True)
class ResolutionRule:
    method: str = "twap"
    twap_secs: float = 60.0

    def __post_init__(self):
        if self.method not in METHODS:
            raise ValueError(f"resolution method must be one of {METHODS}, got {self.method!r}")
        if self.method == "twap" and self.twap_secs <= 0:
            raise ValueError("twap_secs must be > 0")

    def ready(self, book: ChainlinkPriceBook, t: float) -> bool:
        """The boundary value is final once a report at/after the boundary has arrived."""
        return book.covers(t)

    def complete(self, book: ChainlinkPriceBook, t: float, max_gap: float) -> bool:
        """Whether the book has the data behind boundary_price(t): a TWAP over a window that
        started before the first report, or that has a hole in it, would be a wrong strike."""
        return self.method == "spot" or book.spans(t - self.twap_secs, t, max_gap)

    def boundary_price(self, book: ChainlinkPriceBook, t: float) -> float | None:
        if self.method == "twap":
            return book.twap(t - self.twap_secs, t)
        return book.price_at(t)

    def estimate(self, book: ChainlinkPriceBook, now: float, end: float, ref_now: float) -> tuple[float, float, float]:
        """Best estimate of the settlement value seen from `now`, assuming a driftless price.

        Returns (expected_settle, effective_secs, locked_frac) where effective_secs is the
        variance of the settlement value in units of per-second price variance:
        * spot: the remaining time, nothing is locked;
        * twap before the averaging window: (start - now) + W/3;
        * twap inside the window: r^3 / (3 W^2) with r = time left; a fraction e/W of the
          average is already fixed by reports printed so far.
        """
        left = max(0.0, end - now)
        if self.method == "spot":
            return ref_now, left, 0.0
        w = self.twap_secs
        win_start = end - w
        if now <= win_start:
            return ref_now, (win_start - now) + w / 3.0, 0.0
        elapsed = now - win_start
        locked = elapsed / w
        so_far = book.twap(win_start, now) or ref_now
        expected = locked * so_far + (1.0 - locked) * ref_now
        return expected, left ** 3 / (3.0 * w * w), locked


def digital_prob(expected: float, strike: float, vol_per_sec: float, eff_secs: float) -> float:
    """P(settle >= strike) for a driftless log-normal-ish settlement value."""
    if eff_secs <= 1e-9:
        return 1.0 if expected >= strike else 0.0
    z = math.log(expected / strike) / (max(vol_per_sec, 1e-6) * math.sqrt(eff_secs))
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))
