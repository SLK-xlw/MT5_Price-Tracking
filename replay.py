"""历史回放：纸面交易账户 + 可回滚的回放引擎。

引擎记录用户的每一次手动操作（带时间戳），支持：
  - 向前播放：逐 tick 处理，止盈止损/挂单正常结算；
  - 拖动进度条（向前或向后）：重建账户状态到目标时刻；向后拖会"取消"目标之后的操作。
"""


class PaperPosition:
    def __init__(self, ticket, symbol, is_long, volume, price_open, sl=0.0, tp=0.0, time_open=0):
        self.ticket = ticket
        self.symbol = symbol
        self.is_long = is_long
        self.volume = volume
        self.price_open = price_open
        self.sl = sl
        self.tp = tp
        self.time_open = time_open

    def floating_profit(self, mid, contract_size):
        d = 1 if self.is_long else -1
        return d * (mid - self.price_open) * self.volume * contract_size


class PaperOrder:
    def __init__(self, ticket, symbol, is_buy, volume, price, sl=0.0, tp=0.0, is_stop=False):
        self.ticket = ticket
        self.symbol = symbol
        self.is_buy = is_buy
        self.volume = volume
        self.price = price
        self.sl = sl
        self.tp = tp
        self.is_stop = bool(is_stop)   # False=限价单(buy/sell limit)，True=止损单(buy/sell stop)


