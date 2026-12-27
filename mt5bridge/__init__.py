"""mt5bridge —— MT5 数据访问与交易执行的模块包（chart_app 用）。

- session          —— 连接 / 账户 / 行情查询
- SymbolManager    —— 品种列表、历史/实时 tick、账户与延迟（chart_app 的数据来源）
- Trader / OrderResult —— 交易执行（做多/做空/平仓/挂单/撤单/改止损止盈）

旧的逐笔采集器（TickCollector / run_collector.py / collect_ticks.py / backfill_ticks.py /
analysis/tick_data.py）已废弃移除：chart_app 现在直接用 SymbolManager 按需拉取 / 落盘 tick。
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
from .trader import OrderResult, Trader, RETCODE_TEXT

__all__ = [
    "Trader",
    "OrderResult",
    "RETCODE_TEXT",
    "connect",
    "disconnect",
    "server_offset_ms",
    "symbol_info",
    "account_info",
    "current_tick",
    "is_trading_allowed",
    "terminal_trade_allowed",
]
