"""Paper broker for simulation mode: fills taker orders at the current ask, never touches funds."""

from __future__ import annotations

from .core import BotCore, OrderIntent
from .feeds.base import Snapshot


class PaperBroker:
    def __init__(self, core: BotCore, slippage: float = 0.0):
        self.core = core
        self.slippage = slippage

    def execute(self, intent: OrderIntent, s: Snapshot) -> None:
        ask = s.up_ask if intent.side == "UP" else s.down_ask
        if ask is None or ask > intent.price + 0.01:  # quote moved away -> no fill
            self.core.event(s.ts, f"Paper order {intent.side} not filled (ask moved to {ask})")
            return
        fill = min(0.999, ask + self.slippage)
        self.core.on_fill(intent, fill, intent.shares, s.ts)
