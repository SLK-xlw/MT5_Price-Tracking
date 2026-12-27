"""环境自检：Python 版本 / 依赖包 / git。

用法（在项目目录下）：
    py check_env.py
    python check_env.py
"""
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

    print("=" * 46)
    if ok:
        print("环境正常，可以运行:  py chart_app.py")
    else:
        print("缺少依赖，请先执行:  py -m pip install -r requirements.txt")
        print("（注意用同一个 Python：如果上面路径不是你装包的 Python，请改用 py -3.x）")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
