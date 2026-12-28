"""共享会话：MT5 连接与通用查询（连接是进程级全局的，manager 与 trader 共用）"""
from datetime import datetime, timezone

import MetaTrader5 as mt5

_connected = False


def connect():
    """建立到 MT5 终端的连接（幂等，重复调用安全）。返回是否成功。

    已连上时不再重复调 mt5.initialize()——它每次要 ~20ms，会让下单后刷新/每秒的
    持仓查询白等；用 terminal_info() 快速探一下终端还在不在就行。
    """
    global _connected
    if _connected:
        try:
            if mt5.terminal_info() is not None:
                return True
        except Exception:
            pass
        _connected = False
    ok = bool(mt5.initialize())
    _connected = ok
    return ok


def disconnect():
    """断开连接。"""
    global _connected
    _connected = False
    mt5.shutdown()


def ensure_symbol(symbol):
    """把品种加入市场报价（行情/交易前需要）。"""
    return bool(mt5.symbol_select(symbol, True))


def server_offset_ms(symbol):
    """返回「服务器时间 - UTC」的毫秒差（TradeMax 约 +2 小时 = 7192xxx ms）。"""
    utc_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    t = mt5.symbol_info_tick(symbol)
    if t is None:
        return 0
    return int(t.time_msc) - utc_ms


def symbol_info(symbol):
    return mt5.symbol_info(symbol)


def account_info():
    return mt5.account_info()


def current_tick(symbol):
    return mt5.symbol_info_tick(symbol)


def is_trading_allowed():
    """终端与账户是否都允许交易。"""
    ti = mt5.terminal_info()
    ai = mt5.account_info()
    return bool(ti and ai and ti.trade_allowed and ai.trade_allowed)


def terminal_trade_allowed():
    """终端是否打开了「算法交易」开关（False 时 order_send 会被拒 10027）。"""
    ti = mt5.terminal_info()
    return bool(ti and ti.trade_allowed)
