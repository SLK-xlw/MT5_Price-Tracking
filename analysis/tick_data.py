"""逐 tick 数据加载器：读取 tick_data/<品种>/<品种>_YYYY-MM-DD.csv，重建 datetime 与 mid。

目录结构（按品种分类）：
    tick_data/
      XAUUSD/
        XAUUSD_2026-11-02.csv
      BTCUSD/
        ...

CSV 格式：time_ms,bid,ask,side
  time_ms = 交易所(UTC)当天毫秒 0~86,399,999（文件名带日期）
  mid = (bid + ask) / 2
时区：UTC（交易所/服务器时间）
"""
import os
import glob
from datetime import datetime, timezone, timedelta

import pandas as pd

TZ = timezone(timedelta(hours=2))  # 交易所(服务器)时间 = UTC+2


def data_dir(root=None, symbol=None):
    d = os.path.join(root or "", "tick_data")
    if symbol:
        d = os.path.join(d, symbol)
    return d


def list_files(root=None, symbol="XAUUSD"):
    d = data_dir(root, symbol)
    return sorted(glob.glob(os.path.join(d, f"{symbol}_*.csv")))


def load_ticks(root=None, symbol="XAUUSD", dates=None, drop_dup=True):
    """加载指定品种（可选日期）的 tick CSV，返回按时间排序的 DataFrame。

    列：dt(datetime, UTC), bid, ask, mid, side
    """
    files = list_files(root, symbol)
    frames = []
    for f in files:
        name = os.path.basename(f)
        date_str = name.split("_")[1].split(".")[0]
        if dates is not None and date_str not in dates:
            continue
        df = pd.read_csv(f)
        if len(df) == 0:
            continue
        d = datetime.strptime(date_str, "%Y-%m-%d").date()
        base = datetime(d.year, d.month, d.day, tzinfo=TZ)
        df["dt"] = base + pd.to_timedelta(df["time_ms"], unit="ms")
        df["mid"] = (df["bid"] + df["ask"]) / 2.0
        frames.append(df[["dt", "bid", "ask", "mid", "side"]])
    if not frames:
        return pd.DataFrame(columns=["dt", "bid", "ask", "mid", "side"])
    out = pd.concat(frames, ignore_index=True).sort_values("dt").reset_index(drop=True)
    if drop_dup:
        out = out.drop_duplicates(subset=["dt", "bid", "ask"]).reset_index(drop=True)
    return out


if __name__ == "__main__":
    t = load_ticks(symbol="XAUUSD")
    print(f"总 tick 数: {len(t)}")
    print(f"时间范围: {t['dt'].min()}  ~  {t['dt'].max()}")
    print(f"mid 范围: {t['mid'].min():.2f}  ~  {t['mid'].max():.2f}")
    print(f"价差: {(t['ask']-t['bid']).mean():.2f}（平均点差 {(t['ask']-t['bid']).mean()*100:.0f} 点）")
    print("\n每日 tick 数:")
    print(t.groupby(t["dt"].dt.date).size().to_string())
