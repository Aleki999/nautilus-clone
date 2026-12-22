"""Settlement tracker: holds open positions until their 5-minute window resolves."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Position:
    window_start: int
    window_end: int
    side: str           # "UP" / "DOWN"
    shares: float
    entry_price: float
    fee: float
    opened_ts: float
    strike: float

    @property
    def cost(self) -> float:
        return self.shares * self.entry_price + self.fee


@dataclass
class ClosedTrade:
    position: Position
    outcome_up: bool
    payout: float
    pnl: float
    closed_ts: float

    @property
    def won(self) -> bool:
        return self.pnl > 0


@dataclass
class Performance:
    starting_balance: float
    balance: float
    trades: list[ClosedTrade] = field(default_factory=list)
    peak: float = 0.0
    max_drawdown: float = 0.0

    def __post_init__(self):
        self.peak = self.balance

    def record(self, t: ClosedTrade) -> None:
        self.trades.append(t)
        self.peak = max(self.peak, self.balance)
        self.max_drawdown = max(self.max_drawdown, self.peak - self.balance)

    @property
    def n(self) -> int:
        return len(self.trades)

    @property
    def win_rate(self) -> float:
        return sum(t.won for t in self.trades) / self.n if self.n else 0.0

    @property
    def pnl(self) -> float:
        return sum(t.pnl for t in self.trades)

    def summary(self) -> dict:
        return {
            "trades": self.n,
            "win_rate": round(self.win_rate, 4),
            "pnl": round(self.pnl, 2),
            "max_drawdown": round(self.max_drawdown, 2),
            "balance": round(self.balance, 2),
            "return_pct": round(100 * (self.balance / self.starting_balance - 1), 2),
        }


class SettlementTracker:
    def __init__(self, perf: Performance):
        self.perf = perf
        self.open: list[Position] = []
        self.last_run_ts: float = 0.0

    def add(self, pos: Position) -> None:
        self.open.append(pos)

    def has_position(self, window_start: int) -> bool:
        return any(p.window_start == window_start for p in self.open)

    def settle(self, window_start: int, final_price: float, ts: float,
               outcome_up: bool | None = None) -> list[ClosedTrade]:
        """Resolve all positions of a window: on the official outcome if given, else Up wins if
        final price >= strike."""
        self.last_run_ts = ts
        done, keep = [], []
        for p in self.open:
            (done if p.window_start == window_start else keep).append(p)
        self.open = keep
        closed = []
        for p in done:
            up = final_price >= p.strike if outcome_up is None else outcome_up
            won = (p.side == "UP") == up
            payout = p.shares if won else 0.0
            pnl = payout - p.cost
            self.perf.balance += payout
            t = ClosedTrade(p, up, payout, pnl, ts)
            self.perf.record(t)
            closed.append(t)
        return closed

    def overdue(self, now: float, grace: float = 30.0) -> list[Position]:
        return [p for p in self.open if now > p.window_end + grace]