class PaperAccount:
    """纸面账户：资金、持仓、挂单、滑点、延迟、盈亏。"""

    def __init__(self, capital=10000.0, leverage=100.0, slippage=0.0, latency_ms=0, contract_size=1.0,
                 liquidation_pct=0.0):
        self.initial_capital = capital
        self.balance = capital
        self.leverage = leverage
        self.slippage = slippage
        self.latency_ms = latency_ms
        self.contract_size = contract_size
        self.liquidation_pct = liquidation_pct   # 资金保险值(%)：浮亏 ≥ 余额×该% → 强制平仓（0=不启用）
        self.liquidation_events = []             # [(time_ms, mid, 触发时浮亏)]
        self.positions = []
        self.orders = []
        self.deals = []
        self.pending_market = []
        self._ticket = 1

    # ---------- 开平仓 ----------
    def _open(self, symbol, is_long, volume, mid, sl, tp, time_ms=0):
        price = mid + self.slippage if is_long else mid - self.slippage
        t = self._ticket
        self._ticket += 1
        pos = PaperPosition(t, symbol, is_long, volume, price, sl, tp, time_ms)
        self.positions.append(pos)
        return pos

    def buy(self, symbol, volume, time_ms, sl=0.0, tp=0.0):
        self.pending_market.append({
            "time": time_ms + self.latency_ms, "symbol": symbol,
            "is_long": True, "volume": volume, "sl": sl, "tp": tp,
        })

    def sell(self, symbol, volume, time_ms, sl=0.0, tp=0.0):
        self.pending_market.append({
            "time": time_ms + self.latency_ms, "symbol": symbol,
            "is_long": False, "volume": volume, "sl": sl, "tp": tp,
        })

    def close(self, ticket, mid, time_ms=0):
        for p in self.positions:
            if p.ticket == ticket:
                exit_price = mid - self.slippage if p.is_long else mid + self.slippage
                profit = p.floating_profit(exit_price, self.contract_size)
                self.balance += profit
                self.deals.append((p, exit_price, profit, time_ms))
                self.positions.remove(p)
                return profit
        return 0.0

    def close_all(self, mid, time_ms=0):
        for p in list(self.positions):
            self.close(p.ticket, mid, time_ms)

    def close_side(self, is_long, mid, time_ms=0):
        """平掉指定方向的所有持仓（is_long=True 平多，False 平空）。"""
        total = 0.0
        for p in list(self.positions):
            if p.is_long == is_long:
                total += self.close(p.ticket, mid, time_ms)
        return total

    # ---------- 挂单 ----------
    def _pending(self, symbol, is_buy, volume, price, sl, tp, is_stop=False):
        t = self._ticket
        self._ticket += 1
        o = PaperOrder(t, symbol, is_buy, volume, price, sl, tp, is_stop)
        self.orders.append(o)
        return o

    def buy_limit(self, symbol, volume, price, sl=0.0, tp=0.0):
        return self._pending(symbol, True, volume, price, sl, tp, False)

    def sell_limit(self, symbol, volume, price, sl=0.0, tp=0.0):
        return self._pending(symbol, False, volume, price, sl, tp, False)

    def buy_stop(self, symbol, volume, price, sl=0.0, tp=0.0):
        return self._pending(symbol, True, volume, price, sl, tp, True)

    def sell_stop(self, symbol, volume, price, sl=0.0, tp=0.0):
        return self._pending(symbol, False, volume, price, sl, tp, True)

    def cancel(self, ticket):
        self.orders = [o for o in self.orders if o.ticket != ticket]

    def modify_order(self, ticket, price, sl=None, tp=None):
        """修改挂单价格（模拟）；传了 sl/tp 就一并更新（None=保留原值）。"""
        for o in self.orders:
            if o.ticket == ticket:
                o.price = price
                if sl is not None:
                    o.sl = sl
                if tp is not None:
                    o.tp = tp
                return True
        return False

    def set_sl_tp(self, ticket, sl, tp):
        for p in self.positions:
            if p.ticket == ticket:
                p.sl = sl
                p.tp = tp
                break

    # ---------- 每 tick 处理 ----------
    def on_tick(self, symbol, time_ms, bid, ask):
        """推进一个 tick：执行延迟市价单 → 触发挂单 → 触发止盈止损 → 资金保险值强平。"""
        try:
            lpct = float(self.liquidation_pct or 0.0)
        except Exception:
            lpct = 0.0
        if (not self.pending_market and not self.orders and not any(p.sl or p.tp for p in self.positions)
                and not (lpct > 0 and self.positions)):
            return []
        mid = (bid + ask) / 2.0
        events = []
        for o in list(self.pending_market):
            if o["time"] <= time_ms:
                self.pending_market.remove(o)
                pos = self._open(o["symbol"], o["is_long"], o["volume"], mid, o["sl"], o["tp"], time_ms)
                events.append(("market_filled", pos))
        for o in list(self.orders):
            if o.symbol != symbol:
                continue
            is_stop = bool(getattr(o, "is_stop", False))
            if o.is_buy:
                hit = (mid >= o.price) if is_stop else (mid <= o.price)
            else:
                hit = (mid <= o.price) if is_stop else (mid >= o.price)
            if hit:
                self.orders.remove(o)
                pos = self._open(symbol, o.is_buy, o.volume, mid, o.sl, o.tp, time_ms)
                events.append(("order_filled", pos))
        for p in list(self.positions):
            if p.symbol != symbol:
                continue
            hit_sl = p.sl > 0 and ((p.is_long and mid <= p.sl) or ((not p.is_long) and mid >= p.sl))
            hit_tp = p.tp > 0 and ((p.is_long and mid >= p.tp) or ((not p.is_long) and mid <= p.tp))
            if hit_sl or hit_tp:
                exit_price = p.sl if hit_sl else p.tp
                profit = p.floating_profit(exit_price, self.contract_size)
                self.balance += profit
                self.deals.append((p, exit_price, profit, time_ms))
                self.positions.remove(p)
                events.append(("sl" if hit_sl else "tp", p, exit_price))
        # 资金保险值：浮亏超过当前余额的 X% → 强制平仓（全部持仓）
        if lpct > 0 and self.positions:
            floating = self.floating(mid)
            if floating < 0 and (-floating) >= self.balance * lpct / 100.0:
                self.liquidation_events.append((int(time_ms), mid, floating))
                self.close_all(mid, time_ms)
                events.append(("liquidation", floating, mid))
        return events

    # ---------- 净值 / 浮盈 ----------
    def floating(self, mid):
        return sum(p.floating_profit(mid, self.contract_size) for p in self.positions)

    def equity(self, mid):
        return self.balance + self.floating(mid)

    # ---------- 预付款（按杠杆估算） ----------
    def used_margin(self, mid):
        """预付款 = Σ 手数 × 合约大小 × 现价 / 杠杆（按中间价估算，MT5 的通用公式）。"""
        try:
            lev = float(self.leverage)
        except Exception:
            lev = 1.0
        if lev <= 0:
            lev = 1.0
        total = 0.0
        for p in self.positions:
            price = float(mid) if mid else float(p.price_open)
            total += float(p.volume) * float(self.contract_size) * price / lev
        return total

    def margin_free(self, mid):
        """可用付款 = 净值 − 预付款。"""
        return self.equity(mid) - self.used_margin(mid)

    def margin_level(self, mid):
        """预付款维持率(%) = 净值 / 预付款 × 100；无持仓（预付款=0）返回 0。"""
        m = self.used_margin(mid)
        return (self.equity(mid) / m * 100.0) if m > 0 else 0.0


