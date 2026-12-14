# polybot: Polymarket 5-minute BTC Up/Down bot (NautilusTrader + XGBoost)

A replication of the setup from *"How I built Polymarket 5-min Trading Bot using Nautilus Trader
and XGBoost ML model"*:

* It watches the rolling **5-minute Bitcoin Up/Down markets** on Polymarket (`btc-updown-5m-<ts>`).
* It builds **market-microstructure features** from Binance BTCUSDT perpetual data: order flow,
  order-book imbalance, funding, open-interest momentum, liquidations, momentum and volatility,
  distance to strike, and the Polymarket-implied probability.
* An **XGBoost** model estimates P(Up). A rule-based **signal fusion** score (−100…+100) is used as
  a sanity filter.
* An **ML edge gate** compares the model's probability with the market's ask plus Polymarket's
  taker fee. The bot trades only when the edge, confidence and signal direction all clear their
  thresholds.
* **Health checks** cover the market feed, quote freshness, feature warm-up, ML model state
  (COLLECTING → TRAINING → READY), the settlement tracker, the market timer and risk limits. The
  bot trades only when all of them pass.
* A **settlement tracker** resolves each position at window close: Up wins if the final price is
  at or above the strike.
* **Simulation mode** (paper money) is the default. Real orders need an explicit flag.
* A **terminal UI** has the same panels as the video: Decision, Health, Performance, Active
  tasks, Activity and Event feed.

> ⚠️ **Risk.** Prediction-market trading can lose money. This is for education, research and
> simulation. Simulation and backtest results don't guarantee live results. The synthetic market
> in this repo has a *planted* edge so the pipeline can be tested, so its P&L means nothing about
> real markets. Validate on recorded real data and paper-trade before risking anything.

## Install

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
pytest -q          # 9 tests: features, fees, edge gate, settlement, core loop, Nautilus backtest
```

## Run

| Command | What it does |
|---|---|
| `python -m polybot sim` | Simulation with the TUI on a synthetic market. It fast-forwards 150 windows so the ML engine can collect data, then plays 50 windows at 60× speed. |
| `python -m polybot sim --feed live` | Simulation on **live public data** from Binance futures websockets and the Polymarket Gamma + CLOB books. Fills are paper only and no keys are needed. The model starts in COLLECTING and trades after about 400 labelled samples (~2.5 h). Model state persists in `state/model`. |
| `python -m polybot backtest --windows 400` | **NautilusTrader BacktestEngine**. Each window becomes two `BinaryOption` instruments (Up/Down) with 1-second quotes. Uses `PolymarketFeeModel`, IOC limit orders at the ask, and settles at 1.0/0.0 via `InstrumentClose(CONTRACT_EXPIRED)`. |
| `python -m polybot node` | **NautilusTrader TradingNode**: Polymarket + Binance live data with `SandboxExecutionClient`, i.e. paper trading inside Nautilus. Needs the env vars in `.env.example`. |
| `python -m polybot node --live --i-understand-the-risks` | Same, but sends **real orders** through Nautilus' Polymarket execution client. |

Common flags: `--min-edge 0.05 --min-confidence 0.6 --stake 10 --balance 1000 --min-train-samples 400`.
Everything else is in `polybot/config.py`.

## Layout

```
polybot/
  config.py        all tunables (edge, confidence, stake, fees, timing, health limits)
  windows.py       market timer + Polymarket slug builder (also used by the Nautilus instrument provider)
  features.py      microstructure feature engineering (21 features)
  signals.py       weighted signal fusion -> score in [-100, 100]
  model.py         ML engine: collect -> train XGBoost (time-ordered holdout AUC/Brier) -> serve; persist
  edge_gate.py     ML edge gate + Polymarket fee (rate * p * (1-p)) + stake sizing (fixed or fractional Kelly)
  settlement.py    positions, settlement tracker, performance (win rate, P&L, max drawdown)
  health.py        health checks gating trading
  core.py          BotCore: the shared brain used by every run mode
  paper.py         paper broker for standalone simulation
  tui.py           rich terminal UI
  feeds/           synthetic market, live Binance + Polymarket public feed
  nautilus/        MicroSnapshot custom data, PolyUpDownStrategy, backtest runner, live TradingNode
tests/test_bot.py
```

## How a decision is made

1. Each second a `Snapshot` arrives: BTC price, taker buy/sell volume, top-10 book depth, funding,
   OI, liquidations, and Polymarket Up/Down bid/ask.
2. At window open the strike ("price to beat") is fixed. Every 15 s a feature vector is stored
   as a training sample. At window close all of that window's samples are labelled Up/Down.
3. Between 30 s and 240 s into the window, if every health check passes and the model is READY:
   `edge_up = P(up) − ask_up − fee(ask_up)` and `edge_down = (1−P(up)) − ask_down − fee(ask_down)`.
   The bot buys the better side if `edge ≥ min_edge`, `max(P, 1−P) ≥ min_confidence`, the price is
   in the 0.05–0.95 band, and the fused signal agrees.
4. Positions are held to resolution, at most one per window. The model retrains every 12 windows
   on a rolling 20k-sample buffer.

## Known gaps / next steps

* Polymarket resolves these markets on the **Chainlink BTC/USD** stream. Here the strike and outcome
  use the Binance price, which is a close but imperfect proxy. A Chainlink feed should be added
  for live use.
* The live feed and node were written against the public APIs and Nautilus 1.231, but they
  haven't been run against the real endpoints yet. Run them in simulation first and watch the
  Health panel.
* Replace the synthetic market with recorded real data, e.g. `PolymarketDataLoader` plus Binance
  historical trades, before believing any backtest.
* Liquidations aren't streamed in `node` mode (Nautilus has no Binance `forceOrder` stream). The
  standalone live feed does include them.
