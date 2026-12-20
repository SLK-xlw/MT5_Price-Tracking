"""从 MT5 拉取历史逐 tick，按交易所(服务器=UTC)时间分天，落盘到 tick_data/<品种>/。

用法：py backfill_ticks.py [品种] [起始日期] [结束日期]
  - 时间：time_msc 即为 UTC epoch（已验证偏移≈0），time_ms = time_msc % 86400000（UTC 当天毫秒）
  - 文件名：UTC 日期
  - 格式与采集器一致：time_ms,bid,ask,side
"""
import os
import sys
import csv
from datetime import datetime, timezone, timedelta

import MetaTrader5 as mt5

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
SYMBOL = sys.argv[1] if len(sys.argv) > 1 else "XAUUSD"
OUT_DIR = os.path.join(PROJECT_ROOT, "tick_data", SYMBOL)
START = datetime.strptime(sys.argv[2], "%Y-%m-%d").replace(tzinfo=timezone.utc) if len(sys.argv) > 2 else datetime(2026, 11, 1, tzinfo=timezone.utc)
END = datetime.strptime(sys.argv[3], "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1) if len(sys.argv) > 3 else datetime(2026, 12, 13, tzinfo=timezone.utc)


def _side(flags):
    return {2: 0, 4: 1, 6: 2}.get(int(flags) & 6, 2)


def main():
    if not mt5.initialize():
        print("MT5 初始化失败", mt5.last_error())
        return
    mt5.symbol_select(SYMBOL, True)
    os.makedirs(OUT_DIR, exist_ok=True)

    total = 0
    day = START
    while day < END:
        nxt = day + timedelta(days=1)
        ticks = mt5.copy_ticks_range(SYMBOL, day, nxt, mt5.COPY_TICKS_INFO)
        path = os.path.join(OUT_DIR, f"{SYMBOL}_{day.date().isoformat()}.csv")
        n = 0
        if ticks is not None and len(ticks):
            with open(path, "w", newline="", encoding="utf-8") as fh:
                wr = csv.writer(fh)
                wr.writerow(["time_ms", "bid", "ask", "side"])
                for t in ticks:
                    m = int(t["time_msc"])
                    tod = m % 86_400_000          # UTC 当天毫秒
                    bid = round(float(t["bid"]), 2)
                    ask = round(float(t["ask"]), 2)
                    side = _side(t["flags"])
                    wr.writerow([tod, f"{bid:.2f}", f"{ask:.2f}", side])
                    n += 1
        total += n
        print(f"{day.date()}  {n} 笔", flush=True)
        day = nxt

    mt5.shutdown()
    print(f"完成，共 {total} 笔 -> {OUT_DIR}", flush=True)


if __name__ == "__main__":
    main()
