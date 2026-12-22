"""System health checks. The bot only trades when every check passes."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


def run_checks(core, now: float) -> list[Check]:
    cfg = core.cfg
    s = core.features.last
    checks = []

    feed_age = now - (s.price_ts or s.ts) if s else float("inf")
    checks.append(Check("Market feed", feed_age <= cfg.max_feed_age_secs, f"last tick {feed_age:.1f}s ago" if s else "no data"))

    q_age = now - s.quote_ts if s and s.quote_ts else float("inf")
    has_q = s is not None and s.up_ask is not None and s.down_ask is not None
    checks.append(Check("Quote freshness", has_q and q_age <= cfg.max_quote_age_secs,
                        f"quotes {q_age:.1f}s old" if has_q else "no Polymarket quotes"))

    warm = core.features.ready(60)
    checks.append(Check("Feature warm-up", warm, f"{min(len(core.features), 60)}/60 ticks"))

    st = core.ml.status.value
    n = len(core.ml.y)
    detail = f"{st} ({n}/{cfg.min_train_samples} samples)" if st != "READY" else f"READY (v{core.ml.train_count}, {n} samples)"
    checks.append(Check("ML model", st == "READY", detail))

    if core.uses_chainlink:
        age = core.chainlink.age(now)
        name = "Reference (Binance index)" if core.official else "Chainlink BTC/USD"
        checks.append(Check(name, age <= cfg.max_chainlink_age_secs,
                            f"last report {age:.1f}s ago" if age != float("inf") else "no reports yet"))

    overdue = core.tracker.overdue(now, grace=core.settle_timeout + 10)
    checks.append(Check("Settlement tracker", not overdue, f"{len(core.tracker.open)} open, {len(overdue)} overdue"))

    timer_ok = core.window is not None and core.strike is not None
    checks.append(Check("Market timer", timer_ok,
                        f"{core.window.slug(cfg.asset)}" if core.window else "no active window"))

    session_loss = max(0.0, -core.perf.pnl)
    checks.append(Check("Risk limits", session_loss < cfg.daily_loss_limit_usd, f"session loss ${session_loss:.2f} / ${cfg.daily_loss_limit_usd:.0f}"))
    return checks
