"""NautilusTrader strategy wrapping BotCore for Polymarket 5-minute Up/Down markets.

Two data paths:
* backtest / replay: subscribes to `MicroSnapshot` custom data (one per second);
* live node: aggregates Binance BTCUSDT-PERP trade ticks, order book and funding rates
  itself on a 1-second timer, and polls open interest over REST.
Polymarket Up/Down quotes always come in as `QuoteTick`s on BinaryOption instruments.
Chainlink BTC/USD (the resolution source) comes from `MicroSnapshot.ref_*` in backtests and from
Polymarket RTDS (feeds/chainlink.py, on a background thread) on a live node.
Orders are IOC limit buys at the current ask; positions are held to resolution.
"""

from __future__ import annotations

from datetime import timedelta
import time

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.data import DataType, QuoteTick, TradeTick
from nautilus_trader.model.enums import AggressorSide, BookType, OrderSide, TimeInForce
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import ClientId, InstrumentId, Venue
from nautilus_trader.model.instruments import BinaryOption
from nautilus_trader.trading.strategy import Strategy

from ..config import BotConfig
from ..core import BotCore, OrderIntent
from ..feeds.base import Snapshot
from ..feeds.chainlink import ChainlinkRTDS
from ..windows import window_for
from .data import MicroSnapshot

POLYMARKET = Venue("POLYMARKET")


class PolyUpDownConfig(StrategyConfig, frozen=True):
    bot: dict = {}
    data_client_id: str | None = "SYNTH"       # custom MicroSnapshot source (backtest)
    btc_instrument_id: str | None = None        # e.g. "BTCUSDT-PERP.BINANCE" (live)
    open_interest_url: str | None = "https://fapi.binance.com/fapi/v1/openInterest?symbol=BTCUSDT"
    model_dir: str | None = None                # load/save ML engine state here


