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
* **Resolution**: as on Polymarket, a window is Up if the 60-second average BTC/USD price at its close
  is at or above the one at its open (`--resolution twap`, the default; `spot` uses single prices).
  Polymarket settles on Chainlink's average. Its free relay of that price is retired and the
  replacement needs credentials, so `sim --feed live` estimates the price inside the window from
  Binance's index price, and takes every win, loss and training label from the outcome Polymarket
  publishes.
* **Late-window mode** (`--entry late`): only trades between 210 s and 285 s into the window,
  backs only the market favourite, needs ≥ 80% model confidence, and uses a 2¢ edge threshold.
* A **settlement tracker** holds positions until the window's outcome is known, then settles them.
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
pytest -q          # 36 tests: live feed, features, fees, edge gate, settlement, Chainlink resolution, core loop, Nautilus backtest
```

## Run

| Command | What it does |
|---|---|
| `python -m polybot sim` | Simulation with the TUI on a synthetic market. It fast-forwards 150 windows so the ML engine can collect data, then plays 50 windows at 60× speed. |
| `python -m polybot sim --feed live` | Simulation on **live public data** from Binance futures websockets and the Polymarket Gamma + CLOB books. Fills are paper only and no keys are needed. The model starts in COLLECTING and trades after about 400 labelled samples (~2.5 h). Model state persists in `state/model-live`. |
| `python -m polybot backtest --windows 400` | **NautilusTrader BacktestEngine**. Each window becomes two `BinaryOption` instruments (Up/Down) with 1-second quotes. Uses `PolymarketFeeModel`, IOC limit orders at the ask, and settles at 1.0/0.0 via `InstrumentClose(CONTRACT_EXPIRED)`. |
| `python -m polybot node` | **NautilusTrader TradingNode**: Polymarket + Binance live data with `SandboxExecutionClient`, i.e. paper trading inside Nautilus. Needs the env vars in `.env.example`. |
| `python -m polybot node --live --i-understand-the-risks` | Same, but sends **real orders** through Nautilus' Polymarket execution client. |

Common flags: `--min-edge 0.05 --min-confidence 0.6 --stake 10 --balance 1000 --min-train-samples 400`,
`--entry standard|late`, `--resolution spot|twap`, `--twap-secs 60`. Explicit flags override the
entry-mode profile. Everything else is in `polybot/config.py`.

### Entry mode × resolution rule (synthetic backtest, 300 windows, seed 11)

| Entry | Resolution | Trades | Win rate | P&L | Max drawdown | Avg entry price |
|---|---|---|---|---|---|---|
| standard | spot | 282 | 62.1% | +$383.59 | $111.28 | 0.54 |
| standard | twap | 281 | 61.9% | +$90.13 | $147.77 | 0.57 |
| late | spot | 207 | 89.4% | +$159.01 | $44.37 | 0.83 |
| late | twap | 218 | 90.4% | +$123.42 | $70.01 | 0.85 |

The synthetic market has a planted edge, so these numbers only show how the modes behave
relative to each other, not what real markets pay. Late mode wins far more often, but each win
is small (it pays ~$0.83 to win $1), and one loss erases several wins. In real markets, fees and
competition for favourites near expiry squeeze it further.

## Deploy

Step-by-step instructions (simulation → live paper trading → NautilusTrader → real money,
including tmux/systemd and wallet setup) are in [DEPLOY.md](DEPLOY.md).

## Layout

```
polybot/
  config.py        all tunables (edge, confidence, stake, fees, timing, health limits)
  windows.py       market timer + Polymarket slug builder (also used by the Nautilus instrument provider)
  features.py      microstructure feature engineering (21 features)
  signals.py       weighted signal fusion -> score in [-100, 100]
  model.py         ML engine: collect -> train XGBoost (time-ordered holdout AUC/Brier) -> serve; persist
  feeds/live.py       public Binance + Polymarket feed for `sim --feed live`
  feeds/polymarket.py Gamma / CLOB response parsing (tokens, fee, outcome, quotes)
  feeds/chainlink.py  as-of / TWAP price book (+ client for the retired Polymarket RTDS relay)
  resolution.py    spot vs TWAP resolution rule + settlement-value estimate (locked-in share)
  edge_gate.py     ML edge gate + Polymarket fee (rate * p * (1-p)) + stake sizing (fixed or fractional Kelly)
  settlement.py    positions, settlement tracker, performance (win rate, P&L, max drawdown)
  health.py        health checks gating trading
  core.py          BotCore: the shared brain used by every run mode
  paper.py         paper broker for standalone simulation
  tui.py           rich terminal UI
  feeds/           synthetic market, live Binance + Polymarket public feed
  nautilus/        MicroSnapshot custom data, PolyUpDownStrategy, backtest runner, live TradingNode
tests/
```

## How a decision is made

1. Each second a `Snapshot` arrives: BTC price, taker buy/sell volume, top-10 book depth, funding,
   OI, liquidations, Polymarket Up/Down bid/ask, and any new Chainlink BTC/USD reports.
2. The strike ("price to beat") is the Chainlink price as of window open (or its 60 s TWAP). It's fixed once a report
   at or after the open arrives, and the bot can't trade before then. Every 15 s a feature vector
   is stored as a training sample. Features measure distance to strike on the Chainlink price and
   include the Chainlink-vs-exchange basis.
3. Once a Chainlink report at or after window close arrives, usually within a second, the window
   resolves on the Chainlink price as of close (or its TWAP). Positions settle and the window's samples are
   labelled Up/Down. If Chainlink goes silent for `resolution_timeout_secs` (120 s), the bot
   settles on the last known Chainlink price and logs a warning. Set
   `resolution_source="exchange"` to use the exchange price instead (not what Polymarket uses).
   With `sim --feed live` the reference is Binance's index price and the window instead waits
   for Polymarket's published outcome, usually under a minute.
4. Between 30 s and 240 s into the window, if every health check passes and the model is READY:
   `edge_up = P(up) − ask_up − fee(ask_up)` and `edge_down = (1−P(up)) − ask_down − fee(ask_down)`.
   The bot buys the better side if `edge ≥ min_edge`, `max(P, 1−P) ≥ min_confidence`, the price is
   in the 0.05–0.95 band, and the fused signal agrees.
5. Positions are held to resolution, at most one per window. The model retrains every 12 windows
   on a rolling 20k-sample buffer.

## Known gaps / next steps

* `node` mode still reads Chainlink from Polymarket's retired RTDS relay, so it gets no price to beat
  and will not trade. The replacement, PolyBolt, needs Polymarket CLOB credentials plus a Chainlink key.
* `sim --feed live` estimates the in-window price from Binance's index price. The Event feed counts
  how often that estimate agrees with Polymarket's outcome.
* Paper fills assume the whole stake fills at the best ask with no delay.
* Replace the synthetic market with recorded real data, e.g. `PolymarketDataLoader` plus Binance
  historical trades, before believing any backtest.
* Liquidations aren't streamed in `node` mode (Nautilus has no Binance `forceOrder` stream). The
  standalone live feed does include them.
