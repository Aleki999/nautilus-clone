"""Live feed against message shapes from the Binance and Polymarket docs (no network needed)."""

import asyncio
import json

import httpx
import pytest
import websockets

from polybot.config import BotConfig
from polybot.core import BotCore
from polybot.feeds import live
from polybot.feeds.base import Snapshot
from polybot.feeds.chainlink import ChainlinkPriceBook
from polybot.feeds.live import LiveFeed
from polybot.feeds.polymarket import Outcome, best_quotes, parse_market, parse_outcome
from polybot.settlement import Position

T0 = 1_765_700_100

AGG_TRADE = {"e": "aggTrade", "E": 123456789, "s": "BTCUSDT", "a": 5933014, "p": "100050.10", "q": "0.500",
             "f": 100, "l": 105, "T": 123456785, "m": True}
MARK_PRICE = {"e": "markPriceUpdate", "E": 1_765_700_101_000, "s": "BTCUSDT", "p": "100049.0", "ap": "100048.0",
              "i": "100000.50", "P": "100010.0", "r": "0.00038167", "T": 1_765_728_000_000}
FORCE_ORDER = {"e": "forceOrder", "E": 1568014460893, "o": {
    "s": "BTCUSDT", "S": "SELL", "o": "LIMIT", "f": "IOC", "q": "0.014", "p": "9910", "ap": "10000",
    "X": "FILLED", "l": "0.014", "z": "0.014", "T": 1568014460893}}
DEPTH = {"e": "depthUpdate", "E": 1571889248277, "T": 1571889248276, "s": "BTCUSDT", "U": 390497796,
         "u": 390497878, "pu": 390497794, "b": [["7403.89", "0.002"], ["7403.90", "3.906"]],
         "a": [["7405.96", "3.340"], ["7406.63", "4.525"]]}
BOOK = {"market": "0x1", "asset_id": "1", "timestamp": "1782753357257", "hash": "a1",
        "bids": [{"price": "0.01", "size": "2151131.59"}, {"price": "0.45", "size": "100"}],
        "asks": [{"price": "0.99", "size": "218442.27"}, {"price": "0.46", "size": "150"}],
        "min_order_size": "5", "tick_size": "0.01", "neg_risk": False, "last_trade_price": "0.45"}


def wrap(stream, data):
    return json.dumps({"stream": stream, "data": data})


def event(**market):
    m = {"version": "v2", "outcomes": '["Up", "Down"]', "positionIds": ["11", "22"], "clobTokenIds": None,
         "closed": False, "feesEnabled": True,
         "feeSchedule": {"rate": 0.05, "exponent": 1, "takerOnly": True, "rebateRate": 0.25}}
    return {"slug": "x", "markets": [m | market]}


RESOLVED = dict(closed=True, resolutionStatus="resolved", outcomePrices='["0", "1"]')


def test_binance_messages():
    f = LiveFeed()
    assert f.snapshot(T0) is None  # nothing traded yet
    f.on_binance(wrap("btcusdt@aggTrade", AGG_TRADE))
    f.on_binance(wrap("btcusdt@aggTrade", AGG_TRADE | {"m": False, "q": "0.2"}))
    f.on_binance(wrap("btcusdt@markPrice@1s", MARK_PRICE))
    f.on_binance(wrap("btcusdt@forceOrder", FORCE_ORDER))
    f.on_binance(wrap("btcusdt@depth20@100ms", DEPTH))
    s = f.snapshot(T0)
    assert s.btc_price == 100050.10 and s.price_ts is not None
    assert (s.taker_sell_vol, s.taker_buy_vol) == (0.5, 0.2)
    assert s.funding_rate == 0.00038167
    assert s.ref_ticks == [(1_765_700_101.0, 100000.50)]  # index price, not mark price
    assert (s.long_liqs, s.short_liqs) == (pytest.approx(140.0), 0.0)
    assert s.bid_depth == pytest.approx(3.908) and s.ask_depth == pytest.approx(7.865)
    assert f.snapshot(T0 + 1).ref_ticks == []  # drained


def test_binance_streams_use_the_split_endpoints():
    assert live.BINANCE_WS_PUBLIC.startswith("wss://fstream.binance.com/public/stream?streams=")
    assert "depth20" in live.BINANCE_WS_PUBLIC and "depth" not in live.BINANCE_WS_MARKET
    assert live.BINANCE_WS_MARKET.startswith("wss://fstream.binance.com/market/stream?streams=")
    for st in ("aggTrade", "markPrice@1s", "forceOrder"):
        assert st in live.BINANCE_WS_MARKET


