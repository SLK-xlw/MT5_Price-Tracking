"""SymbolManager：连接 MT5、品种列表、懒加载详情、历史/实时 tick、账户与延迟。

设计目标：看图软件按需连接——不使用时不断开，打开时才拉数据。
"""
import os
import csv
from datetime import datetime, timezone, timedelta

import MetaTrader5 as mt5

from . import session

SERVER_TZ = timezone(timedelta(hours=2))   # 交易所(服务器)时区 = UTC+2
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_ROOT = os.path.join(_PROJECT_ROOT, "tick_data")


class SymbolManager:
    """MT5 数据访问的统一入口（懒加载）。"""

    def __init__(self):
        self._connected = False

    # ---------- 连接 ----------
    def connect(self):
        self._connected = session.connect()
        return self._connected

    def disconnect(self):
        session.disconnect()
        self._connected = False

    @property
    def connected(self):
        return self._connected

    # ---------- 品种 ----------
    def list_symbols(self):
        """全部品种名列表（启动时轻量拉取）。"""
        if not self._connected:
            return []
        syms = mt5.symbols_get()
        return [s.name for s in syms] if syms else []

    def search_symbols(self, keyword):
        kw = keyword.strip().upper()
        if not kw:
            return []
        return [s for s in self.list_symbols() if kw in s]

    def symbol_info(self, name):
        """品种详情（懒加载：打开某品种时才拉）。"""
        if not self._connected:
            return None
        mt5.symbol_select(name, True)
        return mt5.symbol_info(name)

    def current_tick(self, name):
        if not self._connected:
            return None
        return mt5.symbol_info_tick(name)

    # ---------- 账户 ----------
    def account(self):
        if not self._connected:
            return None
        return mt5.account_info()

    def all_positions(self):
        """全部持仓（跨品种）。"""
        if not self._connected:
            return []
        return mt5.positions_get() or []

    def all_orders(self):
        """全部挂单（跨品种）。"""
        if not self._connected:
            return []
        return mt5.orders_get() or []

    # ---------- 历史 tick ----------
    def ticks_range(self, name, start_utc, end_utc):
        """返回 numpy 结构化数组（无数据返回 None），供向量化处理。"""
        if not self._connected:
            return None
        mt5.symbol_select(name, True)
        return mt5.copy_ticks_range(name, start_utc, end_utc, mt5.COPY_TICKS_INFO)

    def today_ticks(self, name):
        """当天历史：交易所(服务器) 00:00 到现在。

        关键：copy_ticks_range 把 datetime 的裸值当服务器时间，所以要用服务器墙钟值、
        但包成 tz-aware UTC 传入（避免本地时区二次转换），这样才拉得到完整的当天。
        """
        now = datetime.now(SERVER_TZ).replace(tzinfo=timezone.utc)   # 服务器墙钟值
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return self.ticks_range(name, start, now)

    def days_ticks(self, name, days):
        """最近 N 天的 tick（含今天，按交易所日期）。"""
        now = datetime.now(SERVER_TZ).replace(tzinfo=timezone.utc)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
        return self.ticks_range(name, start, now)

    def day_ticks(self, name, day_date):
        """拉某一天的 tick（day_date 为服务器日期 date 对象，按需补历史）。"""
        start = datetime(day_date.year, day_date.month, day_date.day, tzinfo=timezone.utc)
        end = start + timedelta(days=1)
        return self.ticks_range(name, start, end)

    def rates_range(self, name, timeframe, start_utc, end_utc):
        """K 线历史（timeframe = MetaTrader5.TIMEFRAME_M1/M5/M15…，time 同样是服务器墙钟秒）。"""
        if not self._connected:
            return None
        mt5.symbol_select(name, True)
        return mt5.copy_rates_range(name, timeframe, start_utc, end_utc)

    def new_ticks(self, name, last_ms):
        """拉取 last_ms（服务器毫秒时间戳）之后的新 tick（含区间内全部，不漏单）。"""
        if not self._connected:
            return None
        start = datetime.fromtimestamp(last_ms / 1000.0, tz=timezone.utc)
        now = datetime.now(SERVER_TZ).replace(tzinfo=timezone.utc)
        return mt5.copy_ticks_range(name, start, now, mt5.COPY_TICKS_INFO)

    # ---------- 成交历史（已平仓） ----------
    def today_deals(self, name):
        """当天已平仓的完整成交，按 position_id 配对入场/离场。

        返回 [(entry_deal, exit_deal), ...]，entry_deal.type: 0=多 1=空。
        只有同时有入场(entry=0)和离场(entry=1/3)的才算"已完成"的单子。
        """
        if not self._connected:
            return []
        now = datetime.now(SERVER_TZ).replace(tzinfo=timezone.utc)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        deals = mt5.history_deals_get(start, now)
        if not deals:
            return []
        deals = [d for d in deals if d.symbol == name]
        groups = {}
        for d in deals:
            groups.setdefault(d.position_id, []).append(d)
        out = []
        for ds in groups.values():
            entry = next((d for d in ds if d.entry == 0), None)          # DEAL_ENTRY_IN
            exit_ = next((d for d in ds if d.entry in (1, 3)), None)     # OUT / OUT_BY
            if entry is not None and exit_ is not None:
                out.append((entry, exit_))
        out.sort(key=lambda p: p[0].time)
        return out

    def today_all_deals(self):
        """当天所有已平仓的完整成交（跨品种），按 position_id 配对入场/离场。"""
        if not self._connected:
            return []
        now = datetime.now(SERVER_TZ).replace(tzinfo=timezone.utc)
        return self.deals_for_day(now.date())

    def deals_for_day(self, day):
        """某一天（服务器日期 datetime.date）跨品种的已平仓完整成交 [(entry, exit)]。"""
        if not self._connected:
            return []
        start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
        now = datetime.now(SERVER_TZ).replace(tzinfo=timezone.utc)
        end = min(start + timedelta(days=1), now)   # 今天只查到当前时刻；未来日期为空
        if end <= start:
            return []
        deals = mt5.history_deals_get(start, end)
        if not deals:
            return []
        groups = {}
        for d in deals:
            groups.setdefault(d.position_id, []).append(d)
        out = []
        for ds in groups.values():
            entry = next((d for d in ds if d.entry == 0), None)          # IN
            exit_ = next((d for d in ds if d.entry in (1, 3)), None)     # OUT / OUT_BY
            if entry is not None and exit_ is not None:
                out.append((entry, exit_))
        out.sort(key=lambda p: p[0].time)
        return out

    # ---------- 落盘 ----------
    def save_ticks(self, name, ticks, overwrite=False):
        """把 MT5 tick 落盘到 tick_data/<品种>/<品种>_YYYY-MM-DD.csv（按服务器日期分组）。

        overwrite=True 时覆盖对应文件；否则追加。
        兼容 copy_ticks_range 的 numpy void 与 symbol_info_tick 的命名元组两种类型。
        """
        if ticks is None or len(ticks) == 0:
            return

        def f(t, key):
            try:
                return t[key]
            except (TypeError, KeyError, IndexError):
                return getattr(t, key)

        groups = {}
        for t in ticks:
            m = int(f(t, "time_msc"))
            # fromtimestamp(m, utc) 即服务器墙钟（time_msc 是服务器 epoch）
            dt = datetime.fromtimestamp(m / 1000.0, tz=timezone.utc)
            groups.setdefault(dt.date().isoformat(), []).append(t)
        for date_str, ts in groups.items():
            subdir = os.path.join(DATA_ROOT, name)
            os.makedirs(subdir, exist_ok=True)
            path = os.path.join(subdir, f"{name}_{date_str}.csv")
            mode = "w" if overwrite else "a"
            new = (mode == "w") or (not os.path.exists(path)) or os.path.getsize(path) == 0
            with open(path, mode, newline="", encoding="utf-8") as fh:
                wr = csv.writer(fh)
                if new:
                    wr.writerow(["time_ms", "bid", "ask", "side"])
                for t in ts:
                    m = int(f(t, "time_msc"))
                    tod = m % 86_400_000
                    bid = round(float(f(t, "bid")), 2)
                    ask = round(float(f(t, "ask")), 2)
                    side = {2: 0, 4: 1, 6: 2}.get(int(f(t, "flags")) & 6, 2)
                    wr.writerow([tod, f"{bid:.2f}", f"{ask:.2f}", side])
