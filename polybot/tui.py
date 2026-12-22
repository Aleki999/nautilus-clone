"""Terminal UI (rich): health, decision, performance, active tasks, activity and event feed."""

from __future__ import annotations

import time

from rich.console import Group
from rich.layout import Layout
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .core import BotCore


def _health(core: BotCore) -> Panel:
    t = Table.grid(padding=(0, 1))
    for c in core.checks:
        t.add_row(Text("●", style="green" if c.ok else "red"), c.name, Text(c.detail, style="dim"))
    title = "[green]SYSTEM HEALTHY[/]" if core.healthy else "[yellow]SYSTEM NOT READY[/]"
    return Panel(t, title=f"Health · {title}", border_style="green" if core.healthy else "yellow")


def _decision(core: BotCore) -> Panel:
    s = core.features.last
    v = core.view
    t = Table.grid(padding=(0, 2))
    t.add_column(style="bold")
    t.add_column()
    if core.window and s:
        left = core.window.remaining(s.ts)
        t.add_row("Market", f"{core.window.slug(core.cfg.asset)}  ({int(left // 60)}:{int(left % 60):02d} left)")
        t.add_row("BTC price", f"{s.btc_price:,.2f}")
        t.add_row("Strike", (f"{core.strike:,.2f}" if core.strike else "-") + f"  [dim]({core._src})[/]")
        if v.settle_est is not None:
            lock = f" · {v.locked:.0%} locked" if v.locked else ""
            t.add_row("Settle est.", f"{v.settle_est:,.2f}{lock}")
        t.add_row("Up / Down", f"{s.up_bid}/{s.up_ask}   ·   {s.down_bid}/{s.down_ask}")
    if v.fused:
        col = "green" if v.fused.score > 0 else "red"
        t.add_row("Signal", Text(f"{v.fused.direction} ({v.fused.score:+.0f})", style=col))
    t.add_row("Model P(up)", f"{v.p_up:.2f}" if v.p_up is not None else core.ml.status.value)
    if v.gate:
        t.add_row("Edge gate", f"{v.gate.side} edge {v.gate.edge:+.3f} · conf {v.gate.confidence:.0%} · {v.gate.reason}")
    pos = [p for p in core.tracker.open]
    t.add_row("Position", ", ".join(f"{p.side} {p.shares:.1f}@{p.entry_price:.3f}" for p in pos) or "flat")
    t.add_row("Decision", Text(v.action, style="bold cyan"))
    mode = core.cfg.mode.upper() + (" · LATE-WINDOW" if core.cfg.entry_mode == "late" else "")
    return Panel(t, title=f"Decision · [bold]{mode}[/]", border_style="cyan")


def _perf(core: BotCore) -> Panel:
    p = core.perf
    t = Table.grid(padding=(0, 2))
    t.add_column(style="bold")
    t.add_column(justify="right")
    t.add_row("Trades", str(p.n))
    t.add_row("Win rate", f"{p.win_rate:.1%}")
    t.add_row("P&L", Text(f"${p.pnl:+,.2f}", style="green" if p.pnl >= 0 else "red"))
    t.add_row("Max drawdown", f"${p.max_drawdown:,.2f}")
    t.add_row("Balance", f"${p.balance:,.2f}")
    return Panel(t, title="Performance", border_style="magenta")


def _tasks(core: BotCore) -> Panel:
    s = core.features.last
    now = s.ts if s else time.time()
    t = Table.grid(padding=(0, 1))
    t.add_row("[green]▶[/]", "Settlement tracker", f"{len(core.tracker.open)} open")
    if core.window:
        t.add_row("[green]▶[/]", "Market timer", f"window {core.windows_seen}, {core.window.remaining(now):.0f}s left")
    m = core.ml
    t.add_row("[green]▶[/]", "ML engine", f"{m.status.value} · {len(m.y)} samples · v{m.train_count}")
    if core.feed_status:
        t.add_row("[green]▶[/]", "Data streams", Text(" · ".join(f"{k}: {v}" for k, v in core.feed_status.items())))
    else:
        t.add_row("[green]▶[/]", "Data streams", "order flow · book · funding · OI · liquidations")
    return Panel(t, title="Active tasks", border_style="blue")


def _feed(lines, title, style, n=12) -> Panel:
    body = Text("\n".join(list(lines)[-n:]) or "-")
    return Panel(body, title=title, border_style=style)


def render(core: BotCore) -> Layout:
    root = Layout()
    root.split_column(Layout(name="top", size=13), Layout(name="mid", size=9), Layout(name="bot"))
    root["top"].split_row(Layout(_decision(core), ratio=3), Layout(_health(core), ratio=2))
    root["mid"].split_row(Layout(_perf(core)), Layout(_tasks(core), ratio=2))
    root["bot"].split_row(Layout(_feed(core.activity, "Activity", "green")),
                          Layout(_feed(core.events, "Event feed", "white")))
    return root


def summary(core: BotCore) -> Group:
    return Group(_perf(core), _feed(core.activity, "Recent activity", "green", 10))
