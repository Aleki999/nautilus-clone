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
from .feeds.chainlink import ChainlinkPriceBook
from .health import run_checks
from .model import MLEngine
from .resolution import ResolutionRule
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
    settle_est: float | None = None
    locked: float = 0.0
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
        self.chainlink = ChainlinkPriceBook()
        self.rule = ResolutionRule(cfg.resolution_price, cfg.twap_secs)
        # windows that have ended but await their closing Chainlink report: start -> (window, strike)
        self.unresolved: dict[int, tuple[Window, float | None]] = {}
        self.last_sample_ts: float = 0.0
        # official mode: how often our own estimate of the outcome matched Polymarket's
        self.est_right = self.est_total = 0
        self.feed_status: dict[str, str] = {}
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
    @property
    def uses_chainlink(self) -> bool:
        """Strike and settlement estimate come from the reference book, not the traded price."""
        return self.cfg.resolution_source in ("chainlink", "official")

    @property
    def official(self) -> bool:
        return self.cfg.resolution_source == "official"

    @property
    def settle_timeout(self) -> float:
        return self.cfg.official_timeout_secs if self.official else self.cfg.resolution_timeout_secs

    def on_snapshot(self, s: Snapshot) -> OrderIntent | None:
        if s.ref_ticks:
            self.chainlink.extend(s.ref_ticks)
        if self.uses_chainlink:
            s.ref_price = self.chainlink.price_at(s.ts)
        else:
            s.ref_price = s.btc_price
        if s.taker_fee_rate is not None and s.taker_fee_rate != self.cfg.taker_fee_rate:
            self.event(s.ts, f"Market taker fee rate is {s.taker_fee_rate} (was {self.cfg.taker_fee_rate})")
            self.cfg.taker_fee_rate = s.taker_fee_rate
        w = window_for(s.ts, self.cfg.window_secs)
        if self.window is None or w.start != self.window.start:
            self._roll_window(w, s)
        if self.strike is None:
            self.strike = self._strike_for(w, s)
            if self.strike is not None:
                self.event(s.ts, f"Price to beat {self.strike:,.2f} ({self._src})")
        self._resolve_pending(s)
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
        if self.uses_chainlink:
            est, eff, locked = self.rule.estimate(self.chainlink, s.ts, w.end, s.ref_price or s.btc_price)
        else:
            est, eff, locked = s.btc_price, w.remaining(s.ts), 0.0
        self.view.settle_est, self.view.locked = est, locked
        vec = self.features.vector(self.strike, w.remaining(s.ts), self.cfg.window_secs, est, eff, locked)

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
        if sum(p.window_end > s.ts for p in self.tracker.open) >= self.cfg.max_open_positions:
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

    @property
    def _src(self) -> str:
        if not self.uses_chainlink:
            return "exchange"
        if self.official:
            return "estimate"
        return f"Chainlink {self.cfg.twap_secs:.0f}s TWAP" if self.rule.method == "twap" else "Chainlink"

    def _strike_for(self, w: Window, s: Snapshot) -> float | None:
        """Polymarket's "price to beat": the reference price at window open."""
        if s.strike is not None:
            return s.strike
        if not self.uses_chainlink:
            return s.btc_price
        # final once a report at/after the open has arrived
        if not self.rule.ready(self.chainlink, w.start) or not self.rule.complete(
                self.chainlink, w.start, self.cfg.max_chainlink_age_secs):
            return None
        return self.rule.boundary_price(self.chainlink, w.start)

    def _roll_window(self, w: Window, s: Snapshot) -> None:
        prev = self.window
        if prev is not None:
            if self.uses_chainlink:
                self.unresolved[prev.start] = (prev, self.strike)
            elif self.strike is not None and self.features.last is not None:
                self._resolve(prev, self.strike, self.features.last.btc_price, s.ts, "exchange")
        self.window = w
        self.windows_seen += 1
        self.strike = None
        self.view = DecisionView()
        self.event(s.ts, f"Trading window opened {w.slug(self.cfg.asset)}")

    def _resolve_official(self, s: Snapshot) -> None:
        for o in s.outcomes or []:
            w, strike = self.unresolved.pop(o.window_start, (None, None))
            if w is None:
                continue
            slug = w.slug(self.cfg.asset)
            if strike is None:
                self.ml.pending.pop(w.start, None)
                self.event(s.ts, f"Window {slug} skipped: no complete price data at open")
                continue
            est = self.rule.boundary_price(self.chainlink, w.end)
            est_up = est >= strike
            self.est_total += 1
            self.est_right += est_up == o.went_up
            ptb = f"{o.price_to_beat:,.2f}" if o.price_to_beat is not None else "n/a"
            fin = f"{o.final_price:,.2f}" if o.final_price is not None else "n/a"
            self.event(s.ts, f"Window {slug} resolved {'UP' if o.went_up else 'DOWN'} (Polymarket: "
                             f"{ptb} to {fin}; our estimate: {strike:,.2f} to {est:,.2f}, "
                             f"{'agrees' if est_up == o.went_up else 'DISAGREES'}, "
                             f"{self.est_right}/{self.est_total} right)")
            self._settle(w, est, s.ts, o.went_up)
        for start, (w, strike) in sorted(self.unresolved.items()):
            if s.ts <= w.end + self.settle_timeout:
                continue
            del self.unresolved[start]
            self.ml.pending.pop(start, None)  # never train on a guessed label
            self.event(s.ts, f"WARNING no official outcome for {w.slug(self.cfg.asset)} after "
                             f"{self.settle_timeout:.0f}s; any position settles on our estimate")
            final = self.rule.boundary_price(self.chainlink, w.end)
            if strike is not None and final is not None:
                for t in self.tracker.settle(w.start, final, s.ts):
                    self._report(t)

    def _resolve_pending(self, s: Snapshot) -> None:
        if self.official:
            self._resolve_official(s)
            return
        for start, (w, strike) in sorted(self.unresolved.items()):
            if strike is None:
                # never saw the opening price: no valid label, and no trade was possible
                self.ml.pending.pop(start, None)
                del self.unresolved[start]
                self.event(s.ts, f"Window {w.slug(self.cfg.asset)} skipped: no Chainlink price at open")
                continue
            if self.rule.ready(self.chainlink, w.end):
                self._resolve(w, strike, self.rule.boundary_price(self.chainlink, w.end), s.ts, self._src)
            elif s.ts - w.end >= self.cfg.resolution_timeout_secs:
                last = self.chainlink.latest
                if last is None:
                    continue
                self.event(s.ts, f"WARNING no Chainlink report after {w.slug(self.cfg.asset)} end; "
                                 f"settling on last known price from {s.ts - last[0]:.0f}s ago")
                # the as-of price / TWAP simply carry the last report forward to the boundary
                self._resolve(w, strike, self.rule.boundary_price(self.chainlink, w.end), s.ts, f"{self._src} (stale)")
            else:
                continue
            del self.unresolved[start]

    def _resolve(self, w: Window, strike: float, final: float, ts: float, source: str) -> None:
        went_up = final >= strike
        self.event(ts, f"Window {w.slug(self.cfg.asset)} resolved {'UP' if went_up else 'DOWN'} "
                       f"({source} {final:,.2f} vs {strike:,.2f})")
        self._settle(w, final, ts, went_up)

    def _settle(self, w: Window, final: float, ts: float, went_up: bool) -> None:
        for t in self.tracker.settle(w.start, final, ts, went_up):
            self._report(t)
        was_ready = self.ml.model is not None
        n_before = self.ml.train_count
        self.ml.label_window(w.start, went_up)
        if self.ml.train_count != n_before:
            m = self.ml.metrics
            self.event(ts, f"ML model {'re' if was_ready else ''}trained v{self.ml.train_count}: "
                           f"{int(m['samples'])} samples, holdout AUC {m.get('holdout_auc', float('nan')):.3f}, "
                           f"Brier {m['holdout_brier']:.3f}")

    def _report(self, t: ClosedTrade) -> None:
        p = t.position
        res = "WIN" if t.won else "LOSS"
        self.act(t.closed_ts, f"CLOSE {p.side} {res} pnl {t.pnl:+.3f} | balance ${self.perf.balance:,.2f}")
