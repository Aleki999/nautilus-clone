"""Live public market data (no API keys, no orders) -> one `Snapshot` per second.

* Binance USD-M futures BTCUSDT websockets. Since 2026-04-23 streams are split by path:
  `/public` carries the order book, `/market` carries aggTrade (order flow), markPrice@1s
  (funding + index price) and forceOrder (liquidations). REST polling for open interest.
* Polymarket Gamma for the current `btc-updown-5m-<ts>` market (token ids, taker fee) and,
  after each window closes, its official outcome; CLOB REST order books for the quotes.
* Reference price. Windows resolve on Chainlink's BTC/USD 60 s TWAP. Polymarket's free relay
  of it (RTDS) is retired and its replacement (PolyBolt) needs CLOB credentials plus a Chainlink
  key, so this key-free feed uses Binance's index price (a multi-exchange spot average) as a
  stand-in *inside* the window. The bot only uses the ratio of current to opening price, so a
  constant offset between the two sources cancels. Wins, losses and training labels always come
  from Polymarket's official outcome, never from the stand-in.
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import websockets

from ..windows import Window, window_for
from .base import Snapshot
from .polymarket import MarketInfo, Outcome, best_quotes, parse_market, parse_outcome

BINANCE_WS_PUBLIC = "wss://fstream.binance.com/public/stream?streams=btcusdt@depth20@100ms"
BINANCE_WS_MARKET = ("wss://fstream.binance.com/market/stream"
                     "?streams=btcusdt@aggTrade/btcusdt@markPrice@1s/btcusdt@forceOrder")
BINANCE_OI = "https://fapi.binance.com/fapi/v1/openInterest?symbol=BTCUSDT"
GAMMA_EVENT = "https://gamma-api.polymarket.com/events/slug/"
CLOB_BOOK = "https://clob.polymarket.com/book"

WS_SILENCE_SECS = 15.0      # both sockets normally deliver at least once a second
# Outcomes are published ~30 s after close, but Gamma responses are cached for 5 minutes: asking
# too early would pin a "not resolved yet" answer for that long, so wait before the first request
OUTCOME_FIRST_POLL_SECS = 60.0
OUTCOME_POLL_SECS = 15.0
OUTCOME_GIVE_UP_SECS = 7200.0


def _describe(e: Exception) -> str:
    """Short reason for the status line; HTTP codes matter (451/403 = region or firewall block)."""
    resp = getattr(e, "response", None)
    code = getattr(resp, "status_code", None)
    return f"HTTP {code}" if code else e.__class__.__name__


class LiveFeed:
    def __init__(self, asset: str = "BTC", window_secs: int = 300):
        self.asset = asset
        self.window_secs = window_secs
        self.price: float | None = None
        self.price_ts: float | None = None
        self.buy = self.sell = 0.0
        self.bid_depth = self.ask_depth = 0.0
        self.funding = 0.0
        self.oi = 0.0
        self.long_liqs = self.short_liqs = 0.0
        self.ref_ticks: list[tuple[float, float]] = []
        self.quotes: dict[str, float | None] = {}
        self.quote_ts: float | None = None
        self.quote_window: int | None = None
        self.markets: dict[int, MarketInfo] = {}  # window start -> market
        self.awaiting: set[int] = set()           # windows whose official outcome is still to come
        self.outcomes: list[Outcome] = []
        self.status: dict[str, str] = {}

    # -- Binance -----------------------------------------------------------------
    def on_binance(self, raw: str | bytes) -> None:
        """Handle one combined-stream message: {"stream": name, "data": payload}."""
        msg = json.loads(raw)
        st, d = msg.get("stream", ""), msg.get("data") or {}
        if "@aggTrade" in st:
            q = float(d["q"])
            self.price = float(d["p"])
            self.price_ts = time.time()
            if d["m"]:  # buyer is maker -> taker sold
                self.sell += q
            else:
                self.buy += q
        elif "@depth" in st:
            self.bid_depth = sum(float(q) for _, q in d["b"][:10])
            self.ask_depth = sum(float(q) for _, q in d["a"][:10])
        elif "@markPrice" in st:
            self.funding = float(d["r"])
            self.ref_ticks.append((d["E"] / 1000.0, float(d["i"])))
        elif "@forceOrder" in st:
            o = d["o"]
            usd = float(o["q"]) * float(o["ap"])
            if o["S"] == "SELL":  # a SELL liquidation order closes a long
                self.long_liqs += usd
            else:
                self.short_liqs += usd

    async def _binance(self, name: str, url: str):
        while True:
            try:
                async with websockets.connect(url) as ws:
                    self.status[name] = "connected"
                    while True:
                        # a socket can stay open yet go quiet: treat silence as a drop
                        self.on_binance(await asyncio.wait_for(ws.recv(), WS_SILENCE_SECS))
                        self.status[name] = "streaming"
            except Exception as e:  # reconnect forever
                self.status[name] = f"reconnecting ({_describe(e)})"
                await asyncio.sleep(2)

    async def _open_interest(self, http: httpx.AsyncClient):
        while True:
            try:
                r = await http.get(BINANCE_OI)
                r.raise_for_status()
                self.oi = float(r.json()["openInterest"])
                self.status["open interest"] = "ok"
            except Exception as e:
                self.status["open interest"] = f"error ({_describe(e)})"
            await asyncio.sleep(5)

    # -- Polymarket --------------------------------------------------------------
    async def _event(self, http: httpx.AsyncClient, start: int) -> dict | None:
        r = await http.get(GAMMA_EVENT + Window(start, self.window_secs).slug(self.asset))
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    async def _poll_quotes(self, http: httpx.AsyncClient, now: float) -> None:
        start = window_for(now, self.window_secs).start
        if start not in self.markets:
            event = await self._event(http, start)
            slug = Window(start, self.window_secs).slug(self.asset)
            if event is None:
                self.status["polymarket"] = f"market {slug} not found"
                return
            self.markets[start] = parse_market(event)
            self.awaiting.add(start)
            self.status["polymarket"] = f"tracking {slug}"
        m = self.markets[start]
        books = await asyncio.gather(*(http.get(CLOB_BOOK, params={"token_id": t})
                                       for t in (m.up_token, m.down_token)))
        for r in books:
            r.raise_for_status()
        (ub, ua), (db, da) = (best_quotes(r.json()) for r in books)
        self.quotes = dict(up_bid=ub, up_ask=ua, down_bid=db, down_ask=da)
        self.quote_ts, self.quote_window = time.time(), start

    async def _polymarket(self, http: httpx.AsyncClient):
        while True:
            try:
                await self._poll_quotes(http, time.time())
                self.status["quotes"] = "ok" if self.quote_ts else "none yet"
            except Exception as e:
                self.status["quotes"] = f"error ({_describe(e)})"
            await asyncio.sleep(1)

    async def _poll_outcomes(self, http: httpx.AsyncClient, now: float) -> None:
        for start in sorted(self.awaiting):
            end = start + self.window_secs
            if now < end + OUTCOME_FIRST_POLL_SECS:
                continue
            event = await self._event(http, start)
            out = parse_outcome(event, start) if event else None
            if out is not None:
                self.outcomes.append(out)
            if out is not None or now > end + OUTCOME_GIVE_UP_SECS:
                self.awaiting.discard(start)
                self.markets.pop(start, None)

    async def _official_outcomes(self, http: httpx.AsyncClient):
        while True:
            try:
                await self._poll_outcomes(http, time.time())
                self.status["outcomes"] = f"ok ({len(self.awaiting)} waiting)"
            except Exception as e:
                self.status["outcomes"] = f"error ({_describe(e)})"
            await asyncio.sleep(OUTCOME_POLL_SECS)

    # -- public ------------------------------------------------------------------
    def snapshot(self, now: float) -> Snapshot | None:
        """Drain everything received since the last call. None until a first trade arrives."""
        if self.price is None:
            return None
        start = window_for(now, self.window_secs).start
        fresh = self.quote_window == start  # never carry the previous window's quotes over
        market = self.markets.get(start)
        s = Snapshot(
            ts=now, btc_price=self.price, price_ts=self.price_ts,
            taker_buy_vol=self.buy, taker_sell_vol=self.sell,
            bid_depth=self.bid_depth, ask_depth=self.ask_depth, funding_rate=self.funding,
            open_interest=self.oi, long_liqs=self.long_liqs, short_liqs=self.short_liqs,
            quote_ts=self.quote_ts if fresh else None, ref_ticks=self.ref_ticks,
            outcomes=self.outcomes, taker_fee_rate=market.taker_fee_rate if market else None,
            **(self.quotes if fresh else {}),
        )
        self.buy = self.sell = self.long_liqs = self.short_liqs = 0.0
        self.ref_ticks, self.outcomes = [], []
        return s

    async def stream(self):
        """Async generator: one Snapshot per second, or None while still waiting for Binance."""
        async with httpx.AsyncClient(timeout=10) as http:
            tasks = [asyncio.create_task(c) for c in (
                self._binance("binance book", BINANCE_WS_PUBLIC),
                self._binance("binance market", BINANCE_WS_MARKET),
                self._open_interest(http), self._polymarket(http), self._official_outcomes(http))]
            try:
                while True:
                    await asyncio.sleep(1.0 - (time.time() % 1.0))
                    yield self.snapshot(time.time())
            finally:
                for t in tasks:
                    t.cancel()
