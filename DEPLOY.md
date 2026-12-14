# Deploying polybot

Go in this order: **simulate → paper-trade on live data → paper-trade inside NautilusTrader →
real money**. Don't skip a stage.

> ⚠️ The live data feeds, the NautilusTrader node and real-order mode were written against the
> public APIs and NautilusTrader 1.231 but have **not been run against the real services yet**.
> Expect to debug steps 7–10. Prediction-market trading can lose money.

## 1. Check you're allowed to trade

- **Polymarket**: the international exchange this bot targets is restricted in some countries,
  including the US, which has a separate Polymarket US. Check the terms for where you live.
- **Binance**: the bot reads Binance USD-M futures data, which is blocked from some regions (US
  IPs included). If it's blocked where your server is, the market-data feed won't work.

## 2. Get a machine

- **For simulation**: any Linux or Mac machine with **Python 3.12+** (tested on 3.13).
- **To run 24/7**: a small Linux cloud server with about 2 vCPU and 2–4 GB RAM, ideally in a
  region with low latency to Polymarket and Binance.

## 3. Get the code

```bash
git clone -b claude/quirky-ramanujan-9098uy https://github.com/Aleki999/nautilus-clone.git polybot
cd polybot
```

(Once the branch is merged, clone `main` instead.)

## 4. Install and test

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pytest -q        # expect: 22 passed
```

## 5. Simulate (no internet feeds, no money)

```bash
python -m polybot sim                       # terminal dashboard on a synthetic market
python -m polybot backtest --windows 400    # NautilusTrader backtest
```

Ctrl+C stops it. This proves the software works. The synthetic market has a planted edge, so
its profits mean nothing.

## 6. Confirm the resolution rule (important)

1. Open any **"Bitcoin Up or Down – 5 Minutes"** market on polymarket.com.
2. Read its **Rules** section. Does it use the Chainlink price *at* the start and end, or a
   60-second average (TWAP)?
3. Use `--resolution spot` or `--resolution twap` to match in every command below.
4. Once step 7 is running, compare a few windows' "price to beat" and Up/Down outcomes in the
   bot's Event feed with the website. If they don't match, stop: the bot is resolving windows
   differently from Polymarket.

## 7. Paper-trade on live data (no keys, no money)

```bash
python -m polybot sim --feed live --resolution spot      # or: --resolution twap
```

- The **Health** panel should go green except **ML model**, which shows `COLLECTING`. It needs
  about 400 labelled samples (≈2.5 hours) before it trades.
- Model data is saved to `state/model` and reloaded on the next start.
- Add `--entry late` to try late-window mode.

Let it run for **days**, not hours, before drawing conclusions.

## 8. Keep it running on a server

### Option A: tmux (simplest)

```bash
tmux new -s polybot
source .venv/bin/activate
python -m polybot sim --feed live --resolution spot
# detach: Ctrl+B then D      reattach: tmux attach -t polybot
```

### Option B: systemd (restarts automatically)

A ready-made unit is in [`deploy/polybot.service`](deploy/polybot.service).

```bash
mkdir -p state logs        # the unit only lets the bot write here
sed -e "s#/home/YOU/polybot#$PWD#g" -e "s#User=YOU#User=$USER#" deploy/polybot.service \
  | sudo tee /etc/systemd/system/polybot.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now polybot
journalctl -u polybot -f   # follow the output
```

- The dashboard is interactive, so under systemd the bot runs with `--no-tui` and prints one
  status line per second.
- To change mode, edit `ExecStart` in `/etc/systemd/system/polybot.service` (the file has the
  three commands, two commented out). Then run
  `sudo systemctl daemon-reload && sudo systemctl restart polybot`.
- `sudo systemctl stop polybot` sends Ctrl+C, so the bot saves its model before exiting.

## 9. NautilusTrader paper trading (needs credentials)

`python -m polybot node` runs the bot inside NautilusTrader with live data and **paper** fills
(NautilusTrader's sandbox execution). NautilusTrader's Polymarket client needs wallet credentials
even for market data.

1. **Wallet**: create a new Polygon wallet used only for this bot. Never use your main wallet.
2. **Wallet type**: `polybot/nautilus/live.py` doesn't set Polymarket's `signature_type`, so
   NautilusTrader's default applies: `0`, a plain self-held (EOA) wallet. If your Polymarket
   account uses the email login (`1`) or a browser-wallet proxy (`2`), add
   `signature_type=<n>` to both `PolymarketDataClientConfig` and `PolymarketExecClientConfig`
   there.
3. **Credentials file**:
   ```bash
   cp .env.example .env
   chmod 600 .env
   ```
   Fill in `POLYMARKET_PK` (wallet private key) and `POLYMARKET_FUNDER` (wallet address).
4. **Polymarket API key**, via NautilusTrader's helper script:
   ```bash
   set -a; source .env; set +a
   python -m nautilus_trader.adapters.polymarket.scripts.create_api_key
   ```
   Copy the printed key, secret and passphrase into `POLYMARKET_API_KEY`,
   `POLYMARKET_API_SECRET` and `POLYMARKET_PASSPHRASE`.
5. **Binance**: add a **read-only** key as `BINANCE_API_KEY` / `BINANCE_API_SECRET`.
   NautilusTrader's Binance client may require one even for public data.
6. **Run it**:
   ```bash
   set -a; source .env; set +a
   python -m polybot node --resolution spot
   ```
   Logs go to `logs/`. `.env` is in `.gitignore`. Never commit it or paste it anywhere.

## 10. Real money (only after weeks of paper results you trust)

1. **Fund the wallet**: deposit a small amount of **pUSD** (Polymarket's collateral) and a
   little **POL** for gas.
2. **Approve Polymarket's contracts** (needed for a self-held wallet):
   ```bash
   set -a; source .env; set +a
   python -m nautilus_trader.adapters.polymarket.scripts.set_allowances
   ```
3. **Start small**:
   ```bash
   python -m polybot node --live --i-understand-the-risks --resolution spot --stake 5 --balance 100
   ```
4. **Watch it**: keep an eye on it for the first day. Any failing health check pauses trading;
   Ctrl+C (or `systemctl stop polybot`) stops it.

There's no built-in alerting or remote kill switch yet.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Health: **Market feed** red | Binance websocket blocked or down: check region/firewall |
| Health: **Quote freshness** red | No current `btc-updown-5m-<ts>` market found, or the CLOB API is unreachable |
| Health: **Chainlink BTC/USD** red | Polymarket RTDS (`wss://ws-live-data.polymarket.com`) unreachable, or its message format changed (`polybot/feeds/chainlink.py`) |
| Health: **ML model** stays `COLLECTING` | Normal for the first ~2.5 h; check `state/model` is writable |
| Strikes/outcomes differ from polymarket.com | Wrong `--resolution` (spot vs twap); see step 6 |
| systemd unit fails at start | `state/` or `logs/` missing (see step 8), or wrong paths/user in the unit |
