"""环境自检：Python 版本 / 依赖包 / git / 财经日历数据（XAUUSD 红线）。

用法（在项目目录下）：
    py check_env.py
    python check_env.py
"""
import os
import time
import platform
import subprocess
import sys
import importlib
import importlib.metadata as md

REQUIRED = ["PySide6", "pyqtgraph", "numpy", "pandas", "MetaTrader5"]


def main():
    print("=" * 46)
    print(" Python :", sys.version.split()[0], platform.architecture()[0])
    print(" 路径   :", sys.executable)
    print(" 系统   :", platform.platform())
    print("=" * 46)

    ok = True
    for name in REQUIRED:
        try:
            ver = md.version(name)
        except md.PackageNotFoundError:
            print(f"  [缺] {name:<12} 未安装")
            ok = False
            continue
        try:
            importlib.import_module(name)
            print(f"  [OK] {name:<12} {ver}")
        except Exception as e:            # 装了但 import 失败（常见：位数不对）
            print(f"  [错] {name:<12} {ver}  import 失败: {e}")
            ok = False

    try:
        r = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=10)
        print("  [OK] git         ", (r.stdout or r.stderr).strip())
    except Exception:
        print("  [缺] git          未安装（git clone 要用；ZIP 下载的副本用 deploy.py 更新，不需要 git）")

    # ---- 财经日历 / XAUUSD 红线自检 ----
    print("-" * 46)
    try:
        import chart_app as ca
        cp = ca.calendar_file_path()
        print(" 财经日历文件:", cp)
        if os.path.exists(cp):
            print("   存在；mtime:", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(cp))),
                  "大小:", os.path.getsize(cp))
        else:
            print("   [缺] 文件不存在")
        evs = ca.load_economic_calendar(cp) if os.path.exists(cp) else []
        print("   事件行数:", len(evs))
        am = ca.adapted_calendar_marks("XAUUSD")
        print("   XAUUSD 专属关键事件时刻:", len(am), "个")
        if not evs:
            print("   → 没有日历数据：请到 MT5 里运行 CalendarExport 脚本"
                  "（先 py deploy.py --mt5-calendar 把脚本装进 MQL5\\Scripts）")
        elif not am:
            print("   → 有日历数据，但没有匹配到 XAUUSD 关键事件（event_code / 事件名对不上）")
            for e in evs[:3]:
                print("      样例: currency=%r code=%r event=%r" %
                      (e.get("currency"), e.get("event_code"), e.get("event")))
        else:
            print("   → 红线数据 OK（缩放到有事件的日期就能看到红虚线）")
            import datetime as _dt
            for x, lab in am[:2]:
                print("      %s  %s" % (_dt.datetime.utcfromtimestamp(x + 7200).strftime("%Y-%m-%d %H:%M"), lab))
    except Exception as e:
        print(" 财经日历自检失败:", repr(e))

    print("=" * 46)
    if ok:
        print("环境正常，可以运行:  py chart_app.py")
    else:
        print("缺少依赖，请先执行:  py -m pip install -r requirements.txt")
        print("（注意用同一个 Python：如果上面路径不是你装包的 Python，请改用 py -3.x）")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
