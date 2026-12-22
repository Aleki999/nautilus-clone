"""Parsing for Polymarket's public Gamma and CLOB responses (no credentials, read only).

* `GET gamma-api.polymarket.com/events/slug/{slug}`: token ids, taker fee, and after the
  window closes the official outcome.
* `GET clob.polymarket.com/book?token_id=...`: order book for one outcome.
"""

from __future__ import annotations

from dataclasses import dataclass
import json


@dataclass(frozen=True)
class MarketInfo:
    up_token: str
    down_token: str
    taker_fee_rate: float | None  # None when the market does not publish a usable schedule


@dataclass(frozen=True)
class Outcome:
    """Official result of one window, as published by Polymarket."""
    window_start: int
    went_up: bool
    price_to_beat: float | None = None
    final_price: float | None = None


def _decoded(value):
    """Gamma sends several arrays/objects as JSON-encoded strings."""
    return json.loads(value) if isinstance(value, str) else value


def _by_outcome(market: dict, values) -> dict:
    names = [str(o).lower() for o in _decoded(market["outcomes"])]
    values = _decoded(values)
    if sorted(names) != ["down", "up"] or not isinstance(values, list) or len(values) != 2:
        raise ValueError(f"unexpected outcomes {names!r}")
    return dict(zip(names, values))


def _fee_rate(market: dict) -> float | None:
    if market.get("feesEnabled") is False:
        return 0.0
    sched = market.get("feeSchedule") or {}
    rate = sched.get("rate")
    # BotCore models fee = rate * p * (1 - p), i.e. exponent 1
    if rate is None or float(sched.get("exponent") or 1) != 1:
        return None
    return float(rate)


def parse_market(event: dict) -> MarketInfo:
    m = event["markets"][0]
    # v2 markets trade on positionIds, v1 (CTF) markets on clobTokenIds; the CLOB takes either
    ids = m.get("positionIds") if m.get("version") == "v2" else m.get("clobTokenIds")
    if not ids:
        raise ValueError(f"no token ids (version {m.get('version')!r})")
    tok = _by_outcome(m, ids)
    return MarketInfo(str(tok["up"]), str(tok["down"]), _fee_rate(m))


def _num(x) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_outcome(event: dict, window_start: int) -> Outcome | None:
    """The official outcome, or None while the market is not finally resolved."""
    m = event["markets"][0]
    status = m.get("resolutionStatus") if m.get("version") == "v2" else m.get("umaResolutionStatus")
    if m.get("closed") is not True or status != "resolved" or not m.get("outcomePrices"):
        return None
    px = {k: float(v) for k, v in _by_outcome(m, m["outcomePrices"]).items()}
    if sorted(px.values()) != [0.0, 1.0]:
        return None
    meta = _decoded(event.get("eventMetadata")) or {}
    return Outcome(window_start, px["up"] == 1.0, _num(meta.get("priceToBeat")), _num(meta.get("finalPrice")))


def best_quotes(book: dict) -> tuple[float | None, float | None]:
    """(best bid, best ask). Uses max/min because the docs disagree on the sort order."""
    bids = [float(x["price"]) for x in book.get("bids") or []]
    asks = [float(x["price"]) for x in book.get("asks") or []]
    return (max(bids) if bids else None, min(asks) if asks else None)
