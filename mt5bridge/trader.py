"""交易执行模块：市价买卖、平仓、挂单、撤单、改止损止盈。

接口见 Trader 与 OrderResult。
"""
from dataclasses import dataclass

import MetaTrader5 as mt5

from . import session

RETCODE_TEXT = {
    10004: "REQUOTE 重新报价",
    10006: "REJECT 请求被拒绝",
    10007: "CANCEL 请求已取消",
    10008: "PLACED 挂单已挂出",
    10009: "DONE 成交",
    10010: "DONE_PARTIAL 部分成交",
    10011: "ERROR 请求处理错误",
    10012: "TIMEOUT 请求超时",
    10013: "INVALID 请求无效",
    10014: "INVALID_VOLUME 手数无效",
    10015: "INVALID_PRICE 价格无效",
    10016: "INVALID_STOPS 止损止盈无效",
    10017: "TRADE_DISABLED 交易被禁止",
    10018: "MARKET_CLOSED 市场已关闭",
    10019: "NO_MONEY 资金不足",
    10020: "PRICE_CHANGED 价格已变化",
    10021: "PRICE_OFF 价格不可用",
    10022: "INVALID_EXPIRATION 过期时间无效",
    10023: "ORDER_CHANGED 订单已变化",
    10024: "TOO_MANY_REQUESTS 请求过多",
    10025: "NO_CHANGES 无变化",
    10026: "SERVER_DISABLES_AT 服务端禁止算法交易",
    10027: "CLIENT_DISABLES_AT 客户端未开「算法交易」按钮",
    10028: "LOCKED 请求被锁定",
    10029: "FROZEN 订单冻结",
    10030: "INVALID_FILL 成交类型无效",
    10031: "CONNECTION 无连接",
    10032: "ONLY_REAL 仅真实账户允许",
    10033: "LIMIT_ORDERS 挂单数量达到上限",
    10034: "LIMIT_VOLUME 成交量达到上限",
    10035: "INVALID_ORDER 订单无效",
    10036: "POSITION_CLOSED 持仓已平",
    10038: "INVALID_CLOSE_VOLUME 平仓手数无效",
    10039: "CLOSE_ORDER_EXIST 已有平仓订单",
    10040: "LIMIT_POSITIONS 持仓数量达到上限",
    10041: "REJECT_CANCEL 取消被拒绝",
    10042: "LONG_ONLY 只允许做多",
    10043: "SHORT_ONLY 只允许做空",
    10044: "CLOSE_ONLY 只允许平仓",
    10045: "FIFO_CLOSE 只允许 FIFO 平仓",
}

_DONE_CODES = {mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_DONE_PARTIAL, mt5.TRADE_RETCODE_PLACED}


@dataclass
class OrderResult:
    """下单结果（统一的返回值）。"""
    ok: bool            # 是否成功（成交/部分成交/挂单成功）
    retcode: int
    retcode_text: str
    deal: int = 0       # 成交编号
    order: int = 0      # 订单编号（挂单时有效）
    volume: float = 0.0
    price: float = 0.0
    comment: str = ""
    raw: object = None  # 原始 OrderSendResult


