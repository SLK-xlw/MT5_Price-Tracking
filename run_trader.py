"""交易执行入口。

用法:
  python run_trader.py buy  0.01 [sl] [tp]        # 做多
  python run_trader.py sell 0.01 [sl] [tp]        # 做空
  python run_trader.py close <ticket>             # 平仓
  python run_trader.py closeall                   # 平全部
  python run_trader.py limit buy|sell <price> <vol> [sl] [tp]   # 限价挂单
  python run_trader.py stop  buy|sell <price> <vol> [sl] [tp]   # 止损挂单
  python run_trader.py cancel <ticket>            # 撤单
  python run_trader.py slts <ticket> <sl> <tp>    # 改止损止盈
  python run_trader.py positions / orders         # 查持仓 / 挂单
  python run_trader.py demo                       # 安全演示
"""
import sys

from mt5bridge import Trader


def _p(r):
    print(f"retcode={r.retcode} {r.retcode_text}  ok={r.ok}  deal={r.deal} order={r.order}  vol={r.volume} price={r.price}")


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return
    cmd = args[0]
    t = Trader()
    try:
        if cmd == "buy" or cmd == "sell":
            vol = float(args[1]) if len(args) > 1 else 0.01
            sl = float(args[2]) if len(args) > 2 else 0.0
            tp = float(args[3]) if len(args) > 3 else 0.0
            _p(t.buy(vol, sl, tp, cmd) if cmd == "buy" else t.sell(vol, sl, tp, cmd))
        elif cmd == "close":
            _p(t.close(int(args[1])))
        elif cmd == "closeall":
            for r in t.close_all():
                _p(r)
        elif cmd in ("limit", "stop"):
            side = args[1] if len(args) > 1 else "buy"
            price = float(args[2])
            vol = float(args[3]) if len(args) > 3 else 0.01
            sl = float(args[4]) if len(args) > 4 else 0.0
            tp = float(args[5]) if len(args) > 5 else 0.0
            if cmd == "limit":
                r = t.buy_limit(vol, price, sl, tp) if side == "buy" else t.sell_limit(vol, price, sl, tp)
            else:
                r = t.buy_stop(vol, price, sl, tp) if side == "buy" else t.sell_stop(vol, price, sl, tp)
            _p(r)
        elif cmd == "cancel":
            _p(t.cancel(int(args[1])))
        elif cmd == "slts":
            _p(t.set_sl_tp(int(args[1]), float(args[2]), float(args[3])))
        elif cmd == "positions":
            for p in t.positions():
                side = "多" if p.type == 0 else "空"
                print(f"#{p.ticket} {p.symbol} {side} {p.volume}手 开{p.price_open} 现{p.price_current} 盈亏{p.profit:.2f} sl={p.sl} tp={p.tp}")
        elif cmd == "orders":
            names = {0: "买", 1: "卖", 2: "限价买", 3: "限价卖", 4: "止损买", 5: "止损卖"}
            for o in t.orders():
                print(f"#{o.ticket} {o.symbol} {names.get(o.type, o.type)} {o.volume_current}手 @{o.price_open} sl={o.sl} tp={o.tp}")
        elif cmd == "demo":
            demo(t)
        else:
            print(__doc__)
    except Exception as e:
        print("ERROR:", e)


def demo(t: Trader):
    si = t.symbol_info()
    tick = t.tick()
    print(f"{t.symbol} exemode={si.trade_exemode} 点差={si.spread} bid={tick.bid} ask={tick.ask}")

    print("[1] 做多 0.01")
    _p(t.buy(0.01, comment="demo-long"))
    pos = t.positions()
    if pos:
        print("[2] 平多")
        _p(t.close(pos[0].ticket))

    print("[3] 做空 0.01")
    _p(t.sell(0.01, comment="demo-short"))
    pos = t.positions()
    if pos:
        print("[4] 平空")
        _p(t.close(pos[0].ticket))

    print("[5] 挂 BUY_LIMIT")
    price = round(tick.bid - 50 * si.point, si.digits)
    _p(t.buy_limit(0.01, price, round(price - 100 * si.point, si.digits), round(price + 200 * si.point, si.digits), comment="demo-pending"))
    od = t.orders()
    if od:
        print("[6] 撤单")
        _p(t.cancel(od[0].ticket))
    print("账户净值:", t.account().equity)


if __name__ == "__main__":
    main()
