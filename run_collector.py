"""数据采集入口：python run_collector.py [symbol] [data_dir]"""
import sys

from mt5bridge import TickCollector


def main():
    symbol = sys.argv[1] if len(sys.argv) > 1 else "XAUUSD"
    data_dir = sys.argv[2] if len(sys.argv) > 2 else None
    c = TickCollector(symbol=symbol, data_dir=data_dir)
    c.start()  # 阻塞运行，Ctrl+C 停止


if __name__ == "__main__":
    main()
