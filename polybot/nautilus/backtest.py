"""NautilusTrader backtest of the strategy on synthetic Polymarket 5-minute Up/Down markets.

Each window gets two BinaryOption instruments (Up/Down) with 1-second QuoteTicks and a
settlement price of 1.0/0.0 at expiry, so Nautilus' matching engine, Polymarket fee model and
portfolio do all the accounting. Swap `build_synthetic` for recorded data to backtest real
markets (e.g. via nautilus_trader.adapters.polymarket.PolymarketDataLoader).
"""

from __future__ import annotations

from decimal import Decimal

from nautilus_trader.adapters.polymarket.fee_model import PolymarketFeeModel
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import pUSD
from nautilus_trader.model.data import CustomData, DataType, InstrumentClose, QuoteTick
from nautilus_trader.model.enums import AccountType, AssetClass, InstrumentCloseType, OmsType
from nautilus_trader.model.identifiers import ClientId, InstrumentId, Symbol, TraderId, Venue
from nautilus_trader.model.instruments import BinaryOption
from nautilus_trader.model.objects import Money, Price, Quantity

from ..config import BotConfig
from ..feeds.synthetic import SyntheticMarket
from ..resolution import ResolutionRule
from ..windows import Window
from .data import MicroSnapshot
from .strategy import PolyUpDownConfig, PolyUpDownStrategy

VENUE = Venue("POLYMARKET")
NS = 1_000_000_000
MICRO_TYPE = DataType(MicroSnapshot)


def _instrument(w: Window, outcome: str, taker_fee: float) -> BinaryOption:
    sym = Symbol(f"{w.slug()}-{outcome.upper()}")
    return BinaryOption(
        instrument_id=InstrumentId(sym, VENUE), raw_symbol=sym, outcome=outcome,
        description=f"Bitcoin Up or Down - 5 minutes from {w.start}",
        asset_class=AssetClass.ALTERNATIVE, currency=pUSD,
        price_precision=3, price_increment=Price.from_str("0.001"),
        size_precision=2, size_increment=Quantity.from_str("0.01"),
        activation_ns=w.start * NS, expiration_ns=w.end * NS,
        maker_fee=Decimal(0), taker_fee=Decimal(str(taker_fee)),
        ts_event=0, ts_init=0, info={"category": "crypto"},
    )


def build_synthetic(n_windows: int, seed: int, taker_fee: float, rule: ResolutionRule | None = None):
    rule = rule or ResolutionRule()
    mkt = SyntheticMarket(seed=seed, rule=rule)
    # align so the first tick is the first second of a fresh window
    first = next(mkt)
    while int(first.ts) % 300 != 0:
        first = next(mkt)
    instruments, quotes, micro, closes, settle = [], [], [], [], {}
    snap = first
    for _ in range(n_windows):
        w = Window(int(snap.ts))
        up, down = _instrument(w, "Up", taker_fee), _instrument(w, "Down", taker_fee)
        instruments += [up, down]
        while int(snap.ts) < w.end:
            ts = int(snap.ts * NS)
            ref_ts, ref_px = snap.ref_ticks[-1] if snap.ref_ticks else (0.0, 0.0)
            micro.append(CustomData(MICRO_TYPE, MicroSnapshot(
                ts_event=ts, ts_init=ts, btc_price=float(snap.btc_price),
                taker_buy_vol=float(snap.taker_buy_vol), taker_sell_vol=float(snap.taker_sell_vol),
                bid_depth=float(snap.bid_depth), ask_depth=float(snap.ask_depth),
                funding_rate=float(snap.funding_rate), open_interest=float(snap.open_interest),
                long_liqs=float(snap.long_liqs), short_liqs=float(snap.short_liqs),
                ref_ts=float(ref_ts), ref_price=float(ref_px))))
            for inst, b, a in ((up, snap.up_bid, snap.up_ask), (down, snap.down_bid, snap.down_ask)):
                quotes.append(QuoteTick(inst.id, Price(b, 3), Price(a, 3), Quantity(5_000, 2), Quantity(5_000, 2), ts, ts))
            snap = next(mkt)
        # resolve exactly as Polymarket (and BotCore) do: Chainlink as of window end vs as of open
        went_up = rule.boundary_price(mkt.chainlink, w.end) >= rule.boundary_price(mkt.chainlink, w.start)
        settle[up.id] = 1.0 if went_up else 0.0
        settle[down.id] = 0.0 if went_up else 1.0
        # BinaryOption is not auto-expired by the matching engine: send the resolution event
        for inst in (up, down):
            closes.append(InstrumentClose(inst.id, Price(settle[inst.id], 3),
                                          InstrumentCloseType.CONTRACT_EXPIRED, w.end * NS, w.end * NS))
    return instruments, quotes + closes, micro, settle


def run_backtest(n_windows: int = 400, seed: int = 7, bot: dict | None = None, log_level: str = "ERROR"):
    cfg = BotConfig(**(bot or {}))
    rule = ResolutionRule(cfg.resolution_price, cfg.twap_secs)
    instruments, quotes, micro, settle = build_synthetic(n_windows, seed, cfg.taker_fee_rate, rule)

    engine = BacktestEngine(BacktestEngineConfig(trader_id=TraderId("POLYBOT-001"),
                                                 logging=LoggingConfig(log_level=log_level)))
    engine.add_venue(
        venue=VENUE, oms_type=OmsType.NETTING, account_type=AccountType.CASH, base_currency=pUSD,
        starting_balances=[Money(cfg.starting_balance, pUSD)],
        fee_model=PolymarketFeeModel(maker_rebates_enabled=False), settlement_prices=settle,
    )
    for inst in instruments:
        engine.add_instrument(inst)
    engine.add_data(quotes)
    engine.add_data(micro, client_id=ClientId("SYNTH"))

    strat = PolyUpDownStrategy(PolyUpDownConfig(bot=cfg.to_dict()))
    engine.add_strategy(strat)
    engine.run()

    account = engine.trader.generate_account_report(VENUE)
    fills = engine.trader.generate_order_fills_report()
    positions = engine.trader.generate_positions_report()
    result = {
        "bot": strat.core.perf.summary(),
        "nautilus_final_balance": float(account["total"].iloc[-1]) if len(account) else cfg.starting_balance,
        "nautilus_fills": len(fills),
        "nautilus_positions": len(positions),
        "nautilus_realized_pnl": float(positions["realized_pnl"].str.split(" ").str[0].astype(float).sum()) if len(positions) else 0.0,
        "model": strat.core.ml.metrics,
    }
    engine.dispose()
    return result, strat.core