def test_parse_market_versions_and_fee():
    m = parse_market(event())
    assert (m.up_token, m.down_token, m.taker_fee_rate) == ("11", "22", 0.05)
    v1 = parse_market(event(version="v1", positionIds=None, clobTokenIds='["22", "11"]',
                            outcomes='["Down", "Up"]', feesEnabled=False))
    assert (v1.up_token, v1.down_token, v1.taker_fee_rate) == ("11", "22", 0.0)
    assert parse_market(event(feeSchedule={"rate": 0.05, "exponent": 2})).taker_fee_rate is None
    with pytest.raises(ValueError):
        parse_market(event(positionIds=None))
    with pytest.raises(ValueError):
        parse_market(event(outcomes='["Yes", "No"]'))


def test_parse_outcome_only_when_final():
    e = event(**RESOLVED) | {"eventMetadata": {"priceToBeat": 100000.5, "finalPrice": 99990.25}}
    assert parse_outcome(e, T0) == Outcome(T0, False, 100000.5, 99990.25)
    v1 = event(version="v1", closed=True, umaResolutionStatus="resolved", outcomePrices='["1", "0"]')
    assert parse_outcome(v1, T0) == Outcome(T0, True)
    for change in (dict(closed=False), dict(resolutionStatus="active"), dict(outcomePrices='["0.99", "0.01"]'),
                   dict(outcomePrices='["0.5", "0.5"]'), dict(outcomePrices=None)):
        assert parse_outcome(event(**(RESOLVED | change)), T0) is None


# Trimmed copies of real Gamma responses, captured 2026-12-22
REAL_OPEN = {"eventMetadata": {"priceToBeat": 45520.09248931223}, "markets": [{
    "slug": "btc-updown-5m-1797907500", "version": "v2", "closed": False, "outcomes": '["Up", "Down"]',
    "outcomePrices": '["0.315", "0.685"]',
    "positionIds": ["554350002667425357600839028440180534767551126641465361320588532857306087424",
                    "554350002667425357600839028440180534767551126641465361320588532857306087425"],
    "resolutionStatus": "active", "umaResolutionStatus": None, "feesEnabled": True,
    "feeSchedule": {"exponent": 1, "rate": 0.05, "takerOnly": True, "rebateRate": 0.2}}]}
REAL_CLOSED = {"eventMetadata": {"finalPrice": 45520.09248931223, "priceToBeat": 45494.592824558546}, "markets": [{
    "slug": "btc-updown-5m-1797907200", "version": "v2", "closed": True, "outcomes": '["Up", "Down"]',
    "outcomePrices": '["1", "0"]', "resolutionStatus": "resolved", "umaResolutionStatus": None}]}


def test_real_gamma_responses():
    m = parse_market(REAL_OPEN)
    assert m.up_token.endswith("424") and m.down_token.endswith("425") and m.taker_fee_rate == 0.05
    assert parse_outcome(REAL_OPEN, 1797907500) is None
    assert parse_outcome(REAL_CLOSED, 1797907200) == Outcome(
        1797907200, True, 45494.592824558546, 45520.09248931223)


def test_best_quotes_any_sort_order():
    assert best_quotes(BOOK) == (0.45, 0.46)
    assert best_quotes({"bids": BOOK["bids"][::-1], "asks": BOOK["asks"][::-1]}) == (0.45, 0.46)
    assert best_quotes({"bids": [], "asks": []}) == (None, None)


def test_polymarket_polling_over_a_window_change():
    resolved, books_ok = False, True

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "clob.polymarket.com":
            assert req.url.path == "/book" and req.url.params["token_id"] in ("11", "22")
            return httpx.Response(200, json=BOOK) if books_ok else httpx.Response(404, json={"error": "none"})
        if req.url.path == f"/events/slug/btc-updown-5m-{T0}":
            return httpx.Response(200, json=event(**(RESOLVED if resolved else {})))
        return httpx.Response(404, json={"error": "not found"})

    async def run():
        nonlocal resolved, books_ok
        f = LiveFeed()
        f.on_binance(wrap("btcusdt@aggTrade", AGG_TRADE))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            await f._poll_quotes(http, T0 + 10)
            s = f.snapshot(T0 + 11)
            assert (s.up_bid, s.up_ask, s.down_bid, s.down_ask) == (0.45, 0.46, 0.45, 0.46)
            assert s.quote_ts is not None and s.taker_fee_rate == 0.05
            books_ok = False
            with pytest.raises(httpx.HTTPStatusError):  # an error page must not look like a fresh quote
                await f._poll_quotes(http, T0 + 12)

            await f._poll_quotes(http, T0 + 301)  # next market is not listed yet
            s = f.snapshot(T0 + 301)
            assert s.up_ask is None and s.quote_ts is None  # old window's quotes are not reused

            await f._poll_outcomes(http, T0 + 299)
            resolved = True
            await f._poll_outcomes(http, T0 + 330)  # too early: Gamma would cache the answer
            assert f.awaiting == {T0}
            resolved = False
            await f._poll_outcomes(http, T0 + 361)
            assert f.awaiting == {T0} and f.snapshot(T0 + 302).outcomes == []
            resolved = True
            await f._poll_outcomes(http, T0 + 400)
            assert f.snapshot(T0 + 401).outcomes == [Outcome(T0, False)]
            assert not f.awaiting
    asyncio.run(run())