class Trader:
    """交易执行器（模拟盘/实盘通用）。

    用法:
        t = Trader(symbol="XAUUSD", magic=20261209, deviation=30)
        r = t.buy(0.01, sl=..., tp=...)   # 做多
        r = t.sell(0.01)                  # 做空
        r = t.close(ticket)               # 平仓
        r = t.buy_limit(0.01, price)      # 限价挂单
        r = t.cancel(ticket)              # 撤单
        pos = t.positions()               # 持仓
    """

    def __init__(self, symbol="XAUUSD", magic=20261209, deviation=30):
        self.symbol = symbol
        self.magic = magic
        self.deviation = deviation

    # ---------- 私有辅助 ----------
    def _connect(self):
        if not session.connect():
            raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")
        session.ensure_symbol(self.symbol)

    def _fill_mode(self):
        si = session.symbol_info(self.symbol)
        if si.filling_mode & 2:
            return mt5.ORDER_FILLING_IOC
        if si.filling_mode & 1:
            return mt5.ORDER_FILLING_FOK
        return mt5.ORDER_FILLING_RETURN

    def _norm_volume(self, vol):
        si = session.symbol_info(self.symbol)
        v = round(vol / si.volume_step) * si.volume_step
        return round(max(si.volume_min, min(si.volume_max, v)), 2)

    def _send(self, req):
        r = mt5.order_send(req)
        ok = r.retcode in _DONE_CODES
        return OrderResult(
            ok=ok,
            retcode=r.retcode,
            retcode_text=RETCODE_TEXT.get(r.retcode, str(r.retcode)),
            deal=getattr(r, "deal", 0),
            order=getattr(r, "order", 0),
            volume=getattr(r, "volume", 0.0),
            price=getattr(r, "price", 0.0),
            comment=getattr(r, "comment", ""),
            raw=r,
        )

    # ---------- 市价开仓 ----------
    def buy(self, volume, sl=0.0, tp=0.0, comment=""):
        """市价做多。"""
        return self.market(mt5.ORDER_TYPE_BUY, volume, sl, tp, comment)

    def sell(self, volume, sl=0.0, tp=0.0, comment=""):
        """市价做空。"""
        return self.market(mt5.ORDER_TYPE_SELL, volume, sl, tp, comment)

    def market(self, otype, volume, sl=0.0, tp=0.0, comment=""):
        self._connect()
        si = session.symbol_info(self.symbol)
        tick = session.current_tick(self.symbol)
        req = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": self.symbol,
            "volume": self._norm_volume(volume),
            "type": otype,
            "deviation": self.deviation,
            "magic": self.magic,
            "comment": comment,
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._fill_mode(),
        }
        # 请求/即时执行(exemode 0/1)需要价格；市价/交易所执行(2/3)不填
        if si.trade_exemode in (0, 1):
            req["price"] = tick.ask if otype == mt5.ORDER_TYPE_BUY else tick.bid
        if sl:
            req["sl"] = sl
        if tp:
            req["tp"] = tp
        return self._send(req)

    # ---------- 平仓 ----------
    def close(self, ticket, comment="close"):
        """平掉指定持仓（对冲账户需指定 position ticket）。"""
        self._connect()
        pos = mt5.positions_get(ticket=ticket)
        if not pos:
            return OrderResult(False, 0, "position not found")
        p = pos[0]
        otype = mt5.ORDER_TYPE_SELL if p.type == mt5.ORDER_TYPE_BUY else mt5.ORDER_TYPE_BUY
        req = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": p.symbol,
            "volume": p.volume,
            "type": otype,
            "position": ticket,
            "deviation": self.deviation,
            "magic": self.magic,
            "comment": comment,
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._fill_mode(),
        }
        return self._send(req)

    def close_all(self):
        """平掉该品种全部持仓。"""
        self._connect()
        results = []
        for p in (mt5.positions_get(symbol=self.symbol) or []):
            results.append(self.close(p.ticket))
        return results

    # ---------- 挂单 ----------
    def pending(self, otype, volume, price, sl=0.0, tp=0.0, comment=""):
        self._connect()
        req = {
            "action": mt5.TRADE_ACTION_PENDING,
            "symbol": self.symbol,
            "volume": self._norm_volume(volume),
            "type": otype,
            "price": price,
            "deviation": self.deviation,
            "magic": self.magic,
            "comment": comment,
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_RETURN,
        }
        if sl:
            req["sl"] = sl
        if tp:
            req["tp"] = tp
        chk = mt5.order_check(req)
        if chk is None or chk.retcode != 0:
            code = chk.retcode if chk else 0
            return OrderResult(False, code, RETCODE_TEXT.get(code, "check failed"))
        return self._send(req)

    def buy_limit(self, volume, price, sl=0.0, tp=0.0, comment=""):
        return self.pending(mt5.ORDER_TYPE_BUY_LIMIT, volume, price, sl, tp, comment)

    def sell_limit(self, volume, price, sl=0.0, tp=0.0, comment=""):
        return self.pending(mt5.ORDER_TYPE_SELL_LIMIT, volume, price, sl, tp, comment)

    def buy_stop(self, volume, price, sl=0.0, tp=0.0, comment=""):
        return self.pending(mt5.ORDER_TYPE_BUY_STOP, volume, price, sl, tp, comment)

    def sell_stop(self, volume, price, sl=0.0, tp=0.0, comment=""):
        return self.pending(mt5.ORDER_TYPE_SELL_STOP, volume, price, sl, tp, comment)

    # ---------- 撤单 / 改单 ----------
    def cancel(self, ticket):
        """撤销挂单。"""
        self._connect()
        return self._send({"action": mt5.TRADE_ACTION_REMOVE, "order": ticket})

    def set_sl_tp(self, ticket, sl, tp):
        """修改持仓的止损/止盈价。"""
        self._connect()
        return self._send({
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": self.symbol,
            "position": ticket,
            "sl": sl,
            "tp": tp,
        })

    def modify_pending(self, ticket, price, sl=None, tp=None):
        """修改已挂出的挂单价格（sl/tp 不传则保留原值）。"""
        self._connect()
        orders = mt5.orders_get(ticket=ticket) or []
        if not orders:
            return OrderResult(False, 0, "order not found")
        o = orders[0]
        req = {
            "action": mt5.TRADE_ACTION_MODIFY,
            "order": ticket,
            "price": float(price),
            "sl": float(o.sl if sl is None else sl),
            "tp": float(o.tp if tp is None else tp),
            "type_time": mt5.ORDER_TIME_GTC,
        }
        return self._send(req)

    # ---------- 查询 ----------
    def positions(self):
        """当前持仓列表。"""
        self._connect()
        return mt5.positions_get(symbol=self.symbol) or []

    def orders(self):
        """当前挂单列表。"""
        self._connect()
        return mt5.orders_get(symbol=self.symbol) or []

    def account(self):
        """账户信息。"""
        self._connect()
        return mt5.account_info()

    def tick(self):
        """最新 tick。"""
        self._connect()
        return mt5.symbol_info_tick(self.symbol)

    def symbol_info(self):
        """品种合约信息。"""
        self._connect()
        return mt5.symbol_info(self.symbol)
