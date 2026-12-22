# Deploying polybot

Go in this order: **simulate → paper-trade on live data → paper-trade inside NautilusTrader →
real money**. Don't skip a stage.

> ⚠️ The live feed (step 7) follows the exchanges' current docs and is tested against documented
> message samples, but check it on its first real run (see the checklist in step 7). The
> NautilusTrader node (steps 9-10) **does not trade at the moment**: it relies on Polymarket's
> retired price relay. Prediction-market trading can lose money.

## 1. Check you're allowed to trade

- **Polymarket**: the international exchange this bot targets doesn't accept new positions from
  some places, on its website or its API. The [current list](https://docs.polymarket.com/api-reference/geoblock)
  includes the US and, in Canada, Quebec, Ontario, Alberta and British Columbia. Using a VPN to get
  around this breaks its terms. If you're on the list, stop at step 8: paper trading only reads
  public prices and places no orders, but step 10 isn't open to you.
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
pytest -q        # expect: 36 passed
```

## 5. Simulate (no internet feeds, no money)

```bash
python -m polybot sim                       # terminal dashboard on a synthetic market
python -m polybot backtest --windows 400    # NautilusTrader backtest
```

Ctrl+C stops it. This proves the software works. The synthetic market has a planted edge, so
its profits mean nothing.

## 6. The resolution rule

BTC 5-minute markets resolve on Chainlink's BTC/USD **60-second average** at both the start and
the end of the window, and a tie goes to Up. That is the default (`--resolution twap`). If a
market's **Rules** section ever says otherwise, `--resolution spot` uses single prices instead.

Polymarket's free relay of that Chainlink price has been retired, and the replacement needs
Polymarket API credentials plus a Chainlink key. The live paper mode needs neither:

- **Inside a window** it estimates the price from Binance's index price (an average over several
  exchanges). Its dollar level can differ from the website's "price to beat"; what matters is the
  move since the open, where a constant difference cancels out.
- **Wins, losses and training labels** come only from the result Polymarket publishes, usually
  1 to 6 minutes after the window closes (its responses are cached for 5 minutes).

## 7. Paper-trade on live data (no keys, no money)

```bash
python -m polybot sim --feed live
```

- Until Binance connects, the dashboard stays empty and **Data streams** shows why.
- The **Health** panel should then go green except **ML model**, which shows `COLLECTING`. It
  needs about 400 labelled samples (≈2.5 hours) before it trades.
- Model data is saved to `state/model-live` after every resolved window. It is separate from the
  synthetic simulation's model (`state/model`), whose planted edge must not drive a live run.
- Add `--entry late` to try late-window mode.

**Check on the first run:**

1. **Data streams**: `binance book` and `binance market` say `streaming`; `quotes` and
   `open interest` say `ok`. `HTTP 451` or `403` means your region or network is blocked.
   If only `open interest` is blocked the bot still runs, without that one signal.
2. **Quotes**: the Up / Down prices match the current "Bitcoin Up or Down - 5 Minutes" market on
   polymarket.com to within a cent or two.
3. **Outcomes**: 7 to 16 minutes in, the Event feed shows `resolved UP/DOWN (Polymarket: ...)`.
   Compare a few with the website.
4. **Estimate**: the same lines count how often the estimate agreed with Polymarket. Misses
   should be rare and close to the strike. If it is under about 90% after 50 windows, the
   estimate is too rough: don't trust the paper results.
5. **Clock**: keep the machine's time synced (NTP). Windows are timed off the local clock.

Paper fills assume the whole stake fills at the best ask, with no delay, so results are
optimistic. Let it run for **days**, not hours, before drawing conclusions.

## 8. Keep it running on a server

### Option A: tmux (simplest)

```bash
tmux new -s polybot
source .venv/bin/activate
python -m polybot sim --feed live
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

- The dashboard is interactive, so under systemd the bot runs with `--no-tui` and prints
  every event plus a status line every 10 seconds.
- To change mode, edit `ExecStart` in `/etc/systemd/system/polybot.service` (the file has the
  three commands, two commented out). Then run
  `sudo systemctl daemon-reload && sudo systemctl restart polybot`.
- `sudo systemctl stop polybot` sends Ctrl+C, so the bot saves its model before exiting.

## 9. NautilusTrader paper trading (needs credentials)

> **Not working yet.** This mode still reads Polymarket's retired price relay (RTDS), so it never
> gets a price to beat and will not trade. Stay on step 7 until it is ported.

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
   python -m polybot node
   ```
   Logs go to `logs/`. `.env` is in `.gitignore`. Never commit it or paste it anywhere.

## 10. Real money (only after weeks of paper results you trust)

> Not available if Polymarket restricts where you live, which includes Quebec. See step 1.

1. **Fund the wallet**: deposit a small amount of **pUSD** (Polymarket's collateral) and a
   little **POL** for gas.
2. **Approve Polymarket's contracts** (needed for a self-held wallet):
   ```bash
   set -a; source .env; set +a
   python -m nautilus_trader.adapters.polymarket.scripts.set_allowances
   ```
3. **Start small**:
   ```bash
   python -m polybot node --live --i-understand-the-risks --stake 5 --balance 100
   ```
4. **Watch it**: keep an eye on it for the first day. Any failing health check pauses trading;
   Ctrl+C (or `systemctl stop polybot`) stops it.

There's no built-in alerting or remote kill switch yet.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Dashboard empty, or Health: **Market feed** / **Reference** red | Binance websockets blocked or down: read **Data streams**, check region/firewall |
| Health: **Quote freshness** red | No current `btc-updown-5m-<ts>` market found, or the CLOB API is unreachable |
| No `resolved` events after 20 minutes | Polymarket has not published the outcome, or its format changed (`polybot/feeds/polymarket.py`) |
| Health: **ML model** stays `COLLECTING` | Normal for the first ~2.5 h; check `state/model` is writable |
| Estimate often DISAGREES | Clock out of sync, or Binance's index is a poor stand-in; see step 6 |
| systemd unit fails at start | `state/` or `logs/` missing (see step 8), or wrong paths/user in the unit |
