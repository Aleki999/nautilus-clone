"""Live public market data (no API keys, no orders) -> one `Snapshot` per second.

* Binance USD-M futures BTCUSDT websockets: aggTrade (order flow), depth20 (book imbalance),
  markPrice@1s (funding), forceOrder (liquidations); REST polling for open interest.
* Polymarket Gamma API to discover the current `btc-updown-5m-<ts>` market and its Up/Down
  token ids; CLOB REST order books for the quotes.
* Chainlink BTC/USD via Polymarket RTDS (feeds/chainlink.py): the price these markets resolve on.
  Every report is forwarded in `Snapshot.ref_ticks`; BotCore derives strike and outcome from it.
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import websockets

from ..windows import window_for
from .base import Snapshot
from .chainlink import ChainlinkRTDS

BINANCE_WS = "wss://fstream.binance.com/stream?streams=btcusdt@aggTrade/btcusdt@depth20@100ms/btcusdt@markPrice@1s/btcusdt@forceOrder"
BINANCE_OI = "https://fapi.binance.com/fapi/v1/openInterest?symbol=BTCUSDT"
GAMMA = "https://gamma-api.polymarket.com/events"
CLOB_BOOK = "https://clob.polymarket.com/book"


class LiveFeed:
    def __init__(self, asset: str = "BTC", window_secs: int = 300):
        self.asset = asset
        self.window_secs = window_secs
        self.price = None
        self.buy = self.sell = 0.0
        self.bid_depth = self.ask_depth = 0.0
        self.funding = 0.0
        self.oi = 0.0
        self.long_liqs = self.short_liqs = 0.0
        self.quotes: dict[str, float | None] = dict(up_bid=None, up_ask=None, down_bid=None, down_ask=None)
        self.quote_ts = None
        self.tokens: dict[int, tuple[str, str]] = {}  # window start -> (up_token, down_token)
        self.chainlink = ChainlinkRTDS()
        self.status: dict[str, str] = {}

    # -- Binance -----------------------------------------------------------------
    async def _binance(self):
        while True:
            try:
                async with websockets.connect(BINANCE_WS, ping_interval=20) as ws:
                    self.status["binance"] = "connected"
                    async for raw in ws:
                        msg = json.loads(raw)
                        st, d = msg.get("stream", ""), msg.get("data", {})
                        if st.endswith("aggTrade"):
                            q = float(d["q"])
                            self.price = float(d["p"])
                            # m = buyer is maker -> taker sold
                            if d["m"]:
                                self.sell += q
                            else:
                                self.buy += q
                        elif "depth" in st:
                            self.bid_depth = sum(float(q) for _, q in d["b"][:10])
                            self.ask_depth = sum(float(q) for _, q in d["a"][:10])
                        elif "markPrice" in st:
                            self.funding = float(d["r"])
                        elif "forceOrder" in st:
                            o = d["o"]
                            usd = float(o["q"]) * float(o["ap"])
                            # a SELL liquidation order closes a long
                            if o["S"] == "SELL":
                                self.long_liqs += usd
                            else:
                                self.short_liqs += usd
            except Exception as e:  # reconnect forever
                self.status["binance"] = f"reconnecting ({e.__class__.__name__})"
                await asyncio.sleep(2)

    async def _open_interest(self, http: httpx.AsyncClient):
        while True:
            try:
                r = await http.get(BINANCE_OI)
                self.oi = float(r.json()["openInterest"])
            except Exception:
                pass
            await asyncio.sleep(5)

    # -- Polymarket --------------------------------------------------------------
    async def _discover(self, http: httpx.AsyncClient, start: int):
        if start in self.tokens:
            return
        slug = f"{self.asset.lower()}-updown-{self.window_secs // 60}m-{start}"
        r = await http.get(GAMMA, params={"slug": slug})
        events = r.json()
        if not events:
            self.status["polymarket"] = f"market {slug} not found"
            return
        m = events[0]["markets"][0]
        ids = json.loads(m["clobTokenIds"]) if isinstance(m["clobTokenIds"], str) else m["clobTokenIds"]
        outcomes = json.loads(m["outcomes"]) if isinstance(m["outcomes"], str) else m["outcomes"]
        tok = dict(zip([o.lower() for o in outcomes], ids))
        self.tokens[start] = (tok["up"], tok["down"])
        self.status["polymarket"] = f"tracking {slug}"

    @staticmethod
    def _best(book: dict) -> tuple[float | None, float | None]:
        bids = [float(x["price"]) for x in book.get("bids", [])]
        asks = [float(x["price"]) for x in book.get("asks", [])]
        return (max(bids) if bids else None, min(asks) if asks else None)

    async def _polymarket(self, http: httpx.AsyncClient):
        while True:
            try:
                start = window_for(time.time(), self.window_secs).start
                await self._discover(http, start)
                if start in self.tokens:
                    up, down = self.tokens[start]
                    ru, rd = await asyncio.gather(http.get(CLOB_BOOK, params={"token_id": up}),
                                                  http.get(CLOB_BOOK, params={"token_id": down}))
                    ub, ua = self._best(ru.json())
                    db, da = self._best(rd.json())
                    self.quotes = dict(up_bid=ub, up_ask=ua, down_bid=db, down_ask=da)
                    self.quote_ts = time.time()
            except Exception as e:
                self.status["polymarket"] = f"error {e.__class__.__name__}"
            await asyncio.sleep(1)

    # -- public ------------------------------------------------------------------
    async def stream(self):
        """Async generator of one Snapshot per second."""
        async with httpx.AsyncClient(timeout=10) as http:
            tasks = [asyncio.create_task(c) for c in (
                self._binance(), self._open_interest(http), self._polymarket(http), self.chainlink.run())]
            try:
                while True:
                    await asyncio.sleep(1.0 - (time.time() % 1.0))
                    if self.price is None:
                        continue
                    now = time.time()
                    self.status["chainlink"] = self.chainlink.status
                    yield Snapshot(
                        ts=now, btc_price=self.price, taker_buy_vol=self.buy, taker_sell_vol=self.sell,
                        bid_depth=self.bid_depth, ask_depth=self.ask_depth, funding_rate=self.funding,
                        open_interest=self.oi, long_liqs=self.long_liqs, short_liqs=self.short_liqs,
                        quote_ts=self.quote_ts, ref_ticks=self.chainlink.drain(), **self.quotes,
                    )
                    self.buy = self.sell = self.long_liqs = self.short_liqs = 0.0
            finally:
                for t in tasks:
                    t.cancel()
