import pytest

from polybot.config import LATE_WINDOW_PROFILE, BotConfig
from polybot.core import BotCore
from polybot.edge_gate import evaluate
from polybot.feeds.base import Snapshot
from polybot.feeds.chainlink import ChainlinkPriceBook
from polybot.resolution import ResolutionRule
from polybot.settlement import Position

T0 = 1_765_700_100


def test_twap_step_average():
    b = ChainlinkPriceBook()
    b.extend([(0, 100.0), (10, 110.0), (20, 120.0)])
    assert b.twap(0, 20) == pytest.approx(105.0)
    assert b.twap(5, 25) == pytest.approx((100 * 5 + 110 * 10 + 120 * 5) / 20)
    assert b.twap(-10, 20) == pytest.approx(105.0)  # partial coverage: averages what exists
    assert b.twap(-10, -5) is None


def test_rule_validation():
    with pytest.raises(ValueError):
        ResolutionRule("median")
    with pytest.raises(ValueError):
        ResolutionRule("twap", 0)


def test_twap_estimate_locks_in():
    b = ChainlinkPriceBook()
    end = 300.0
    rule = ResolutionRule("twap", 60)
    # flat at 100 until the averaging window, then jumps to 110 at t=270
    b.extend([(t, 100.0) for t in range(0, 270)] + [(t, 110.0) for t in range(270, 286)])
    est, eff, locked = rule.estimate(b, 285.0, end, 110.0)
    # 45 of 60 s elapsed: 30 s @100, 15 s @110 so far, remaining 15 s assumed @110
    assert locked == pytest.approx(0.75)
    assert est == pytest.approx(0.75 * (100 * 30 + 110 * 15) / 45 + 0.25 * 110)
    assert eff == pytest.approx(15 ** 3 / (3 * 60 ** 2))
    # spot: nothing locked, full remaining variance
    est, eff, locked = ResolutionRule("spot").estimate(b, 285.0, end, 110.0)
    assert (est, eff, locked) == (110.0, 15.0, 0.0)
    # twap before the averaging window: variance = time to window + W/3
    _, eff, locked = rule.estimate(b, 200.0, end, 100.0)
    assert locked == 0 and eff == pytest.approx(40 + 20)


def _snap(ts, ref):
    return Snapshot(ts=ts, btc_price=ref, taker_buy_vol=1, taker_sell_vol=1, bid_depth=1, ask_depth=1,
                    funding_rate=0, open_interest=1, up_bid=0.49, up_ask=0.51, down_bid=0.49,
                    down_ask=0.51, quote_ts=ts, ref_ticks=[(ts - 0.3, ref)])


def test_twap_resolution_differs_from_spot():
    """Below the strike for most of the last minute, then a spike: spot says UP, the 60 s TWAP DOWN."""
    def run(method):
        core = BotCore(BotConfig(resolution_price=method))
        for t in range(T0 - 70, T0 + 300):
            px = 100_000 if t < T0 + 240 else (99_950 if t < T0 + 295 else 100_100)
            core.on_snapshot(_snap(t, px))
        core.tracker.add(Position(T0, T0 + 300, "UP", 10, 0.5, 0.0, T0 + 60, core.strike))
        core.on_snapshot(_snap(T0 + 300, 100_100))
        core.on_snapshot(_snap(T0 + 301, 100_100))
        return core

    spot, twap = run("spot"), run("twap")
    assert spot.perf.trades[0].outcome_up is True
    assert twap.perf.trades[0].outcome_up is False  # last-60 s average ~99_962 < strike 100_000
    assert any("60s TWAP" in e for e in twap.events)


def test_late_profile_and_overrides():
    cfg = BotConfig().apply_entry_mode("late", {"min_edge": 0.03, "stake_usd": None})
    assert cfg.entry_mode == "late" and cfg.favorite_only
    assert cfg.decision_start_secs == LATE_WINDOW_PROFILE["decision_start_secs"]
    assert cfg.min_edge == 0.03  # explicit flag wins
    back = cfg.apply_entry_mode("standard")
    assert back.decision_start_secs == BotConfig.decision_start_secs and not back.favorite_only
    with pytest.raises(ValueError):
        BotConfig().apply_entry_mode("yolo")


def test_favorite_only_gate():
    cfg = BotConfig().apply_entry_mode("late")
    # model loves the underdog DOWN (cheap), but late mode only backs the favourite UP
    d = evaluate(cfg, p_up=0.10, up_ask=0.80, down_ask=0.22, fused_score=-50)
    assert not d.approved and d.side == "UP" and "favourite" in d.reason
    d = evaluate(cfg, p_up=0.97, up_ask=0.88, down_ask=0.13, fused_score=40)
    assert d.approved and d.side == "UP"


def test_late_mode_only_trades_late():
    from polybot.feeds.synthetic import SyntheticMarket
    from polybot.paper import PaperBroker

    cfg = BotConfig(min_train_samples=300).apply_entry_mode("late")
    core = BotCore(cfg)
    broker = PaperBroker(core)
    mkt = SyntheticMarket(seed=4)
    opened = []
    for _ in range(300 * 70):
        s = next(mkt)
        it = core.on_snapshot(s)
        if it:
            opened.append(s.ts - it.window.start)
            broker.execute(it, s)
    assert opened, "late mode should trade at least once"
    assert min(opened) >= cfg.decision_start_secs and max(opened) <= cfg.decision_end_secs
    assert all(t.position.entry_price >= 0.5 for t in core.perf.trades)
