"""Market timer: maps wall-clock time onto Polymarket 5-minute Up/Down windows."""

from __future__ import annotations

from dataclasses import dataclass
import time


@dataclass(frozen=True)
class Window:
    start: int  # unix seconds, multiple of the window length
    length: int = 300

    @property
    def end(self) -> int:
        return self.start + self.length

    def elapsed(self, now: float) -> float:
        return now - self.start

    def remaining(self, now: float) -> float:
        return max(0.0, self.end - now)

    def slug(self, asset: str = "BTC") -> str:
        # Polymarket event slug pattern, e.g. btc-updown-5m-1765700100
        minutes = self.length // 60
        return f"{asset.lower()}-updown-{minutes}m-{self.start}"


def window_for(ts: float, length: int = 300) -> Window:
    return Window(start=int(ts // length) * length, length=length)


def current_and_next_slugs(asset: str = "BTC", length: int = 300, now: float | None = None) -> list[str]:
    w = window_for(time.time() if now is None else now, length)
    return [w.slug(asset), Window(w.end, length).slug(asset)]


def nautilus_slug_builder() -> list[str]:
    """Used by PolymarketInstrumentProviderConfig(event_slug_builder=...)."""
    return current_and_next_slugs("BTC", 300)
