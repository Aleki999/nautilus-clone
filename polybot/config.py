"""Bot configuration. Every tunable lives here so a run is reproducible from one object."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict


@dataclass
class BotConfig:
    # --- market -----------------------------------------------------------------
    asset: str = "BTC"
    window_secs: int = 300  # Polymarket 5-minute Up/Down markets

    # --- decision timing (seconds into the window) ------------------------------
    decision_start_secs: int = 30   # ignore the first seconds: features are not warm yet
    decision_end_secs: int = 240    # stop opening new positions this close to expiry
    sample_every_secs: int = 15     # how often a training sample is captured per window

    # --- ML engine --------------------------------------------------------------
    min_train_samples: int = 400    # "collecting data" until this many labelled samples exist
    retrain_every_windows: int = 12 # retrain cadence once ready
    max_train_samples: int = 20_000 # rolling window of most recent samples
    xgb_params: dict = field(
        default_factory=lambda: dict(
            n_estimators=250,
            max_depth=3,
            learning_rate=0.05,
            subsample=0.8,
            colsample_bytree=0.8,
            min_child_weight=5,
            reg_lambda=1.0,
            eval_metric="logloss",
        )
    )

    # --- ML edge gate -----------------------------------------------------------
    min_edge: float = 0.05          # model prob minus (ask + fee) must exceed this
    min_confidence: float = 0.60    # max(p, 1-p) must exceed this
    require_signal_agreement: bool = True  # fused rule signal must point the same way
    min_entry_price: float = 0.05
    max_entry_price: float = 0.95

    # --- risk / sizing ----------------------------------------------------------
    stake_usd: float = 10.0         # fixed stake per trade (the video uses $10)
    kelly_fraction: float = 0.0     # >0 enables fractional-Kelly sizing capped at stake_usd*3
    max_open_positions: int = 1     # one position per 5-minute window
    daily_loss_limit_usd: float = 100.0
    starting_balance: float = 1_000.0

    # --- fees (Polymarket crypto Up/Down taker fee, approximated) ---------------
    # Polymarket formula: fee = shares * rate * p * (1 - p); crypto markets use rate 0.072
    taker_fee_rate: float = 0.072

    # --- resolution ---------------------------------------------------------------
    # "chainlink": strike & outcome from Chainlink BTC/USD (what Polymarket uses)
    # "exchange":  strike & outcome from the exchange price in Snapshot.btc_price (approximation)
    resolution_source: str = "chainlink"
    max_chainlink_age_secs: float = 10.0
    # if no Chainlink report at/after window end arrives within this many seconds, settle on
    # the last known Chainlink price (and flag it) rather than leave positions stuck
    resolution_timeout_secs: float = 120.0

    # --- health -----------------------------------------------------------------
    max_quote_age_secs: float = 5.0
    max_feed_age_secs: float = 5.0

    # --- mode -------------------------------------------------------------------
    mode: str = "simulation"        # "simulation" (paper) or "live"

    def to_dict(self) -> dict:
        return asdict(self)
