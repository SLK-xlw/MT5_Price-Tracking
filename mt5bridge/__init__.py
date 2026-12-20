"""mt5bridge —— MT5 数据采集与交易执行的独立模块包

对外暴露两个稳定接口，中间的分析模块只依赖这两个接口：

- TickCollector / Tick   —— 数据收集（逐笔 tick 采集 + 落盘 CSV + 实时回调）
- Trader / OrderResult   —— 交易执行（做多/做空/平仓/挂单/撤单/改止损止盈）
"""
from .session import (
    connect,
    disconnect,
    server_offset_ms,
    symbol_info,
    account_info,
    current_tick,
    is_trading_allowed,
    terminal_trade_allowed,
)
from .collector import Tick, TickCollector, DEFAULT_DATA_DIR
from .trader import OrderResult, Trader, RETCODE_TEXT

__all__ = [
    "Tick",
    "TickCollector",
    "Trader",
    "OrderResult",
    "RETCODE_TEXT",
    "DEFAULT_DATA_DIR",
    "connect",
    "disconnect",
    "server_offset_ms",
    "symbol_info",
    "account_info",
    "current_tick",
    "is_trading_allowed",
    "terminal_trade_allowed",
]
