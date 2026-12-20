"""数据收集模块：逐笔 tick 采集。

职责：
1. 实时拉取 tick（copy_ticks_range，不漏 tick、同毫秒不丢）；
2. 逐条落盘 CSV（按天分文件，价格为 2 位小数）；
3. 把每条 tick 通过回调交给分析模块（实时逐条）。

接口见 TickCollector 与 Tick。
"""
import csv
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone, date, timedelta

import MetaTrader5 as mt5

from . import session

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DATA_DIR = os.path.join(_PROJECT_ROOT, "tick_data")


@dataclass
class Tick:
    """一条 tick 的完整信息（传给分析模块的实时单元）。"""
    time_ms: int      # 交易所(服务器)当天毫秒 0~86,399,999
    time_msc: int     # 服务器毫秒时间戳（跨天唯一，算频率/速度用它最准）
    bid: float        # 买价（2 位小数）
    ask: float        # 卖价（2 位小数）
    side: int         # 0=BID 变化  1=ASK 变化  2=双方同时变
    dt: datetime      # 交易所(服务器)时间（含日期，便于按小时/分钟分组）


class TickCollector:
    """tick 采集器。

    用法:
        c = TickCollector(symbol="XAUUSD", data_dir="tick_data", on_tick=handler)
        c.start()          # 阻塞运行
        # 或 c.start_in_thread() 后台运行，c.stop() 停止
    """

    def __init__(self, symbol="XAUUSD", data_dir=None, poll_interval=0.2, on_tick=None):
        self.symbol = symbol
        self.data_dir = data_dir or DEFAULT_DATA_DIR
        self.poll_interval = poll_interval
        self.on_tick = on_tick   # callable(Tick) 或 None
        self._stop = False
        self.total = 0           # 已采集条数（本进程）

    # ---------- 对外接口 ----------
    def start(self):
        """阻塞运行采集循环，直到 stop()（需在别的线程调用）或 Ctrl+C。"""
        self._stop = False
        self._run()

    def start_in_thread(self):
        """在后台守护线程里运行，立即返回线程对象；用 stop() 停止。"""
        self._stop = False
        t = threading.Thread(target=self._run, daemon=True, name="tick-collector")
        t.start()
        return t

    def stop(self):
        """请求停止采集（线程会在下一轮询退出）。"""
        self._stop = True

    # ---------- 内部实现 ----------
    def _run(self):
        if not session.connect():
            print(f"[collector] MT5 initialize failed: {mt5.last_error()}", flush=True)
            return
        session.ensure_symbol(self.symbol)
        os.makedirs(self.data_dir, exist_ok=True)

        offset_ms = session.server_offset_ms(self.symbol)
        st = session.current_tick(self.symbol)
        last_msc = int(st.time_msc) if st else int(datetime.now(timezone.utc).timestamp() * 1000)

        def _side(flags):
            return {2: 0, 4: 1, 6: 2}.get(int(flags) & 6, 2)

        def _open_day(d: date):
            subdir = os.path.join(self.data_dir, self.symbol)
            os.makedirs(subdir, exist_ok=True)
            path = os.path.join(subdir, f"{self.symbol}_{d.isoformat()}.csv")
            new = (not os.path.exists(path)) or os.path.getsize(path) == 0
            fh = open(path, "a", newline="", encoding="utf-8")
            wr = csv.writer(fh)
            if new:
                wr.writerow(["time_ms", "bid", "ask", "side"])
            return fh, wr, path

        # 交易所(服务器)当前日期：服务器时间戳 → UTC → 加服务器偏移
        _srv_now = datetime.fromtimestamp((last_msc - offset_ms) / 1000.0, tz=timezone.utc) + timedelta(milliseconds=offset_ms)
        cur_date = _srv_now.date()
        fh, wr, path = _open_day(cur_date)
        # 内容去重：同一毫秒可能有多笔，用 (时间,买,卖,标志) 四元组去重
        recent = deque(maxlen=64)
        if st is not None:
            recent.append((int(st.time_msc), float(st.bid), float(st.ask), int(st.flags)))

        print(f"[collector] start {self.symbol} -> {path}", flush=True)
        try:
            while not self._stop:
                st = session.current_tick(self.symbol)
                server_now_ms = int(st.time_msc) if st else last_msc
                from_dt = datetime.fromtimestamp(last_msc / 1000.0, tz=timezone.utc)
                to_dt = datetime.fromtimestamp((server_now_ms + 1000) / 1000.0, tz=timezone.utc)
                ticks = mt5.copy_ticks_range(self.symbol, from_dt, to_dt, mt5.COPY_TICKS_INFO)

                if ticks is not None:
                    for t in ticks:
                        m = int(t["time_msc"])
                        key = (m, float(t["bid"]), float(t["ask"]), int(t["flags"]))
                        if key in recent:
                            continue
                        dt_server = datetime.fromtimestamp((m - offset_ms) / 1000.0, tz=timezone.utc) + timedelta(milliseconds=offset_ms)
                        if dt_server.date() != cur_date:
                            fh.close()
                            cur_date = dt_server.date()
                            fh, wr, path = _open_day(cur_date)
                            print(f"[collector] new file -> {path}", flush=True)
                        tod = m % 86_400_000   # 交易所(服务器)当天毫秒 0~86,399,999
                        bid = round(float(t["bid"]), 2)
                        ask = round(float(t["ask"]), 2)
                        side = _side(t["flags"])
                        wr.writerow([tod, f"{bid:.2f}", f"{ask:.2f}", side])
                        recent.append(key)
                        self.total += 1
                        last_msc = m
                        if self.on_tick is not None:
                            self.on_tick(Tick(tod, m, bid, ask, side, dt_server))
                    fh.flush()
                time.sleep(self.poll_interval)
        except KeyboardInterrupt:
            pass
        finally:
            fh.close()
            print(f"[collector] stop total={self.total}", flush=True)
