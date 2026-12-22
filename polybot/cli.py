"""Command line entry point.

    python -m polybot sim                    # simulation, synthetic market, terminal UI
    python -m polybot sim --feed live        # simulation, LIVE Binance + Polymarket data, paper fills
    python -m polybot backtest               # NautilusTrader backtest on synthetic markets
    python -m polybot backtest --entry late --resolution twap   # late-window mode, 60 s TWAP rule
    python -m polybot node                   # NautilusTrader live node, sandbox (paper) execution
    python -m polybot node --live --i-understand-the-risks   # real Polymarket orders
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import time

from rich.console import Console
from rich.live import Live

from .config import BotConfig
from .core import BotCore
from .paper import PaperBroker


def _bot_config(a) -> BotConfig:
    cfg = BotConfig()
    # explicit flags win over the entry-mode profile
    flags = {k: getattr(a, k, None) for k in ("min_edge", "min_confidence", "stake_usd", "starting_balance", "min_train_samples")}
    cfg.apply_entry_mode(getattr(a, "entry", "standard") or "standard", flags)
    if getattr(a, "resolution", None):
        cfg.resolution_price = a.resolution
    if getattr(a, "twap_secs", None):
        cfg.twap_secs = a.twap_secs
    return cfg


def _add_bot_args(p):
    p.add_argument("--min-edge", dest="min_edge", type=float)
    p.add_argument("--min-confidence", dest="min_confidence", type=float)
    p.add_argument("--stake", dest="stake_usd", type=float)
    p.add_argument("--balance", dest="starting_balance", type=float)
    p.add_argument("--min-train-samples", dest="min_train_samples", type=int)
    p.add_argument("--model-dir", help="where the ML engine persists samples + model (default: state/model, "
                                       "or state/model-live for `sim --feed live`; empty = don't persist)")
    p.add_argument("--entry", choices=["standard", "late"], default="standard",
                   help="late = late-window mode: only trade the last ~90 s, favourites only")
    p.add_argument("--resolution", choices=["spot", "twap"],
                   help="how the Chainlink boundary price is read (default twap, Polymarket's rule)")
    p.add_argument("--twap-secs", dest="twap_secs", type=float, help="TWAP averaging window (default 60)")


def cmd_sim(a) -> None:
    from .tui import render, summary

    cfg = _bot_config(a)
    console = Console()
    live_feed = a.feed == "live"
    if live_feed:
        cfg.resolution_source = "official"
    if a.model_dir is None:
        # a model trained on the synthetic market's planted edge must never drive a live run
        a.model_dir = "state/model-live" if live_feed else "state/model"
    core = BotCore(cfg, log=(lambda m: print(m, flush=True)) if live_feed and a.no_tui else None)
    broker = PaperBroker(core)
    if a.model_dir and not a.fresh:
        core.ml.load(a.model_dir)

    def step(s):
        intent = core.on_snapshot(s)
        if intent:
            broker.execute(intent, s)

    try:
        if a.feed == "synthetic":
            from .feeds.synthetic import SyntheticMarket

            mkt = SyntheticMarket(seed=a.seed)
            if a.pretrain:
                with console.status(f"ML engine collecting data: fast-forwarding {a.pretrain} windows..."):
                    for _ in range(a.pretrain * cfg.window_secs):
                        step(next(mkt))
                # pretrain results are warm-up, start the scoreboard fresh
                core.perf.__init__(cfg.starting_balance, cfg.starting_balance)
                core.tracker.open.clear()
                core.activity.clear()
            total = a.windows * cfg.window_secs
            if a.no_tui:
                for _ in range(total):
                    step(next(mkt))
            else:
                with Live(render(core), console=console, refresh_per_second=8, screen=True) as live:
                    for i in range(total):
                        step(next(mkt))
                        if i % max(1, int(a.speed // 8)) == 0:
                            live.update(render(core))
                            time.sleep(1 / 8 if a.speed >= 8 else 1 / a.speed)
        else:
            from .feeds.live import LiveFeed

            async def run():
                feed = LiveFeed(cfg.asset, cfg.window_secs)
                core.feed_status = feed.status
                ui = contextlib.nullcontext() if a.no_tui else Live(
                    render(core), console=console, refresh_per_second=4, screen=True)
                saved = len(core.ml.y)
                with ui as live:
                    async for s in feed.stream():
                        if s is not None:
                            step(s)
                        if a.model_dir and len(core.ml.y) != saved:  # samples take hours to collect
                            core.ml.save(a.model_dir)
                            saved = len(core.ml.y)
                        if live is not None:
                            live.update(render(core))
                        elif s is None or int(s.ts) % 10 == 0:
                            action = "WAITING FOR BINANCE" if s is None else core.view.action
                            bad = [f"{c.name}: {c.detail}" for c in core.checks if not c.ok]
                            print(action, core.perf.summary(), feed.status, "failing:", bad, flush=True)

            asyncio.run(run())
    except KeyboardInterrupt:
        pass
    finally:
        if a.model_dir:
            core.ml.save(a.model_dir)
        console.print(summary(core))
        console.print(json.dumps(core.perf.summary()))


def cmd_backtest(a) -> None:
    from .nautilus.backtest import run_backtest

    cfg = _bot_config(a)
    res, core = run_backtest(a.windows, a.seed, cfg.to_dict(), log_level=a.log_level)
    print(json.dumps(res, indent=2))
    imp = core.ml.feature_importance()
    if imp:
        print("Top features:", ", ".join(f"{k}={v:.3f}" for k, v in imp))


def cmd_node(a) -> None:
    if a.live and not a.i_understand_the_risks:
        sys.exit("Refusing to trade real money without --i-understand-the-risks")
    from .nautilus.live import run_node

    run_node(_bot_config(a), live=a.live, model_dir="state/model" if a.model_dir is None else a.model_dir)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="polybot", description="Polymarket 5-min BTC Up/Down bot (NautilusTrader + XGBoost)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sim", help="simulation mode with terminal UI (paper money)")
    s.add_argument("--feed", choices=["synthetic", "live"], default="synthetic")
    s.add_argument("--windows", type=int, default=50, help="synthetic: number of 5-min windows to play")
    s.add_argument("--pretrain", type=int, default=150, help="synthetic: windows to fast-forward for ML data first")
    s.add_argument("--speed", type=float, default=60.0, help="synthetic: playback speed (x real time)")
    s.add_argument("--seed", type=int, default=7)
    s.add_argument("--no-tui", action="store_true")
    s.add_argument("--fresh", action="store_true", help="ignore saved model state")
    _add_bot_args(s)
    s.set_defaults(func=cmd_sim)

    b = sub.add_parser("backtest", help="NautilusTrader backtest on synthetic markets")
    b.add_argument("--windows", type=int, default=400)
    b.add_argument("--seed", type=int, default=7)
    b.add_argument("--log-level", default="ERROR")
    _add_bot_args(b)
    b.set_defaults(func=cmd_backtest)

    n = sub.add_parser("node", help="NautilusTrader live node (sandbox paper trading by default)")
    n.add_argument("--live", action="store_true", help="send REAL orders to Polymarket")
    n.add_argument("--i-understand-the-risks", action="store_true")
    _add_bot_args(n)
    n.set_defaults(func=cmd_node)

    a = p.parse_args(argv)
    a.func(a)


if __name__ == "__main__":
    main()
