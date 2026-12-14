"""ML edge gate: only trade when the model's probability beats the market price by enough."""

from __future__ import annotations

from dataclasses import dataclass

from .config import BotConfig


def taker_fee_per_share(price: float, rate: float) -> float:
    return rate * price * (1.0 - price)


@dataclass
class GateDecision:
    approved: bool
    side: str | None        # "UP" or "DOWN"
    price: float | None     # ask we would pay
    edge: float             # best net edge found (prob - ask - fee)
    confidence: float       # max(p, 1-p)
    reason: str


def evaluate(
    cfg: BotConfig,
    p_up: float,
    up_ask: float | None,
    down_ask: float | None,
    fused_score: float,
) -> GateDecision:
    conf = max(p_up, 1.0 - p_up)
    cands = []
    if up_ask is not None:
        cands.append(("UP", up_ask, p_up - up_ask - taker_fee_per_share(up_ask, cfg.taker_fee_rate)))
    if down_ask is not None:
        cands.append(("DOWN", down_ask, (1 - p_up) - down_ask - taker_fee_per_share(down_ask, cfg.taker_fee_rate)))
    if not cands:
        return GateDecision(False, None, None, 0.0, conf, "no quotes")
    if cfg.favorite_only and len(cands) == 2:
        fav = max(cands, key=lambda c: c[1])  # the side the market prices higher
        if fav[2] < cfg.min_edge:
            return GateDecision(False, fav[0], fav[1], fav[2], conf, f"favourite {fav[0]} edge {fav[2]:+.3f} < {cfg.min_edge:.3f}")
        cands = [fav]
    side, price, edge = max(cands, key=lambda c: c[2])

    if conf < cfg.min_confidence:
        return GateDecision(False, side, price, edge, conf, f"confidence {conf:.2f} < {cfg.min_confidence:.2f}")
    if edge < cfg.min_edge:
        return GateDecision(False, side, price, edge, conf, f"edge {edge:+.3f} < {cfg.min_edge:.3f}")
    if not (cfg.min_entry_price <= price <= cfg.max_entry_price):
        return GateDecision(False, side, price, edge, conf, f"price {price:.3f} outside band")
    if cfg.require_signal_agreement:
        if (side == "UP" and fused_score < 0) or (side == "DOWN" and fused_score > 0):
            return GateDecision(False, side, price, edge, conf, f"fused signal {fused_score:+.0f} disagrees")
    return GateDecision(True, side, price, edge, conf, "approved")


def stake_for(cfg: BotConfig, decision: GateDecision, balance: float) -> float:
    """Fixed stake, or fractional Kelly on a binary payoff, capped and bounded by balance."""
    stake = cfg.stake_usd
    if cfg.kelly_fraction > 0 and decision.price:
        p_win = decision.confidence if decision.edge > 0 else 0.0
        b = (1.0 - decision.price) / decision.price
        kelly = max(0.0, (b * p_win - (1 - p_win)) / b)
        stake = min(cfg.stake_usd * 3, cfg.kelly_fraction * kelly * balance)
    return max(0.0, min(stake, balance))
