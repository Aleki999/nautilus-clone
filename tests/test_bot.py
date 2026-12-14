import math

import numpy as np
import pytest

from polybot.config import BotConfig
from polybot.core import BotCore
from polybot.edge_gate import evaluate, taker_fee_per_share
from polybot.features import FEATURE_NAMES, FeatureState, digital_fair_up
from polybot.feeds.synthetic import SyntheticMarket
from polybot.paper import PaperBroker
from polybot.settlement import Performance, Position, SettlementTracker
from polybot.signals import fuse
from polybot.windows import Window, window_for


def test_window_and_slug():
    w = window_for(1_765_700_123)
    assert w.start == 1_765_700_100 and w.end == 1_765_700_400
    assert w.slug() == "btc-updown-5m-1765700100"


def test_digital_fair_value():
    assert digital_fair_up(100, 100, 1e-4, 100) == pytest.approx(0.5)
    assert digital_fair_up(101, 100, 1e-4, 100) > 0.9
    assert digital_fair_up(99, 100, 1e-4, 0) == 0.0


def test_polymarket_fee_formula():
    # fee = rate * p * (1 - p) per share, max at 0.5
    assert taker_fee_per_share(0.5, 0.072) == pytest.approx(0.018)
    assert taker_fee_per_share(0.9, 0.072) == pytest.approx(0.072 * 0.09)


def test_edge_gate():
    cfg = BotConfig()
    d = evaluate(cfg, p_up=0.80, up_ask=0.60, down_ask=0.42, fused_score=30)
    assert d.approved and d.side == "UP" and d.edge > cfg.min_edge
    d = evaluate(cfg, p_up=0.80, up_ask=0.78, down_ask=0.24, fused_score=30)
    assert not d.approved and "edge" in d.reason
    d = evaluate(cfg, p_up=0.20, up_ask=0.60, down_ask=0.42, fused_score=30)
    assert not d.approved and "disagrees" in d.reason  # DOWN edge but bullish signals
    d = evaluate(cfg, p_up=0.55, up_ask=0.30, down_ask=0.72, fused_score=30)
    assert not d.approved and "confidence" in d.reason


def test_settlement_pnl():
    perf = Performance(100, 100)
    tr = SettlementTracker(perf)
    pos = Position(0, 300, "UP", shares=20, entry_price=0.5, fee=0.2, opened_ts=10, strike=100)
    perf.balance -= pos.cost
    tr.add(pos)
    (t,) = tr.settle(0, final_price=101, ts=300)
    assert t.won and t.pnl == pytest.approx(20 - 10.2)
    assert perf.balance == pytest.approx(100 - 10.2 + 20)


def test_features_and_signal():
    fs = FeatureState()
    mkt = SyntheticMarket(seed=1)
    for _ in range(120):
        fs.update(next(mkt))
    v = fs.vector(strike=mkt.chainlink.price_at(fs.last.ts - 60), secs_left=150)
    assert v.shape == (len(FEATURE_NAMES),) and np.all(np.isfinite(v))
    sig = fuse(fs.as_dict(v))
    assert -100 <= sig.score <= 100


def test_core_end_to_end_simulation():
    cfg = BotConfig(min_train_samples=300)
    core = BotCore(cfg)
    broker = PaperBroker(core)
    mkt = SyntheticMarket(seed=2)
    for _ in range(300 * 80):
        s = next(mkt)
        intent = core.on_snapshot(s)
        if intent:
            assert core.healthy  # never trades while a health check fails
            broker.execute(intent, s)
    assert core.ml.status.value == "READY"
    assert core.perf.n > 0
    # at most one position per window
    starts = [t.position.window_start for t in core.perf.trades]
    assert len(starts) == len(set(starts))
    # ledger consistency: balance == start + realised pnl - cost of open positions
    open_cost = sum(p.cost for p in core.tracker.open)
    assert core.perf.balance == pytest.approx(cfg.starting_balance + core.perf.pnl - open_cost)


def test_no_trading_while_collecting():
    core = BotCore(BotConfig(min_train_samples=10_000))
    mkt = SyntheticMarket(seed=3)
    for _ in range(300 * 10):
        assert core.on_snapshot(next(mkt)) is None
    assert core.ml.status.value == "COLLECTING"


def test_nautilus_backtest_settles_positions():
    from polybot.nautilus.backtest import run_backtest

    res, core = run_backtest(n_windows=60, seed=5, bot=dict(min_train_samples=250))
    assert res["nautilus_positions"] > 0
    # every entry fill has a matching settlement fill (except possibly the last window)
    assert res["nautilus_fills"] >= 2 * res["nautilus_positions"] - 1
    # Nautilus settles on the same Chainlink outcome as the bot: P&L agrees up to one open position
    assert abs(res["nautilus_realized_pnl"] - core.perf.pnl) < 15
