"""Rule-based signal fusion.

Each microstructure signal votes bullish/bearish with a weight; the votes are fused into a
score in [-100, 100] (the "bearish score of 100" in the video's event feed). The fused score
is used as a sanity filter on top of the ML model, not as the trading decision itself.
"""

from __future__ import annotations

from dataclasses import dataclass
import math

WEIGHTS = {
    "order_flow": 0.30,
    "book_imbalance": 0.20,
    "momentum": 0.20,
    "oi_momentum": 0.10,
    "funding": 0.10,
    "liquidations": 0.10,
}


@dataclass
class FusedSignal:
    score: float            # -100 (max bearish) .. +100 (max bullish)
    components: dict[str, float]

    @property
    def direction(self) -> str:
        if self.score > 10:
            return "BULLISH"
        if self.score < -10:
            return "BEARISH"
        return "NEUTRAL"


def _squash(x: float, scale: float) -> float:
    return math.tanh(x / scale)


def fuse(f: dict[str, float]) -> FusedSignal:
    price_dir = 1.0 if f["ret_60s"] >= 0 else -1.0
    comps = {
        "order_flow": _squash(0.6 * f["ofi_30s"] + 0.4 * f["ofi_10s"], 0.25),
        "book_imbalance": _squash(f["book_imb"], 0.3),
        "momentum": _squash(f["ret_30s"] / max(f["vol_60s"] * math.sqrt(30), 1e-9), 1.0),
        # rising OI confirms the current price direction, falling OI fades it
        "oi_momentum": _squash(f["oi_mom_60s"] * price_dir, 0.002),
        # crowded positive funding is contrarian-bearish
        "funding": -_squash(f["funding"], 1.0),
        "liquidations": _squash(f["liq_imb_60s"], 0.5),
    }
    score = 100.0 * sum(WEIGHTS[k] * v for k, v in comps.items())
    return FusedSignal(score=max(-100.0, min(100.0, score)), components=comps)
