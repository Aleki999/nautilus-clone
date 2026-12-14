"""NautilusTrader TradingNode: Polymarket + Binance data, sandbox (paper) or real execution.

    python -m polybot node                 # SIMULATION: live data, paper fills (SandboxExecutionClient)
    python -m polybot node --live --i-understand-the-risks   # REAL orders on Polymarket

Credentials come from the environment (see README): POLYMARKET_PK, POLYMARKET_FUNDER,
POLYMARKET_API_KEY, POLYMARKET_API_SECRET, POLYMARKET_PASSPHRASE, and optionally
BINANCE_API_KEY / BINANCE_API_SECRET for the Binance futures data client.
"""

from __future__ import annotations

from nautilus_trader.adapters.binance import (
    BinanceAccountType,
    BinanceDataClientConfig,
    BinanceLiveDataClientFactory,
)
from nautilus_trader.adapters.polymarket import (
    POLYMARKET,
    PolymarketDataClientConfig,
    PolymarketExecClientConfig,
    PolymarketLiveDataClientFactory,
    PolymarketLiveExecClientFactory,
)
from nautilus_trader.adapters.polymarket.providers import PolymarketInstrumentProviderConfig
from nautilus_trader.adapters.sandbox.config import SandboxExecutionClientConfig
from nautilus_trader.adapters.sandbox.factory import SandboxLiveExecClientFactory
from nautilus_trader.config import (
    InstrumentProviderConfig,
    LiveExecEngineConfig,
    LoggingConfig,
    TradingNodeConfig,
)
from nautilus_trader.live.node import TradingNode
from nautilus_trader.model.identifiers import TraderId

from ..config import BotConfig
from .strategy import PolyUpDownConfig, PolyUpDownStrategy

BTC_PERP = "BTCUSDT-PERP.BINANCE"


def build_node(bot: BotConfig, live: bool = False, model_dir: str = "state/model") -> TradingNode:
    instruments = PolymarketInstrumentProviderConfig(
        event_slug_builder="polybot.windows:nautilus_slug_builder",
    )
    data_clients = {
        POLYMARKET: PolymarketDataClientConfig(
            instrument_config=instruments,
            update_instruments_interval_mins=1,  # a new 5-minute market lists every 5 minutes
        ),
        "BINANCE": BinanceDataClientConfig(
            account_type=BinanceAccountType.USDT_FUTURES,
            instrument_provider=InstrumentProviderConfig(load_ids=frozenset({BTC_PERP})),
        ),
    }
    if live:
        exec_clients = {POLYMARKET: PolymarketExecClientConfig(instrument_config=instruments)}
        exec_factory = PolymarketLiveExecClientFactory
    else:
        exec_clients = {
            POLYMARKET: SandboxExecutionClientConfig(
                venue=POLYMARKET,
                starting_balances=[f"{bot.starting_balance} pUSD"],
                base_currency="pUSD",
                account_type="CASH",
                oms_type="NETTING",
            )
        }
        exec_factory = SandboxLiveExecClientFactory

    node = TradingNode(
        TradingNodeConfig(
            trader_id=TraderId("POLYBOT-001"),
            logging=LoggingConfig(log_level="INFO", log_directory="logs", log_level_file="DEBUG"),
            exec_engine=LiveExecEngineConfig(reconciliation=live),
            data_clients=data_clients,
            exec_clients=exec_clients,
        )
    )
    node.add_data_client_factory(POLYMARKET, PolymarketLiveDataClientFactory)
    node.add_data_client_factory("BINANCE", BinanceLiveDataClientFactory)
    node.add_exec_client_factory(POLYMARKET, exec_factory)

    bot.mode = "live" if live else "simulation"
    node.trader.add_strategy(
        PolyUpDownStrategy(
            PolyUpDownConfig(bot=bot.to_dict(), btc_instrument_id=BTC_PERP, data_client_id=None, model_dir=model_dir)
        )
    )
    node.build()
    return node


def run_node(bot: BotConfig, live: bool = False, model_dir: str = "state/model") -> None:
    node = build_node(bot, live, model_dir)
    try:
        node.run()
    finally:
        node.dispose()