class PolyUpDownStrategy(Strategy):
    def __init__(self, config: PolyUpDownConfig):
        super().__init__(config)
        self.bot_cfg = BotConfig(**config.bot)
        self.core = BotCore(self.bot_cfg, log=self.log.info)
        self.windows: dict[int, dict[str, InstrumentId]] = {}
        self.quotes: dict[InstrumentId, QuoteTick] = {}
        self.pending: dict = {}
        self.subscribed: set[InstrumentId] = set()
        # live aggregation state
        self._agg = dict(price=None, buy=0.0, sell=0.0, bid=0.0, ask=0.0, funding=0.0, oi=0.0)
        self.chainlink: ChainlinkRTDS | None = None

    # -- lifecycle -------------------------------------------------------------
    def on_start(self) -> None:
        if self.config.model_dir:
            self.core.ml.load(self.config.model_dir)
        self._index_instruments()
        if self.config.btc_instrument_id:
            btc = InstrumentId.from_str(self.config.btc_instrument_id)
            self.subscribe_trade_ticks(btc)
            self.subscribe_order_book_at_interval(btc, BookType.L2_MBP, depth=10, interval_ms=1000)
            self.subscribe_funding_rates(btc)
            if self.bot_cfg.resolution_source == "chainlink":
                self.chainlink = ChainlinkRTDS()
                self.chainlink.start_in_thread()
            self.clock.set_timer("snapshot", timedelta(seconds=1), callback=self._on_timer)
            if self.config.open_interest_url:
                self.clock.set_timer("open_interest", timedelta(seconds=5), callback=self._poll_oi)
        else:
            self.subscribe_data(DataType(MicroSnapshot), client_id=ClientId(self.config.data_client_id))
        # pick up newly listed windows (the Polymarket provider refreshes instruments)
        self.clock.set_timer("reindex", timedelta(seconds=30), callback=lambda e: self._index_instruments())

    def on_stop(self) -> None:
        if self.config.model_dir:
            self.core.ml.save(self.config.model_dir)
        self.log.info(f"Bot performance: {self.core.perf.summary()}")

    # -- instruments -----------------------------------------------------------
    def _index_instruments(self) -> None:
        for inst in self.cache.instruments(venue=POLYMARKET):
            if not isinstance(inst, BinaryOption) or not inst.outcome:
                continue
            start = inst.expiration_ns // 1_000_000_000 - self.bot_cfg.window_secs
            outcome = inst.outcome.lower()
            if outcome not in ("up", "down"):
                continue
            self.windows.setdefault(start, {})[outcome] = inst.id
            if inst.id not in self.subscribed:
                self.subscribe_quote_ticks(inst.id)
                self.subscribed.add(inst.id)

    def on_quote_tick(self, tick: QuoteTick) -> None:
        self.quotes[tick.instrument_id] = tick

    def _quotes_for(self, start: int) -> dict:
        ids = self.windows.get(start, {})
        out = dict(up_bid=None, up_ask=None, down_bid=None, down_ask=None, quote_ts=None)
        ts = []
        for side in ("up", "down"):
            q = self.quotes.get(ids.get(side))
            if q is not None:
                out[f"{side}_bid"] = float(q.bid_price)
                out[f"{side}_ask"] = float(q.ask_price)
                ts.append(q.ts_event / 1e9)
        out["quote_ts"] = min(ts) if len(ts) == 2 else None
        return out

    # -- backtest data path ----------------------------------------------------
    def on_data(self, data) -> None:
        if not isinstance(data, MicroSnapshot):
            return
        now = data.ts_event / 1e9
        start = window_for(now, self.bot_cfg.window_secs).start
        s = Snapshot(
            ts=now, btc_price=data.btc_price, taker_buy_vol=data.taker_buy_vol,
            taker_sell_vol=data.taker_sell_vol, bid_depth=data.bid_depth, ask_depth=data.ask_depth,
            funding_rate=data.funding_rate, open_interest=data.open_interest,
            long_liqs=data.long_liqs, short_liqs=data.short_liqs,
            ref_ticks=[(data.ref_ts, data.ref_price)] if data.ref_ts else None,
            **self._quotes_for(start),
        )
        self._process(s)

    # -- live data path --------------------------------------------------------
    def on_trade_tick(self, tick: TradeTick) -> None:
        q = float(tick.size)
        self._agg["price"] = float(tick.price)
        if tick.aggressor_side == AggressorSide.BUYER:
            self._agg["buy"] += q
        elif tick.aggressor_side == AggressorSide.SELLER:
            self._agg["sell"] += q

    def on_order_book(self, book: OrderBook) -> None:
        self._agg["bid"] = sum(float(l.size()) for l in book.bids()[:10])
        self._agg["ask"] = sum(float(l.size()) for l in book.asks()[:10])

    def on_funding_rate(self, update) -> None:
        self._agg["funding"] = float(update.rate)

    def _poll_oi(self, event) -> None:
        try:
            import httpx
            self._agg["oi"] = float(httpx.get(self.config.open_interest_url, timeout=2).json()["openInterest"])
        except Exception as e:
            self.log.warning(f"open interest poll failed: {e}")

    def _on_timer(self, event) -> None:
        a = self._agg
        if a["price"] is None:
            return
        now = self.clock.timestamp_ns() / 1e9
        start = window_for(now, self.bot_cfg.window_secs).start
        s = Snapshot(
            ts=now, btc_price=a["price"], taker_buy_vol=a["buy"], taker_sell_vol=a["sell"],
            bid_depth=a["bid"], ask_depth=a["ask"], funding_rate=a["funding"], open_interest=a["oi"],
            ref_ticks=self.chainlink.drain() if self.chainlink else None, **self._quotes_for(start),
        )
        a["buy"] = a["sell"] = 0.0
        self._process(s)

    # -- decisions & orders ----------------------------------------------------
    def _process(self, s: Snapshot) -> None:
        # forget orders that are done (filled, cancelled, rejected, expired)
        for cid in [c for c in self.pending if (o := self.cache.order(c)) is None or o.is_closed]:
            del self.pending[cid]
        intent = self.core.on_snapshot(s)
        if intent is None or self.pending:
            return
        inst_id = self.windows.get(intent.window.start, {}).get(intent.side.lower())
        if inst_id is None:
            self.log.warning(f"No instrument for {intent.window.slug()} {intent.side}")
            return
        inst = self.cache.instrument(inst_id)
        order = self.order_factory.limit(
            instrument_id=inst_id,
            order_side=OrderSide.BUY,
            quantity=inst.make_qty(intent.shares),
            price=inst.make_price(intent.price),
            time_in_force=TimeInForce.IOC,
        )
        self.pending[order.client_order_id] = intent
        self.submit_order(order)

    def on_order_filled(self, event: OrderFilled) -> None:
        intent: OrderIntent | None = self.pending.get(event.client_order_id)
        if intent is not None:
            self.core.on_fill(intent, float(event.last_px), float(event.last_qty), event.ts_event / 1e9)