def test_socket_reconnects_when_dropped_or_silent(monkeypatch):
    """Real local websocket server: first connection is closed, second goes silent, third works."""
    monkeypatch.setattr(live, "WS_SILENCE_SECS", 0.2)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(live.asyncio, "sleep", lambda s: real_sleep(min(s, 0.01)))
    conns = 0

    async def handler(ws):
        nonlocal conns
        conns += 1
        if conns == 1:
            return
        if conns >= 3:
            await ws.send(wrap("btcusdt@aggTrade", AGG_TRADE))
        await ws.wait_closed()

    async def run():
        async with websockets.serve(handler, "127.0.0.1", 0) as srv:
            f = LiveFeed()
            port = srv.sockets[0].getsockname()[1]
            task = asyncio.create_task(f._binance("m", f"ws://127.0.0.1:{port}/market/stream?streams=x"))
            for _ in range(500):
                if f.price is not None:
                    break
                await real_sleep(0.01)
            assert f.price == 100050.10 and f.status["m"] == "streaming" and conns == 3
            task.cancel()
    asyncio.run(run())


def test_price_book_spans():
    b = ChainlinkPriceBook()
    b.extend([(0.0, 1.0), (5.0, 1.0), (30.0, 1.0), (35.0, 1.0)])
    assert b.spans(1, 5, 10) and b.spans(30, 34, 10)
    assert not b.spans(1, 32, 10)   # 25 s hole
    assert not b.spans(-1, 5, 10)   # starts before the first report
    assert not b.spans(30, 36, 10)  # not covered yet


def _snap(ts, ref, **kw):
    return Snapshot(ts=ts, btc_price=ref + 40, taker_buy_vol=1, taker_sell_vol=1, bid_depth=1, ask_depth=1,
                    funding_rate=0, open_interest=1, up_bid=0.49, up_ask=0.51, down_bid=0.49, down_ask=0.51,
                    quote_ts=ts, ref_ticks=[(ts - 0.3, ref)], **kw)


def _official_core(first=T0 - 70, **cfg):
    core = BotCore(BotConfig(resolution_source="official", **cfg))
    for t in range(first, T0 + 301):
        core.on_snapshot(_snap(t, 100_000 if t < T0 + 100 else 100_020))
    return core


def test_official_outcome_beats_our_estimate():
    core = _official_core()
    core.tracker.add(Position(T0, T0 + 300, "UP", 10, 0.5, 0.0, T0 + 60, 100_000))
    core.on_snapshot(_snap(T0 + 310, 100_020))
    assert T0 in core.unresolved and core.tracker.open  # our estimate alone never settles it
    assert core.ml.pending[T0] and not core.ml.y
    core.on_snapshot(_snap(T0 + 400, 100_020, outcomes=[Outcome(T0, False, 100_010.0, 100_009.0)]))
    (t,) = core.perf.trades
    assert t.outcome_up is False and not t.won  # estimate said UP, Polymarket said DOWN
    assert set(core.ml.y) == {0}
    assert (core.est_right, core.est_total) == (0, 1)
    assert any("DISAGREES" in e for e in core.events)


def test_no_strike_without_a_full_opening_average():
    core = _official_core(first=T0 - 20)  # started 20 s before the open: only part of the 60 s
    core.on_snapshot(_snap(T0 + 400, 100_000, outcomes=[Outcome(T0, True)]))
    assert not core.ml.y and T0 not in core.ml.pending
    assert any("skipped" in e for e in core.events)


def test_missing_official_outcome_never_becomes_a_label():
    core = _official_core(official_timeout_secs=60)
    core.tracker.add(Position(T0, T0 + 300, "UP", 10, 0.5, 0.0, T0 + 60, 100_000))
    core.on_snapshot(_snap(T0 + 361, 100_020))
    assert core.perf.trades[0].outcome_up is True and not core.ml.y
    assert T0 not in core.ml.pending and any("no official outcome" in e for e in core.events)


def test_frozen_binance_feed_fails_health():
    core = BotCore(BotConfig(resolution_source="official"))
    core.on_snapshot(_snap(T0, 100_000, price_ts=T0 - 60))
    assert not next(c for c in core.checks if c.name == "Market feed").ok


def test_live_run_does_not_load_the_synthetic_model(monkeypatch, tmp_path):
    from polybot import cli

    async def no_data(self):
        for _ in range(2):
            yield None
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(LiveFeed, "stream", no_data)
    cli.main(["sim", "--feed", "live", "--no-tui"])
    assert (tmp_path / "state/model-live").exists() and not (tmp_path / "state/model").exists()
