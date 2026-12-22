import json

import pytest

from polybot.config import BotConfig
from polybot.core import BotCore
from polybot.feeds.base import Snapshot
from polybot.feeds.chainlink import ChainlinkPriceBook, parse_rtds_message
from polybot.settlement import Position

T0 = 1_765_700_100  # a window start (multiple of 300)


def test_parse_rtds_update_and_snapshot():
    upd = {"topic": "crypto_prices_chainlink", "type": "update", "timestamp": 1,
           "payload": {"symbol": "btc/usd", "timestamp": 1_765_700_100_250, "value": 101234.5}}
    assert parse_rtds_message(json.dumps(upd)) == [(1_765_700_100.25, 101234.5)]
    snap = {"topic": "crypto_prices_chainlink", "type": "subscribe",
            "payload": {"symbol": "btc/usd", "data": [{"timestamp": 1_765_700_102_000, "value": 2.0},
                                                      {"timestamp": 1_765_700_101_000, "value": 1.0}]}}
    assert parse_rtds_message(json.dumps(snap)) == [(1_765_700_101.0, 1.0), (1_765_700_102.0, 2.0)]
    other = {"topic": "crypto_prices", "payload": {"symbol": "btcusdt", "timestamp": 1, "value": 1}}
    assert parse_rtds_message(json.dumps(other)) == []
    eth = {"topic": "crypto_prices_chainlink", "payload": {"symbol": "eth/usd", "timestamp": 1, "value": 1}}
    assert parse_rtds_message(json.dumps(eth)) == []
    assert parse_rtds_message("PONG") == [] and parse_rtds_message("not json") == []


def test_price_book_as_of_semantics():
    b = ChainlinkPriceBook()
    b.extend([(10.0, 100.0), (11.5, 101.0), (13.0, 102.0)])
    b.add(12.0, 999.0)  # out of order -> ignored
    assert b.price_at(9.9) is None
    assert b.price_at(10.0) == 100.0
    assert b.price_at(12.9) == 101.0
    assert b.covers(13.0) and not b.covers(13.1)
    assert b.age(15.0) == pytest.approx(2.0)


def _snap(ts, btc, ref=None):
    return Snapshot(ts=ts, btc_price=btc, taker_buy_vol=1, taker_sell_vol=1, bid_depth=1, ask_depth=1,
                    funding_rate=0, open_interest=1, up_bid=0.49, up_ask=0.51, down_bid=0.49,
                    down_ask=0.51, quote_ts=ts, ref_ticks=[(ts - 0.3, ref)] if ref is not None else None)


def test_strike_and_outcome_follow_chainlink_not_exchange():
    core = BotCore(BotConfig(resolution_price="spot"))
    # Chainlink opens at 100_000; the exchange trades 50 higher the whole time
    for t in range(T0 - 5, T0 + 300):
        core.on_snapshot(_snap(t, 100_050, ref=100_000 if t < T0 + 290 else 99_990))
    assert core.strike == 100_000
    # a position held into the close: exchange says UP (100_050 >= 100_000), Chainlink says DOWN
    core.tracker.add(Position(T0, T0 + 300, "UP", 10, 0.5, 0.0, T0 + 60, core.strike))
    core.on_snapshot(_snap(T0 + 300, 100_050, ref=None))  # window rolls; no closing report yet
    assert T0 in core.unresolved and core.tracker.open  # waits for Chainlink
    core.on_snapshot(_snap(T0 + 301, 100_050, ref=99_990))  # report at T0+300.7 covers the end
    assert not core.unresolved and not core.tracker.open
    (t,) = core.perf.trades
    assert t.outcome_up is False and not t.won
    assert any("resolved DOWN (Chainlink 99,990.00" in e for e in core.events)


def test_no_strike_without_chainlink_means_no_trading():
    core = BotCore(BotConfig(min_train_samples=1))
    for t in range(T0, T0 + 200):
        assert core.on_snapshot(_snap(t, 100_000)) is None
    assert core.strike is None
    assert not next(c for c in core.checks if c.name == "Chainlink BTC/USD").ok


def test_stale_fallback_after_timeout():
    core = BotCore(BotConfig(resolution_timeout_secs=30, resolution_price="spot"))
    for t in range(T0 - 5, T0 + 300):
        core.on_snapshot(_snap(t, 100_000, ref=100_000 if t < T0 + 200 else 100_100))
    core.tracker.add(Position(T0, T0 + 300, "UP", 10, 0.5, 0.0, T0 + 60, core.strike))
    for t in range(T0 + 300, T0 + 331):  # Chainlink goes silent
        core.on_snapshot(_snap(t, 100_000))
    assert not core.unresolved and core.perf.trades[0].outcome_up is True
    assert any("WARNING no Chainlink report" in e for e in core.events)


def test_exchange_resolution_mode_still_available():
    core = BotCore(BotConfig(resolution_source="exchange"))
    for t in range(T0, T0 + 301):
        core.on_snapshot(_snap(t, 100_000 + (t - T0)))
    assert core.strike is not None and not core.unresolved
    assert any("resolved UP (exchange" in e for e in core.events)
