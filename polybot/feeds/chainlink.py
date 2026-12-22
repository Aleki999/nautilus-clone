"""Chainlink BTC/USD reference price: the source Polymarket resolves Up/Down markets on.

Polymarket's crypto Up/Down rules: the market resolves Up if the Chainlink BTC/USD Data Stream
price at the end of the window is >= the price at the start ("price to beat"), else Down.

Chainlink Data Streams itself needs paid API credentials, but Polymarket relays the same
stream for free on its Real-Time Data Socket (RTDS) until late 2026:

    wss://ws-live-data.polymarket.com   topic "crypto_prices_chainlink", filter {"symbol": "btc/usd"}

RETIRED: Polymarket has replaced the RTDS price topics with PolyBolt, which needs CLOB
credentials plus a Chainlink API key. `sim --feed live` no longer uses RTDS (see feeds/live.py);
`polybot node` still does, so it gets no reference price and will not trade until it is ported.

`ChainlinkRTDS` subscribes to that topic and appends every report to a `ChainlinkPriceBook`;
`BotCore` keeps its own book fed from `Snapshot.ref_ticks`, so live, simulated and backtest
runs all strike and resolve windows the same way.
"""

from __future__ import annotations

import asyncio
from bisect import bisect_right
from collections import deque
import json
import threading

RTDS_URL = "wss://ws-live-data.polymarket.com"
TOPIC = "crypto_prices_chainlink"


class ChainlinkPriceBook:
    """Time-ordered Chainlink reports with "as-of" lookups.

    price_at(t) is the price of the latest report with timestamp <= t, i.e. the reference
    price in effect at time t. A boundary price is only final once a report at or after the
    boundary has arrived (`covers(t)`), otherwise a late report could still change it.
    """

    def __init__(self, maxlen: int = 20_000):
        self.ts: deque[float] = deque(maxlen=maxlen)
        self.px: deque[float] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self.received = 0

    def add(self, ts: float, price: float) -> None:
        with self._lock:
            if self.ts and ts <= self.ts[-1]:
                if ts == self.ts[-1]:
                    self.px[-1] = price
                return  # ignore out-of-order / duplicate reports
            self.ts.append(ts)
            self.px.append(price)
            self.received += 1

    def extend(self, ticks) -> None:
        for ts, px in ticks:
            self.add(ts, px)

    @property
    def latest(self) -> tuple[float, float] | None:
        with self._lock:
            return (self.ts[-1], self.px[-1]) if self.ts else None

    def covers(self, t: float) -> bool:
        with self._lock:
            return bool(self.ts) and self.ts[-1] >= t

    def price_at(self, t: float) -> float | None:
        with self._lock:
            i = bisect_right(self.ts, t)  # deque supports indexing, bisect works on it
            return self.px[i - 1] if i > 0 else None

    def twap(self, t0: float, t1: float) -> float | None:
        """Time-weighted average of the as-of price over [t0, t1] (step function between reports).

        If the book starts after t0, the average covers only the part with data.
        """
        with self._lock:
            n = len(self.ts)
            i = bisect_right(self.ts, t0)
            if i == 0:
                if n == 0 or self.ts[0] > t1:
                    return None
                cur_t, cur_p = self.ts[0], self.px[0]
                i = 1
            else:
                cur_t, cur_p = t0, self.px[i - 1]
            area = 0.0
            while i < n and self.ts[i] <= t1:
                area += cur_p * (self.ts[i] - cur_t)
                cur_t, cur_p = self.ts[i], self.px[i]
                i += 1
            area += cur_p * (t1 - cur_t)
            span = t1 - (t0 if bisect_right(self.ts, t0) > 0 else self.ts[0])
            return area / span if span > 0 else cur_p

    def spans(self, t0: float, t1: float, max_gap: float) -> bool:
        """True if reports cover all of [t0, t1] with no hole longer than max_gap."""
        with self._lock:
            i = bisect_right(self.ts, t0)
            if i == 0 or not self.ts or self.ts[-1] < t1:
                return False
            prev = self.ts[i - 1]
            while prev < t1:
                if self.ts[i] - prev > max_gap:
                    return False
                prev = self.ts[i]
                i += 1
            return True

    def age(self, now: float) -> float:
        last = self.latest
        return now - last[0] if last else float("inf")


def parse_rtds_message(raw: str | bytes) -> list[tuple[float, float]]:
    """Extract (unix_secs, price) reports for btc/usd from one RTDS message.

    Handles live updates  {"topic":..., "payload": {"symbol": "btc/usd", "timestamp": ms, "value": x}}
    and the subscribe snapshot  {"payload": {"symbol": "btc/usd", "data": [{"timestamp": ms, "value": x}, ...]}}.
    """
    if not raw or raw in ("PONG", b"PONG"):
        return []
    try:
        msg = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(msg, dict) or msg.get("topic") != TOPIC:
        return []
    p = msg.get("payload") or {}
    if str(p.get("symbol", "btc/usd")).lower() != "btc/usd":
        return []
    rows = p.get("data") if isinstance(p.get("data"), list) else [p]
    out = []
    for r in rows:
        try:
            ts = float(r["timestamp"])
            out.append((ts / 1000.0 if ts > 1e11 else ts, float(r["value"])))
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(out)


class ChainlinkRTDS:
    """Streams Chainlink BTC/USD from Polymarket RTDS into a price book (auto-reconnect)."""

    def __init__(self, book: ChainlinkPriceBook | None = None, url: str = RTDS_URL, ping_secs: float = 5.0):
        self.book = book or ChainlinkPriceBook()
        self.url = url
        self.ping_secs = ping_secs
        self.status = "idle"
        self._pending: list[tuple[float, float]] = []
        self._plock = threading.Lock()
        self._thread: threading.Thread | None = None

    def drain(self) -> list[tuple[float, float]]:
        """Reports received since the previous drain (for Snapshot.ref_ticks)."""
        with self._plock:
            out, self._pending = self._pending, []
        return out

    def _on_ticks(self, ticks) -> None:
        self.book.extend(ticks)
        with self._plock:
            self._pending.extend(ticks)

    async def run(self) -> None:
        import websockets

        sub = {"action": "subscribe", "subscriptions": [
            {"topic": TOPIC, "type": "*", "filters": json.dumps({"symbol": "btc/usd"})}]}
        while True:
            try:
                async with websockets.connect(self.url, ping_interval=None) as ws:
                    await ws.send(json.dumps(sub))
                    self.status = "connected"

                    async def pinger():
                        while True:
                            await asyncio.sleep(self.ping_secs)
                            await ws.send("PING")

                    ping_task = asyncio.create_task(pinger())
                    try:
                        async for raw in ws:
                            ticks = parse_rtds_message(raw)
                            if ticks:
                                self._on_ticks(ticks)
                    finally:
                        ping_task.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.status = f"reconnecting ({e.__class__.__name__})"
                await asyncio.sleep(2)

    def start_in_thread(self) -> None:
        """Run in a daemon thread with its own event loop (for NautilusTrader strategies)."""
        if self._thread is None:
            self._thread = threading.Thread(target=lambda: asyncio.run(self.run()), name="chainlink-rtds", daemon=True)
            self._thread.start()

