import sys
import csv
import os
import time
from collections import deque
from datetime import datetime, timezone, date
import MetaTrader5 as mt5

SYMBOL = "XAUUSD"
DATA_DIR = r"D:\VS_Code_P\mt5\tick_data"
POLL_INTERVAL = 0.2  # 秒

# 身份码: 0=BID(买方价变), 1=ASK(卖方价变), 2=双方同时变
def side_code(flags):
    return {2: 0, 4: 1, 6: 2}.get(int(flags) & 6, 2)


def main():
    os.makedirs(DATA_DIR, exist_ok=True)

    if not mt5.initialize():
        print("INIT_FAILED:", mt5.last_error(), flush=True)
        sys.exit(1)
    mt5.symbol_select(SYMBOL, True)

    # 服务器时间 = UTC + offset
    utc_now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    st = mt5.symbol_info_tick(SYMBOL)
    server_now_ms = st.time_msc if st else utc_now_ms
    offset_ms = server_now_ms - utc_now_ms

    def open_day_file(d: date):
        # 日期 + 品种写入文件名
        path = os.path.join(DATA_DIR, f"{SYMBOL}_{d.isoformat()}.csv")
        new = (not os.path.exists(path)) or os.path.getsize(path) == 0
        fh = open(path, "a", newline="", encoding="utf-8")
        wr = csv.writer(fh)
        if new:
            wr.writerow(["time_ms", "bid", "ask", "side"])
        return fh, wr, path

    cur_date = datetime.now(timezone.utc).astimezone().date()
    fh, wr, path = open_day_file(cur_date)
    print(f"START {SYMBOL} -> {path}", flush=True)
    print(f"offset(server-utc)={offset_ms} ms", flush=True)

    last_msc = server_now_ms  # 服务器毫秒（仅内部排序，不写入文件）
    # 内容去重：同一毫秒可能有多笔 tick，单靠时间戳会漏；用 (时间,买,卖,标志) 四元组去重
    recent = deque(maxlen=64)
    if st is not None:
        recent.append((int(st.time_msc), float(st.bid), float(st.ask), int(st.flags)))

    total = 0
    try:
        while True:
            st = mt5.symbol_info_tick(SYMBOL)
            server_now_ms = st.time_msc if st else last_msc
            from_dt = datetime.fromtimestamp(last_msc / 1000.0, tz=timezone.utc)
            to_dt = datetime.fromtimestamp((server_now_ms + 1000) / 1000.0, tz=timezone.utc)
            ticks = mt5.copy_ticks_range(SYMBOL, from_dt, to_dt, mt5.COPY_TICKS_INFO)

            if ticks is not None:
                for t in ticks:
                    m = int(t["time_msc"])
                    key = (m, float(t["bid"]), float(t["ask"]), int(t["flags"]))
                    if key in recent:
                        continue
                    dt_local = datetime.fromtimestamp((m - offset_ms) / 1000.0, tz=timezone.utc).astimezone()
                    if dt_local.date() != cur_date:
                        fh.close()
                        cur_date = dt_local.date()
                        fh, wr, path = open_day_file(cur_date)
                        print(f"NEW FILE -> {path}", flush=True)
                    # 时间: 当天毫秒数 0~86,399,999（纯24小时、最紧凑）
                    tod_ms = ((dt_local.hour * 60 + dt_local.minute) * 60 + dt_local.second) * 1000 + dt_local.microsecond // 1000
                    wr.writerow([tod_ms, f"{float(t['bid']):.2f}", f"{float(t['ask']):.2f}", side_code(t["flags"])])
                    recent.append(key)
                    total += 1
                    last_msc = m
                fh.flush()
                if total % 1000 == 0 and total > 0:
                    print(f"ticks={total}  file={path}", flush=True)
            time.sleep(POLL_INTERVAL)
    except KeyboardInterrupt:
        pass
    finally:
        fh.close()
        mt5.shutdown()
        print(f"STOP total={total}", flush=True)


if __name__ == "__main__":
    main()
