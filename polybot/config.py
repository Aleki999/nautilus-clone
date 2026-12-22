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
            n_jobs=1,  # tiny data + per-second predictions: threads only add overhead
        )
    )

    # --- ML edge gate -----------------------------------------------------------
    min_edge: float = 0.05          # model prob minus (ask + fee) must exceed this
    min_confidence: float = 0.60    # max(p, 1-p) must exceed this
    require_signal_agreement: bool = True  # fused rule signal must point the same way
    min_entry_price: float = 0.05
    max_entry_price: float = 0.95
    favorite_only: bool = False     # only buy the side the market already prices above 0.5

    # --- entry mode -------------------------------------------------------------
    # "standard": trade anywhere in [decision_start_secs, decision_end_secs]
    # "late":     late-window mode, see LATE_WINDOW_PROFILE / apply_entry_mode()
    entry_mode: str = "standard"

    # --- risk / sizing ----------------------------------------------------------
    stake_usd: float = 10.0         # fixed stake per trade (the video uses $10)
    kelly_fraction: float = 0.0     # >0 enables fractional-Kelly sizing capped at stake_usd*3
    max_open_positions: int = 1     # in windows still running; closed ones only await settlement
    daily_loss_limit_usd: float = 100.0
    starting_balance: float = 1_000.0

    # --- fees (Polymarket crypto Up/Down taker fee, approximated) ---------------
    # Polymarket formula: fee = shares * rate * p * (1 - p); BTC 5-minute markets use rate 0.05.
    # The live feed overrides this with the rate each market publishes.
    taker_fee_rate: float = 0.05

    # --- resolution ---------------------------------------------------------------
    # "chainlink": strike & outcome from Chainlink BTC/USD (what Polymarket uses)
    # "official":  in-window strike & price estimated from Snapshot.ref_ticks, but wins, losses and
    #              training labels only from Polymarket's published outcome (`sim --feed live`)
    # "exchange":  strike & outcome from the exchange price in Snapshot.btc_price (approximation)
    resolution_source: str = "chainlink"
    # how the boundary price is read: "twap" (time-weighted average over the `twap_secs`
    # ending at the boundary, Polymarket's rule) or "spot" (latest report). See resolution.py.
    resolution_price: str = "twap"
    twap_secs: float = 60.0
    max_chainlink_age_secs: float = 10.0
    # if no Chainlink report at/after window end arrives within this many seconds, settle on
    # the last known Chainlink price (and flag it) rather than leave positions stuck
    resolution_timeout_secs: float = 120.0
    # same for the official outcome, which Polymarket publishes some time after the close
    official_timeout_secs: float = 3600.0

    # --- health -----------------------------------------------------------------
    max_quote_age_secs: float = 5.0
    max_feed_age_secs: float = 5.0

    # --- mode -------------------------------------------------------------------
    mode: str = "simulation"        # "simulation" (paper) or "live"

    def to_dict(self) -> dict:
        return asdict(self)

    def apply_entry_mode(self, mode: str, overrides: dict | None = None) -> "BotConfig":
        """Switch entry mode; explicit `overrides` (e.g. CLI flags) win over the profile."""
        if mode not in ENTRY_MODES:
            raise ValueError(f"entry mode must be one of {tuple(ENTRY_MODES)}, got {mode!r}")
        for k, v in ENTRY_MODES[mode].items():
            setattr(self, k, v)
        for k, v in (overrides or {}).items():
            if v is not None:
                setattr(self, k, v)
        self.entry_mode = mode
        return self


# Late-window mode: only trade the last ~90 s, when the outcome is far more predictable (and,
# under TWAP resolution, much of the closing average is already printed). Favourites are
# expensive, so the edge threshold is lower but confidence must be high; we stop 15 s before the
# close so orders can fill, and only back the side the market already leads with.
LATE_WINDOW_PROFILE = dict(
    decision_start_secs=210,
    decision_end_secs=285,
    min_edge=0.02,
    min_confidence=0.80,
    min_entry_price=0.50,
    max_entry_price=0.97,
    favorite_only=True,
)

STANDARD_PROFILE = dict(
    decision_start_secs=BotConfig.decision_start_secs,
    decision_end_secs=BotConfig.decision_end_secs,
    min_edge=BotConfig.min_edge,
    min_confidence=BotConfig.min_confidence,
    min_entry_price=BotConfig.min_entry_price,
    max_entry_price=BotConfig.max_entry_price,
    favorite_only=BotConfig.favorite_only,
)

ENTRY_MODES = {"standard": STANDARD_PROFILE, "late": LATE_WINDOW_PROFILE}