class ReplayEngine:
    """可回滚的回放引擎。"""

    def __init__(self, symbol, times_msc, bids, asks, make_account):
        self.symbol = symbol
        self.times_msc = times_msc
        self.bids = bids
        self.asks = asks
        self.make_account = make_account
        self.account = make_account()
        self.idx = 0
        self.user_actions = []   # [(time_ms, action_dict)]
        self.equity_history = []  # [(time_ms, equity)] 资金曲线
        m0 = (float(self.bids[0]) + float(self.asks[0])) / 2.0
        self.equity_history.append((int(self.times_msc[0]), self.account.equity(m0)))

    @property
    def n(self):
        return len(self.times_msc)

    def current_time_ms(self):
        return int(self.times_msc[self.idx])

    def current_mid(self):
        return (float(self.bids[self.idx]) + float(self.asks[self.idx])) / 2.0

    # ---------- 用户手动操作 ----------
    def _apply(self, acc, action, time_ms, mid):
        t = action["type"]
        vol = action.get("volume", 0.01)
        sl = action.get("sl", 0.0)
        tp = action.get("tp", 0.0)
        if t == "buy":
            acc.buy(self.symbol, vol, time_ms, sl, tp)
        elif t == "sell":
            acc.sell(self.symbol, vol, time_ms, sl, tp)
        elif t == "close":
            acc.close_all(mid, time_ms)
        elif t == "close_long":
            acc.close_side(True, mid, time_ms)
        elif t == "close_short":
            acc.close_side(False, mid, time_ms)
        elif t == "close_ticket":
            acc.close(action["ticket"], mid, time_ms)
        elif t == "buy_limit":
            acc.buy_limit(self.symbol, vol, action["price"], sl, tp)
        elif t == "sell_limit":
            acc.sell_limit(self.symbol, vol, action["price"], sl, tp)
        elif t == "buy_stop":
            acc.buy_stop(self.symbol, vol, action["price"], sl, tp)
        elif t == "sell_stop":
            acc.sell_stop(self.symbol, vol, action["price"], sl, tp)
        elif t == "set_sl_tp":
            acc.set_sl_tp(action["ticket"], sl, tp)
        elif t == "modify_order":
            acc.modify_order(action["ticket"], action["price"], sl=action.get("sl"), tp=action.get("tp"))
        elif t == "cancel_order":
            acc.cancel(action["ticket"])

    def add_action(self, action):
        """记录一次手动操作并立即应用到当前账户。"""
        self.user_actions.append((self.current_time_ms(), action))
        self._apply(self.account, action, self.current_time_ms(), self.current_mid())

    # ---------- 回放推进 ----------
    def advance_time(self, target_time_ms, max_steps=200000):
        """向前播放：按真实时间逐 tick 处理（检查下一个 tick 的时间，避免快进）。"""
        steps = 0
        while self.idx + 1 < self.n and int(self.times_msc[self.idx + 1]) <= target_time_ms and steps < max_steps:
            self.idx += 1
            self.account.on_tick(self.symbol, int(self.times_msc[self.idx]),
                                 float(self.bids[self.idx]), float(self.asks[self.idx]))
            mid = (float(self.bids[self.idx]) + float(self.asks[self.idx])) / 2.0
            self.equity_history.append((int(self.times_msc[self.idx]), self.account.equity(mid)))
            steps += 1
        return steps >= max_steps

    def rebuild(self, target_idx):
        """重建账户状态到 target_idx（用于拖动进度条，向前/向后都正确）。"""
        target_idx = max(0, min(target_idx, self.n - 1))
        target_time = int(self.times_msc[target_idx])
        # 向后拖：取消目标之后的操作
        self.user_actions = [(t, a) for t, a in self.user_actions if t <= target_time]
        acc = self.make_account()
        actions = sorted(self.user_actions, key=lambda a: a[0])
        ai = 0
        m0 = (float(self.bids[0]) + float(self.asks[0])) / 2.0
        self.equity_history = [(int(self.times_msc[0]), acc.equity(m0))]
        for i in range(1, target_idx + 1):
            t = int(self.times_msc[i])
            mid = (float(self.bids[i]) + float(self.asks[i])) / 2.0
            while ai < len(actions) and actions[ai][0] <= t:
                self._apply(acc, actions[ai][1], t, mid)
                ai += 1
            acc.on_tick(self.symbol, t, float(self.bids[i]), float(self.asks[i]))
            self.equity_history.append((t, acc.equity(mid)))
        self.account = acc
        self.idx = target_idx

    def seek(self, idx):
        """轻量定位（不重建账户，仅用于拖动过程中的预览）。"""
        self.idx = max(0, min(idx, self.n - 1))
