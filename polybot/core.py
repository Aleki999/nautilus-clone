"""BotCore: the strategy brain shared by the standalone simulator and the Nautilus strategy.

Feed it `Snapshot`s in time order. It runs the market timer, captures ML training samples,
settles finished windows, runs health checks, and when everything is healthy asks the
XGBoost model + edge gate whether to buy Up or Down in the current 5-minute window.
Order execution is left to the caller (paper broker or NautilusTrader).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import time

from .config import BotConfig
from .edge_gate import GateDecision, evaluate, stake_for, taker_fee_per_share
from .features import FeatureState
from .feeds.base import Snapshot
from .health import run_checks
from .model import MLEngine
from .settlement import ClosedTrade, Performance, Position, SettlementTracker
from .signals import FusedSignal, fuse
from .windows import Window, window_for


@dataclass
class OrderIntent:
    window: Window
    side: str      # UP / DOWN
    price: float   # limit = current ask (taker)
    stake: float   # USD
    shares: float
    decision: GateDecision


@dataclass
class DecisionView:
    """What the TUI decision panel shows."""
    p_up: float | None = None
    fused: FusedSignal | None = None
    gate: GateDecision | None = None
    action: str = "WAIT"


class BotCore:
    def __init__(self, cfg: BotConfig, log=None):
        self.cfg = cfg
        self.features = FeatureState()
        self.ml = MLEngine(cfg)
        self.perf = Performance(cfg.starting_balance, cfg.starting_balance)
        self.tracker = SettlementTracker(self.perf)
        self.window: Window | None = None
        self.strike: float | None = None
        self.last_sample_ts: float = 0.0
        self.view = DecisionView()
        self.events: deque[str] = deque(maxlen=200)
        self.activity: deque[str] = deque(maxlen=200)
        self.healthy = False
        self.checks = []
        self._log = log
        self.windows_seen = 0

    # -- logging -----------------------------------------------------------------
    def _stamp(self, ts: float) -> str:
        return time.strftime("%H:%M:%S", time.gmtime(ts))

    def event(self, ts: float, msg: str) -> None:
        line = f"{self._stamp(ts)} {msg}"
        self.events.append(line)
        if self._log:
            self._log(line)

    def act(self, ts: float, msg: str) -> None:
        line = f"{self._stamp(ts)} {msg}"
        self.activity.append(line)
        if self._log:
            self._log(line)

    # -- main entry --------------------------------------------------------------
    def on_snapshot(self, s: Snapshot) -> OrderIntent | None:
        w = window_for(s.ts, self.cfg.window_secs)
        if self.window is None or w.start != self.window.start:
            self._roll_window(w, s)
        self.features.update(s)

        self.checks = run_checks(self, s.ts)
        healthy = all(c.ok for c in self.checks)
        if healthy != self.healthy:
            bad = [c.name for c in self.checks if not c.ok]
            self.event(s.ts, "All systems healthy - trading enabled" if healthy else f"Trading paused: {', '.join(bad)}")
        self.healthy = healthy

        if not self.features.ready(60) or self.strike is None:
            return None
        elapsed = w.elapsed(s.ts)
        vec = self.features.vector(self.strike, w.remaining(s.ts), self.cfg.window_secs)

        # capture training samples on a fixed cadence across the whole window
        if elapsed >= 5 and s.ts - self.last_sample_ts >= self.cfg.sample_every_secs:
            self.ml.add_unlabelled(w.start, vec)
            self.last_sample_ts = s.ts

        fdict = self.features.as_dict(vec)
        fused = fuse(fdict)
        p_up = self.ml.predict_up(vec)
        self.view.fused, self.view.p_up = fused, p_up

        if self.tracker.has_position(w.start):
            self.view.action = "HOLD"
            return None
        if not (self.cfg.decision_start_secs <= elapsed <= self.cfg.decision_end_secs):
            self.view.action = "WAIT" if elapsed < self.cfg.decision_start_secs else "CLOSED"
            return None
        if not healthy or p_up is None:
            self.view.action = "SKIP (unhealthy)" if not healthy else "SKIP (no model)"
            return None
        if len(self.tracker.open) >= self.cfg.max_open_positions:
            self.view.action = "SKIP (max positions)"
            return None

        gate = evaluate(self.cfg, p_up, s.up_ask, s.down_ask, fused.score)
        self.view.gate = gate
        if not gate.approved:
            self.view.action = "SKIP"
            return None

        stake = stake_for(self.cfg, gate, self.perf.balance)
        fee_per_share = taker_fee_per_share(gate.price, self.cfg.taker_fee_rate)
        shares = round(stake / (gate.price + fee_per_share), 2)
        if shares < 1:
            self.view.action = "SKIP (stake too small)"
            return None
        self.view.action = f"TRADE {gate.side}"
        self.event(s.ts, f"Signals fused: {fused.direction.lower()} score {abs(fused.score):.0f} | P(up)={p_up:.2f}")
        self.event(s.ts, f"ML edge gate APPROVED {gate.side}: edge {gate.edge:+.3f}, conf {gate.confidence:.0%}")
        return OrderIntent(w, gate.side, gate.price, stake, shares, gate)

    # -- fills / settlement ------------------------------------------------------
    def on_fill(self, intent: OrderIntent, fill_price: float, shares: float, ts: float) -> None:
        fee = shares * taker_fee_per_share(fill_price, self.cfg.taker_fee_rate)
        pos = Position(intent.window.start, intent.window.end, intent.side, shares, fill_price, fee, ts, self.strike)
        self.perf.balance -= pos.cost
        self.tracker.add(pos)
        label = "long (UP)" if intent.side == "UP" else "short (DOWN)"
        self.act(ts, f"OPEN {label} ${pos.cost:.2f} @ {fill_price:.3f} x {shares:.2f} | conf {intent.decision.confidence:.0%}")

    def _roll_window(self, w: Window, s: Snapshot) -> None:
        prev = self.window
        if prev is not None and self.strike is not None and self.features.last is not None:
            final = self.features.last.btc_price
            went_up = final >= self.strike
            self.event(s.ts, f"Window {prev.slug(self.cfg.asset)} resolved {'UP' if went_up else 'DOWN'} ({final:,.2f} vs {self.strike:,.2f})")
            for t in self.tracker.settle(prev.start, final, s.ts):
                self._report(t)
            was_ready = self.ml.model is not None
            n_before = self.ml.train_count
            self.ml.label_window(prev.start, went_up)
            if self.ml.train_count != n_before:
                m = self.ml.metrics
                self.event(s.ts, f"ML model {'re' if was_ready else ''}trained v{self.ml.train_count}: "
                                 f"{int(m['samples'])} samples, holdout AUC {m.get('holdout_auc', float('nan')):.3f}, "
                                 f"Brier {m['holdout_brier']:.3f}")
        self.window = w
        self.windows_seen += 1
        # Polymarket's "price to beat" is the reference price at window open
        self.strike = s.strike if s.strike is not None else s.btc_price
        self.view = DecisionView()
        self.event(s.ts, f"Trading window opened {w.slug(self.cfg.asset)} | strike {self.strike:,.2f}")

    def _report(self, t: ClosedTrade) -> None:
        p = t.position
        res = "WIN" if t.won else "LOSS"
        self.act(t.closed_ts, f"CLOSE {p.side} {res} pnl {t.pnl:+.3f} | balance ${self.perf.balance:,.2f}")
