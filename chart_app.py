"""PC 看图软件（PySide6 + pyqtgraph）：纯价格路径，多品种 MDI 子窗口，缩放/平移/滚轮内置。

布局：
  题头（工具栏）：账户信息 + 连接状态 + 手数 + 重连按钮
  左侧（QDockWidget）：交易品种（搜索/收藏）｜盈亏图表（当天/模拟）——两个独立 dock，可关可拖
  中央（QMdiArea）：每个品种一个独立子窗口，可拖拽/缩放/平铺
  底部（QDockWidget）：订单（当前/历史/预警）｜回放（独立 dock，与订单同级、底部标签可切）
数据流：打开时拉当天历史 + 每 500ms 轮询追加实时 tick（边展示边落盘）
"""
import sys
import os
import json
import csv
import re
import time
import math
import queue
import subprocess
import threading
from datetime import datetime, timezone, timedelta

import numpy as np

from PySide6.QtCore import Qt, QTimer, QRectF, QByteArray, Signal, QDate, QPointF, QEvent, QPoint, QUrl, QObject
from PySide6.QtGui import QShortcut, QKeySequence, QColor, QPainter, QPen, QPolygonF, QCursor, QDesktopServices, QBrush, QPainterPath
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QLineEdit,
    QListWidget, QPushButton, QMdiArea, QMdiSubWindow, QDockWidget, QToolBar,
    QSizePolicy, QMenu, QMenuBar, QTableWidget, QTableWidgetItem, QHeaderView,
    QDoubleSpinBox, QTabWidget, QSpinBox, QComboBox, QSlider, QStyleOptionSlider, QStyle, QCheckBox, QDateEdit,
    QGraphicsRectItem, QGraphicsItem, QGraphicsView, QTabBar, QMessageBox, QColorDialog,
    QDialog, QFormLayout, QDialogButtonBox, QKeySequenceEdit, QFrame, QAbstractItemView,
)
import pyqtgraph as pg

from mt5bridge.manager import SymbolManager
from mt5bridge.trader import Trader
from mt5bridge import session
from replay import PaperAccount, ReplayEngine

POLL_MS = 100
REPLAY_FRAME_MS = 33     # 回放界面刷新约 30fps；引擎按墙上时间逐帧增量推进（不按总耗时追帧）
REPLAY_MAX_STEP_MS = 66  # 回放单帧最多推进约 2 帧的墙上时间：卡顿时宁可稍慢，也不“追帧”瞬间跳到后面的时间段
STATUS_MS = 3000
SERVER_OFFSET_MS = 2 * 3600 * 1000   # 服务器时区偏移（UTC+2）：time_msc 比真实 UTC 快 2 小时
DEFAULT_VOLUME = 0.01                 # 执行手数
DEFAULT_VIEW_SECONDS = 3600           # 默认视图：最近 1 小时
INITIAL_DAYS = 1                      # 打开时先加载最近 1 天（tick，仅当天）
HIST_LOD_SPANS = (2 * 3600, 8 * 3600, 3 * 86400)   # 历史 LOD：≤2h→tick 价格路径(0)；≤8h→M1(1)；≤3天→M5(2)；否则 M15(3)
HIST_LOD_TF = {1: 1, 2: 5, 3: 15}                 # MetaTrader5 TIMEFRAME_M1 / M5 / M15
GAP_MIN_SEC = 1800                                # 空档合并：相邻数据间隔 > 30 分钟 → 视为休市/休盘空档
GAP_KEEP_SEC = 600                                # 合并后该空档只保留 10 分钟的显示宽度
EQUITY_WINDOW = 3600                  # 资金曲线副图跟随窗口：最近 1 小时
LAYOUT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chart_layout.json")
REPO_DIR = os.path.dirname(os.path.abspath(__file__))


# ---------- 检查 / 拉取 git 更新（后台线程里跑，不卡界面） ----------
def _find_git():
    """找 git.exe：先在 PATH 里找，再试常见安装位置（PATH 没刷新时也能用）。"""
    import shutil
    exe = shutil.which("git")
    if exe:
        return exe
    cands = [
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Git", "cmd", "git.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Git", "cmd", "git.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Git", "cmd", "git.exe"),
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Git", "bin", "git.exe"),
    ]
    for p in cands:
        if p and os.path.isfile(p):
            return p
    return None


def _git_run(args, timeout=30):
    """在程序目录执行 git 命令 → (returncode, stdout, stderr)。"""
    git = _find_git()
    if git is None:
        return -2, "", "GIT_NOT_FOUND"
    try:
        r = subprocess.run(
            [git, "-C", REPO_DIR] + args,
            capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as e:
        return -1, "", str(e)


def _git_update_ready():
    """这个目录能不能走 git 更新：有 .git 且 git 可用。"""
    if _find_git() is None:
        return False
    if not os.path.isdir(os.path.join(REPO_DIR, ".git")):
        return False
    rc, out, err = _git_run(["rev-parse", "--is-inside-work-tree"])
    return rc == 0 and out == "true"


def _zip_update_check_worker():
    """ZIP 下载的副本（没有 .git）：用独立更新器 deploy.py 检查 GitHub/ZIP 有没有新版。"""
    try:
        import deploy as _deployer
    except Exception as e:
        return "error", f"ZIP 版更新器 deploy.py 不可用：{e}"
    try:
        return _deployer.check_for_update(REPO_DIR)
    except Exception as e:
        return "error", f"检查更新失败：{e}"


def _update_check_worker():
    """检查远端有没有新提交/新版 → (state, msg)；state: available / none / error"""
    if not _git_update_ready():
        # 不是 git 仓库（ZIP 下载）或没装 git → 走 ZIP 更新器（不需要 git）
        return _zip_update_check_worker()
    rc, out, err = _git_run(["fetch", "--quiet"], timeout=30)
    if rc != 0:
        return "error", err or "git fetch 失败（网络不通？）"
    rc, out, err = _git_run(["rev-list", "--count", "HEAD..origin/main"])
    if rc != 0:
        return "error", err or "没有 origin/main 分支"
    try:
        n = int(out or "0")
    except ValueError:
        n = 0
    if n > 0:
        return "available", f"有新的更新（远端多 {n} 个提交）"
    return "none", "已是最新版本"


def _update_pull_worker():
    """拉取最新代码 → (state, msg)。ZIP 副本（没有 .git）走 deploy.py 的 ZIP 更新。"""
    if _git_update_ready():
        rc, out, err = _git_run(["pull", "--ff-only"], timeout=60)
        if rc == 0:
            return "pulled", out or "已更新"
        return "error", (err or out or "git pull 失败")[-300:]
    try:
        import deploy as _deployer
        return _deployer.apply_update(REPO_DIR)
    except Exception as e:
        return "error", f"ZIP 更新失败：{e}"


# ---------- 后台 MT5 操作队列：下单/撤单/改单等阻塞调用不卡界面 ----------
class _Mt5Bg(QObject):
    """串行后台线程跑 MT5 的阻塞调用；结果回主线程调用回调 cb(result, error)。"""
    _done = Signal(object)

    def __init__(self):
        super().__init__()
        self._q = queue.Queue()
        self._done.connect(self._handle)
        threading.Thread(target=self._loop, daemon=True, name="mt5-bg").start()

    def submit(self, fn, cb=None):
        self._q.put((fn, cb))

    def _loop(self):
        while True:
            fn, cb = self._q.get()
            try:
                res = fn()
                err = None
            except Exception as e:
                res = None
                err = e
            try:
                self._done.emit((cb, res, err))
            except Exception:
                pass

    def _handle(self, payload):
        cb, res, err = payload
        if cb is None:
            return
        try:
            cb(res, err)
        except Exception:
            pass


_mt5_bg = None


def mt5_background():
    """全局唯一的 MT5 后台线程队列（在 GUI 线程里首次创建）。"""
    global _mt5_bg
    if _mt5_bg is None:
        _mt5_bg = _Mt5Bg()
    return _mt5_bg


# ---------- 经济日历（数据由 MT5 的 CalendarExport.mq5 导出，时间为交易服务器时间） ----------
CALENDAR_FILE_NAME = "economic_calendar.tsv"
CAL_IMPORTANCE_TEXT = {0: "无", 1: "低", 2: "中", 3: "高"}


def calendar_file_path():
    """MT5 的 Common\\Files 目录下的日历导出文件（CalendarExport.mq5 写在这里）。"""
    appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(appdata, "MetaQuotes", "Terminal", "Common", "Files", CALENDAR_FILE_NAME)


def load_economic_calendar(path=None):
    """读 CalendarExport.mq5 导出的 TSV（UTF-16）→ list[dict]（按时间升序）。"""
    try:
        path = path or calendar_file_path()
        if not os.path.exists(path):
            return []
        try:
            f = open(path, "r", encoding="utf-16", errors="replace")
        except Exception:
            f = open(path, "r", encoding="utf-8", errors="replace")
        with f:
            rows = list(csv.DictReader(f, delimiter="\t"))
        out = []
        for r in rows:
            try:
                ms = int(float((r.get("epoch_ms") or "0").strip()))
            except Exception:
                continue
            if ms <= 0:
                continue
            try:
                imp = int(float(r.get("importance") or 0))
            except Exception:
                imp = 0
            out.append({
                "epoch_ms": ms,
                "currency": (r.get("currency") or "").strip(),
                "country": (r.get("country") or "").strip(),
                "importance": imp,
                "event": (r.get("event") or "").strip(),
                "actual": (r.get("actual") or "").strip(),
                "forecast": (r.get("forecast") or "").strip(),
                "previous": (r.get("previous") or "").strip(),
                "event_id": (r.get("event_id") or "").strip(),
                "source_url": (r.get("source_url") or "").strip(),
                "event_code": (r.get("event_code") or "").strip(),
                "unit": (r.get("unit") or "").strip(),
                "multiplier": (r.get("multiplier") or "").strip(),
                "digits": (r.get("digits") or "").strip(),
                "currency_symbol": (r.get("currency_symbol") or "").strip(),
            })
        out.sort(key=lambda e: e["epoch_ms"])
        return out
    except Exception:
        return []


CAL_MULTIPLIER_SUFFIX = {
    "CALENDAR_MULTIPLIER_THOUSANDS": "K",
    "CALENDAR_MULTIPLIER_MILLIONS": "M",
    "CALENDAR_MULTIPLIER_BILLIONS": "B",
    "CALENDAR_MULTIPLIER_TRILLIONS": "T",
}
CAL_UNIT_WORDS = {
    "CALENDAR_UNIT_HOUR": "h",
    "CALENDAR_UNIT_JOB": "jobs",
    "CALENDAR_UNIT_RIG": "rigs",
    "CALENDAR_UNIT_PEOPLE": "people",
    "CALENDAR_UNIT_MORTGAGE": "mortgages",
    "CALENDAR_UNIT_VOTE": "votes",
    "CALENDAR_UNIT_BARREL": "barrels",
    "CALENDAR_UNIT_CUBICFEET": "cubic feet",
    "CALENDAR_UNIT_POSITION": "positions",
    "CALENDAR_UNIT_BUILDING": "buildings",
}


def format_calendar_value(raw, ev):
    """把 MT5 日历的 long 原始值（数值×1e6）按 MT5 的展示方式格式化。

    MT5 原生日历：按 digits 保留小数 + unit 单位（%、货币符号…）+ multiplier（K/M/B/T 数量级）。
    """
    s = ("" if raw is None else str(raw)).strip()
    if not s:
        return ""
    meta = (ev.get("unit") or "") or (ev.get("multiplier") or "") or (ev.get("digits") or "")
    if not meta:
        return s            # 旧版导出（没带单位元数据）：退回原始整数
    try:
        n = int(float(s))
    except Exception:
        return s
    v = n / 1_000_000.0        # MqlCalendarValue 里的 actual/forecast/prev 都是 数值×1e6
    suf = CAL_MULTIPLIER_SUFFIX.get(ev.get("multiplier") or "", "")
    try:
        digits = max(0, min(8, int(float(ev.get("digits") or 0))))
    except Exception:
        digits = 2
    txt = f"{v:.{digits}f}"
    if suf:
        txt += " " + suf
    unit = ev.get("unit") or ""
    if unit == "CALENDAR_UNIT_PERCENT":
        txt += "%"
    elif unit == "CALENDAR_UNIT_USD":
        txt = "$" + txt
    elif unit == "CALENDAR_UNIT_CURRENCY":
        sym = ev.get("currency_symbol") or ""
        if sym:
            txt = sym + txt
        elif ev.get("currency"):
            txt = ev["currency"] + " " + txt
    elif unit in CAL_UNIT_WORDS:
        txt += " " + CAL_UNIT_WORDS[unit]
    return txt


# ---------- 财经日历「专属」适配：XAUUSD 的关键波动消息 ----------
# 来源：2026 全年 M5 回测（事件 [t-15min, t+15min] 的振幅/ tick 频率 vs 无事件同时段基线）：
#   30 分钟振幅 ≥ 2× 全年中位（23.4 美元）的概率 ≥ 20% 的事件组。
# 事件组（同一时刻会同时出多条）：非农就业 / CPI / PPI / ISM 制造业 / FOMC / JOLTS / ADP / 零售销售 / 初请失业金。
# 匹配：event_code 或「规范化后的中文事件名」(去空格+小写后完全相同) —— 防名字对不上。
CAL_ADAPT = {
    "XAUUSD": {
        "currency": "USD",
        "groups": [
            {"label": "非农就业",
             "codes": ("nonfarm-payrolls", "private-nonfarm-payrolls", "unemployment-rate",
                       "u6-unemployment-rate", "average-hourly-earnings-mm", "average-hourly-earnings-yy",
                       "government-payrolls", "manufacturing-payrolls",
                       "labor-force-participation-rate", "average-weekly-hours"),
             "names": ("U6 失业率", "制造业就业人口", "参与率", "周平均工时", "失业率",
                       "平均时薪年率 y/y", "平均时薪月率 m/m", "政府就业人口",
                       "私人非农就业人口", "非农就业人口")},
            {"label": "CPI",
             "codes": ("consumer-price-index-mm", "consumer-price-index-yy",
                       "consumer-price-index-ex-food-energy-mm", "consumer-price-index-ex-food-energy-yy",
                       "consumer-price-index-nsa-mm", "consumer-price-index-ex-food-energy-nsa-mm",
                       "consumer-price-index", "consumer-price-index-ex-food-energy-nsa"),
             "names": ("CPI", "CPI n.s.a. 月率m/m", "CPI 年率y/y", "CPI 月率m/m",
                       "核心CPI n.s.a.", "核心CPI n.s.a. 月率m/m", "核心CPI年率 y/y", "核心CPI月率 m/m")},
            {"label": "PPI",
             "codes": ("producer-price-index-mm", "producer-price-index-ex-food-energy-mm",
                       "producer-price-index-yy", "producer-price-index-ex-food-energy-yy"),
             "names": ("PPI月率m/m", "核心生产者物价指数(PPI)年率 y/y",
                       "核心生产者物价指数(PPI)月率 m/m", "生产者物价指数（PPI）年率y/y")},
            {"label": "ISM 制造业PMI",
             "codes": ("ism-manufacturing-pmi", "ism-prices-paid",
                       "ism-manufacturing-employment", "ism-manufacturing-new-orders"),
             "names": ("ISM 制造业PMI", "ISM 制造业价格支付", "ISM 制造业就业指数", "ISM 制造业新订单")},
            {"label": "FOMC",
             "codes": ("fed-interest-rate-decision", "fomc-meeting-statement", "fomc-press-conference"),
             "names": ("FOMC 会议声明", "美联储利率决议", "联邦公开市场委员会(FOMC)新闻发布会")},
            {"label": "JOLTS", "codes": ("jolts-job-openings",), "names": ("JOLTS 职位空缺",)},
            {"label": "ADP", "codes": ("adp-nonfarm-employment-change",), "names": ("ADP非农就业变化",)},
            {"label": "零售销售",
             "codes": ("retail-sales-mm", "retail-sales-ex-autos-mm", "retail-control-mm",
                       "retail-sales-ex-autos-gas-mm", "retail-sales-yy"),
             "names": ("核心零售销售指数月率 m/m", "零售管理月率m/m", "零售销售指数月率 m/m",
                       "零售销售额年率 y/y", "零售销售（不包括汽车和天然气）月率m/m")},
            {"label": "初请失业金",
             "codes": ("initial-jobless-claims", "continuing-jobless-claims",
                       "initial-jobless-claims-4-week-average"),
             "names": ("4周初领失业金平均人数", "初领失业金人数", "续领失业金人数")},
        ],
    },
}


def _norm_cal_name(s):
    return re.sub(r"\s+", "", str(s or "")).lower()


def calendar_adapt_label(ev, profile):
    """该事件是否属于 profile 的「专属」关键波动消息 → 返回分组简称；不适配返回 None。"""
    prof = CAL_ADAPT.get(profile or "")
    if not prof:
        return None
    if (ev.get("currency") or "") != prof["currency"]:
        return None
    code = (ev.get("event_code") or "").strip()
    nm = _norm_cal_name(ev.get("event"))
    for g in prof["groups"]:
        if code and code in g["codes"]:
            return g["label"]
        for n in g["names"]:
            if nm == _norm_cal_name(n):
                return g["label"]
    return None


_CAL_CACHE = {"mtime": None, "events": None}


def calendar_events_cached():
    """日历 TSV（按文件 mtime 缓存；财经日历表格 & 图表上的消息标线共用）。"""
    try:
        p = calendar_file_path()
        mt = os.path.getmtime(p) if os.path.exists(p) else None
        if _CAL_CACHE["events"] is None or _CAL_CACHE["mtime"] != mt:
            _CAL_CACHE["events"] = load_economic_calendar(p) if mt is not None else []
            _CAL_CACHE["mtime"] = mt
            _ADAPT_MARKS_CACHE.clear()
        return _CAL_CACHE["events"] or []
    except Exception:
        return []


_ADAPT_MARKS_CACHE = {}


def adapted_calendar_marks(profile):
    """profile 的专属关键消息 → [(x 秒, 分组简称)]；同一时刻多条合并成一条。"""
    key = (profile, _CAL_CACHE.get("mtime"))
    if key in _ADAPT_MARKS_CACHE:
        return _ADAPT_MARKS_CACHE[key]
    out = {}
    for e in calendar_events_cached():
        lab = calendar_adapt_label(e, profile)
        if not lab:
            continue
        x = (int(e["epoch_ms"]) - SERVER_OFFSET_MS) / 1000.0
        if x not in out:
            out[x] = lab
    res = sorted(out.items())
    _ADAPT_MARKS_CACHE[key] = res
    return res


def time_display_offset_sec(mode):
    """显示钟 = 真实 UTC + offset：server=UTC+2(服务器)，local=GMT+8。"""
    return 8 * 3600 if mode == "local" else 2 * 3600


def pg_utc_offset(mode):
    """给 pyqtgraph DateAxisItem.utcOffset 用：0.14 的符号是反的（UTC+2 要传 -7200，实测）。"""
    return -time_display_offset_sec(mode)


pg.setConfigOptions(antialias=True, background="k", foreground="w")

DARK_QSS = """
QMainWindow, QMdiArea, QDockWidget, QWidget { background-color: #0d0d0d; color: #e0e0e0; }
QToolBar { background-color: #1a1a1a; border: none; spacing: 6px; }
QLabel { color: #e0e0e0; }
QLineEdit { background-color: #1e1e1e; color: #e0e0e0; border: 1px solid #333; padding: 4px; }
QListWidget { background-color: #141414; color: #e0e0e0; border: 1px solid #2a2a2a; }
QPushButton { background-color: #2a2a2a; color: #e0e0e0; border: none; padding: 5px 14px; }
QPushButton:hover { background-color: #3a3a3a; }
QTableWidget { gridline-color: #888888; }
/* 主窗口分隔条（拖拽调整 dock / 窗口大小的边界，更明显） */
QMainWindow::separator { background-color: #3a3a3a; width: 5px; height: 5px; }
QMainWindow::separator:hover { background-color: #4da6ff; }
QDockWidget::title { background-color: #1a1a1a; border-bottom: 1px solid #333333; padding: 4px 8px; }
/* MDI 浏览器式标签页 */
QTabBar { background-color: #141414; }
QTabBar::tab { background-color: #1a1a1a; color: #9e9e9e; padding: 6px 14px; margin-right: 2px;
               border: 1px solid #2c2c2c; border-bottom: none;
               border-top-left-radius: 4px; border-top-right-radius: 4px; }
QTabBar::tab:selected { background-color: #2b2b2b; color: #ffffff; border-top: 2px solid #4da6ff; }
QTabBar::tab:hover { background-color: #333333; }
QTabWidget::pane { border: 1px solid #333333; }
"""


# ---------- 可自定义的快捷键：(key, 显示名, 默认键)；可在「个性化 → 快捷键设定…」里改 ----------
SHORTCUT_DEFS = [
    ("long", "做多", "W"),
    ("short", "做空", "S"),
    ("close_long", "全部多平（当前品种）", "A"),
    ("close_short", "全部空平（当前品种）", "D"),
    ("pending_buy", "按鼠标价挂多单（上方=买入止损 / 下方=买入限价）", "Alt+W"),
    ("pending_sell", "按鼠标价挂空单（下方=卖出止损 / 上方=卖出限价）", "Alt+S"),
    ("cancel_buy_orders", "撤销全部多单挂单（当前品种）", "Alt+A"),
    ("cancel_sell_orders", "撤销全部空单挂单（当前品种）", "Alt+D"),
    ("vol_double", "手数 ×2", "Q"),
    ("vol_half", "手数 ÷2", "E"),
    ("play_pause", "回放 播放/暂停", "P"),
    ("step_back", "回放 后退一步", "Left"),
    ("step_fwd", "回放 前进一步", "Right"),
]


class DragZoomDateAxis(pg.DateAxisItem):
    """时间轴：左键左右拖动 = 横向缩放（左拉宽/右拉窄）。

    还支持「时间空档压缩」：x 是压缩后的显示坐标时，用 _ct/_ut 把刻度位置映射回真实时间；
    _ut_fn 为 None 时行为和原 DateAxisItem 完全一样。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._ct_fn = None
        self._ut_fn = None

    def tickValues(self, minVal, maxVal, size):
        if getattr(self, "_ut_fn", None) is None:
            return super().tickValues(minVal, maxVal, size)
        try:
            rmin = float(self._ut_fn(minVal))
            rmax = float(self._ut_fn(maxVal))
            if rmax <= rmin:
                return super().tickValues(minVal, maxVal, size)
            density = (rmax - rmin) / max(float(size), 1.0)
            self.setZoomLevelForDensity(density)
            vals = self.zoomLevel.tickValues(rmin, rmax, minSpc=self.minSpacing)
            out = []
            min_gap = abs(float(maxVal) - float(minVal)) * 0.02
            for spacing, arr in vals:
                arr = np.asarray(arr, dtype=np.float64)
                disp = np.asarray(self._ct_fn(arr), dtype=np.float64)
                m = (disp >= minVal) & (disp <= maxVal)
                arr = arr[m]
                disp = disp[m]
                if len(disp) > 1 and min_gap > 0:
                    # 空档压缩后，落在空档里的日期刻度会挤在一起 → 按显示间距贪心去重；
                    # 同簇里若后面那个是「恢复交易」后的刻度（后一秒斜率≈1）→ 用它替换前一个。
                    kept_x = [float(disp[0])]
                    kept_r = [float(arr[0])]
                    for i in range(1, len(disp)):
                        v = float(disp[i])
                        if v - kept_x[-1] >= min_gap:
                            kept_x.append(v)
                            kept_r.append(float(arr[i]))
                        else:
                            try:
                                s_now = abs(float(self._ct_fn(np.asarray([arr[i] + 1.0]))[0]) - v - 1.0)
                                s_prev = abs(float(self._ct_fn(np.asarray([kept_r[-1] + 1.0]))[0]) - kept_x[-1] - 1.0)
                                if s_now < 0.05 and s_prev >= 0.05:
                                    kept_x[-1] = v
                                    kept_r[-1] = float(arr[i])
                            except Exception:
                                pass
                    disp = np.asarray(kept_x, dtype=np.float64)
                out.append((spacing, disp.tolist()))
            return out
        except Exception:
            return super().tickValues(minVal, maxVal, size)

    def tickStrings(self, values, scale, spacing):
        if getattr(self, "_ut_fn", None) is None:
            return super().tickStrings(values, scale, spacing)
        try:
            rv = np.asarray(self._ut_fn(np.asarray(values, dtype=np.float64)), dtype=np.float64)
            # 压缩坐标反算回真实时间会带 <1 秒的浮点误差（22:00 → 21:59:59.999），
            # 直接格式化会把日期显示成前一天。刻度本来就是整秒，四舍五入回去。
            rv = np.rint(rv)
            return super().tickStrings(rv, scale, spacing)
        except Exception:
            return super().tickStrings(values, scale, spacing)

    def mouseDragEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            vb = self.linkedView()
            if vb is not None:
                dx = ev.pos().x() - ev.lastPos().x()
                if dx != 0:
                    factor = 1.0 + dx * 0.005
                    vb.scaleBy(s=(factor, 1.0))
                    try:
                        vb.disableAutoRange()   # 手动缩放后别再被自动范围拉回去（盈亏图表每秒刷新）
                    except Exception:
                        pass
                    ev.accept()
                    return
        super().mouseDragEvent(ev)

    def mouseDoubleClickEvent(self, ev):
        """（可选）双击坐标轴 → 恢复自动缩放（盈亏图表打开了这个开关）。"""
        if getattr(self, "double_click_resets_auto", False) and ev.button() == Qt.LeftButton:
            vb = self.linkedView()
            if vb is not None:
                try:
                    vb.enableAutoRange(axis="xy", enable=True)
                except Exception:
                    pass
                ev.accept()
                return
        super().mouseDoubleClickEvent(ev)


class DragZoomPriceAxis(pg.AxisItem):
    """价格轴：左键上下拖动 = 纵向缩放（上拉长/下拉短）。"""

    def mouseDragEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            vb = self.linkedView()
            if vb is not None:
                dy = ev.pos().y() - ev.lastPos().y()
                if dy != 0:
                    factor = 1.0 + dy * 0.005
                    vb.scaleBy(s=(1.0, factor))
                    try:
                        vb.disableAutoRange()   # 手动缩放后别再被自动范围拉回去
                    except Exception:
                        pass
                    ev.accept()
                    return
        super().mouseDragEvent(ev)

    def mouseDoubleClickEvent(self, ev):
        """（可选）双击坐标轴 → 恢复自动缩放。"""
        if getattr(self, "double_click_resets_auto", False) and ev.button() == Qt.LeftButton:
            vb = self.linkedView()
            if vb is not None:
                try:
                    vb.enableAutoRange(axis="xy", enable=True)
                except Exception:
                    pass
                ev.accept()
                return
        super().mouseDoubleClickEvent(ev)


class CornerHandle(QGraphicsRectItem):
    """矩形手柄：四角（调两个方向）+ 四边中点（只调那一条边）。"""

    SIZE = 8

    def __init__(self, rect, corner):
        super().__init__(-self.SIZE / 2, -self.SIZE / 2, self.SIZE, self.SIZE)
        self.rect = rect
        self.corner = corner
        self.setPen(pg.mkPen("#ffeb3b", width=1))
        self.setBrush(pg.mkBrush("#ffeb3b"))
        self.setZValue(2)
        self.setAcceptHoverEvents(True)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations, True)  # 固定像素大小，正方形
        if corner in ("t", "b"):
            self.setCursor(Qt.SizeVerCursor)
        elif corner in ("l", "r"):
            self.setCursor(Qt.SizeHorCursor)
        elif corner in ("tl", "br"):
            self.setCursor(Qt.SizeFDiagCursor)
        else:
            self.setCursor(Qt.SizeBDiagCursor)
        self._dragging = False

    def mousePressEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            self._dragging = True
            ev.accept()
        else:
            super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev):
        if self._dragging:
            vb = self.rect.vb
            view = vb.mapSceneToView(ev.scenePos())
            if self.corner in ("t", "b", "l", "r"):
                self.rect.resize_edge_to(self.corner, view.x(), view.y())
            else:
                self.rect.resize_corner_to(self.corner, view.x(), view.y())
            ev.accept()
        else:
            super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev):
        if self._dragging:
            self._dragging = False
            self.rect.vb._save_rects()
            ev.accept()
        else:
            super().mouseReleaseEvent(ev)


class DrawRect(QGraphicsRectItem):
    """可选中（描边+四角手柄）、可调整、可删除/无限向右延伸、可换色的矩形。"""

    DEFAULT_COLOR = QColor(255, 235, 59, 40)   # 淡黄，透明度约 40

    def __init__(self, x, y, w, h, vb, infinite=False, color=None):
        super().__init__(x, y, w, h)
        self.vb = vb
        self.infinite = infinite
        self.color = QColor(color) if color is not None else QColor(self.DEFAULT_COLOR)
        if not self.color.isValid():
            self.color = QColor(self.DEFAULT_COLOR)
        self.setPen(pg.mkPen(None))                  # 默认不描边
        self.setBrush(pg.mkBrush(self.color))
        self.setZValue(1.5)                           # 高于遮罩(1)、低于光标/水平线(2)，半透明不挡价格路径
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.setAcceptHoverEvents(True)
        self._handles = []
        self._dragging = False
        self._drag_last = None
        self._create_handles()

    def _create_handles(self):
        # 四角 + 四边中点（上/下/左/右）
        for corner in ("tl", "tr", "bl", "br", "t", "b", "l", "r"):
            h = CornerHandle(self, corner)
            h.setVisible(False)
            self.vb.addItem(h, ignoreBounds=True)
            self._handles.append(h)
        self._update_handles()

    def _update_handles(self):
        """定位手柄：四角用真实角点；四边中点用「可见部分的中点」。

        跨天/超大矩形的边中点可能超出屏幕 → 取这条边与当前视野交集的中点
        （视野横跨整条边时 = 屏幕中间），这样总拖得到；整条边都不在视野里就藏掉该手柄。
        """
        r = self.rect()
        try:
            (vx0, vx1), (vy0, vy1) = self.vb.viewRange()
        except Exception:
            vx0 = vx1 = vy0 = vy1 = None
        selected = self.isSelected()
        for h in self._handles:
            c = h.corner
            if c in ("tl", "tr", "bl", "br"):
                if self.infinite and c in ("tr", "br"):
                    h.setVisible(False)   # 无限矩形右侧手柄不显示
                    continue
                if c == "tl":
                    x, y = r.left(), r.top()
                elif c == "tr":
                    x, y = r.right(), r.top()
                elif c == "bl":
                    x, y = r.left(), r.bottom()
                else:
                    x, y = r.right(), r.bottom()
                h.setPos(x, y)
                h.setVisible(bool(selected))
                continue
            # ---- 四边中点手柄：只放在可见的那段边的中点 ----
            pos = None
            try:
                if vx0 is not None:
                    if c in ("t", "b"):
                        xa = max(r.left(), vx0)
                        xb = min(r.right(), vx1)
                        y = r.top() if c == "t" else r.bottom()
                        if xb > xa and vy0 <= y <= vy1:
                            pos = ((xa + xb) / 2.0, y)
                    else:
                        ya = max(r.top(), vy0)
                        yb = min(r.bottom(), vy1)
                        x = r.left() if c == "l" else r.right()
                        if yb > ya and vx0 <= x <= vx1:
                            pos = (x, (ya + yb) / 2.0)
            except Exception:
                pos = None
            if pos is None:
                h.setVisible(False)
            else:
                h.setPos(float(pos[0]), float(pos[1]))
                h.setVisible(bool(selected))

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemSelectedHasChanged:
            if value:
                self.setPen(pg.mkPen("#ffeb3b", width=1))   # 选中显示描边
            else:
                self.setPen(pg.mkPen(None))                  # 取消选中隐藏描边
            self._update_handles()
        return super().itemChange(change, value)

    def resize_corner_to(self, corner, x, y):
        r = self.rect()
        if "l" in corner:
            r.setLeft(min(x, r.right() - 0.0001))
        if "r" in corner:
            r.setRight(max(x, r.left() + 0.0001))
        if "t" in corner:
            r.setTop(min(y, r.bottom() - 0.0001))
        if "b" in corner:
            r.setBottom(max(y, r.top() + 0.0001))
        self.setRect(r)
        self._update_handles()

    def resize_edge_to(self, edge, x, y):
        """拖边中点手柄：只动那一条边（上/下/左/右），另一个方向不变。"""
        r = self.rect()
        if edge == "t":
            r.setTop(min(y, r.bottom() - 0.0001))
        elif edge == "b":
            r.setBottom(max(y, r.top() + 0.0001))
        elif edge == "l":
            r.setLeft(min(x, r.right() - 0.0001))
        elif edge == "r":
            r.setRight(max(x, r.left() + 0.0001))
        self.setRect(r)
        self._update_handles()

    def mousePressEvent(self, ev):
        if ev.button() == Qt.RightButton:
            if self.isSelected():
                # 只有已选中的矩形才显示 删除/无限 菜单
                self.vb._suppress_context = True
                menu = QMenu()
                act_del = menu.addAction("删除")
                act_inf = menu.addAction("无限向右延伸")
                menu.addSeparator()
                act_col = menu.addAction("换色…")
                chosen = menu.exec(ev.screenPos())
                if chosen == act_del:
                    self._remove()
                elif chosen == act_inf:
                    self._extend_infinite()
                elif chosen == act_col:
                    self._pick_color()
                ev.accept()
            else:
                # 未选中的矩形：不拦截右键，让图表右键（下单）生效
                ev.ignore()
        elif ev.button() == Qt.LeftButton:
            if self.isSelected():
                # 选中状态：左键拖动移动矩形
                self._dragging = True
                self._drag_last = self.vb.mapSceneToView(ev.scenePos())
                ev.accept()
            else:
                # 未选中：不拦截，让 ViewBox 拖动平移图表（选中靠双击）
                ev.ignore()
        else:
            ev.ignore()

    def mouseMoveEvent(self, ev):
        if self._dragging:
            pos = self.vb.mapSceneToView(ev.scenePos())
            dx = pos.x() - self._drag_last.x()
            dy = pos.y() - self._drag_last.y()
            self._drag_last = pos
            r = self.rect()
            r.translate(dx, dy)   # 平移矩形
            self.setRect(r)
            self._update_handles()
            ev.accept()
        else:
            super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev):
        if self._dragging:
            self._dragging = False
            self.vb._save_rects()
            ev.accept()
        else:
            super().mouseReleaseEvent(ev)

    def mouseDoubleClickEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            self.vb.select_rect(self)   # 双击选中
            ev.accept()
        else:
            super().mouseDoubleClickEvent(ev)

    def set_color(self, color, save=True):
        """设置填充色（只改这一个矩形）；保留原来的透明度，只换色相。"""
        c = QColor(color)
        if not c.isValid():
            return
        if c.alpha() == 255 and self.color.alpha() < 255:
            c.setAlpha(self.color.alpha())   # 选色对话框返回不透明色时，沿用原来的半透明
        self.color = c
        self.setBrush(pg.mkBrush(self.color))
        if save:
            self.vb._save_rects()

    def _pick_color(self):
        """右键 →「换色…」：只给当前选中的这个矩形换色。"""
        parent = None
        try:
            sc = self.vb.scene()
            if sc is not None and sc.views():
                parent = sc.views()[0]
        except Exception:
            parent = None
        c = QColorDialog.getColor(QColor(self.color), parent, "选择矩形颜色")
        if c.isValid():
            self.set_color(c)

    def _remove(self):
        for h in self._handles:
            self.vb.removeItem(h)
        self.vb.removeItem(self)
        if self in self.vb.rect_items:
            self.vb.rect_items.remove(self)
        self.vb._save_rects()

    def _extend_infinite(self):
        self.infinite = True
        r = self.rect()
        r.setRight(2e9)   # 无限向右（约 2033 年，足够覆盖未来数据，避免超大浮点导致填充渲染异常）
        self.setRect(r)
        self._update_handles()
        self.vb._save_rects()


class DensityBox(pg.GraphicsObject):
    """选区密度：框选的时间×价格范围内，按价格分档统计 tick 次数 → 横向柱（毛刺）。"""

    def __init__(self, x0, x1, y0, y1, counts):
        super().__init__()
        self._x0, self._x1 = float(min(x0, x1)), float(max(x0, x1))
        self._y0, self._y1 = float(min(y0, y1)), float(max(y0, y1))
        self._counts = np.asarray(counts, dtype=np.float64)
        self._bounds = QRectF(self._x0, self._y0,
                              max(self._x1 - self._x0, 1e-9), max(self._y1 - self._y0, 1e-9))
        self.setZValue(1.7)
        self._refresh_tooltip()

    def _refresh_tooltip(self):
        try:
            total = int(self._counts.sum())
            n = len(self._counts)
            if n and self._counts.max() > 0:
                i = int(self._counts.argmax())
                poc = self._y0 + (i + 0.5) * (self._y1 - self._y0) / n
                self.setToolTip(f"选区密度：{total} 个 tick；峰值 {int(self._counts.max())} 次 @ {poc:.2f}（POC）")
            else:
                self.setToolTip("选区密度：暂无 tick")
        except Exception:
            pass

    def set_counts(self, counts, x1=None):
        """新 tick 进来后更新计数（不重建这个 item）；传 x1 则右边也跟着延伸。"""
        if x1 is not None and float(x1) > self._x1:
            self.prepareGeometryChange()   # 必须先通知（此时 boundingRect 还是旧的），再改 _bounds
            self._x1 = float(x1)
            self._bounds = QRectF(self._x0, self._y0,
                                  max(self._x1 - self._x0, 1e-9), max(self._y1 - self._y0, 1e-9))
        self._counts = np.asarray(counts, dtype=np.float64)
        self._refresh_tooltip()
        self.update()

    def boundingRect(self):
        return self._bounds

    def paint(self, p, *args):
        b = self._bounds
        if b.width() <= 0 or b.height() <= 0:
            return
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(QColor(255, 179, 0, 18)))
        p.drawRect(b)
        pen = QPen(QColor("#ffb300"))
        pen.setWidth(1)
        pen.setCosmetic(True)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawRect(b)
        n = len(self._counts)
        if n == 0:
            return
        mx = float(self._counts.max())
        if mx <= 0:
            return
        dy = b.height() / n
        # 每档一条水平线（1px cosmetic 笔）—— 比画一堆小矩形省事很多，档数可以开得密
        path = QPainterPath()
        for i in range(n):
            c = float(self._counts[i])
            if c <= 0:
                continue
            w = b.width() * c / mx
            ym = self._y0 + (i + 0.5) * dy
            path.moveTo(b.left(), ym)
            path.lineTo(b.left() + w, ym)
        pen3 = QPen(QColor(77, 166, 255, 102))   # 40% 不透明（alpha 102/255），不挡价格路径
        pen3.setWidthF(1.0)
        pen3.setCosmetic(True)
        p.setPen(pen3)
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)
        # POC：次数最多的价位，画一条水平虚线
        try:
            im = int(self._counts.argmax())
            yp = self._y0 + (im + 0.5) * dy
            pen2 = QPen(QColor("#ffd54f"))
            pen2.setWidth(1)
            pen2.setCosmetic(True)
            pen2.setStyle(Qt.DashLine)
            p.setPen(pen2)
            p.drawLine(QPointF(b.left(), yp), QPointF(b.right(), yp))
        except Exception:
            pass


class DrawViewBox(pg.ViewBox):
    """支持矩形画图的 ViewBox：点按起点、拖动松手为终点，淡黄色半透明填充；按品种长期保存（不再按天清除）。"""
    RECT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chart_rects.json")

    def __init__(self, *args, symbol=None, persist=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.symbol = symbol or "UNKNOWN"
        # persist=False（模拟回放）：矩形只存在本次回放的内存里，不读也不写 chart_rects.json，
        # 避免回放矩形混进实盘/独立图表，也避免回放之间互相泄露
        self.persist = bool(persist)
        self.draw_mode = False
        self._rect_start = None
        self._rect_temp = None
        self.rect_items = []
        self.density_mode = False     # 「选区密度」模式：拖一个框 → 框内按价位画 tick 次数
        self._dens_start = None
        self._dens_temp = None
        self.density_items = []
        self.on_density_drawn = None  # ChartWindow 设的回调：(xd0, xd1, y0, y1) → 计算并画密度
        if self.persist:
            self.load_rects()
        # 视野缩放/平移后，选中矩形的边中点手柄要跟着重新放到「可见部分的中点」
        self.sigRangeChanged.connect(self._on_view_range_changed_handles)

    @staticmethod
    def _merge_rects(data):
        """把矩形数据归一成 {symbol: [rect,...]}；兼容旧版「按日期」结构（全部合并、去重）。"""
        merged = {}
        for k, v in (data or {}).items():
            if isinstance(v, list):      # 新格式：symbol -> [rect, ...]
                merged.setdefault(k, []).extend(v)
        for k, v in (data or {}).items():
            if isinstance(v, dict):      # 旧格式：date -> {symbol: [rect, ...]}
                for sym, rs in v.items():
                    if isinstance(rs, list):
                        merged.setdefault(sym, []).extend(rs)
        out = {}
        for sym, rs in merged.items():
            seen = set()
            lst = []
            for r in rs:
                try:
                    key = (round(float(r.get("x", 0)), 3), round(float(r.get("y", 0)), 3),
                           round(float(r.get("w", 0)), 1), round(float(r.get("h", 0)), 3),
                           bool(r.get("infinite", False)), str(r.get("color", "")))
                except Exception:
                    continue
                if key in seen:
                    continue
                seen.add(key)
                lst.append(r)
            out[sym] = lst
        return out

    def _read_rects_file(self):
        if not os.path.exists(self.RECT_FILE):
            return {}
        try:
            with open(self.RECT_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_rects(self):
        if not getattr(self, "persist", True):
            return
        data = self._merge_rects(self._read_rects_file())
        rects = []
        for r in self.rect_items:
            rect = r.rect()
            rects.append({"x": rect.left(), "y": rect.top(), "w": rect.width(),
                          "h": rect.height(), "infinite": r.infinite,
                          "color": r.color.name(QColor.NameFormat.HexArgb)})
        data[self.symbol] = rects
        try:
            with open(self.RECT_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def load_rects(self):
        if not getattr(self, "persist", True):
            return
        data = self._merge_rects(self._read_rects_file())
        for d in data.get(self.symbol, []):
            try:
                w = d.get("w", 0)
                h = d.get("h", 0)
                if w <= 0 or h <= 0:
                    continue
                r = DrawRect(d.get("x", 0), d.get("y", 0), w, h, self, infinite=d.get("infinite", False),
                             color=d.get("color"))
                self.addItem(r, ignoreBounds=True)
                self.rect_items.append(r)
            except Exception:
                pass

    def clear_rects(self):
        """清空本视图里画的所有矩形（含手柄、拖拽中的临时框）；回放结束/关闭时调用。"""
        items = list(getattr(self, "rect_items", []) or [])
        for r in items:
            try:
                r.setSelected(False)
            except Exception:
                pass
            for h in list(getattr(r, "_handles", []) or []):
                try:
                    self.removeItem(h)
                except Exception:
                    pass
            try:
                r._handles = []
            except Exception:
                pass
            try:
                self.removeItem(r)
            except Exception:
                pass
        self.rect_items = []
        for attr in ("_rect_temp", "_dens_temp"):
            it = getattr(self, attr, None)
            if it is not None:
                try:
                    self.removeItem(it)
                except Exception:
                    pass
                setattr(self, attr, None)
        self._rect_start = None
        self._dens_start = None

    def set_draw_mode(self, enabled):
        self.draw_mode = enabled
        if not enabled:
            self._rect_start = None
            if self._rect_temp is not None:
                self.removeItem(self._rect_temp)
                self._rect_temp = None

    def set_density_mode(self, enabled):
        """「选区密度」模式：拖一个框 → 松手回调 on_density_drawn。"""
        self.density_mode = bool(enabled)
        if not enabled:
            self._dens_start = None
            if self._dens_temp is not None:
                try:
                    self.removeItem(self._dens_temp)
                except Exception:
                    pass
                self._dens_temp = None

    def _mk_temp_dens(self, x0, y0, x1, y1):
        r = QGraphicsRectItem(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
        r.setPen(pg.mkPen("#ffb300", width=1, style=Qt.DashLine))
        r.setBrush(pg.mkBrush(255, 179, 0, 25))
        r.setZValue(1.6)
        self.addItem(r, ignoreBounds=True)
        return r

    def _mk_temp_rect(self, x0, y0, x1, y1):
        r = QGraphicsRectItem(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
        r.setPen(pg.mkPen(None))
        r.setBrush(pg.mkBrush(255, 235, 59, 40))
        r.setZValue(1.5)
        self.addItem(r, ignoreBounds=True)
        return r

    def _mk_final_rect(self, x0, y0, x1, y1):
        r = DrawRect(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0), self)
        self.addItem(r, ignoreBounds=True)
        return r

    def select_rect(self, rect):
        for r in self.rect_items:
            r.setSelected(r is rect)

    def deselect_all(self):
        for r in self.rect_items:
            r.setSelected(False)

    def _on_view_range_changed_handles(self, *args):
        """视野变了：重新算选中矩形的边中点手柄位置（跨天矩形的手柄保持在可见边的中间）。"""
        for r in list(getattr(self, "rect_items", [])):
            try:
                if r.isSelected():
                    r._update_handles()
            except Exception:
                pass

    def mousePressEvent(self, ev):
        if self.density_mode and ev.button() == Qt.LeftButton:
            pos = self.mapSceneToView(ev.scenePos())
            self._dens_start = (pos.x(), pos.y())
            ev.accept()
            return
        if self.draw_mode and ev.button() == Qt.LeftButton:
            pos = self.mapSceneToView(ev.scenePos())
            self._rect_start = (pos.x(), pos.y())
            ev.accept()
            return
        if ev.button() == Qt.LeftButton:
            self.deselect_all()   # 单击取消选中（选中靠双击）
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev):
        if self.density_mode and self._dens_start is not None:
            pos = self.mapSceneToView(ev.scenePos())
            x0, y0 = self._dens_start
            x1, y1 = pos.x(), pos.y()
            if self._dens_temp is None:
                self._dens_temp = self._mk_temp_dens(x0, y0, x1, y1)
            else:
                self._dens_temp.setRect(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
            ev.accept()
            return
        if self.draw_mode and self._rect_start is not None:
            pos = self.mapSceneToView(ev.scenePos())
            x0, y0 = self._rect_start
            x1, y1 = pos.x(), pos.y()
            if self._rect_temp is None:
                self._rect_temp = self._mk_temp_rect(x0, y0, x1, y1)
            else:
                self._rect_temp.setRect(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
            ev.accept()
            return
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev):
        if self.density_mode and self._dens_start is not None:
            pos = self.mapSceneToView(ev.scenePos())
            x0, y0 = self._dens_start
            x1, y1 = pos.x(), pos.y()
            self._dens_start = None
            if self._dens_temp is not None:
                self.removeItem(self._dens_temp)
                self._dens_temp = None
            if abs(x1 - x0) > 0 and abs(y1 - y0) > 0:
                cb = getattr(self, "on_density_drawn", None)
                if cb is not None:
                    try:
                        cb(min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1))
                    except Exception:
                        pass
            ev.accept()
            return
        if self.draw_mode and self._rect_start is not None:
            pos = self.mapSceneToView(ev.scenePos())
            x0, y0 = self._rect_start
            x1, y1 = pos.x(), pos.y()
            self._rect_start = None
            if self._rect_temp is not None:
                self.removeItem(self._rect_temp)
                self._rect_temp = None
            if abs(x1 - x0) > 0 and abs(y1 - y0) > 0:
                self.rect_items.append(self._mk_final_rect(x0, y0, x1, y1))
                self._save_rects()
            ev.accept()
            return
        super().mouseReleaseEvent(ev)


class DefaultViewPlotItem(pg.PlotItem):
    """A 键回到默认尺度（最近 N 秒），而不是全图。"""

    def __init__(self, *args, default_view_fn=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._default_view_fn = default_view_fn

    def autoBtnClicked(self):
        if self._default_view_fn is not None:
            self._default_view_fn()


class RangeSlider(QSlider):
    """带高亮区间（区间窗口）的进度条。"""

    def __init__(self, *args, **kwargs):
        super().__init__(Qt.Horizontal, *args, **kwargs)
        self._hl = (0, 0)   # 高亮区间（0-1000）

    def set_highlight(self, a, b):
        self._hl = (min(a, b), max(a, b))
        self.update()

    def paintEvent(self, ev):
        super().paintEvent(ev)
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        groove = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, self)
        a, b = self._hl
        if b <= a:
            return
        ax = groove.left() + a / 1000.0 * groove.width()
        bx = groove.left() + b / 1000.0 * groove.width()
        p = QPainter(self)
        p.fillRect(QRectF(ax, groove.top(), bx - ax, groove.height()), QColor(255, 152, 0, 70))
        p.end()


def _remove_plot_item(plot, item):
    """从图表移除一项，但先把挂在它下面的标签子项摘掉再移除父项。

    PySide6 6.12 下直接销毁“无限线 + InfLineLabel 子标签”会让父子项的
    Python/Qt 析构顺序错乱，触发原生崩溃（ucrtbase 0xc0000409 BEX64 或
    pyside6.abi3.dll 0xc0000005）。refresh_positions 每 500ms 重建一次
    持仓线，所以这里必须先把子标签从父项和场景中摘掉。
    """
    try:
        for child in list(item.childItems()):
            try:
                child.setParentItem(None)
                sc = child.scene()
                if sc is not None:
                    sc.removeItem(child)
            except Exception:
                pass
    except Exception:
        pass
    try:
        plot.removeItem(item)
    except Exception:
        pass


class SLTPButton(pg.InfLineLabel):
    """SL/TP 控制标签：拖动设置/调整，点击取消。"""

    def __init__(self, line, prefix="SL", profit_fn=None, volume=0.0, detail=False,
                 move_line=False, on_finish=None, on_cancel=None, color_by_profit=False, **kwds):
        self.prefix = prefix
        self.profit_fn = profit_fn
        self.volume = volume
        self.detail = detail
        self.move_line = move_line
        self.on_finish = on_finish
        self.on_cancel = on_cancel
        self.color_by_profit = color_by_profit   # 标签文字颜色随浮盈亏：盈利绿 / 亏损红
        self._last_price = None
        kwds.setdefault("movable", True)
        super().__init__(line, text="", **kwds)

    def _text_for(self, price):
        if self.detail:
            if self.profit_fn is not None:
                return f"× {self.volume} {self.profit_fn(price):+.2f} {self.prefix}"
            return f"× {self.volume} {self.prefix}"
        return self.prefix

    def _apply_profit_color(self, price):
        if not self.color_by_profit or self.profit_fn is None:
            return
        try:
            pv = float(self.profit_fn(price))
        except Exception:
            return
        self.setColor("#00e676" if pv >= 0 else "#ff5252")

    def valueChanged(self):
        if not self.isVisible():
            return
        price = self.line.value()
        self.setText(self._text_for(price))
        self._apply_profit_color(price)
        self.updatePosition()

    def mouseDragEvent(self, ev):
        if self.movable and ev.button() == Qt.LeftButton:
            ev.accept()
            if ev.isStart():
                self.moving = True
                if self.move_line:
                    self._orig_pen = self.line.pen
                    gray = QPen(self.line.pen)
                    gray.setColor(QColor("#9e9e9e"))
                    self.line.setPen(gray)   # 拖动时原线变灰
            if not self.moving:
                return
            vb = self.getViewBox()
            if vb is not None:
                view = vb.mapSceneToView(ev.scenePos())
                self._last_price = float(view.y())
                if self.move_line:
                    self.line.setValue(self._last_price)   # 实时移动线（跟随鼠标）
                else:
                    self.setText(self._text_for(self._last_price))
                    self._apply_profit_color(self._last_price)
                    self.updatePosition()
            if ev.isFinish():
                self.moving = False
                if self.move_line and hasattr(self, "_orig_pen"):
                    self.line.setPen(self._orig_pen)   # 恢复原样式
                if self.on_finish is not None and self._last_price is not None:
                    self.on_finish(self._last_price)

    def mouseClickEvent(self, ev):
        if ev.button() == Qt.LeftButton and self.on_cancel is not None:
            self.on_cancel()
            ev.accept()
        else:
            super().mouseClickEvent(ev)


class ClickableLabel(pg.InfLineLabel):
    """可点击的订单标签：点击关闭该订单。"""

    def __init__(self, line, text="", on_click=None, **kwds):
        self.on_click = on_click
        super().__init__(line, text=text, **kwds)

    def mouseClickEvent(self, ev):
        if ev.button() == Qt.LeftButton and self.on_click is not None:
            self.on_click()
            ev.accept()
        else:
            super().mouseClickEvent(ev)


def compute_density(times_sec):
    """按 5 秒桶统计 tick 密度（活跃度），返回柱中心、归一化密度、柱宽。"""
    if times_sec is None or len(times_sec) < 2:
        return None
    tmin = float(times_sec[0])
    tmax = float(times_sec[-1])
    if tmax <= tmin:
        return None
    start = np.floor(tmin / 5.0) * 5.0
    end = np.ceil(tmax / 5.0) * 5.0
    bins = np.arange(start, end + 5.0, 5.0)
    if len(bins) < 2:
        return None
    hist, edges = np.histogram(times_sec, bins=bins)
    max_c = float(hist.max()) if hist.max() > 0 else 1.0
    norm = hist / max_c
    centers = (edges[:-1] + edges[1:]) / 2.0
    return centers, norm, 5.0


class ActivityCurveItem(pg.GraphicsObject):
    """价格路径：按 5 秒桶活跃度调节线宽/透明度（密集段粗亮，稀疏段细淡）。

    档位按「该桶 tick 数 / 该品种桶均值」的倍率划分，而不是按全期最大值，
    这样整体不活跃的品种也不会被压成全透明。
    """

    LEVELS = (0.5, 1.5, 3.0)                                    # 相对品种均值的倍率阈值 -> 4 档
    STYLES = ((1.0, 90), (1.8, 150), (2.6, 215), (3.6, 255))   # (线宽 px, alpha)

    def __init__(self):
        super().__init__()
        self._x = None
        self._y = None
        self._pt_bucket = None      # 每个数据点所属桶下标
        self._bucket_tier = None    # 每个桶的活跃度档位 0..3
        self._geom_key = None
        self._geom = None
        self._path_key = None
        self._paths = None
        self._tier_ver = 0
        self._pens = []
        for w, a in self.STYLES:
            pen = pg.mkPen(QColor(77, 166, 255, a), width=w)
            pen.setCosmetic(True)   # 线宽固定为屏幕像素
            self._pens.append(pen)
        self.setZValue(0.2)         # 价格路径(0)之上、活跃度柱(0.5)/遮罩(1)之下

    # ---------- 数据 ----------
    def set_data(self, x, y, pt_bucket, bucket_tier):
        self.prepareGeometryChange()
        self._x = x
        self._y = y
        self._pt_bucket = pt_bucket
        self._bucket_tier = bucket_tier
        self._geom_key = None
        self._path_key = None
        self._tier_ver += 1
        self.update()

    def set_bucket_tier(self, bucket_tier):
        """只更新档位（回放推进时用，x/y 不变）。"""
        self._bucket_tier = bucket_tier
        self._path_key = None
        self._tier_ver += 1
        self.update()

    def boundingRect(self):
        if self._x is None or len(self._x) == 0:
            return QRectF()
        x0 = float(self._x[0])
        x1 = float(self._x[-1])
        y0 = float(np.min(self._y))
        y1 = float(np.max(self._y))
        return QRectF(x0, y0, max(x1 - x0, 1e-9), max(y1 - y0, 1e-9))

    # ---------- 绘制 ----------
    def _get_geom(self):
        """按当前视图宽度做峰值下采样，返回 (xs, ys, 采样点桶下标)。"""
        vb = self.getViewBox()
        xr = vb.viewRange()[0] if vb is not None else (float(self._x[0]), float(self._x[-1]))
        wpx = int(vb.width()) if vb is not None else 800
        wpx = max(wpx, 100)
        key = (round(float(xr[0]), 6), round(float(xr[1]), 6), wpx, len(self._x))
        if self._geom_key == key:
            return self._geom
        x, y = self._x, self._y
        i0 = int(np.searchsorted(x, xr[0], side="left")) - 1
        i1 = int(np.searchsorted(x, xr[1], side="right")) + 1
        i0 = max(i0, 0)
        i1 = min(i1, len(x))
        if i1 - i0 < 2:
            self._geom_key = key
            self._geom = None
            return None
        xs = x[i0:i1]
        ys = y[i0:i1]
        pb = self._pt_bucket[i0:i1]
        n = len(xs)
        ds = max(1, n // (wpx * 2))
        if ds > 1:
            m = n // ds
            xb = xs[:m * ds].reshape(m, ds)
            yb = ys[:m * ds].reshape(m, ds)
            pbb = pb[:m * ds].reshape(m, ds)
            xs = np.repeat(xb[:, ds // 2], 2)
            ys = np.empty(2 * m)
            ys[0::2] = yb.max(axis=1)
            ys[1::2] = yb.min(axis=1)
            pb = np.repeat(pbb[:, ds // 2], 2)
        self._geom_key = key
        self._geom = (xs, ys, pb)
        return self._geom

    def _get_paths(self, geom):
        key = (self._geom_key, self._tier_ver)
        if self._path_key == key:
            return self._paths
        xs, ys, pb = geom
        tier = self._bucket_tier[pb]
        n = len(xs)
        paths = []
        for t in range(len(self._pens)):
            conn = np.zeros(n, dtype=np.int32)
            conn[:-1] = (tier[:-1] == t)
            if conn.any():
                paths.append((t, pg.arrayToQPath(xs, ys, connect=conn, finiteCheck=False)))
        self._path_key = key
        self._paths = paths
        return paths

    def paint(self, p, *args):
        if self._x is None or len(self._x) < 2 or self._bucket_tier is None:
            return
        geom = self._get_geom()
        if geom is None:
            return
        paths = self._get_paths(geom)
        p.setBrush(Qt.BrushStyle.NoBrush)
        for t, path in paths:
            p.setPen(self._pens[t])
            p.drawPath(path)


class PositionArrowItem(pg.GraphicsObject):
    """持仓箭头：从入场价指向本持仓的 SL / TP 价位（视图右侧固定比例 x，多个持仓错开）。"""

    X_FRAC = 0.995
    STAGGER = 0.008    # 多个持仓横向错开的比例（避免箭头重叠）

    def __init__(self, entry, sl, tp, color, x_frac=None):
        super().__init__()
        self.entry = float(entry)
        self.sl = float(sl or 0.0)
        self.tp = float(tp or 0.0)
        self.x_frac = float(self.X_FRAC if x_frac is None else x_frac)
        c = QColor(color)
        c.setAlpha(150)      # 颜色淡一点
        self.color = c
        self._rect = QRectF()
        self.setZValue(1.0)

    def update_geom(self):
        vb = self.getViewBox()
        if vb is None:
            return
        xr, yr = vb.viewRange()
        w = xr[1] - xr[0]
        h = yr[1] - yr[0]
        if w <= 0 or h <= 0:
            return
        ys = [self.entry]
        if self.sl > 0:
            ys.append(self.sl)
        if self.tp > 0:
            ys.append(self.tp)
        x = xr[0] + w * self.x_frac
        dx = max(w * 0.004, 1e-9)
        pad = max(h * 0.03, 1e-9)
        self.prepareGeometryChange()
        self._rect = QRectF(x - dx, min(ys) - pad, 2 * dx, (max(ys) - min(ys)) + 2 * pad)
        self.update()

    def boundingRect(self):
        return self._rect

    def paint(self, p, *args):
        vb = self.getViewBox()
        if vb is None:
            return
        xr, yr = vb.viewRange()
        w = xr[1] - xr[0]
        h = yr[1] - yr[0]
        if w <= 0 or h <= 0:
            return
        x = xr[0] + w * self.x_frac
        head_h = h * 0.006      # 箭头小一点
        head_w = w * 0.0018
        p.setPen(pg.mkPen(self.color, width=1.0))
        p.setBrush(pg.mkBrush(self.color))
        for target in (self.sl, self.tp):
            if target <= 0:
                continue
            p.drawLine(QPointF(x, self.entry), QPointF(x, target))
            s = 1.0 if target > self.entry else -1.0
            p.drawPolygon(QPolygonF([
                QPointF(x, target),
                QPointF(x - head_w, target - s * head_h),
                QPointF(x + head_w, target - s * head_h),
            ]))


class CandleItem(pg.GraphicsObject):
    """LOD 历史 K 线：视野内根数 ≤ MAX_CANDLES 画蜡烛（影线+实体），太密则退化画收盘价折线。"""

    MAX_CANDLES = 3000
    UP = QColor("#26a69a")
    DOWN = QColor("#ef5350")

    def __init__(self):
        super().__init__()
        self._t = None
        self._o = self._h = self._l = self._c = None
        self._bar_sec = 60.0
        self._bounds = QRectF()
        self.setZValue(-1)

    def clear(self):
        self.prepareGeometryChange()
        self._t = None
        self._bounds = QRectF()
        self.update()

    def set_data(self, t, o, h, l, c, bar_sec=60.0):
        self.prepareGeometryChange()   # 先通知旧包围盒，再改 _bounds（否则旧位置不重绘 → 残影）
        self._bar_sec = float(bar_sec)
        self._t = np.asarray(t, dtype=np.float64)
        self._o = np.asarray(o, dtype=np.float64)
        self._h = np.asarray(h, dtype=np.float64)
        self._l = np.asarray(l, dtype=np.float64)
        self._c = np.asarray(c, dtype=np.float64)
        if len(self._t):
            half = max(self._bar_sec * 0.6, 60.0)
            x0 = float(self._t[0]) - half
            x1 = float(self._t[-1]) + half
            y0 = float(np.nanmin(self._l))
            y1 = float(np.nanmax(self._h))
            self._bounds = QRectF(x0, y0, max(x1 - x0, 1.0), max(y1 - y0, 1e-9))
        else:
            self._bounds = QRectF()
        self.update()

    def boundingRect(self):
        return self._bounds

    def paint(self, p, *args):
        t = self._t
        if t is None or len(t) == 0:
            return
        vb = self.getViewBox()
        if vb is None:
            i0, i1, wpx = 0, len(t), 1.0
        else:
            xr = vb.viewRange()[0]
            i0 = max(0, int(np.searchsorted(t, xr[0], side="left")) - 1)
            i1 = min(len(t), int(np.searchsorted(t, xr[1], side="right")) + 1)
            try:
                wpx = float(vb.viewPixelSize()[0])
            except Exception:
                wpx = 1.0
        n = i1 - i0
        if n <= 0:
            return
        if n > self.MAX_CANDLES:
            # 太密：只画收盘价折线（一根 QPainterPath，很快）
            step = max(1, n // 4000)
            path = pg.arrayToQPath(t[i0:i1:step], self._c[i0:i1:step], finiteCheck=False)
            pen = QPen(self.UP)
            pen.setCosmetic(True)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawPath(path)
            return
        # 蜡烛：实体约 7 像素宽（随缩放变），最宽不超过一根 K 的 70%
        bw = min(max(wpx * 7.0, 0.5), self._bar_sec * 0.7)
        p.setRenderHint(QPainter.Antialiasing, False)
        for i in range(i0, i1):
            o = float(self._o[i])
            h = float(self._h[i])
            l = float(self._l[i])
            c = float(self._c[i])
            col = self.UP if c >= o else self.DOWN
            pen = QPen(col)
            pen.setCosmetic(True)
            p.setPen(pen)
            x = float(t[i])
            p.drawLine(QPointF(x, l), QPointF(x, h))
            top = max(o, c)
            bot = min(o, c)
            p.setBrush(QBrush(col))
            if top - bot > 0:
                p.drawRect(QRectF(x - bw / 2.0, bot, bw, top - bot))
            else:
                p.drawLine(QPointF(x - bw / 2.0, c), QPointF(x + bw / 2.0, c))


class DealMarkersItem(pg.GraphicsObject):
    """已平仓成交标记：入场/出场连线 + 小三角箭头（全部成交一个自绘项，避免几百个场景项反复增删）。"""

    def __init__(self):
        super().__init__()
        self._x0 = None
        self._x1 = None
        self._y0 = None
        self._y1 = None
        self._long = None
        self._bounds = QRectF()
        self.setZValue(0.45)     # 价格路径(0)之上、活跃度柱(0.5)/遮罩(1)之下

    def set_data(self, x0, x1, y0, y1, is_long):
        self.prepareGeometryChange()
        self._x0 = np.asarray(x0, dtype=np.float64)
        self._x1 = np.asarray(x1, dtype=np.float64)
        self._y0 = np.asarray(y0, dtype=np.float64)
        self._y1 = np.asarray(y1, dtype=np.float64)
        self._long = np.asarray(is_long, dtype=bool)
        n = len(self._x0)
        if n == 0:
            self._bounds = QRectF()
            self._x0 = self._x1 = self._y0 = self._y1 = self._long = None
        else:
            xs = np.concatenate([self._x0, self._x1])
            ys = np.concatenate([self._y0, self._y1])
            xmin = float(np.min(xs))
            xmax = float(np.max(xs))
            ymin = float(np.min(ys))
            ymax = float(np.max(ys))
            # 留足给三角箭头的边距（按屏幕像素画，约 3.5px）；item 是 ignoreBounds 的，不会影响自动范围
            px = max((xmax - xmin) * 0.1, 86400.0)
            py = max((ymax - ymin) * 0.1, abs(ymax) * 0.01, 1e-6)
            self._bounds = QRectF(xmin - px, ymin - py, (xmax - xmin) + 2 * px, (ymax - ymin) + 2 * py)
        self.update()

    def boundingRect(self):
        return self._bounds

    def paint(self, p, *args):
        if self._x0 is None or len(self._x0) == 0:
            return
        try:
            vb = self.getViewBox()
            if vb is None:
                return
            sx, sy = vb.viewPixelSize()
            px = abs(float(sx))
            py = abs(float(sy))
            if px <= 0 or py <= 0:
                return
        except Exception:
            return
        p.setRenderHint(QPainter.Antialiasing, False)
        # 入场→出场虚线（多单亮绿 / 空单红）
        for want_long, color in ((True, "#00ff00"), (False, "#ff0000")):
            m = self._long == want_long
            if not m.any():
                continue
            path = QPainterPath()
            for i in np.flatnonzero(m):
                path.moveTo(float(self._x0[i]), float(self._y0[i]))
                path.lineTo(float(self._x1[i]), float(self._y1[i]))
            pen = QPen(QColor(color))
            pen.setWidth(1)
            pen.setCosmetic(True)
            pen.setStyle(Qt.DashLine)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawPath(path)
        # 三角箭头（固定屏幕像素大小）：入场 多=▲/空=▼；出场 多=▼/空=▲
        sz = 3.5
        for i in range(len(self._x0)):
            is_long = bool(self._long[i])
            draws = (
                (float(self._x0[i]), float(self._y0[i]), is_long, "#00ff00" if is_long else "#ff0000"),
                (float(self._x1[i]), float(self._y1[i]), not is_long, "#90ee90" if is_long else "#ff0000"),
            )
            for x, y, up, color in draws:
                dx = px * sz
                dy = py * sz
                if up:
                    poly = QPolygonF([QPointF(x, y - dy), QPointF(x - dx, y + dy), QPointF(x + dx, y + dy)])
                else:
                    poly = QPolygonF([QPointF(x, y + dy), QPointF(x - dx, y - dy), QPointF(x + dx, y - dy)])
                p.setPen(Qt.NoPen)
                p.setBrush(QBrush(QColor(color)))
                p.drawPolygon(poly)


class CalendarMarkItem(pg.GraphicsObject):
    """专属关键财经消息的提醒：垂直红色虚线（只在视野内绘制）。"""

    def __init__(self):
        super().__init__()
        self._xs = np.empty(0, dtype=np.float64)
        self._bounds = QRectF()
        self.setZValue(1.8)

    def set_data(self, xs):
        self.prepareGeometryChange()
        self._xs = np.asarray(xs, dtype=np.float64)
        if len(self._xs):
            x0 = float(self._xs[0]) - 1.0
            x1 = float(self._xs[-1]) + 1.0
            self._bounds = QRectF(x0, -1e6, max(x1 - x0, 1.0), 2e6)
        else:
            self._bounds = QRectF()
        self.update()

    def clear(self):
        self.set_data(np.empty(0, dtype=np.float64))

    def boundingRect(self):
        return self._bounds

    def paint(self, p, *args):
        if len(self._xs) == 0:
            return
        vb = self.getViewBox()
        if vb is None:
            return
        (x0, x1), _yr = vb.viewRange()
        i0 = int(np.searchsorted(self._xs, x0))
        i1 = int(np.searchsorted(self._xs, x1))
        if i1 <= i0:
            return
        pen = QPen(QColor("#ff1744"))
        pen.setStyle(Qt.DashLine)
        pen.setWidth(1)
        pen.setCosmetic(True)
        p.setPen(pen)
        yr = _yr[1] - _yr[0]
        y0 = _yr[0] - yr     # 超出视野一点，缩放时不露空
        y1 = _yr[1] + yr
        for i in range(i0, i1):
            x = float(self._xs[i])
            p.drawLine(QPointF(x, y0), QPointF(x, y1))


def local_position_profit(p, tick, contract_size):
    """用最新 tick 在本地估算持仓浮动盈亏（跟 MT5 的 profit 口径一致：多单按 bid 平、空单按 ask 平）。

    只用于界面实时显示 —— 最终结算 / 已实现盈亏仍以 MT5 返回的成交数据为准。
    """
    try:
        vol = float(p.volume)
        op = float(p.price_open)
        cs = float(contract_size)
        if int(p.type) == 0:
            return (float(tick.bid) - op) * vol * cs
        return (op - float(tick.ask)) * vol * cs
    except Exception:
        try:
            return float(p.profit)
        except Exception:
            return 0.0


def pull_be_plan(longs, shorts, price, tp_points, meta, current):
    """【限价拉保本】计算：返回计划 dict（ok=False 时 reason 说明原因）。

    已有同方向持仓 N 手、加权均价 A；在鼠标价 P 挂同方向限价单，
    新单止盈价 Q = P ± T（T = 顶部止盈点数 × point）。
    求新单手数 m，使 (N*A + m*P)/(N+m) = Q，
    即到 Q 时新单盈利正好抵消旧仓亏损（全组保本）：
        m = N*(A - Q)/(Q - P)
    手数按品种 volume_step 向上取整（不低于 volume_min，超过 volume_max 则不可用）。
    """
    out = {"ok": False, "reason": "", "is_long": None, "price": float(price),
           "target": 0.0, "volume": 0.0, "raw_volume": 0.0, "count": 0,
           "lots": 0.0, "avg": 0.0, "digits": 2, "step": 0.01}
    try:
        gd = meta.get("digits", 2) if meta else 2
        digits = int(gd) if gd is not None else 2
    except Exception:
        digits = 2
    out["digits"] = digits
    try:
        point = float(meta.get("point") or 0.0) if meta else 0.0
        step = float(meta.get("step") or 0.01) if meta else 0.01
        vmin = float(meta.get("vmin") or 0.01) if meta else 0.01
        vmax = float(meta.get("vmax") or 100.0) if meta else 100.0
    except Exception:
        point, step, vmin, vmax = 0.0, 0.01, 0.01, 100.0
    out["step"] = step
    try:
        tpp = int(tp_points)
    except Exception:
        tpp = 0
    if tpp <= 0:
        out["reason"] = "顶部止盈点数为 0，请先设置止盈"
        return out
    if point <= 0:
        out["reason"] = "无法读取品种 point，暂不能计算"
        return out
    try:
        current = float(current)
    except Exception:
        out["reason"] = "当前没有报价，暂不能计算"
        return out
    try:
        p = round(float(price), digits)
    except Exception:
        out["reason"] = "价格无效"
        return out
    out["price"] = p
    if abs(p - current) < 1e-12:
        out["reason"] = "鼠标价需在现价上方或下方"
        return out
    is_long = p < current
    out["is_long"] = is_long
    entries = list(longs if is_long else shorts)
    out["count"] = len(entries)
    side = "多" if is_long else "空"
    if len(entries) < 1:
        out["reason"] = f"{side}方向没有持仓"
        return out
    n = sum(v for _, v in entries)
    if n <= 0:
        out["reason"] = f"{side}方向持仓手数无效"
        return out
    avg = sum(pr * v for pr, v in entries) / n
    t = tpp * point
    q = round(p + t, digits) if is_long else round(p - t, digits)
    out.update({"target": q, "lots": n, "avg": avg})
    # 新单止盈价必须越过旧均价（多单低于均价、空单高于均价），手数才会 > 0
    if is_long:
        th = round(avg - t, digits)
        if p >= th:
            out["reason"] = f"买入限价需低于 {th:.{digits}f}（均价 − 止盈点数）"
            return out
    else:
        th = round(avg + t, digits)
        if p <= th:
            out["reason"] = f"卖出限价需高于 {th:.{digits}f}（均价 + 止盈点数）"
            return out
    denom = q - p
    if abs(denom) < 1e-15:
        out["reason"] = "止盈点数过小，无法计算"
        return out
    m_raw = n * (avg - q) / denom
    if not (m_raw > 0) or not np.isfinite(m_raw):
        out["reason"] = "当前价位无法拉到保本（所需手数 ≤ 0）"
        return out
    if step <= 0:
        step = 0.01
    try:
        m_out = math.ceil(m_raw / step - 1e-9) * step
        m_out = round(m_out, 8)
    except Exception:
        m_out = m_raw
    if m_out < vmin:
        m_out = vmin
    if vmax > 0 and m_out > vmax + 1e-9:
        out["reason"] = f"所需手数 {m_out:.2f} 超过品种上限 {vmax:g}"
        return out
    out["raw_volume"] = float(m_raw)
    out["volume"] = float(m_out)
    out["ok"] = True
    return out


class PullBeMixin:
    """【限价拉保本】主图/回放窗口共用逻辑：按钮、Alt 鼠标预览、自动手数与下单。"""

    def _make_pull_be_button(self, strip_lay):
        btn = QPushButton("限价拉保本")
        btn.setCheckable(True)
        btn.setEnabled(False)
        self._pull_be_tip = (
            "限价拉保本：同方向持仓 ≥1 单即启用（没有持仓时禁用）。\n"
            "开启后按钮显示 ✓ 并变绿；按住 Alt 移动鼠标：按鼠标价 ± 顶部止盈点数预显示保本价，\n"
            "并算出手数（新单止盈价 = 原持仓 + 新单的加权保本价）。\n"
            "手数按品种最小步长向上取整；按住 Alt 再按 W/S 或右键限价挂单都会使用该手数。")
        btn.setToolTip(self._pull_be_tip)
        btn.toggled.connect(self._on_pull_be_toggled)
        strip_lay.addWidget(btn)
        self.pull_be_btn = btn
        return btn

    def _init_pull_be(self):
        self._pull_be_cache = None
        self._pull_be_plan = None
        self._pull_be_line = pg.InfiniteLine(
            angle=0, pos=0, movable=False,
            pen=pg.mkPen("#ffb300", width=1, style=Qt.DashLine, dash=[4, 4]))
        self._pull_be_line.setZValue(1.8)
        self._pull_be_line.setVisible(False)
        self.plot.addItem(self._pull_be_line, ignoreBounds=True)
        self._pull_be_label = pg.TextItem("", color="#ffd54f", anchor=(1, 0.5),
                                          fill=pg.mkBrush("#1a1a1a"))
        self._pull_be_label.setZValue(1.9)
        self._pull_be_label.setVisible(False)
        self.plot.addItem(self._pull_be_label, ignoreBounds=True)
        self._pull_be_timer = QTimer(self)
        self._pull_be_timer.setInterval(40)   # 按住 Alt 时轮询鼠标位置；松开 Alt 自动隐藏预览
        self._pull_be_timer.timeout.connect(self._pull_be_timer_tick)

    def _pull_be_mode_on(self):
        try:
            return bool(self.pull_be_btn.isChecked())
        except Exception:
            return False

    def _pull_be_alt_held(self):
        try:
            return bool(QApplication.keyboardModifiers() & Qt.AltModifier)
        except Exception:
            return False

    def _pull_be_cursor_price(self):
        """鼠标在图表绘图区内的价格；不在则 None。"""
        try:
            gpos = QCursor.pos()
            vp = self.plot.viewport()
            lp = vp.mapFromGlobal(gpos)
            if not vp.rect().contains(lp):
                return None
            scene_pos = self.plot.mapToScene(lp)
            return float(self.vb.mapSceneToView(scene_pos).y())
        except Exception:
            return None

    def _on_pull_be_toggled(self, checked):
        btn = getattr(self, "pull_be_btn", None)
        if btn is not None:
            try:
                # 开启状态要明显：✓ + 绿色高亮（和「画矩形」一致）
                btn.setText("✓ 限价拉保本" if checked else "限价拉保本")
                if checked:
                    btn.setStyleSheet(
                        "QPushButton { background-color: #2e7d32; color: #ffffff; padding: 5px 14px; }"
                        "QPushButton:hover { background-color: #388e3c; }")
                    btn.setToolTip("限价拉保本已开启：按住 Alt 移动鼠标预览保本价/手数；"
                                   "Alt+W(下方买入限价) / Alt+S(上方卖出限价) 或右键限价挂单；再点此按钮关闭。")
                else:
                    btn.setStyleSheet("")
                    btn.setToolTip(getattr(self, "_pull_be_tip", "限价拉保本"))
            except Exception:
                pass
        try:
            if checked:
                self._pull_be_timer.start()
            else:
                self._pull_be_timer.stop()
                self._hide_pull_be_preview()
        except Exception:
            pass
        try:
            mw = getattr(self, "_mainwin", None)
            if mw is not None:
                if checked:
                    mw.statusBar().showMessage(
                        "限价拉保本已开启：按住 Alt 移动鼠标预览保本价/手数；按 Alt+W（下方买入限价）"
                        "或 Alt+S（上方卖出限价），也可右键限价挂单；再点按钮可关闭", 6000)
                else:
                    mw.statusBar().showMessage("限价拉保本已关闭（恢复普通挂单）", 3000)
        except Exception:
            pass

    def _hide_pull_be_preview(self):
        self._pull_be_plan = None
        for attr in ("_pull_be_line", "_pull_be_label"):
            it = getattr(self, attr, None)
            if it is not None:
                try:
                    it.setVisible(False)
                except Exception:
                    pass

    def _pull_be_timer_tick(self):
        if not self._pull_be_mode_on():
            try:
                self._pull_be_timer.stop()
            except Exception:
                pass
            self._hide_pull_be_preview()
            return
        if not self._pull_be_alt_held():
            self._hide_pull_be_preview()
            return
        price = self._pull_be_cursor_price()
        if price is None:
            self._hide_pull_be_preview()
            return
        self._update_pull_be_preview(price)

    def _update_pull_be_preview(self, price):
        if not self._pull_be_mode_on():
            self._hide_pull_be_preview()
            return
        plan = self._pull_be_calc(price)
        self._pull_be_plan = plan
        try:
            (x0, x1), _yr = self.vb.viewRange()
        except Exception:
            x0, x1 = 0.0, 1.0
        gd = plan.get("digits", 2)
        digits = int(gd) if gd is not None else 2
        line = getattr(self, "_pull_be_line", None)
        label = getattr(self, "_pull_be_label", None)
        if line is None or label is None:
            return
        if plan.get("ok"):
            q = float(plan["target"])
            line.setPos(q)
            line.setVisible(True)
            label.setPos(x1, q)
            label.setText(f"限价拉保本 · 手数 {plan['volume']:.2f} · 保本价 {q:.{digits}f}")
        else:
            line.setVisible(False)
            label.setPos(x1, float(price))
            label.setText(f"限价拉保本：{plan.get('reason', '无法计算')}")
        label.setVisible(True)

    def _update_pull_be_enabled(self):
        """同方向持仓 ≥1 单即可启用按钮；没有同方向持仓时自动退出模式并收起预览。"""
        try:
            longs, shorts = self._pull_be_entries(False)
            enabled = len(longs) >= 1 or len(shorts) >= 1
        except Exception:
            enabled = False
        btn = getattr(self, "pull_be_btn", None)
        if btn is None:
            return
        try:
            if not enabled and btn.isChecked():
                btn.setChecked(False)
            btn.setEnabled(bool(enabled))
        except Exception:
            pass
        if not enabled:
            self._hide_pull_be_preview()

    def _pull_be_calc(self, price, fresh=False):
        """计算拉保本计划；fresh=True 时重新读取持仓（下单前用，避免用旧缓存）。"""
        try:
            longs, shorts = self._pull_be_entries(bool(fresh))
        except Exception:
            longs, shorts = [], []
        try:
            meta = self._pull_be_meta()
        except Exception:
            meta = {}
        try:
            current = self._pull_be_current()
        except Exception:
            current = None
        try:
            tpp = int(self.tp_spin.value())
        except Exception:
            tpp = 0
        return pull_be_plan(longs, shorts, price, tpp, meta, current)

    def _pull_be_submit(self, plan):
        """按拉保本计划挂限价单：volume/tp 用计划值，止损仍按顶部止损点数。"""
        sl = 0.0
        try:
            is_long = bool(plan.get("is_long"))
            dsl, _dtp = self._default_sltp_prices(is_long, ref_price=plan["price"])
            sl = float(dsl or 0.0)
            gd = plan.get("digits", 2)
            digits = int(gd) if gd is not None else 2
            if sl > 0:
                sl = round(sl, digits)
        except Exception:
            sl = 0.0
        self._submit_pending_order(plan["price"], is_buy=bool(plan.get("is_long")),
                                   is_stop=False, volume=float(plan["volume"]),
                                   sl=sl, tp=float(plan["target"]))


class ChartWindow(PullBeMixin, QMdiSubWindow):
    """单个品种的纯价格路径子窗口（缩放/平移由 pyqtgraph 内置）。"""

    def moveEvent(self, ev):
        super().moveEvent(ev)
        self._clamp_to_mdi()

    def _clamp_to_mdi(self):
        """自由窗口模式下把窗口限制在 MDI 可视区域内，不允许拖出边界。"""
        area = self.mdiArea()
        if area is None or self.isMaximized() or self.isMinimized():
            return
        vr = area.viewport().rect()
        g = self.geometry()
        nx = min(max(g.x(), 0), max(0, vr.width() - g.width()))
        ny = min(max(g.y(), 0), max(0, vr.height() - g.height()))
        if nx != g.x() or ny != g.y():
            self.move(nx, ny)

    def _on_strip_context_menu(self, pos):
        # 已脱离成独立窗口时：右击顶部工具条 → 复原（停靠回标签页）
        if self.mdiArea() is not None:
            return
        menu = QMenu(self)
        act = menu.addAction("复原（停靠回主窗口标签页）")
        chosen = menu.exec(self.sender().mapToGlobal(pos))
        if chosen == act:
            mw = getattr(self, "_mainwin", None)
            if mw is not None:
                mw._redock_subwindow(self)

    def contextMenuEvent(self, ev):
        # 独立窗口：空白处右击也能「复原」（图内右键菜单仍走 plot 的 挂单/预警）
        if self.mdiArea() is None:
            menu = QMenu(self)
            act = menu.addAction("复原（停靠回主窗口标签页）")
            if menu.exec(ev.globalPos()) == act:
                mw = getattr(self, "_mainwin", None)
                if mw is not None:
                    mw._redock_subwindow(self)
            return
        super().contextMenuEvent(ev)

    def __init__(self, manager, symbol, notify=None, get_volume=None, add_alert=None, get_alerts=None,
                 sltp=None, on_sltp_changed=None, volume=None, on_volume_changed=None):
        super().__init__()
        self.manager = manager
        self.symbol = symbol
        self.notify = notify
        self.get_volume = get_volume
        self.add_alert = add_alert
        self.get_alerts = get_alerts
        self.times_msc = None
        self.prices = None
        self.last_bid = None
        self.last_ask = None
        self._backfilling = False
        self.hist = None          # 历史 K 线（按当前 LOD）：{"t","o","h","l","c"}，t 为服务器秒
        self.hist_ticks = None    # 历史 tick 价格路径（LOD0）：{"t","p"}，t 为服务器毫秒
        self._hist_lod = None     # 当前历史 LOD：0=tick, 1=M1, 2=M5, 3=M15
        self._hist_cover = None   # 已加载的历史窗口 (ms0, ms1)
        self.lod_mode = "auto"    # LOD 下拉：auto=按缩放自动；0..3=固定只显示该级别
        self._tmap_x = None       # 时间空档压缩映射 knots：真实 x(UTC秒) …
        self._tmap_y = None       #                        … → 显示 x（空档被压掉后）
        self.setWindowTitle(symbol)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.resize(780, 420)

        axis = DragZoomDateAxis(orientation="bottom", utcOffset=-2 * 3600)
        y_axis = DragZoomPriceAxis(orientation="right")
        self.vb = DrawViewBox(symbol=symbol)
        self.vb.on_density_drawn = self._on_density_selection   # 选区密度：拖完框 → 回调
        self.plot = pg.PlotWidget(plotItem=DefaultViewPlotItem(axisItems={"bottom": axis, "right": y_axis}, viewBox=self.vb, default_view_fn=self.default_view))
        self.plot.showGrid(x=True, y=True, alpha=0.15)
        self.plot.setLabel("right", "价格")
        self.plot.setLabel("bottom", "时间")
        self.plot.getPlotItem().showAxis("right")
        self.plot.getPlotItem().hideAxis("left")
        self.plot.getPlotItem().showButtons()
        try:
            # 整视口重绘：避免局部刷新模式下自定义图形项/标签偶尔留下残影（图内性能已按视野缓存）
            self.plot.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        except Exception:
            pass

        self.curve = self.plot.plot([], [], pen=pg.mkPen("#4da6ff", width=1))
        self.curve.setDownsampling(auto=True, method="peak")
        self.curve.setClipToView(True)
        # 历史 K 线（LOD1-3）：M1 / M5 / M15，画在 tick 路径下面
        self.candle_item = CandleItem()
        self.plot.addItem(self.candle_item)
        # 历史 tick 价格路径（LOD0，放大看细节时用）
        self.hist_tick_curve = self.plot.plot([], [], pen=pg.mkPen("#4da6ff", width=1))
        self.hist_tick_curve.setDownsampling(auto=True, method="peak")
        self.hist_tick_curve.setClipToView(True)
        # 专属关键财经消息的提醒线（红色虚线 + 顶部名称标签）
        self.cal_mark_item = CalendarMarkItem()
        self.plot.addItem(self.cal_mark_item, ignoreBounds=True)
        self._cal_label_items = []
        self._cal_label_key = None
        # 实时最佳买卖线：买价(bid) 青 / 卖价(ask) 橙
        self.bid_line = pg.InfiniteLine(angle=0, pen=pg.mkPen(QColor(0, 229, 255, 128), width=2))
        self.ask_line = pg.InfiniteLine(angle=0, pen=pg.mkPen(QColor(255, 145, 0, 128), width=2))
        self.plot.addItem(self.bid_line)
        self.plot.addItem(self.ask_line)
        self.bid_line.setVisible(False)
        self.ask_line.setVisible(False)
        self.v_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen("#808080", style=Qt.DashLine))
        self.h_line = pg.InfiniteLine(angle=0, movable=False, pen=pg.mkPen("#808080", style=Qt.DashLine))
        self.v_line.setVisible(False)
        self.h_line.setVisible(False)
        self.plot.addItem(self.v_line, ignoreBounds=True)
        self.plot.addItem(self.h_line, ignoreBounds=True)
        self.cross_label = pg.TextItem("", color="#e0e0e0", fill="#1a1a1a", anchor=(0, 0))
        self.cross_label.setVisible(False)
        self.plot.addItem(self.cross_label, ignoreBounds=True)
        self.proxy = pg.SignalProxy(self.plot.scene().sigMouseMoved, rateLimit=60, slot=self._on_mouse_moved)
        # 顶部左上角控制条：手数 + ×2 + 只做多/只做空（每个窗口独立）
        container = QWidget()
        container_lay = QVBoxLayout(container)
        container_lay.setContentsMargins(0, 0, 0, 0)
        container_lay.setSpacing(0)
        strip = QWidget()
        strip.setContextMenuPolicy(Qt.CustomContextMenu)
        strip.customContextMenuRequested.connect(self._on_strip_context_menu)
        strip_lay = QHBoxLayout(strip)
        strip_lay.setContentsMargins(4, 2, 4, 2)
        strip_lay.setSpacing(6)
        strip_lay.addWidget(QLabel("手数"))
        self.volume_spin = QDoubleSpinBox()
        self.volume_spin.setRange(0.01, 100.0)
        self.volume_spin.setDecimals(2)
        self.volume_spin.setSingleStep(0.01)
        self.volume_spin.setValue(DEFAULT_VOLUME)
        self.volume_spin.setFixedWidth(80)
        strip_lay.addWidget(self.volume_spin)
        if volume is not None:
            try:
                self.volume_spin.setValue(float(volume))
            except Exception:
                pass
        self._on_volume_changed = on_volume_changed
        self.volume_spin.valueChanged.connect(self._on_volume_spin_changed)
        self.double_btn = QPushButton("×2")
        self.double_btn.setFixedWidth(38)
        self.double_btn.clicked.connect(self._double_volume)
        self.double_btn.setToolTip("手数 ×2（快捷键 Q）")
        strip_lay.addWidget(self.double_btn)
        self.half_btn = QPushButton("/2")
        self.half_btn.setFixedWidth(38)
        self.half_btn.clicked.connect(self._half_volume)
        self.half_btn.setToolTip("手数 /2（快捷键 E）")
        strip_lay.addWidget(self.half_btn)
        strip_lay.addWidget(QLabel("止损"))
        self.sl_spin = QSpinBox()
        self.sl_spin.setRange(0, 1000000)
        self.sl_spin.setSingleStep(10)
        self.sl_spin.setSuffix(" 点")
        self.sl_spin.setFixedWidth(78)
        self.sl_spin.setToolTip("默认止损（点）；0 = 不设；按品种记忆")
        strip_lay.addWidget(self.sl_spin)
        strip_lay.addWidget(QLabel("止盈"))
        self.tp_spin = QSpinBox()
        self.tp_spin.setRange(0, 1000000)
        self.tp_spin.setSingleStep(10)
        self.tp_spin.setSuffix(" 点")
        self.tp_spin.setFixedWidth(78)
        self.tp_spin.setToolTip("默认止盈（点）；0 = 不设；按品种记忆")
        strip_lay.addWidget(self.tp_spin)
        self._make_pull_be_button(strip_lay)   # 止盈右边：限价拉保本（同方向≥1单即可启用）
        if sltp:
            self.sl_spin.setValue(int(sltp.get("sl", 0)))
            self.tp_spin.setValue(int(sltp.get("tp", 0)))
        self._on_sltp_changed = on_sltp_changed
        self.sl_spin.valueChanged.connect(self._on_sltp_spin_changed)
        self.tp_spin.valueChanged.connect(self._on_sltp_spin_changed)
        self.long_only = QCheckBox("只做多")
        self.long_only.toggled.connect(self._on_long_only_toggled)
        strip_lay.addWidget(self.long_only)
        self.short_only = QCheckBox("只做空")
        self.short_only.toggled.connect(self._on_short_only_toggled)
        strip_lay.addWidget(self.short_only)
        self.rect_btn = QPushButton("画矩形")
        self.rect_btn.setCheckable(True)
        self.rect_btn.setToolTip("点击开启/关闭画矩形（开启时按钮显示 ✓ 并变绿）")
        self.rect_btn.toggled.connect(self._toggle_rect_mode)
        strip_lay.addWidget(self.rect_btn)
        self.density_box_btn = QPushButton("选区密度")
        self.density_box_btn.setCheckable(True)
        self.density_box_btn.setToolTip(
            "点击开启/关闭选区密度：在图上拖一个框 → 框内按价位画 tick 次数（横向毛刺，POC 黄虚线）")
        self.density_box_btn.toggled.connect(self._toggle_density_box_mode)
        strip_lay.addWidget(self.density_box_btn)
        self.density_cb = QCheckBox("活跃度")
        self.density_cb.toggled.connect(self._toggle_density)
        strip_lay.addWidget(self.density_cb)
        self.width_cb = QCheckBox("活跃度线宽")
        self.width_cb.toggled.connect(self._toggle_activity_width)
        strip_lay.addWidget(self.width_cb)
        strip_lay.addWidget(QLabel("LOD"))
        self.lod_combo = QComboBox()
        self.lod_combo.addItem("自动", "auto")
        self.lod_combo.addItem("LOD0 tick", 0)
        self.lod_combo.addItem("LOD1 M1", 1)
        self.lod_combo.addItem("LOD2 M5", 2)
        self.lod_combo.addItem("LOD3 M15", 3)
        self.lod_combo.setToolTip("自动 = 按缩放切换级别（默认）；选了固定级别 → 整张图只显示该级别（当天也一样）")
        self.lod_combo.currentIndexChanged.connect(self._on_lod_mode_changed)
        strip_lay.addWidget(self.lod_combo)
        self.cal_cb = QCheckBox("启动财经日历" if self.symbol in CAL_ADAPT else "无财经日历")
        if self.symbol in CAL_ADAPT:
            self.cal_cb.setChecked(True)          # 默认开
            self.cal_cb.setToolTip("在图上该品种已适配的关键财经消息位置画红色虚线 + 名称（默认开）")
            self.cal_cb.toggled.connect(self._toggle_cal_marks)
        else:
            self.cal_cb.setEnabled(False)
            self.cal_cb.setToolTip("该品种还没有专属适配")
        strip_lay.addWidget(self.cal_cb)
        strip_lay.addStretch(1)
        container_lay.addWidget(strip)
        container_lay.addWidget(self.plot)
        self.setWidget(container)
        self.plot.getPlotItem().vb.sigRangeChanged.connect(self._on_range_changed)
        self.plot.getPlotItem().vb.sigRangeChanged.connect(self._on_density_range_changed)
        self.plot.getPlotItem().vb.sigRangeChanged.connect(self._on_arrow_range_changed)
        self.plot.getPlotItem().vb.sigResized.connect(lambda *args: self._update_axis_tags())

        self.trader = Trader(symbol=symbol)
        si = self.manager.symbol_info(symbol)
        self.contract_size = si.trade_contract_size if si else 1.0
        self.entry_lines = []
        self._pos_sig = None      # 持仓/挂单结构签名（没变就只改浮盈文字，不重建线/标签）
        self._pos_refs = []       # 每个持仓对应 {ticket, entry_line, entry_label, sl_label, tp_label}
        self._axis_tags = []   # 右侧价格轴上的保本价彩色标签
        self.arrow_items = []
        self._deal_item = None
        self.separator_lines = []
        self.alert_lines = []
        self._density_bars = None
        self._density_centers = None
        self._density_norm = None
        self._density_width = 5.0
        self._act_curve = None

        self.plot.getPlotItem().vb.setMenuEnabled(False)
        self.plot.setContextMenuPolicy(Qt.CustomContextMenu)
        self.plot.customContextMenuRequested.connect(self._show_context_menu)

        self._init_pull_be()
        self.load_history()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(POLL_MS)
        self.pos_timer = QTimer(self)
        self.pos_timer.timeout.connect(self.refresh_positions)
        self.pos_timer.timeout.connect(self.refresh_deals)
        self.pos_timer.timeout.connect(self.refresh_alerts)
        self.pos_timer.start(500)   # 浮盈标签 / 成交箭头等刷新更快（本地算 PnL，成本 ~2ms）
        self.refresh_positions()
        self.refresh_deals()
        self.refresh_alerts()

    # ---------- 数据 ----------
    def load_history(self):
        try:
            ticks = self.manager.days_ticks(self.symbol, INITIAL_DAYS)
            if ticks is not None and len(ticks):
                tm = ticks["time_msc"].astype(np.int64)
                bid = ticks["bid"].astype(np.float64)
                ask = ticks["ask"].astype(np.float64)
                self.times_msc = tm
                self.prices = (bid + ask) / 2.0
                self.last_bid = float(bid[-1])
                self.last_ask = float(ask[-1])
                self.manager.save_ticks(self.symbol, ticks, overwrite=True)
            else:
                self.times_msc = None
                self.prices = None
                self.last_bid = None
                self.last_ask = None
        except Exception as e:
            self.times_msc = None
            self.prices = None
            self.last_bid = None
            self.last_ask = None
            self.plot.setTitle(f"{self.symbol} 加载失败: {e}")
        # 历史数据不预读：只按当前视野按需加载（见 _refresh_hist_view）
        self._rebuild_gap_map()
        self._sync_axis_time_map()
        self._backfilling = True
        try:
            self.redraw()
        finally:
            self._backfilling = False
        self.default_view()                       # 设默认视图 → 触发按需加载该窗口的 LOD
        self.refresh_day_separators(force=True)

    @staticmethod
    def _server_midnight():
        """服务器墙钟的今天 0 点（用 UTC 包住墙钟值，和 copy_*_range 的时间约定一致）。"""
        now = datetime.now(timezone.utc) + timedelta(milliseconds=SERVER_OFFSET_MS)
        return datetime(now.year, now.month, now.day, tzinfo=timezone.utc)

    def _server_midnight_ms(self):
        return int(self._server_midnight().timestamp() * 1000)

    def _pick_hist_lod(self, span_sec):
        """历史 LOD：≤2h tick 价格路径(0)；≤8h M1(1)；≤3天 M5(2)；更宽 M15(3)。"""
        s0, s1, s2 = HIST_LOD_SPANS
        if span_sec <= s0:
            return 0
        if span_sec <= s1:
            return 1
        if span_sec <= s2:
            return 2
        return 3

    def _clear_hist_display(self):
        """当前视野全是今天 tick → 不需要历史图层。"""
        if self._hist_lod is None and self.hist is None and self.hist_ticks is None:
            return
        self.hist = None
        self.hist_ticks = None
        self._hist_lod = None
        self._hist_cover = None
        try:
            self.candle_item.clear()
            self.hist_tick_curve.setData([], [])
        except Exception:
            pass
        self._update_title()

    # ---------- 时间空档合并（休市/休盘空白自动压缩） ----------
    def _rebuild_gap_map(self):
        """用已加载的数据自动找空档：相邻数据间隔 > GAP_MIN_SEC → 视为休市，压成 GAP_KEEP_SEC。"""
        try:
            parts = []
            if self.times_msc is not None and len(self.times_msc):
                parts.append(self.times_msc.astype(np.int64) // 1000)
            if self.hist_ticks is not None and len(self.hist_ticks.get("t", [])):
                parts.append(self.hist_ticks["t"].astype(np.int64) // 1000)
            if self.hist is not None and len(self.hist.get("t", [])):
                parts.append(self.hist["t"].astype(np.int64))
            if not parts:
                self._tmap_x = self._tmap_y = None
                return
            secs = np.unique(np.concatenate(parts)).astype(np.int64)
            if len(secs) < 2:
                self._tmap_x = self._tmap_y = None
                return
            real = secs.astype(np.float64) - SERVER_OFFSET_MS / 1000.0
            gi = np.where(np.diff(real) > GAP_MIN_SEC)[0]
            if len(gi) == 0:
                self._tmap_x = self._tmap_y = None
                return
            xs = [float(real[0])]
            ys = [float(real[0])]
            removed = 0.0
            for i in gi:
                a = float(real[i]); b = float(real[i + 1])
                if a > xs[-1]:
                    xs.append(a); ys.append(a - removed)
                removed += (b - a) - GAP_KEEP_SEC
                if b > xs[-1]:
                    xs.append(b); ys.append(b - removed)
            if float(real[-1]) > xs[-1]:
                xs.append(float(real[-1])); ys.append(float(real[-1]) - removed)
            xs = np.asarray(xs, float); ys = np.asarray(ys, float)
            ext = 1e7
            self._tmap_x = np.concatenate([[xs[0] - ext], xs, [xs[-1] + ext]])
            self._tmap_y = np.concatenate([[ys[0] - ext], ys, [ys[-1] + ext]])
        except Exception:
            self._tmap_x = self._tmap_y = None

    def _ct(self, x):
        """真实时间 x → 显示 x（空档合并后）。"""
        try:
            if self._tmap_x is None:
                return x
            return np.interp(x, self._tmap_x, self._tmap_y)
        except Exception:
            return x

    def _ut(self, x):
        """显示 x → 真实时间 x。"""
        try:
            if self._tmap_y is None:
                return x
            return np.interp(x, self._tmap_y, self._tmap_x)
        except Exception:
            return x

    def _plot_hist_layers(self):
        """把当前 hist / hist_ticks 按压缩后的 x 画出来。"""
        try:
            if self._hist_lod == 0 and self.hist_ticks is not None and len(self.hist_ticks.get("t", [])):
                tm = self.hist_ticks["t"].astype(np.float64) / 1000.0 - SERVER_OFFSET_MS / 1000.0
                self.hist_tick_curve.setData(self._ct(tm), self.hist_ticks["p"])
            elif self._hist_lod in (1, 2, 3) and self.hist is not None and len(self.hist.get("t", [])):
                t = self.hist["t"].astype(np.float64) - SERVER_OFFSET_MS / 1000.0
                bar_sec = HIST_LOD_TF.get(self._hist_lod, 15) * 60.0
                self.candle_item.set_data(self._ct(t), self.hist["o"], self.hist["h"],
                                          self.hist["l"], self.hist["c"], bar_sec=bar_sec)
        except Exception:
            pass

    def _sync_axis_time_map(self):
        """把压缩/还原函数交给 x 轴，让刻度标签仍显示真实时间。"""
        try:
            ax = self.plot.getPlotItem().getAxis("bottom")
            if self._tmap_x is None:
                ax._ct_fn = None
                ax._ut_fn = None
            else:
                ax._ct_fn = self._ct
                ax._ut_fn = self._ut
            ax.picture = None
            ax.update()
        except Exception:
            pass

    def _after_gap_map_change(self, x0, x1, rx0, rx1):
        """空档映射变了：保持原来的真实时间视野，并用新坐标重画今天的 tick 曲线。"""
        self._sync_axis_time_map()
        try:
            vb = self.plot.getPlotItem().vb
            nx0 = float(self._ct(rx0)); nx1 = float(self._ct(rx1))
            if nx1 > nx0 and (abs(nx0 - x0) > 1e-9 or abs(nx1 - x1) > 1e-9):
                vb.setXRange(nx0, nx1, padding=0)
        except Exception:
            pass
        self.redraw()

    def _refresh_hist_view(self, force=False):
        """按当前视野按需加载历史（只取窗口内数据）：LOD 由视野跨度决定。

        LOD0 = tick 价格路径（放大看细节），LOD1 = M1，LOD2 = M5，LOD3 = M15；
        今天永远用 tick 路径（self.times_msc/self.curve），历史只处理今天 0 点以前。
        """
        if self._backfilling:
            return
        self._backfilling = True
        try:
            vb = self.plot.getPlotItem().vb
            x0, x1 = vb.viewRange()[0]
            rx0 = float(self._ut(x0)); rx1 = float(self._ut(x1))
            span = float(rx1 - rx0)
            today0 = self._server_midnight_ms()
            ms0 = int(rx0 * 1000) + SERVER_OFFSET_MS
            ms1 = int(rx1 * 1000) + SERVER_OFFSET_MS
            if ms1 <= ms0:
                return
            mode = getattr(self, "lod_mode", "auto")
            fixed = (mode != "auto")
            if (not fixed) and ms0 >= today0:
                # 只有今天的视野：历史图层不需要
                if self._hist_lod is not None or self.hist is not None or self.hist_ticks is not None:
                    self._clear_hist_display()
                    self._rebuild_gap_map()
                    self._plot_hist_layers()
                    self._after_gap_map_change(x0, x1, rx0, rx1)
                return
            if not fixed:
                lod = self._pick_hist_lod(span)
                tgt0, tgt1 = ms0, min(ms1, today0)
            else:
                # 固定级别：整个可见范围（含当天）统一用这一级
                lod = int(mode)
                now_ms = int(time.time() * 1000) + SERVER_OFFSET_MS
                tgt0, tgt1 = ms0, min(ms1, now_ms)
            # 前后各留 50% 缓冲（少重复请求），仍然只取「当前窗口附近」的数据
            pad_ms = int(max(span * 0.5, 600) * 1000)
            req0 = max(0, tgt0 - pad_ms)
            req1 = tgt1 + pad_ms
            if not fixed:
                req1 = min(req1, today0)
            else:
                req1 = min(req1, int(time.time() * 1000) + SERVER_OFFSET_MS + 60000)
            cov = self._hist_cover
            if (not force) and lod == self._hist_lod and cov is not None and cov[0] <= tgt0 and cov[1] >= tgt1:
                return   # 已覆盖当前视野，不重复拉数据
            d0 = datetime.fromtimestamp(req0 / 1000.0, tz=timezone.utc)
            d1 = datetime.fromtimestamp(req1 / 1000.0, tz=timezone.utc)
            if lod == 0:
                ticks = self.manager.ticks_range(self.symbol, d0, d1)
                self.candle_item.clear()
                if ticks is None or len(ticks) == 0:
                    self.hist = None
                    self.hist_ticks = None
                    self.hist_tick_curve.setData([], [])
                else:
                    tm = ticks["time_msc"].astype(np.int64)
                    mid = (ticks["bid"].astype(np.float64) + ticks["ask"].astype(np.float64)) / 2.0
                    self.hist_ticks = {"t": tm, "p": mid}
                    self.hist = None
            else:
                tf = HIST_LOD_TF.get(lod, 15)
                rates = self.manager.rates_range(self.symbol, tf, d0, d1)
                self.hist_tick_curve.setData([], [])
                self.hist_ticks = None
                if rates is None or len(rates) == 0:
                    self.candle_item.clear()
                    self.hist = None
                else:
                    t = rates["time"].astype(np.int64)
                    self.hist = {
                        "t": t,
                        "o": rates["open"].astype(np.float64),
                        "h": rates["high"].astype(np.float64),
                        "l": rates["low"].astype(np.float64),
                        "c": rates["close"].astype(np.float64),
                    }
            self._hist_lod = lod
            self._hist_cover = (req0, req1)
            self._rebuild_gap_map()
            self._plot_hist_layers()
            self._after_gap_map_change(x0, x1, rx0, rx1)
            self._apply_today_curve_visibility()
            self._update_title()
        except Exception:
            pass
        finally:
            self._backfilling = False

    def _update_title(self):
        try:
            has_tick = self.times_msc is not None and len(self.times_msc) > 0
            if has_tick:
                quote = f"   买 {self.last_bid:.2f} / 卖 {self.last_ask:.2f}" if self.last_bid is not None else ""
                title = f"{self.symbol}   {len(self.times_msc)} tick   最新 {self.prices[-1]:.2f}{quote}"
            else:
                title = self.symbol
            lod = getattr(self, "_hist_lod", None)
            tag = "历史" if getattr(self, "lod_mode", "auto") == "auto" else "固定"
            if lod == 0 and self.hist_ticks is not None and len(self.hist_ticks["t"]):
                title += f"   ·   {tag} LOD0 tick {len(self.hist_ticks['t'])}"
            elif lod in (1, 2, 3) and self.hist is not None and len(self.hist["t"]):
                name = {1: "M1", 2: "M5", 3: "M15"}[lod]
                title += f"   ·   {tag} LOD{lod} {name} {len(self.hist['t'])} 根"
            self.plot.setTitle(title)
        except Exception:
            pass

    def _fit_y_to_view(self):
        """把 Y 轴拟合到当前可见的数据（tick + 当前历史 LOD）。"""
        try:
            vb = self.plot.getPlotItem().vb
            x0, x1 = vb.viewRange()[0]
            lo = hi = None
            if self.times_msc is not None and len(self.times_msc):
                xs = self._ct((self.times_msc - SERVER_OFFSET_MS) / 1000.0)
                i0 = int(np.searchsorted(xs, x0)); i1 = int(np.searchsorted(xs, x1)) + 1
                if i1 > i0:
                    seg = self.prices[i0:i1]
                    lo, hi = float(np.nanmin(seg)), float(np.nanmax(seg))
            if self._hist_lod == 0 and self.hist_ticks is not None and len(self.hist_ticks["t"]):
                xs = self._ct(self.hist_ticks["t"].astype(np.float64) / 1000.0 - SERVER_OFFSET_MS / 1000.0)
                i0 = int(np.searchsorted(xs, x0)); i1 = int(np.searchsorted(xs, x1)) + 1
                if i1 > i0:
                    seg = self.hist_ticks["p"][i0:i1]
                    a, b = float(np.nanmin(seg)), float(np.nanmax(seg))
                    lo = a if lo is None else min(lo, a)
                    hi = b if hi is None else max(hi, b)
            elif self._hist_lod in (1, 2, 3) and self.hist is not None and len(self.hist["t"]):
                xs = self._ct(self.hist["t"].astype(np.float64) - SERVER_OFFSET_MS / 1000.0)
                i0 = int(np.searchsorted(xs, x0)); i1 = int(np.searchsorted(xs, x1)) + 1
                if i1 > i0:
                    a = float(np.nanmin(self.hist["l"][i0:i1])); b = float(np.nanmax(self.hist["h"][i0:i1]))
                    lo = a if lo is None else min(lo, a)
                    hi = b if hi is None else max(hi, b)
            if lo is None or hi is None or hi <= lo:
                return
            pad = (hi - lo) * 0.05 or hi * 0.0005
            vb.setYRange(lo - pad, hi + pad, padding=0.02)
        except Exception:
            pass

    def poll(self):
        try:
            if self.times_msc is None or len(self.times_msc) == 0:
                return
            last_ms = int(self.times_msc[-1])
            new = self.manager.new_ticks(self.symbol, last_ms)
            if new is not None and len(new):
                tm_all = new["time_msc"].astype(np.int64)
                bid = new["bid"].astype(np.float64)
                ask = new["ask"].astype(np.float64)
                # MT5 copy_ticks_range 会把 start 截到整秒 → 会带回同一秒里已经收过的 tick。
                # 以前把原始 new 原样 save_ticks → 每秒内的旧 tick 被重复追加（tick_data 重复的根因）。
                # 现在只保留真正新的：> last_ms；同毫秒的按「已有条数」跳过已收的、保留多出来的。
                keep = tm_all > last_ms
                eq_idx = np.flatnonzero(tm_all == last_ms)
                if len(eq_idx):
                    have = int(np.count_nonzero(self.times_msc == last_ms))
                    extra = eq_idx[have:]
                    if len(extra):
                        keep[extra] = True
                tm = tm_all[keep]
                mid = (bid[keep] + ask[keep]) / 2.0
                if len(tm):
                    self.times_msc = np.concatenate([self.times_msc, tm])
                    self.prices = np.concatenate([self.prices, mid])
                    self.last_bid = float(bid[keep][-1])
                    self.last_ask = float(ask[keep][-1])
                    try:
                        self._update_density_on_new_ticks(tm, mid)   # 选区密度：新 tick 进来累加
                    except Exception:
                        pass
                    # 跨天（或隔了几天的周末后重新有 tick）：tick 数组只保留「今天」的。
                    # 昨天及更早的 tick 归历史 LOD（K线 / 历史 tick 路径）显示；不然昨天的
                    # tick 曲线还会和昨天的历史 K 线同时画出来 → 重叠。
                    day_changed = False
                    try:
                        today0 = self._server_midnight_ms()
                        if int(self.times_msc[0]) < today0:
                            mask = self.times_msc >= today0
                            if mask.any():
                                self.times_msc = self.times_msc[mask]
                                self.prices = self.prices[mask]
                                day_changed = True
                    except Exception:
                        pass
                    self.redraw()
                    if day_changed:
                        # 新的一天：按当前视野重载历史（昨天变成 LOD K线/历史tick），再刷新分隔线和日历标记
                        self._refresh_hist_view(force=True)
                        try:
                            self.refresh_day_separators(force=True)
                        except Exception:
                            pass
                        self._refresh_cal_marks()
                    elif getattr(self, "lod_mode", "auto") != "auto":
                        # 固定 LOD 时 K 线/整段 tick 来自按视野快照的拉取 → 有行情时每秒左右刷新一次
                        tnow = time.monotonic()
                        if tnow - getattr(self, "_hist_live_ts", 0.0) > 1.0:
                            self._hist_live_ts = tnow
                            self._refresh_hist_view(force=True)
                    try:
                        # 只存真正新的 tick（new[keep]）——不能存原始 new：同一秒里已收过的会被重复追加
                        self.manager.save_ticks(self.symbol, new[keep], overwrite=False)
                    except Exception:
                        pass
        except Exception:
            pass

    # ---------- 绘制 ----------
    def redraw(self):
        has_tick = self.times_msc is not None and len(self.times_msc) > 0
        if has_tick:
            x = self._ct((self.times_msc - SERVER_OFFSET_MS) / 1000.0)
            y = self.prices
            self.curve.setData(x, y)
            if self.last_bid is not None and self.last_ask is not None:
                self.bid_line.setPos(self.last_bid)
                self.ask_line.setPos(self.last_ask)
                self.bid_line.setVisible(True)
                self.ask_line.setVisible(True)
        self._update_title()
        self._apply_today_curve_visibility()
        if has_tick and self.density_cb.isChecked():
            self._compute_density_data()
            self._refresh_density_bars()
        if has_tick and self.width_cb.isChecked():
            self._update_activity_curve()

    def _on_mouse_moved(self, evt):
        pos = evt[0]
        vb = self.plot.getPlotItem().vb
        if vb.sceneBoundingRect().contains(pos):
            mouse = vb.mapSceneToView(pos)
            self.v_line.setPos(mouse.x())
            self.h_line.setPos(mouse.y())
            self.v_line.setVisible(True)
            self.h_line.setVisible(True)
            off = time_display_offset_sec(getattr(self, "_time_mode", "server"))
            t = datetime.fromtimestamp(float(self._ut(mouse.x())) + off, tz=timezone.utc)
            self.cross_label.setText(f"{mouse.y():.2f}  {t.strftime('%H:%M:%S')}")
            self.cross_label.setPos(mouse.x(), mouse.y())
            self.cross_label.setVisible(True)
        else:
            self.v_line.setVisible(False)
            self.h_line.setVisible(False)
            self.cross_label.setVisible(False)

    def apply_time_mode(self, mode=None):
        """按「个性化 → 时间显示」刷新 x 轴刻度（server=UTC+2 / local=GMT+8）。"""
        try:
            if mode is None:
                mw = getattr(self, "_mainwin", None)
                mode = getattr(mw, "time_mode", getattr(self, "_time_mode", "server"))
            self._time_mode = "local" if mode == "local" else "server"
            ax = self.plot.getPlotItem().getAxis("bottom")
            ax.utcOffset = pg_utc_offset(self._time_mode)   # pyqtgraph 0.14 符号相反
            ax.picture = None      # 让 axis 重新生成刻度
            ax.update()
        except Exception:
            pass

    def default_view(self):
        vb = self.plot.getPlotItem().vb
        last_ms = None
        if self.times_msc is not None and len(self.times_msc):
            last_ms = int(self.times_msc[-1])
        else:
            try:
                tk = self.manager.current_tick(self.symbol)   # 休市（周末）时取最后 tick 的时间
                if tk is not None:
                    last_ms = int(tk.time_msc)
            except Exception:
                last_ms = None
        if last_ms is None:
            return
        last_t = (last_ms - SERVER_OFFSET_MS) / 1000.0
        first_t = last_t - DEFAULT_VIEW_SECONDS
        vb.setXRange(float(self._ct(first_t)), float(self._ct(last_t)), padding=0.02)   # 显示坐标（空档已压缩）
        self._refresh_hist_view()
        self._fit_y_to_view()

    def _on_range_changed(self):
        if self._backfilling:
            return
        try:
            self._refresh_hist_view()
            self.refresh_day_separators()
            self._refresh_cal_marks()
        except Exception:
            pass

    def _toggle_cal_marks(self, on=True):
        """「启动财经日历」勾选框：显示/隐藏专属关键消息的红色虚线标记。"""
        self._cal_label_key = None
        self._refresh_cal_marks()

    def _clear_cal_labels(self):
        for _x, it in getattr(self, "_cal_label_items", []):
            try:
                self.plot.removeItem(it)
            except Exception:
                pass
        self._cal_label_items = []
        self._cal_label_key = None

    def _refresh_cal_marks(self):
        """专属关键财经消息 → 红色竖虚线（只画视野内）+ 顶部名称标签。"""
        try:
            cb = getattr(self, "cal_cb", None)
            if cb is None or not cb.isEnabled() or not cb.isChecked():
                self.cal_mark_item.clear()
                self._clear_cal_labels()
                return
            evs = adapted_calendar_marks(self.symbol)
            if not evs:
                self.cal_mark_item.clear()
                self._clear_cal_labels()
                try:
                    self.cal_cb.setToolTip(
                        "没有已适配的财经事件：请确认已在 MT5 里运行 CalendarExport 导出财经日历"
                        "（财经日历 dock 里有没有事件？）")
                except Exception:
                    pass
                return
            xs = self._ct(np.array([a for a, _ in evs], dtype=np.float64))
            self.cal_mark_item.set_data(xs)
            vb = self.plot.getPlotItem().vb
            x0, x1 = vb.viewRange()[0]
            i0 = int(np.searchsorted(xs, x0))
            i1 = int(np.searchsorted(xs, x1))
            try:
                self.cal_cb.setToolTip(
                    f"已匹配 {len(evs)} 个 XAUUSD 关键消息时刻；当前视野内 {max(0, i1 - i0)} 个"
                    "（只画视野内的；缩放到有事件的日期就能看到红色虚线）")
            except Exception:
                pass
            key = (i0, i1)
            if key != getattr(self, "_cal_label_key", None):
                self._clear_cal_labels()
                self._cal_label_key = key
                if 0 < i1 - i0 <= 30:          # 太多就不画字，免得糊成一片
                    ytop = vb.viewRange()[1][1]
                    for i in range(i0, i1):
                        it = pg.TextItem(evs[i][1], color="#ff5252", anchor=(0, 0))
                        it.setZValue(1.9)
                        self.plot.addItem(it, ignoreBounds=True)
                        it.setPos(float(xs[i]), ytop)
                        self._cal_label_items.append((float(xs[i]), it))
            ytop = vb.viewRange()[1][1]
            for x, it in getattr(self, "_cal_label_items", []):
                it.setPos(x, ytop)
        except Exception:
            pass

    # ---------- 执行 ----------
    def _msg(self, text):
        if self.notify:
            self.notify(text)

    def _volume(self):
        try:
            return float(self.volume_spin.value())
        except Exception:
            return DEFAULT_VOLUME

    def _double_volume(self):
        self.volume_spin.setValue(self.volume_spin.value() * 2)

    def _half_volume(self):
        self.volume_spin.setValue(self.volume_spin.value() / 2)

    def _toggle_rect_mode(self, enabled):
        self.vb.set_draw_mode(enabled)
        # 开启时按钮前加 ✓ 并高亮，明确表示已经在画矩形模式（再点一次退出）
        self.rect_btn.setText("✓ 画矩形" if enabled else "画矩形")
        if enabled:
            self.rect_btn.setStyleSheet(
                "QPushButton { background-color: #2e7d32; color: #ffffff; padding: 5px 14px; }"
                "QPushButton:hover { background-color: #388e3c; }")
            try:
                if getattr(self, "density_box_btn", None) is not None and self.density_box_btn.isChecked():
                    self.density_box_btn.setChecked(False)   # 两个画图模式互斥
            except Exception:
                pass
        else:
            self.rect_btn.setStyleSheet("")

    def _toggle_density_box_mode(self, enabled):
        """「选区密度」按钮：开启后按画矩形的方式拖一个框，松手算出框内价位密度。"""
        try:
            self.density_box_btn.setText("✓ 选区密度" if enabled else "选区密度")
            if enabled:
                self.density_box_btn.setStyleSheet(
                    "QPushButton { background-color: #2e7d32; color: #ffffff; padding: 5px 14px; }"
                    "QPushButton:hover { background-color: #388e3c; }")
                try:
                    if self.rect_btn.isChecked():
                        self.rect_btn.setChecked(False)
                except Exception:
                    pass
                self.vb.set_density_mode(True)
            else:
                self.density_box_btn.setStyleSheet("")
                self.vb.set_density_mode(False)
        except Exception:
            pass

    def _on_density_selection(self, xd0, xd1, y0, y1):
        """拖完选区框（显示坐标）→ 后台读该时间段的 tick → 统计价位分布 → 画 DensityBox。"""
        try:
            rx0 = float(self._ut(xd0))
            rx1 = float(self._ut(xd1))
            ms0 = int(rx0 * 1000) + SERVER_OFFSET_MS
            ms1 = int(rx1 * 1000) + SERVER_OFFSET_MS
            d0 = datetime.fromtimestamp(ms0 / 1000.0, tz=timezone.utc)
            d1 = datetime.fromtimestamp(ms1 / 1000.0, tz=timezone.utc)
            last_ms = int(self.times_msc[-1]) if (self.times_msc is not None and len(self.times_msc)) else 0
            # 选区右边画到最新 tick 附近 → 视为「实时选区」：新 tick 进来会一直累加、框往右延伸
            live = bool(last_ms and ms1 >= last_ms - 5000)
            self._msg(f"选区密度：读取 {self.symbol} {d0:%m-%d %H:%M} ~ {d1:%m-%d %H:%M} 的 tick…")

            def work():
                return self.manager.ticks_range(self.symbol, d0, d1)

            def done(tk, err):
                if err is not None:
                    self._msg(f"选区密度 ✗ {err}")
                    return
                self._build_density_box(xd0, xd1, y0, y1, tk, ms0, ms1, live)

            mt5_background().submit(work, done)
        except Exception:
            pass

    def _update_density_on_new_ticks(self, tm, mid):
        """新 tick 进来：落在选区的时间×价格范围内就累加计数；live 选区右边同时延伸到最新。"""
        try:
            sel = getattr(self, "_density_sel", None)
            box = getattr(self, "_density_box_item", None)
            if sel is None or box is None:
                return
            tm = np.asarray(tm, dtype=np.int64)
            mid = np.asarray(mid, dtype=np.float64)
            if len(tm) == 0:
                return
            grew = False
            if sel.get("live"):
                mm = int(tm.max())
                if mm > sel["ms1"]:
                    sel["ms1"] = mm
                    sel["x1d"] = float(self._ct((mm - SERVER_OFFSET_MS) / 1000.0))
                    grew = True
            m = (tm >= sel["ms0"]) & (tm <= sel["ms1"]) & (mid >= sel["y0"]) & (mid <= sel["y1"])
            added = False
            if m.any():
                add, _ = np.histogram(mid[m], bins=int(sel["n"]), range=(sel["y0"], sel["y1"]))
                if int(add.sum()) > 0:
                    sel["counts"] = sel["counts"] + add
                    added = True
            if added or grew:
                box.set_counts(sel["counts"], x1=sel["x1d"])
        except Exception:
            pass

    def _build_density_box(self, xd0, xd1, y0, y1, tk, ms0=None, ms1=None, live=False):
        try:
            if tk is None or len(tk) == 0:
                self._msg("选区密度：该时间段没有 tick 数据")
                return
            mid = (tk["bid"].astype(np.float64) + tk["ask"].astype(np.float64)) / 2.0
            sel = mid[(mid >= y0) & (mid <= y1)]
            if len(sel) == 0:
                self._msg("选区密度：框内没有 tick（价位区间不含成交价）")
                return
            # 分档数不再固定 40：按「选区在屏幕上的像素高度」≈ 1 档/px，且粒度不低于品种最小价位 point。
            # 画法是每档一条 1px 水平线，所以档数密一些也不费性能。
            try:
                si = self.manager.symbol_info(self.symbol)
                point = float(si.point) if si is not None else 0.01
            except Exception:
                point = 0.01
            yspan = float(y1 - y0)
            n_px = 0
            try:
                vy0, vy1 = self.vb.viewRange()[1]
                vh = float(vy1 - vy0)
                if vh > 0:
                    n_px = int(round((yspan / vh) * max(1, self.vb.height())))
            except Exception:
                n_px = 0
            n = n_px if n_px > 0 else 40
            n = max(8, min(n, 800))           # 线最多 800 条（再密也看不出来）
            try:
                if point > 0:
                    n = min(n, max(4, int(round(yspan / point))))
            except Exception:
                pass
            n = max(4, int(n))
            counts, _edges = np.histogram(sel, bins=n, range=(y0, y1))
            old = getattr(self, "_density_box_item", None)
            if old is not None:
                try:
                    self.plot.removeItem(old)
                except Exception:
                    pass
            box = DensityBox(xd0, xd1, y0, y1, counts)
            self.plot.addItem(box, ignoreBounds=True)
            self._density_box_item = box
            self._density_sel = {"x0d": float(xd0), "x1d": float(xd1),
                                 "y0": float(y0), "y1": float(y1),
                                 "ms0": int(ms0) if ms0 is not None else 0,
                                 "ms1": int(ms1) if ms1 is not None else 0,
                                 "n": int(n), "counts": counts.astype(np.float64).copy(),
                                 "live": bool(live)}
            total = int(counts.sum())
            i = int(counts.argmax())
            poc = y0 + (i + 0.5) * (y1 - y0) / n
            self._msg(f"选区密度：{total} 个 tick / {n} 档；峰值 {int(counts.max())} 次 @ {poc:.2f}"
                      + ("（实时：新 tick 会继续累加）" if live else ""))
        except Exception:
            pass

    def _toggle_density(self, enabled):
        if enabled:
            self._compute_density_data()
            self._refresh_density_bars()
        else:
            self._remove_density_bars()

    def _on_density_range_changed(self, *args):
        if not getattr(self, "_density_pending", False):
            self._density_pending = True
            QTimer.singleShot(0, self._flush_density)

    def _on_arrow_range_changed(self, *args):
        for ar in getattr(self, "arrow_items", ()):
            try:
                ar.update_geom()
            except Exception:
                pass
        self._update_axis_tags()

    def _add_axis_tag(self, text, color, value):
        """在右侧价格轴上挂彩色保本价标签（贴住价格轴，随缩放/拖动跟价）。"""
        vp = self.plot.viewport()
        tag = QLabel(text, vp)
        tag.setStyleSheet(
            "QLabel { background-color: %s; color: #0b0b0b; font-weight: bold; "
            "padding: 0px 4px; border-radius: 3px; }" % color)
        tag.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        tag.show()
        tag.raise_()
        self._axis_tags.append((tag, float(value)))
        self._update_axis_tags()

    def _update_axis_tags(self):
        for tag, val in getattr(self, "_axis_tags", ()):
            try:
                vb = self.plot.getPlotItem().vb
                sp = vb.mapViewToScene(QPointF(0.0, float(val)))
                pt = self.plot.mapFromScene(sp)
                w = tag.sizeHint().width()
                h = tag.sizeHint().height()
                x = self.plot.width() - w - 2
                y = int(pt.y() - h / 2)
                tag.setGeometry(int(x), y, w, h)
            except Exception:
                pass

    def _flush_density(self):
        self._density_pending = False
        try:
            if not self.density_cb.isChecked():
                return
            yr = self.plot.getPlotItem().vb.viewRange()[1]
            if self._density_bars is not None and (float(yr[0]), float(yr[1])) == getattr(self, "_density_last_y", None):
                return   # 只有 y 范围没变（横向拖动）就无需重建
            self._refresh_density_bars()
        except Exception as e:
            print(f"[density] {e}")

    def _compute_density_data(self):
        ts = (self.times_msc - SERVER_OFFSET_MS) / 1000.0 if self.times_msc is not None else None
        data = compute_density(ts)
        if data is None:
            self._density_centers = None
            self._density_norm = None
        else:
            self._density_centers, self._density_norm, self._density_width = data

    def _refresh_density_bars(self):
        if not self.density_cb.isChecked() or self._density_centers is None:
            return
        ymin, ymax = self.plot.getPlotItem().vb.viewRange()[1]
        view_h = max(ymax - ymin, 1e-9)
        heights = self._density_norm * view_h * 0.25
        baseline = ymin   # 始终锚定在窗口底部，向上延伸
        # 必须整件重建而不是 setOpts：pyqtgraph 的 setOpts 先改数据再 prepareGeometryChange，
        # Qt 场景只失效新包围盒，旧位置的像素不会重绘 -> 拖动后留下残影/柱子被剔除
        self._remove_density_bars()
        self._density_bars = pg.BarGraphItem(
            x=self._ct(self._density_centers), height=heights, width=self._density_width, y0=baseline,
            brush=pg.mkBrush(255, 152, 0, 50), pen=pg.mkPen(None),
        )
        self._density_bars.setZValue(0.5)   # 在价格路径(0)之上、遮罩(1)之下，始终可见
        self.plot.addItem(self._density_bars, ignoreBounds=True)
        self._density_last_y = (float(ymin), float(ymax))

    def _remove_density_bars(self):
        if hasattr(self, "_density_bars") and self._density_bars is not None:
            self.plot.removeItem(self._density_bars)
            self._density_bars = None
        self._density_last_y = None

    def _toggle_activity_width(self, enabled):
        if enabled:
            self._update_activity_curve()
        else:
            if getattr(self, "_act_curve", None) is not None:
                self.plot.removeItem(self._act_curve)
                self._act_curve = None
            self._apply_today_curve_visibility()

    def _apply_today_curve_visibility(self):
        """LOD 固定模式下隐藏当天 tick 曲线（整张图统一显示选定的级别）。"""
        try:
            auto = getattr(self, "lod_mode", "auto") == "auto"
            self.curve.setVisible(bool(auto and not self.width_cb.isChecked()))
        except Exception:
            pass

    def _on_lod_mode_changed(self, idx=0):
        try:
            d = self.lod_combo.currentData()
            self.lod_mode = "auto" if d == "auto" else int(d)
            self._hist_lod = None
            self._hist_cover = None
            self._apply_today_curve_visibility()
            self._refresh_hist_view(force=True)
        except Exception:
            pass

    def _update_activity_curve(self):
        if not self.width_cb.isChecked() or self.times_msc is None or len(self.times_msc) < 2:
            return
        self._compute_density_data()
        centers = self._density_centers
        if centers is None or len(centers) < 1:
            return
        x = (self.times_msc - SERVER_OFFSET_MS) / 1000.0
        start = float(centers[0]) - self._density_width / 2.0
        bidx = ((x - start) / self._density_width).astype(np.int32)
        np.clip(bidx, 0, len(self._density_norm) - 1, out=bidx)
        norm = self._density_norm
        mean_c = float(np.mean(norm)) if len(norm) else 0.0
        ratio = norm / mean_c if mean_c > 0 else norm   # 相对品种均值的倍率
        tier_bucket = np.digitize(ratio, ActivityCurveItem.LEVELS).astype(np.int8)
        if self._act_curve is None:
            self._act_curve = ActivityCurveItem()
            self.plot.addItem(self._act_curve, ignoreBounds=True)
        self._act_curve.set_data(self._ct(x), self.prices, bidx, tier_bucket)
        self.curve.setVisible(False)

    def _on_volume_spin_changed(self, *args):
        cb = getattr(self, "_on_volume_changed", None)
        if cb is not None:
            try:
                cb(float(self.volume_spin.value()))
            except Exception:
                pass

    def _on_sltp_spin_changed(self, *args):
        cb = getattr(self, "_on_sltp_changed", None)
        if cb is not None:
            try:
                cb(self.sl_spin.value(), self.tp_spin.value())
            except Exception:
                pass

    def _on_long_only_toggled(self, checked):
        if checked and self.short_only.isChecked():
            self.short_only.setChecked(False)   # 只做多 / 只做空 互斥
        self._on_filter_changed()

    def _on_short_only_toggled(self, checked):
        if checked and self.long_only.isChecked():
            self.long_only.setChecked(False)    # 只做多 / 只做空 互斥
        self._on_filter_changed()

    def _on_filter_changed(self):
        self.refresh_positions()

    def _default_sltp_prices(self, is_long, ref_price=None):
        """按顶部「止损/止盈（点）」换算成绝对价；0 → 不设。
        ref_price=None 用当前报价（市价单）；挂单则传挂单价。"""
        try:
            si = self.manager.symbol_info(self.symbol)
            point = float(si.point) if si is not None and getattr(si, "point", 0) else 0.0
        except Exception:
            point = 0.0
        slp = int(self.sl_spin.value())
        tpp = int(self.tp_spin.value())
        if point <= 0 or (slp <= 0 and tpp <= 0):
            return 0.0, 0.0
        if ref_price is None:
            tk = self.manager.current_tick(self.symbol)
            if tk is None:
                return 0.0, 0.0
            ref_price = float(tk.ask) if is_long else float(tk.bid)
        sl = tp = 0.0
        if slp > 0:
            sl = ref_price - slp * point if is_long else ref_price + slp * point
        if tpp > 0:
            tp = ref_price + tpp * point if is_long else ref_price - tpp * point
        return float(sl), float(tp)

    def _run_trade_async(self, fn, done=None):
        """MT5 下单/撤单/改单这类阻塞调用 → 后台线程串行执行（界面继续画 tick），
        完成后回主线程调用 done(result, error)。"""
        try:
            mt5_background().submit(fn, done)
        except Exception as e:
            if done is not None:
                try:
                    done(None, e)
                except Exception:
                    pass

    def execute_long(self):
        if getattr(self, "_order_busy", False):
            self._msg(f"{self.symbol} 下单中…（上一次还没返回）")
            return
        sl, tp = self._default_sltp_prices(True)
        vol = self._volume()

        def work():
            return self.trader.buy(vol, sl=sl, tp=tp, comment="w_long")

        def done(r, err):
            self._order_busy = False
            if err is not None:
                self._msg(f"{self.symbol} 做多 ✗ {err}")
                return
            self._msg(f"{self.symbol} 做多 {'✓' if r.ok else '✗'} {r.retcode_text}" + (f" @ {r.price:.2f}" if r.ok else ""))
            self.refresh_positions()

        self._order_busy = True
        self._run_trade_async(work, done)

    def execute_short(self):
        if getattr(self, "_order_busy", False):
            self._msg(f"{self.symbol} 下单中…（上一次还没返回）")
            return
        sl, tp = self._default_sltp_prices(False)
        vol = self._volume()

        def work():
            return self.trader.sell(vol, sl=sl, tp=tp, comment="s_short")

        def done(r, err):
            self._order_busy = False
            if err is not None:
                self._msg(f"{self.symbol} 做空 ✗ {err}")
                return
            self._msg(f"{self.symbol} 做空 {'✓' if r.ok else '✗'} {r.retcode_text}" + (f" @ {r.price:.2f}" if r.ok else ""))
            self.refresh_positions()

        self._order_busy = True
        self._run_trade_async(work, done)

    def close_position(self):
        def work():
            return self.trader.close_all()

        def done(results, err):
            if err is not None:
                self._msg(f"{self.symbol} 平仓 ✗ {err}")
                return
            self.refresh_positions()
            if not results:
                self._msg(f"{self.symbol} 无持仓")
            else:
                ok = all(x.ok for x in results)
                self._msg(f"{self.symbol} 平仓 {'✓' if ok else '✗'}")

        self._run_trade_async(work, done)

    def refresh_positions(self):
        """以 MT5 实际持仓/挂单为准重绘（SL/TP 通过拖动线上标签设置）。"""
        if getattr(self.plot.scene(), "dragItem", None) is not None:
            return   # 正在拖动标签（SL/TP/挂单）：不重建，避免销毁被拖动的项导致崩溃
        try:
            positions = self.trader.positions() or []
            orders = self.trader.orders() or []
        except Exception:
            return
        try:
            self._pull_be_cache = self._split_pull_be_positions(positions)
            self._update_pull_be_enabled()
        except Exception:
            pass
        show_long = self.long_only.isChecked()
        show_short = self.short_only.isChecked()
        # 结构签名：只有线/标签需要增删或改价时才重建；浮盈随 tick 变化走轻量更新
        sig_parts = [("f", bool(show_long), bool(show_short))]
        for p in positions:
            sig_parts.append(("p", int(p.ticket), int(p.type), float(p.volume),
                              float(p.price_open), float(p.sl), float(p.tp)))
        for o in orders:
            sig_parts.append(("o", int(o.ticket), int(o.type), float(o.volume_current),
                              float(o.price_open), float(o.sl), float(o.tp)))
        sig = tuple(sig_parts)
        if (sig == getattr(self, "_pos_sig", None)
                and getattr(self, "_pos_refs", None) is not None
                and self._fast_update_positions(positions, show_long, show_short)):
            return
        self._pos_sig = None
        self._pos_refs = []
        for line in self.entry_lines:
            _remove_plot_item(self.plot, line)
        self.entry_lines.clear()
        for tag, _val in getattr(self, "_axis_tags", ()):
            try:
                tag.setParent(None)
                tag.deleteLater()
            except Exception:
                pass
        self._axis_tags = []
        self.arrow_items.clear()
        try:
            pos_i = 0
            refs = []
            dir_entries = {True: [], False: []}   # 同方向持仓的 (开仓价, 手数)，用于算保本价
            for p in positions:
                is_long = p.type == 0
                if show_long and not show_short and not is_long:
                    continue   # 只做多：跳过多空
                if show_short and not show_long and is_long:
                    continue   # 只做空：跳过多单
                color = "#00ff00" if is_long else "#ff0000"
                entry = float(p.price_open)
                dir_entries[is_long].append((entry, float(p.volume)))
                # SL 线（已设置才画）—— 红色虚线，标签可拖调整/点击取消
                sl_lbl = None
                if p.sl > 0:
                    sl = pg.InfiniteLine(angle=0, pos=p.sl, pen=pg.mkPen("#ff5252", width=1, style=Qt.DashLine, dash=[6, 4, 2, 4]))
                    sl_lbl = SLTPButton(sl, prefix="SL", profit_fn=lambda price, pp=p: self._pos_profit(pp, price),
                               volume=p.volume, detail=True, move_line=True, color_by_profit=True,
                               on_finish=lambda price, pp=p: self._set_sltp(pp.ticket, "sl", price),
                               on_cancel=lambda pp=p: self._cancel_sltp(pp.ticket, "sl"),
                               position=0.975, color="#ff5252", fill="#1a1a1a",
                               anchors=[(1, 0.5), (1, 0.5)])
                    self.plot.addItem(sl)
                    self.entry_lines.append(sl)
                # TP 线（已设置才画）—— 绿色虚线
                tp_lbl = None
                if p.tp > 0:
                    tp = pg.InfiniteLine(angle=0, pos=p.tp, pen=pg.mkPen("#00e676", width=1, style=Qt.DashLine, dash=[6, 4, 2, 4]))
                    tp_lbl = SLTPButton(tp, prefix="TP", profit_fn=lambda price, pp=p: self._pos_profit(pp, price),
                               volume=p.volume, detail=True, move_line=True, color_by_profit=True,
                               on_finish=lambda price, pp=p: self._set_sltp(pp.ticket, "tp", price),
                               on_cancel=lambda pp=p: self._cancel_sltp(pp.ticket, "tp"),
                               position=0.99, color="#00e676", fill="#1a1a1a",
                               anchors=[(1, 0.5), (1, 0.5)])
                    self.plot.addItem(tp)
                    self.entry_lines.append(tp)
                # 入场订单线（实线）+ 标签栏：× 手数 浮盈（可点击平仓）
                line = pg.InfiniteLine(angle=0, pos=entry, pen=pg.mkPen(color, width=2))
                tk = self.manager.current_tick(self.symbol)
                # 与 MT5 的 profit 同口径：多单按 bid 平、空单按 ask 平
                cur = (float(tk.bid) if p.type == 0 else float(tk.ask)) if tk else p.price_open
                pnl = self._pos_profit(p, cur)
                lbl_color = "#00e676" if pnl >= 0 else "#ff5252"   # 浮盈绿 / 浮亏红
                line.label = ClickableLabel(line, text=f"× {p.volume} {pnl:+.2f}",
                                            on_click=lambda pp=p: self._close_position_by_ticket(pp.ticket),
                                            position=0.95, color=lbl_color, fill="#1a1a1a",
                                            anchors=[(1, 0.5), (1, 0.5)])
                self.plot.addItem(line)
                self.entry_lines.append(line)
                refs.append({"ticket": int(p.ticket), "entry_line": line,
                             "entry_label": line.label, "sl_label": sl_lbl, "tp_label": tp_lbl})
                # 指向箭头：入场价 → 本单的 SL / TP（多单时区分归属，按持仓错开 x）
                if p.sl > 0 or p.tp > 0:
                    ar = PositionArrowItem(entry, p.sl, p.tp, color,
                                           x_frac=PositionArrowItem.X_FRAC - pos_i * PositionArrowItem.STAGGER)
                    self.plot.addItem(ar, ignoreBounds=True)
                    ar.update_geom()
                    self.entry_lines.append(ar)
                    self.arrow_items.append(ar)
                    pos_i += 1
                # SL 按钮（未设置才显示，挂在入场线上，拖动设置）
                if p.sl <= 0:
                    SLTPButton(line, prefix="SL",
                               profit_fn=lambda price, pp=p: self._pos_profit(pp, price),
                               on_finish=lambda price, pp=p: self._set_sltp(pp.ticket, "sl", price),
                               position=0.975, color="#ff5252", fill="#1a1a1a",
                               anchors=[(1, 0.5), (1, 0.5)])
                # TP 按钮（未设置才显示）
                if p.tp <= 0:
                    SLTPButton(line, prefix="TP",
                               profit_fn=lambda price, pp=p: self._pos_profit(pp, price),
                               on_finish=lambda price, pp=p: self._set_sltp(pp.ticket, "tp", price),
                               position=0.99, color="#00e676", fill="#1a1a1a",
                               anchors=[(1, 0.5), (1, 0.5)])
            # 同方向 ≥2 单：画“盈亏刚好为 0”的保本价水平线（多=绿，空=红）
            for dlong, ents in dir_entries.items():
                if len(ents) < 2:
                    continue
                tot = sum(v for _, v in ents)
                if tot <= 0:
                    continue
                be = sum(pr * v for pr, v in ents) / tot
                bcol = "#00e676" if dlong else "#ff5252"
                bline = pg.InfiniteLine(angle=0, pos=be,
                                        pen=pg.mkPen(bcol, width=2, style=Qt.DashLine, dash=[10, 5]))
                self.plot.addItem(bline)
                self.entry_lines.append(bline)
                self._add_axis_tag(f"{'多' if dlong else '空'}保本 {be:.2f}", bcol, be)
            for o in orders:
                is_buy = o.type % 2 == 0
                if show_long and not show_short and not is_buy:
                    continue   # 只做多：跳过多空
                if show_short and not show_long and is_buy:
                    continue   # 只做空：跳过多单
                color = "#00ff00" if is_buy else "#ff0000"
                line = pg.InfiniteLine(angle=0, pos=o.price_open, pen=pg.mkPen(color, width=2, style=Qt.DashLine))
                self.plot.addItem(line)
                self.entry_lines.append(line)
                # 挂单拖拽按钮：拖动改挂单价格，松手生效
                order_name = {2: "买限价", 3: "卖限价", 4: "买止损", 5: "卖止损"}.get(o.type, "挂单")
                SLTPButton(line, prefix=f"× {order_name} {o.volume_current}",
                           move_line=True,
                           on_finish=lambda price, oo=o: self._modify_order(oo.ticket, price),
                           on_cancel=lambda oo=o: self._cancel_order(oo.ticket),
                           position=0.95, color=color, fill="#1a1a1a",
                           anchors=[(1, 0.5), (1, 0.5)])
            self._pos_refs = refs
            self._pos_sig = sig
        except Exception:
            self._pos_sig = None
            self._pos_refs = []
            pass

    def _fast_update_positions(self, positions, show_long, show_short):
        """结构没变时的轻量更新：只改入场标签的浮盈文字/颜色。
        （SL/TP 标签显示的是“线在止损/止盈价时的盈亏”，只随线价/手数变化，结构没变时不用动。）"""
        try:
            refs = getattr(self, "_pos_refs", None) or []
            by_ticket = {int(r["ticket"]): r for r in refs}
            visible = []
            for p in positions:
                is_long = p.type == 0
                if show_long and not show_short and not is_long:
                    continue
                if show_short and not show_long and is_long:
                    continue
                visible.append(p)
            if len(visible) != len(refs):
                return False
            try:
                tk = self.manager.current_tick(self.symbol)
            except Exception:
                tk = None
            for p in visible:
                ref = by_ticket.get(int(p.ticket))
                if ref is None or ref.get("entry_label") is None:
                    return False
                cur = (float(tk.bid) if p.type == 0 else float(tk.ask)) if tk else p.price_open
                pnl = self._pos_profit(p, cur)
                lbl_color = "#00e676" if pnl >= 0 else "#ff5252"
                lbl = ref["entry_label"]
                lbl.setText(f"× {p.volume} {pnl:+.2f}")
                lbl.setColor(QColor(lbl_color))
                lbl.updatePosition()
            return True
        except Exception:
            return False

    def _order_label(self, p):
        tk = self.manager.current_tick(self.symbol)
        cur = (float(tk.bid) + float(tk.ask)) / 2.0 if tk else p.price_open
        profit = self._pos_profit(p, cur)
        return f"× {p.volume} {profit:+.2f}"

    def _pos_profit(self, p, price):
        """持仓在给定价格平仓时的盈亏。"""
        if p.type == 0:
            return (price - p.price_open) * p.volume * self.contract_size
        return (p.price_open - price) * p.volume * self.contract_size

    def _close_position_by_ticket(self, ticket):
        def work():
            return self.trader.close(ticket)

        def done(r, err):
            if err is not None:
                self._msg(f"平仓 ✗ {err}")
                return
            self._msg(f"平仓 {'✓' if r.ok else '✗'} {r.retcode_text}")
            self.refresh_positions()

        self._run_trade_async(work, done)

    def _set_sltp(self, ticket, role, price):
        def work():
            positions = {p.ticket: p for p in self.trader.positions()}
            p = positions.get(ticket)
            if p is None:
                return None
            sl, tp = p.sl, p.tp
            if role == "sl":
                sl = price
            else:
                tp = price
            return self.trader.set_sl_tp(ticket, sl, tp)

        def done(r, err):
            if err is not None:
                self._msg(f"设{'止损' if role == 'sl' else '止盈'} ✗ {err}")
                return
            if r is None:
                return
            self._msg(f"设{'止损' if role == 'sl' else '止盈'} {'✓' if r.ok else '✗'} {r.retcode_text}")
            QTimer.singleShot(0, self.refresh_positions)   # 延迟重绘，避免销毁正在拖动的标签

        self._run_trade_async(work, done)

    def _cancel_sltp(self, ticket, role):
        def work():
            positions = {p.ticket: p for p in self.trader.positions()}
            p = positions.get(ticket)
            if p is None:
                return None
            sl, tp = p.sl, p.tp
            if role == "sl":
                sl = 0.0
            else:
                tp = 0.0
            return self.trader.set_sl_tp(ticket, sl, tp)

        def done(r, err):
            if err is not None:
                self._msg(f"取消{'止损' if role == 'sl' else '止盈'} ✗ {err}")
                return
            if r is None:
                return
            self._msg(f"取消{'止损' if role == 'sl' else '止盈'} {'✓' if r.ok else '✗'} {r.retcode_text}")
            QTimer.singleShot(0, self.refresh_positions)   # 延迟重绘，避免销毁正在点击的标签

        self._run_trade_async(work, done)

    def _modify_order(self, ticket, price):
        """拖动挂单按钮松手：修改挂单价格；SL/TP 保持相对挂单价的偏移一起平移。"""
        def work():
            orders = self.trader.orders() or []
            o = next((x for x in orders if x.ticket == ticket), None)
            if o is None:
                return None
            delta = float(price) - float(o.price_open)
            sl = float(getattr(o, "sl", 0.0) or 0.0)
            tp = float(getattr(o, "tp", 0.0) or 0.0)
            digits = None
            try:
                si = self.manager.symbol_info(self.symbol)
                if si is not None:
                    digits = int(si.digits)
            except Exception:
                digits = None
            if sl > 0:
                sl = sl + delta
                if digits is not None:
                    sl = round(sl, digits)
            if tp > 0:
                tp = tp + delta
                if digits is not None:
                    tp = round(tp, digits)
            return self.trader.modify_pending(ticket, price, sl=sl, tp=tp)

        def done(r, err):
            if err is not None:
                self._msg(f"改挂单 ✗ {err}")
                return
            if r is None:
                self._msg("改挂单 ✗ 挂单不存在或已被执行/撤销")
                return
            self._msg(f"改挂单 {'✓' if r.ok else '✗'} {r.retcode_text}")
            QTimer.singleShot(0, self.refresh_positions)

        self._run_trade_async(work, done)

    def _cancel_order(self, ticket):
        """点击挂单标签上的 ×：撤掉该挂单。"""
        def work():
            return self.trader.cancel(ticket)

        def done(r, err):
            if err is not None:
                self._msg(f"撤单 ✗ {err}")
                return
            self._msg(f"撤单 {'✓' if r.ok else '✗'} {r.retcode_text}")
            QTimer.singleShot(0, self.refresh_positions)

        self._run_trade_async(work, done)

    def _cancel_pending_orders(self, is_buy):
        """撤销当前品种的全部多单/空单挂单（买=限价/止损买单，卖=限价/止损卖单）。"""
        def work():
            try:
                orders = list(self.trader.orders() or [])
            except Exception:
                return None
            results = []
            for o in orders:
                try:
                    if (o.type % 2 == 0) != bool(is_buy):
                        continue
                except Exception:
                    continue
                try:
                    results.append(self.trader.cancel(o.ticket))
                except Exception:
                    pass
            return results

        def done(results, err):
            side = "多" if is_buy else "空"
            if err is not None:
                self._msg(f"撤销全部{side}单挂单 ✗ {err}")
                return
            if results is None:
                self._msg(f"撤销全部{side}单挂单 ✗ 读取挂单失败")
                return
            if not results:
                self._msg(f"当前品种没有{side}单挂单")
                return
            ok = sum(1 for r in results if getattr(r, "ok", False))
            self._msg(f"撤销全部{side}单挂单：{ok}/{len(results)} {'✓' if ok == len(results) else '✗'}")
            self.refresh_positions()

        self._run_trade_async(work, done)

    def refresh_deals(self):
        try:
            pairs = self.manager.today_deals(self.symbol) or []
        except Exception:
            return
        # 成交列表 + 时间轴压缩映射都没变 → 不重画（原来每 500ms 全删全建，成交多时一次几十 ms）
        sig = (id(getattr(self, "_tmap_x", None)),
               tuple((int(e.time_msc), int(getattr(e, "position_id", 0)), int(x.time_msc),
                      float(e.price), float(x.price), int(e.type)) for e, x in pairs))
        if sig == getattr(self, "_deals_sig", None):
            return
        try:
            if pairs:
                et = np.array([int(e.time_msc) for e, _ in pairs], dtype=np.int64)
                xt = np.array([int(x.time_msc) for _, x in pairs], dtype=np.int64)
                ep = np.array([float(e.price) for e, _ in pairs], dtype=np.float64)
                xp = np.array([float(x.price) for _, x in pairs], dtype=np.float64)
                longs = np.array([e.type == 0 for e, _ in pairs], dtype=bool)
                ex = np.asarray(self._ct((et - SERVER_OFFSET_MS) / 1000.0), dtype=np.float64)
                xx = np.asarray(self._ct((xt - SERVER_OFFSET_MS) / 1000.0), dtype=np.float64)
            else:
                ex = xx = ep = xp = np.empty(0, dtype=np.float64)
                longs = np.empty(0, dtype=bool)
            if self._deal_item is None:
                self._deal_item = DealMarkersItem()
                self.plot.addItem(self._deal_item, ignoreBounds=True)
            self._deal_item.set_data(ex, xx, ep, xp, longs)
            self._deals_sig = sig
        except Exception:
            self._deals_sig = None
            pass

    def refresh_day_separators(self, force=False):
        """每日竖虚线：只画当前视野内的日期；视野 >14 天就不画（避免满屏虚线）。"""
        try:
            x0, x1 = self.plot.getPlotItem().vb.viewRange()[0]
            rx0 = float(self._ut(x0)); rx1 = float(self._ut(x1))
            lo = int(rx0 * 1000) + SERVER_OFFSET_MS
            hi = int(rx1 * 1000) + SERVER_OFFSET_MS
            hide = (rx1 - rx0) > 14 * 86400
            key = None if hide else (lo // 86400000, hi // 86400000)
        except Exception:
            return
        if (not force) and key == getattr(self, "_sep_key", "unset"):
            return
        self._sep_key = key
        for line in self.separator_lines:
            self.plot.removeItem(line)
        self.separator_lines.clear()
        if hide:
            return
        first_date = datetime.fromtimestamp(lo / 1000.0, tz=timezone.utc).date()
        last_date = datetime.fromtimestamp(hi / 1000.0, tz=timezone.utc).date()
        if (last_date - first_date).days > 20:
            return
        d = first_date + timedelta(days=1)
        while d <= last_date:
            x = self._ct(datetime(d.year, d.month, d.day, tzinfo=timezone(timedelta(hours=2))).timestamp())
            line = pg.InfiniteLine(angle=90, pos=float(x), pen=pg.mkPen("#999999", width=2, style=Qt.DashLine))
            self.plot.addItem(line, ignoreBounds=True)
            self.separator_lines.append(line)
            d += timedelta(days=1)

    def refresh_alerts(self):
        try:
            raw = self.get_alerts() if self.get_alerts is not None else []
            items = [(float(a["price"]), bool(a["above"])) for a in (raw or [])
                     if a["symbol"] == self.symbol and a["active"]]
        except Exception:
            return
        sig = tuple(items)
        if sig == getattr(self, "_alerts_sig", None):
            return
        for line in self.alert_lines:
            _remove_plot_item(self.plot, line)
        self.alert_lines.clear()
        try:
            for price, above in items:
                direction = "↑" if above else "↓"
                line = pg.InfiniteLine(angle=0, pos=price,
                                       pen=pg.mkPen("#ff9800", width=2, style=Qt.DashLine),
                                       label=f"预警{direction} {price:.2f}",
                                       labelOpts={"position": 0.99, "color": "#ff9800",
                                                  "fill": "#1a1a1a", "movable": False})
                self.plot.addItem(line, ignoreBounds=True)
                self.alert_lines.append(line)
            self._alerts_sig = sig
        except Exception:
            self._alerts_sig = None
            pass

    def _split_pull_be_positions(self, positions):
        longs, shorts = [], []
        for p in positions or []:
            try:
                ent = (float(p.price_open), float(p.volume))
            except Exception:
                continue
            try:
                is_long = int(p.type) == 0
            except Exception:
                is_long = False
            (longs if is_long else shorts).append(ent)
        return (longs, shorts)

    def _pull_be_entries(self, fresh=False):
        if fresh or getattr(self, "_pull_be_cache", None) is None:
            try:
                self._pull_be_cache = self._split_pull_be_positions(self.trader.positions() or [])
            except Exception:
                if getattr(self, "_pull_be_cache", None) is None:
                    self._pull_be_cache = ([], [])
        return self._pull_be_cache

    def _pull_be_meta(self):
        d = {"point": 0.0, "digits": 2, "step": 0.01, "vmin": 0.01, "vmax": 100.0}
        try:
            si = self.manager.symbol_info(self.symbol)
            if si is not None:
                d["point"] = float(getattr(si, "point", 0.0) or 0.0)
                gd = getattr(si, "digits", 2)
                d["digits"] = int(gd) if gd is not None else 2
                d["step"] = float(getattr(si, "volume_step", 0.01) or 0.01)
                d["vmin"] = float(getattr(si, "volume_min", 0.01) or 0.01)
                d["vmax"] = float(getattr(si, "volume_max", 100.0) or 100.0)
        except Exception:
            pass
        return d

    def _pull_be_current(self):
        try:
            tk = self.manager.current_tick(self.symbol)
            if tk is not None:
                return (float(tk.bid) + float(tk.ask)) / 2.0
        except Exception:
            pass
        return None

    def _submit_pending_order(self, price, is_buy, is_stop, volume=None, sl=None, tp=None):
        """右键挂单：限价/止损、买/卖由调用方按点击价相对现价决定。
        volume/sl/tp 为可选覆盖（限价拉保本 传计划值）；默认用顶部设置。"""
        vol = self._volume() if volume is None else float(volume)
        dsl, dtp = self._default_sltp_prices(bool(is_buy), ref_price=price)
        if sl is None:
            sl = dsl
        if tp is None:
            tp = dtp
        if is_stop:
            fn = self.trader.buy_stop if is_buy else self.trader.sell_stop
            comment = "ctx_buy_stop" if is_buy else "ctx_sell_stop"
            label = f"{'买入止损' if is_buy else '卖出止损'} @ {price:.2f}"
        else:
            fn = self.trader.buy_limit if is_buy else self.trader.sell_limit
            comment = "ctx_buy_limit" if is_buy else "ctx_sell_limit"
            label = f"{'买入限价' if is_buy else '卖出限价'} @ {price:.2f}"

        def work():
            return fn(vol, price, sl=sl, tp=tp, comment=comment)

        def done(r, err, _label=label):
            if err is not None:
                self._msg(f"{_label} ✗ {err}")
                return
            self._msg(f"{_label} {'✓' if r.ok else '✗'} {r.retcode_text}")
            self.refresh_positions()

        self._run_trade_async(work, done)

    def _show_context_menu(self, pos):
        if getattr(self.vb, "_suppress_context", False):
            self.vb._suppress_context = False   # 矩形菜单已弹出，跳过挂单菜单
            return
        vb = self.plot.getPlotItem().vb
        scene_pos = self.plot.mapToScene(pos)
        price = float(vb.mapSceneToView(scene_pos).y())
        tk = self.manager.current_tick(self.symbol)
        current = (float(tk.bid) + float(tk.ask)) / 2.0 if tk else price
        above = price > current
        menu = QMenu(self.plot)
        be_plan = self._pull_be_calc(price, fresh=True) if self._pull_be_mode_on() else None
        # 两个方向都给：相对方向是限价单（上方=卖出限价 / 下方=买入限价），
        # 另一方向是止损单（上方=买入止损 / 下方=卖出止损）。
        limit_label = f"挂单 {'卖出限价' if above else '买入限价'} @ {price:.2f}"
        limit_ok = True
        if be_plan is not None:
            if be_plan.get("ok") and bool(be_plan.get("is_long")) == (not above):
                limit_label += (f" · 拉保本 {be_plan['volume']:.2f}手"
                                f"（保本价 {be_plan['target']:.{int(be_plan.get('digits', 2))}f}）")
            else:
                limit_ok = False
                reason = be_plan.get("reason") or "该方向无法拉保本"
                limit_label += f"（拉保本不可用：{reason}）"
        act_limit = menu.addAction(limit_label)
        if not limit_ok:
            act_limit.setEnabled(False)
        act_stop = menu.addAction(f"挂单 {'买入止损' if above else '卖出止损'} @ {price:.2f}")
        menu.addSeparator()
        act_alert = menu.addAction(f"预警 {'上方' if above else '下方'} @ {price:.2f}")
        chosen = menu.exec(self.plot.viewport().mapToGlobal(pos))
        if chosen == act_limit:
            if be_plan is not None:
                if be_plan.get("ok"):
                    self._pull_be_submit(be_plan)
            else:
                self._submit_pending_order(price, is_buy=not above, is_stop=False)
        elif chosen == act_stop:
            self._submit_pending_order(price, is_buy=above, is_stop=True)
        elif chosen == act_alert:
            if self.add_alert:
                self.add_alert(self.symbol, price, above)
                self.refresh_alerts()
                self._msg(f"已设预警 {'上方' if above else '下方'} @ {price:.2f}")


class ReplayChartWindow(PullBeMixin, QMdiSubWindow):
    """回放图表：与正常图表同一套交互，高亮边框。"""

    def clear_drawn_rects(self):
        """回放结束/关闭：清掉回放期间画的所有矩形（只存内存，不写 chart_rects.json）。"""
        try:
            self.vb.clear_rects()
        except Exception:
            pass

    def closeEvent(self, ev):
        self.clear_drawn_rects()
        cb = getattr(self, "on_close", None)
        self.on_close = None
        if cb is not None:
            try:
                cb()
            except Exception:
                pass
        super().closeEvent(ev)

    def moveEvent(self, ev):
        super().moveEvent(ev)
        self._clamp_to_mdi()

    def _clamp_to_mdi(self):
        area = self.mdiArea()
        if area is None or self.isMaximized() or self.isMinimized():
            return
        vr = area.viewport().rect()
        g = self.geometry()
        nx = min(max(g.x(), 0), max(0, vr.width() - g.width()))
        ny = min(max(g.y(), 0), max(0, vr.height() - g.height()))
        if nx != g.x() or ny != g.y():
            self.move(nx, ny)

    def _on_strip_context_menu(self, pos):
        # 已脱离成独立窗口时：右击顶部工具条 → 复原（停靠回标签页）
        if self.mdiArea() is not None:
            return
        menu = QMenu(self)
        act = menu.addAction("复原（停靠回主窗口标签页）")
        chosen = menu.exec(self.sender().mapToGlobal(pos))
        if chosen == act:
            mw = getattr(self, "_mainwin", None)
            if mw is not None:
                mw._redock_subwindow(self)

    def contextMenuEvent(self, ev):
        if self.mdiArea() is None:
            menu = QMenu(self)
            act = menu.addAction("复原（停靠回主窗口标签页）")
            if menu.exec(ev.globalPos()) == act:
                mw = getattr(self, "_mainwin", None)
                if mw is not None:
                    mw._redock_subwindow(self)
            return
        super().contextMenuEvent(ev)

    def __init__(self, engine, sltp=None, on_sltp_changed=None, volume=None, on_volume_changed=None):
        super().__init__()
        self.engine = engine
        self.on_close = None
        self.setWindowTitle(f"【模拟】回放 {engine.symbol}")
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.resize(780, 420)
        self.setStyleSheet("QMdiSubWindow { border: 2px solid #ff9800; }")
        axis = DragZoomDateAxis(orientation="bottom", utcOffset=-2 * 3600)
        y_axis = DragZoomPriceAxis(orientation="right")
        # 回放专用：矩形只在内存里，不加载实盘矩形、也不写回 chart_rects.json
        self.vb = DrawViewBox(symbol=engine.symbol, persist=False)
        self.plot = pg.PlotWidget(plotItem=pg.PlotItem(axisItems={"bottom": axis, "right": y_axis}, viewBox=self.vb))
        self.plot.showGrid(x=True, y=True, alpha=0.15)
        self.plot.setLabel("right", "价格")
        self.plot.setLabel("bottom", "时间")
        self.plot.getPlotItem().showAxis("right")
        self.plot.getPlotItem().hideAxis("left")
        # 回放现在约 30fps、每帧只做必要更新；实测整视口重绘比局部刷新只多约 0.04ms/帧，
        # 统一整视口重绘，彻底避免局部刷新残留（之前为 60fps 才回退局部刷新的取舍已不再需要）
        try:
            self.plot.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        except Exception:
            pass
        # 顶部左上角控制条（与正常窗口统一）：手数 + ×2 + /2 + 只做多/只做空
        container = QWidget()
        container_lay = QVBoxLayout(container)
        container_lay.setContentsMargins(0, 0, 0, 0)
        container_lay.setSpacing(0)
        strip = QWidget()
        strip.setContextMenuPolicy(Qt.CustomContextMenu)
        strip.customContextMenuRequested.connect(self._on_strip_context_menu)
        strip_lay = QHBoxLayout(strip)
        strip_lay.setContentsMargins(4, 2, 4, 2)
        strip_lay.setSpacing(6)
        strip_lay.addWidget(QLabel("手数"))
        self.volume_spin = QDoubleSpinBox()
        self.volume_spin.setRange(0.01, 100.0)
        self.volume_spin.setDecimals(2)
        self.volume_spin.setSingleStep(0.01)
        self.volume_spin.setValue(DEFAULT_VOLUME)
        self.volume_spin.setFixedWidth(80)
        strip_lay.addWidget(self.volume_spin)
        if volume is not None:
            try:
                self.volume_spin.setValue(float(volume))
            except Exception:
                pass
        self._on_volume_changed = on_volume_changed
        self.volume_spin.valueChanged.connect(self._on_volume_spin_changed)
        self.double_btn = QPushButton("×2")
        self.double_btn.setFixedWidth(38)
        self.double_btn.clicked.connect(self._double_volume)
        self.double_btn.setToolTip("手数 ×2（快捷键 Q）")
        strip_lay.addWidget(self.double_btn)
        self.half_btn = QPushButton("/2")
        self.half_btn.setFixedWidth(38)
        self.half_btn.clicked.connect(self._half_volume)
        self.half_btn.setToolTip("手数 /2（快捷键 E）")
        strip_lay.addWidget(self.half_btn)
        strip_lay.addWidget(QLabel("止损"))
        self.sl_spin = QSpinBox()
        self.sl_spin.setRange(0, 1000000)
        self.sl_spin.setSingleStep(10)
        self.sl_spin.setSuffix(" 点")
        self.sl_spin.setFixedWidth(78)
        self.sl_spin.setToolTip("默认止损（点）；0 = 不设；按品种记忆")
        strip_lay.addWidget(self.sl_spin)
        strip_lay.addWidget(QLabel("止盈"))
        self.tp_spin = QSpinBox()
        self.tp_spin.setRange(0, 1000000)
        self.tp_spin.setSingleStep(10)
        self.tp_spin.setSuffix(" 点")
        self.tp_spin.setFixedWidth(78)
        self.tp_spin.setToolTip("默认止盈（点）；0 = 不设；按品种记忆")
        strip_lay.addWidget(self.tp_spin)
        self._make_pull_be_button(strip_lay)   # 止盈右边：限价拉保本（同方向≥1单即可启用）
        if sltp:
            self.sl_spin.setValue(int(sltp.get("sl", 0)))
            self.tp_spin.setValue(int(sltp.get("tp", 0)))
        self._on_sltp_changed = on_sltp_changed
        self.sl_spin.valueChanged.connect(self._on_sltp_spin_changed)
        self.tp_spin.valueChanged.connect(self._on_sltp_spin_changed)
        self.long_only = QCheckBox("只做多")
        self.long_only.toggled.connect(self._on_long_only_toggled)
        strip_lay.addWidget(self.long_only)
        self.short_only = QCheckBox("只做空")
        self.short_only.toggled.connect(self._on_short_only_toggled)
        strip_lay.addWidget(self.short_only)
        self.rect_btn = QPushButton("画矩形")
        self.rect_btn.setCheckable(True)
        self.rect_btn.setToolTip("点击开启/关闭画矩形（开启时按钮显示 ✓ 并变绿）")
        self.rect_btn.toggled.connect(self._toggle_rect_mode)
        strip_lay.addWidget(self.rect_btn)
        self.density_cb = QCheckBox("活跃度")
        self.density_cb.toggled.connect(self._toggle_density)
        strip_lay.addWidget(self.density_cb)
        self.width_cb = QCheckBox("活跃度线宽")
        self.width_cb.toggled.connect(self._toggle_activity_width)
        strip_lay.addWidget(self.width_cb)
        self.cal_cb = QCheckBox("启动财经日历" if engine.symbol in CAL_ADAPT else "无财经日历")
        if engine.symbol in CAL_ADAPT:
            self.cal_cb.setChecked(True)          # 默认开（和普通品种窗口一致）
            self.cal_cb.setToolTip("在回放图上该品种已适配的关键财经消息位置画红色虚线 + 名称（默认开）")
            self.cal_cb.toggled.connect(self._toggle_cal_marks)
        else:
            self.cal_cb.setEnabled(False)
            self.cal_cb.setToolTip("该品种还没有专属适配")
        strip_lay.addWidget(self.cal_cb)
        strip_lay.addStretch(1)
        container_lay.addWidget(strip)
        container_lay.addWidget(self.plot)
        self.setWidget(container)
        self.full_x = (engine.times_msc - SERVER_OFFSET_MS) / 1000.0
        self.full_y = (engine.bids + engine.asks) / 2.0
        self.curve = self.plot.plot(self.full_x, self.full_y, pen=pg.mkPen("#4da6ff", width=1))
        self.curve.setDownsampling(auto=True, method="peak")
        self.curve.setClipToView(True)
        # 遮罩：覆盖"未来"（当前时刻之后），随回放逐步揭开；只遮行情，不遮水平线
        self.mask = pg.LinearRegionItem(
            values=[float(self.full_x[0]), float(self.full_x[-1])],
            orientation="vertical", brush=pg.mkBrush("#000000"), pen=pg.mkPen(None), movable=False,
        )
        self.mask.setZValue(1)
        self.plot.addItem(self.mask, ignoreBounds=True)
        self.cursor = pg.InfiniteLine(angle=90, pen=pg.mkPen(QColor(255, 235, 59, 102), width=1))   # 回放光标线：透明度降到 40%（削弱 60%）
        self.cursor.setZValue(2)
        self.plot.addItem(self.cursor, ignoreBounds=True)
        # 实时最佳买卖线：买价(bid) 青 / 卖价(ask) 橙
        self.bid_line = pg.InfiniteLine(angle=0, pen=pg.mkPen(QColor(0, 229, 255, 128), width=2))
        self.ask_line = pg.InfiniteLine(angle=0, pen=pg.mkPen(QColor(255, 145, 0, 128), width=2))
        self.bid_line.setZValue(2)
        self.ask_line.setZValue(2)
        self.plot.addItem(self.bid_line, ignoreBounds=True)
        self.plot.addItem(self.ask_line, ignoreBounds=True)
        self.v_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen("#808080", style=Qt.DashLine))
        self.h_line = pg.InfiniteLine(angle=0, movable=False, pen=pg.mkPen("#808080", style=Qt.DashLine))
        self.v_line.setZValue(2)
        self.h_line.setZValue(2)
        self.v_line.setVisible(False)
        self.h_line.setVisible(False)
        self.plot.addItem(self.v_line, ignoreBounds=True)
        self.plot.addItem(self.h_line, ignoreBounds=True)
        self.cross_label = pg.TextItem("", color="#e0e0e0", fill="#1a1a1a", anchor=(0, 0))
        self.cross_label.setZValue(2)
        self.cross_label.setVisible(False)
        self.plot.addItem(self.cross_label, ignoreBounds=True)
        self.proxy = pg.SignalProxy(self.plot.scene().sigMouseMoved, rateLimit=60, slot=self._on_mouse_moved)
        self.plot.getPlotItem().vb.setMenuEnabled(False)
        self.plot.setContextMenuPolicy(Qt.CustomContextMenu)
        self.plot.customContextMenuRequested.connect(self._show_context_menu)
        self.pos_lines = []
        self._pos_refs = []       # 每个可见持仓的 {ticket, entry_label}，用于逐帧更新浮盈文字
        self._axis_tags = []   # 右侧价格轴上的保本价彩色标签
        self.arrow_items = []
        self._marker_signature = None
        self._density_bars = None
        self._density_centers = None
        self._density_norm = None
        self._density_width = 5.0
        self._density_edges = None
        self._density_full_counts = None
        self._act_curve = None
        self._act_pt_bucket = None
        # 专属关键财经消息的提醒线（和普通品种窗口一致）
        self.cal_mark_item = CalendarMarkItem()
        self.plot.addItem(self.cal_mark_item, ignoreBounds=True)
        self._cal_label_items = []
        self._cal_label_key = None
        self.plot.getPlotItem().vb.sigRangeChanged.connect(self._on_density_range_changed)
        self.plot.getPlotItem().vb.sigRangeChanged.connect(self._on_arrow_range_changed)
        self.plot.getPlotItem().vb.sigRangeChanged.connect(self._on_replay_range_changed)
        self.plot.getPlotItem().vb.sigResized.connect(lambda *args: self._update_axis_tags())
        self._init_pull_be()
        self.refresh()
        self._refresh_cal_marks()

    def _on_mouse_moved(self, evt):
        pos = evt[0]
        vb = self.plot.getPlotItem().vb
        if vb.sceneBoundingRect().contains(pos):
            mouse = vb.mapSceneToView(pos)
            self.v_line.setPos(mouse.x())
            self.h_line.setPos(mouse.y())
            self.v_line.setVisible(True)
            self.h_line.setVisible(True)
            off = time_display_offset_sec(getattr(self, "_time_mode", "server"))
            t = datetime.fromtimestamp(mouse.x() + off, tz=timezone.utc)
            self.cross_label.setText(f"{mouse.y():.2f}  {t.strftime('%H:%M:%S')}")
            self.cross_label.setPos(mouse.x(), mouse.y())
            self.cross_label.setVisible(True)
        else:
            self.v_line.setVisible(False)
            self.h_line.setVisible(False)
            self.cross_label.setVisible(False)

    def apply_time_mode(self, mode=None):
        """回放窗口的 x 轴/adjust 时间显示（server=UTC+2 / local=GMT+8）。"""
        try:
            if mode is None:
                mw = getattr(self, "_mainwin", None)
                mode = getattr(mw, "time_mode", getattr(self, "_time_mode", "server"))
            self._time_mode = "local" if mode == "local" else "server"
            ax = self.plot.getPlotItem().getAxis("bottom")
            ax.utcOffset = pg_utc_offset(self._time_mode)
            ax.picture = None
            ax.update()
        except Exception:
            pass

    def _on_replay_range_changed(self, *args):
        self._refresh_cal_marks()

    def _toggle_cal_marks(self, on=True):
        """「启动财经日历」勾选框：显示/隐藏回放图上的专属关键消息红色虚线。"""
        self._cal_label_key = None
        self._refresh_cal_marks()

    def _clear_cal_labels(self):
        for _x, it in getattr(self, "_cal_label_items", []):
            try:
                self.plot.removeItem(it)
            except Exception:
                pass
        self._cal_label_items = []
        self._cal_label_key = None

    def _refresh_cal_marks(self):
        """专属关键财经消息 → 红色竖虚线（只画视野内）+ 顶部名称标签（回放窗口）。"""
        try:
            cb = getattr(self, "cal_cb", None)
            if cb is None or not cb.isEnabled() or not cb.isChecked():
                self.cal_mark_item.clear()
                self._clear_cal_labels()
                return
            evs = adapted_calendar_marks(self.engine.symbol)
            if not evs:
                self.cal_mark_item.clear()
                self._clear_cal_labels()
                try:
                    self.cal_cb.setToolTip(
                        "没有已适配的财经事件：请确认已在 MT5 里运行 CalendarExport 导出财经日历"
                        "（财经日历 dock 里有没有事件？）")
                except Exception:
                    pass
                return
            xs = np.array([a for a, _ in evs], dtype=np.float64)
            self.cal_mark_item.set_data(xs)
            vb = self.plot.getPlotItem().vb
            x0, x1 = vb.viewRange()[0]
            i0 = int(np.searchsorted(xs, x0))
            i1 = int(np.searchsorted(xs, x1))
            try:
                self.cal_cb.setToolTip(
                    f"已匹配 {len(evs)} 个关键消息时刻；当前视野内 {max(0, i1 - i0)} 个"
                    "（只画视野内的；缩放到有事件的日期就能看到红色虚线）")
            except Exception:
                pass
            key = (i0, i1)
            if key != getattr(self, "_cal_label_key", None):
                self._clear_cal_labels()
                self._cal_label_key = key
                if 0 < i1 - i0 <= 30:
                    ytop = vb.viewRange()[1][1]
                    for i in range(i0, i1):
                        it = pg.TextItem(evs[i][1], color="#ff5252", anchor=(0, 0))
                        it.setZValue(1.9)
                        self.plot.addItem(it, ignoreBounds=True)
                        it.setPos(float(xs[i]), ytop)
                        self._cal_label_items.append((float(xs[i]), it))
            ytop = vb.viewRange()[1][1]
            for x, it in getattr(self, "_cal_label_items", []):
                it.setPos(x, ytop)
        except Exception:
            pass

    def _double_volume(self):
        self.volume_spin.setValue(self.volume_spin.value() * 2)

    def _half_volume(self):
        self.volume_spin.setValue(self.volume_spin.value() / 2)

    def _toggle_rect_mode(self, enabled):
        self.vb.set_draw_mode(enabled)
        # 开启时按钮前加 ✓ 并高亮，明确表示已经在画矩形模式（再点一次退出）
        self.rect_btn.setText("✓ 画矩形" if enabled else "画矩形")
        if enabled:
            self.rect_btn.setStyleSheet(
                "QPushButton { background-color: #2e7d32; color: #ffffff; padding: 5px 14px; }"
                "QPushButton:hover { background-color: #388e3c; }")
        else:
            self.rect_btn.setStyleSheet("")

    def _toggle_density(self, enabled):
        if enabled:
            self._compute_density_data()
            self._refresh_density_bars()
        else:
            self._remove_density_bars()

    def _on_density_range_changed(self, *args):
        if not getattr(self, "_density_pending", False):
            self._density_pending = True
            QTimer.singleShot(0, self._flush_density)

    def _on_arrow_range_changed(self, *args):
        for ar in getattr(self, "arrow_items", ()):
            try:
                ar.update_geom()
            except Exception:
                pass
        self._update_axis_tags()

    def _add_axis_tag(self, text, color, value):
        """在右侧价格轴上挂彩色保本价标签（贴住价格轴，随缩放/拖动跟价）。"""
        vp = self.plot.viewport()
        tag = QLabel(text, vp)
        tag.setStyleSheet(
            "QLabel { background-color: %s; color: #0b0b0b; font-weight: bold; "
            "padding: 0px 4px; border-radius: 3px; }" % color)
        tag.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        tag.show()
        tag.raise_()
        self._axis_tags.append((tag, float(value)))
        self._update_axis_tags()

    def _update_axis_tags(self):
        for tag, val in getattr(self, "_axis_tags", ()):
            try:
                vb = self.plot.getPlotItem().vb
                sp = vb.mapViewToScene(QPointF(0.0, float(val)))
                pt = self.plot.mapFromScene(sp)
                w = tag.sizeHint().width()
                h = tag.sizeHint().height()
                x = self.plot.width() - w - 2
                y = int(pt.y() - h / 2)
                tag.setGeometry(int(x), y, w, h)
            except Exception:
                pass

    def _flush_density(self):
        self._density_pending = False
        try:
            if not self.density_cb.isChecked():
                return
            yr = self.plot.getPlotItem().vb.viewRange()[1]
            if self._density_bars is not None and (float(yr[0]), float(yr[1])) == getattr(self, "_density_last_y", None):
                return   # 只有 y 范围没变（横向拖动）就无需重建
            self._refresh_density_bars()
        except Exception as e:
            print(f"[density] {e}")

    def _compute_density_data(self):
        # 回放不能提前泄露未来：全天 5 秒分桶只预计算总量，
        # 真正显示时在 _replay_density_seen() 里按 engine.idx 截断到"已回放"的位置
        self._density_edges = None
        self._density_full_counts = None
        self._density_centers = None
        self._density_norm = None
        fx = self.full_x
        if fx is None or len(fx) < 2:
            return
        tmin, tmax = float(fx[0]), float(fx[-1])
        if tmax <= tmin:
            return
        start = np.floor(tmin / 5.0) * 5.0
        end = np.ceil(tmax / 5.0) * 5.0
        bins = np.arange(start, end + 5.0, 5.0)
        if len(bins) < 2:
            return
        counts, edges = np.histogram(fx, bins=bins)
        self._density_edges = edges
        self._density_full_counts = counts
        self._density_width = 5.0
        # 每个数据点所属桶（按全天分桶固定，回放推进时不用重算）
        self._act_pt_bucket = np.clip(
            np.searchsorted(edges, fx, side="right") - 1, 0, len(counts) - 1
        ).astype(np.int32)

    def _replay_density_seen(self):
        """只取已回放到的 tick 为止的桶计数（不泄露未来活跃度）。"""
        edges = getattr(self, "_density_edges", None)
        full = getattr(self, "_density_full_counts", None)
        if edges is None or full is None:
            return None, None
        k = int(self.engine.idx) + 1
        if k <= 0 or len(self.full_x) == 0:
            return None, None
        k = min(k, len(self.full_x))
        t_cur = float(self.full_x[k - 1])
        b = int(np.searchsorted(edges, t_cur, side="right") - 1)
        b = max(0, min(b, len(full) - 1))
        seen = np.zeros(b + 1, dtype=np.float64)
        if b > 0:
            seen[:b] = full[:b]
        prev = float(full[:b].sum()) if b > 0 else 0.0
        seen[b] = max(k - prev, 0.0)
        mx = float(seen.max())
        if mx <= 0:
            return None, None
        centers = (edges[:b + 2][:-1] + edges[:b + 2][1:]) / 2.0
        return centers[:b + 1], seen / mx

    def _refresh_density_bars(self):
        if not self.density_cb.isChecked():
            return
        centers, norm = self._replay_density_seen()
        if centers is None or len(centers) == 0:
            self._remove_density_bars()
            return
        vb = self.plot.getPlotItem().vb
        xr = vb.viewRange()[0]
        i0 = int(np.searchsorted(centers, xr[0], side="left"))
        i1 = int(np.searchsorted(centers, xr[1], side="right"))
        if i1 > i0:
            centers = centers[i0:i1]
            norm = norm[i0:i1]
        ymin, ymax = vb.viewRange()[1]
        view_h = max(ymax - ymin, 1e-9)
        heights = norm * view_h * 0.25
        baseline = ymin   # 始终锚定在窗口底部，向上延伸
        # 必须整件重建而不是 setOpts：pyqtgraph 的 setOpts 先改数据再 prepareGeometryChange，
        # Qt 场景只失效新包围盒，旧位置的像素不会重绘 -> 拖动后留下残影/柱子被剔除
        self._remove_density_bars()
        self._density_bars = pg.BarGraphItem(
            x=centers, height=heights, width=self._density_width, y0=baseline,
            brush=pg.mkBrush(255, 152, 0, 50), pen=pg.mkPen(None),
        )
        self._density_bars.setZValue(0.5)   # 在价格路径(0)之上、遮罩(1)之下，始终可见
        self.plot.addItem(self._density_bars, ignoreBounds=True)
        self._density_last_y = (float(ymin), float(ymax))

    def _remove_density_bars(self):
        if hasattr(self, "_density_bars") and self._density_bars is not None:
            self.plot.removeItem(self._density_bars)
            self._density_bars = None
        self._density_last_y = None

    def _toggle_activity_width(self, enabled):
        if enabled:
            self._update_activity_curve()
        else:
            if getattr(self, "_act_curve", None) is not None:
                self.plot.removeItem(self._act_curve)
                self._act_curve = None
            self.curve.setVisible(True)

    def _update_activity_curve(self):
        if not self.width_cb.isChecked():
            return
        if getattr(self, "_density_edges", None) is None:
            self._compute_density_data()
        if getattr(self, "_density_edges", None) is None:
            return
        centers, norm = self._replay_density_seen()
        if centers is None or norm is None or len(norm) == 0:
            return
        nb = len(self._density_full_counts)
        tier_bucket = np.zeros(nb, dtype=np.int8)
        mean_c = float(np.mean(norm)) if len(norm) else 0.0
        ratio = norm / mean_c if mean_c > 0 else norm   # 相对品种（已见部分）均值的倍率
        tier_bucket[:len(norm)] = np.digitize(ratio, ActivityCurveItem.LEVELS)
        if self._act_curve is None:
            self._act_curve = ActivityCurveItem()
            self.plot.addItem(self._act_curve, ignoreBounds=True)
            self._act_curve.set_data(self.full_x, self.full_y,
                                     self._act_pt_bucket, tier_bucket)
        else:
            self._act_curve.set_bucket_tier(tier_bucket)   # 只更新档位，x/y 不动
        self.curve.setVisible(False)

    def _on_volume_spin_changed(self, *args):
        cb = getattr(self, "_on_volume_changed", None)
        if cb is not None:
            try:
                cb(float(self.volume_spin.value()))
            except Exception:
                pass

    def _on_sltp_spin_changed(self, *args):
        cb = getattr(self, "_on_sltp_changed", None)
        if cb is not None:
            try:
                cb(self.sl_spin.value(), self.tp_spin.value())
            except Exception:
                pass

    def _on_long_only_toggled(self, checked):
        if checked and self.short_only.isChecked():
            self.short_only.setChecked(False)   # 只做多 / 只做空 互斥
        self._on_filter_changed()

    def _on_short_only_toggled(self, checked):
        if checked and self.long_only.isChecked():
            self.long_only.setChecked(False)    # 只做多 / 只做空 互斥
        self._on_filter_changed()

    def _on_filter_changed(self):
        self._marker_signature = None   # 强制重建标记，应用过滤
        self.refresh()

    def _set_sltp(self, ticket, role, price):
        mid = self.engine.current_mid()
        ok = False
        for p in self.engine.account.positions:
            if p.ticket != ticket:
                continue
            # 校验方向：止盈止损必须在现价的正确一侧
            if role == "sl":
                invalid = (p.is_long and price >= mid) or ((not p.is_long) and price <= mid)
            else:
                invalid = (p.is_long and price <= mid) or ((not p.is_long) and price >= mid)
            if not invalid:
                sl, tp = p.sl, p.tp
                if role == "sl":
                    sl = price
                else:
                    tp = price
                self.engine.add_action({"type": "set_sl_tp", "ticket": ticket, "sl": sl, "tp": tp})
                ok = True
            break
        self._marker_signature = None
        QTimer.singleShot(0, self.refresh)   # 无论成败都重绘（失败时回退到原值）
        if not ok:
            QApplication.beep()   # 不成立报个信号

    def _cancel_sltp(self, ticket, role):
        for p in self.engine.account.positions:
            if p.ticket == ticket:
                sl, tp = p.sl, p.tp
                if role == "sl":
                    sl = 0.0
                else:
                    tp = 0.0
                self.engine.add_action({"type": "set_sl_tp", "ticket": ticket, "sl": sl, "tp": tp})
                break
        self._marker_signature = None
        QTimer.singleShot(0, self.refresh)   # 延迟重绘，避免销毁正在点击的标签

    def _default_sltp_prices(self, is_long, ref_price):
        """回放：按「止损/止盈（点）」把相对点数换算成绝对价；0 → 不设。"""
        slp = int(self.sl_spin.value())
        tpp = int(self.tp_spin.value())
        if slp <= 0 and tpp <= 0:
            return 0.0, 0.0
        mw = getattr(self, "_mainwin", None)
        point = 0.0
        try:
            si = mw.manager.symbol_info(self.engine.symbol) if mw is not None else None
            point = float(si.point) if si is not None and getattr(si, "point", 0) else 0.0
        except Exception:
            point = 0.0
        if point <= 0:
            return 0.0, 0.0
        sl = tp = 0.0
        if slp > 0:
            sl = ref_price - slp * point if is_long else ref_price + slp * point
        if tpp > 0:
            tp = ref_price + tpp * point if is_long else ref_price - tpp * point
        return float(sl), float(tp)

    def _close_position(self, ticket):
        self.engine.add_action({"type": "close_ticket", "ticket": ticket})
        self._marker_signature = None
        QTimer.singleShot(0, self.refresh)

    def _modify_order(self, ticket, price):
        """拖动挂单按钮松手：修改模拟挂单价格。"""
        mid = self.engine.current_mid()
        ok = False
        for o in self.engine.account.orders:
            if o.ticket != ticket:
                continue
            # 方向校验：限价单须在现价同侧挂；止损单须在现价另一侧（买止损高于现价、卖止损低于现价）
            is_stop = bool(getattr(o, "is_stop", False))
            if o.is_buy:
                invalid = (price <= mid) if is_stop else (price >= mid)
            else:
                invalid = (price >= mid) if is_stop else (price <= mid)
            if not invalid:
                # 挂单的 SL/TP 跟着挂单价一起平移（保持原有相对距离）
                delta = float(price) - float(o.price)
                sl = float(getattr(o, "sl", 0.0) or 0.0)
                tp = float(getattr(o, "tp", 0.0) or 0.0)
                if sl > 0:
                    sl = sl + delta
                if tp > 0:
                    tp = tp + delta
                self.engine.add_action({"type": "modify_order", "ticket": ticket, "price": price,
                                        "sl": sl, "tp": tp})
                ok = True
            break
        self._marker_signature = None
        QTimer.singleShot(0, self.refresh)
        if not ok:
            QApplication.beep()

    def _cancel_order(self, ticket):
        """点击挂单标签上的 ×：撤掉该模拟挂单（记入操作历史，可回滚）。"""
        self.engine.add_action({"type": "cancel_order", "ticket": ticket})
        self._marker_signature = None
        QTimer.singleShot(0, self.refresh)

    def _cancel_pending_orders(self, is_buy):
        """撤销当前模拟账户全部多单/空单挂单（记入操作历史，可回滚）。"""
        try:
            targets = [o.ticket for o in list(self.engine.account.orders)
                       if bool(o.is_buy) == bool(is_buy)]
            for tk in targets:
                self.engine.add_action({"type": "cancel_order", "ticket": tk})
            if targets:
                self._marker_signature = None
                QTimer.singleShot(0, self.refresh)
            mw = getattr(self, "_mainwin", None)
            if mw is not None:
                side = "多" if is_buy else "空"
                msg = (f"撤销全部{side}单挂单：{len(targets)} 笔" if targets
                       else f"当前品种没有{side}单挂单")
                mw.statusBar().showMessage(msg, 3000)
        except Exception:
            pass

    def _split_pull_be_positions(self, positions):
        longs, shorts = [], []
        sym = self.engine.symbol
        for p in positions or []:
            try:
                if getattr(p, "symbol", sym) != sym:
                    continue
                ent = (float(p.price_open), float(p.volume))
            except Exception:
                continue
            (longs if getattr(p, "is_long", False) else shorts).append(ent)
        return (longs, shorts)

    def _pull_be_entries(self, fresh=False):
        if fresh or getattr(self, "_pull_be_cache", None) is None:
            try:
                self._pull_be_cache = self._split_pull_be_positions(self.engine.account.positions)
            except Exception:
                if getattr(self, "_pull_be_cache", None) is None:
                    self._pull_be_cache = ([], [])
        return self._pull_be_cache

    def _pull_be_meta(self):
        d = {"point": 0.0, "digits": 2, "step": 0.01, "vmin": 0.01, "vmax": 100.0}
        try:
            mw = getattr(self, "_mainwin", None)
            si = mw.manager.symbol_info(self.engine.symbol) if mw is not None else None
            if si is not None:
                d["point"] = float(getattr(si, "point", 0.0) or 0.0)
                gd = getattr(si, "digits", 2)
                d["digits"] = int(gd) if gd is not None else 2
                d["step"] = float(getattr(si, "volume_step", 0.01) or 0.01)
                d["vmin"] = float(getattr(si, "volume_min", 0.01) or 0.01)
                d["vmax"] = float(getattr(si, "volume_max", 100.0) or 100.0)
        except Exception:
            pass
        return d

    def _pull_be_current(self):
        try:
            return float(self.engine.current_mid())
        except Exception:
            return None

    def _submit_pending_order(self, price, is_buy, is_stop, volume=None, sl=None, tp=None):
        """回放右键挂单：限价/止损、买/卖（在行情里同样记录成可回滚的模拟操作）。
        volume/sl/tp 为可选覆盖（限价拉保本 传计划值）；默认用顶部设置。"""
        try:
            vol = self.volume_spin.value() if volume is None else float(volume)
            dsl, dtp = self._default_sltp_prices(bool(is_buy), price)
            if sl is None:
                sl = dsl
            if tp is None:
                tp = dtp
            if is_stop:
                kind = "buy_stop" if is_buy else "sell_stop"
            else:
                kind = "buy_limit" if is_buy else "sell_limit"
            self.engine.add_action({"type": kind, "volume": vol, "price": price, "sl": sl, "tp": tp})
            self._marker_signature = None
            QTimer.singleShot(0, self.refresh)
        except Exception:
            pass

    def _show_context_menu(self, pos):
        if getattr(self.vb, "_suppress_context", False):
            self.vb._suppress_context = False   # 矩形菜单已弹出，跳过挂单菜单
            return
        vb = self.plot.getPlotItem().vb
        scene_pos = self.plot.mapToScene(pos)
        price = float(vb.mapSceneToView(scene_pos).y())
        current = self.engine.current_mid()
        above = price > current
        menu = QMenu(self.plot)
        be_plan = self._pull_be_calc(price, fresh=True) if self._pull_be_mode_on() else None
        # 相对方向=限价单；另一个方向=止损单（这样两个方向都可在任意价位挂单）
        limit_label = f"挂单 {'卖出限价' if above else '买入限价'} @ {price:.2f}"
        limit_ok = True
        if be_plan is not None:
            if be_plan.get("ok") and bool(be_plan.get("is_long")) == (not above):
                limit_label += (f" · 拉保本 {be_plan['volume']:.2f}手"
                                f"（保本价 {be_plan['target']:.{int(be_plan.get('digits', 2))}f}）")
            else:
                limit_ok = False
                reason = be_plan.get("reason") or "该方向无法拉保本"
                limit_label += f"（拉保本不可用：{reason}）"
        act_limit = menu.addAction(limit_label)
        if not limit_ok:
            act_limit.setEnabled(False)
        act_stop = menu.addAction(f"挂单 {'买入止损' if above else '卖出止损'} @ {price:.2f}")
        chosen = menu.exec(self.plot.viewport().mapToGlobal(pos))
        if chosen == act_limit:
            if be_plan is not None:
                if be_plan.get("ok"):
                    self._pull_be_submit(be_plan)
            else:
                self._submit_pending_order(price, is_buy=not above, is_stop=False)
        elif chosen == act_stop:
            self._submit_pending_order(price, is_buy=above, is_stop=True)

    def _marker_sig(self, acc):
        sig = []
        for p in acc.positions:
            sig.append(("p", p.ticket, round(p.price_open, 6), p.sl, p.tp))
        for o in acc.orders:
            sig.append(("o", o.ticket, round(o.price, 6), o.sl, o.tp))
        sig.append(("d", len(acc.deals)))
        return tuple(sig)

    def refresh(self, view_time_ms=None):
        eng = self.engine
        if eng.n == 0:
            return
        idx = eng.idx
        tick_x = (int(eng.times_msc[idx]) - SERVER_OFFSET_MS) / 1000.0
        cursor_x = tick_x
        if view_time_ms is not None:
            # 只有光标（时间指示）按回放目标时间连续移动；
            # 遮罩必须停在最后一个已播出的 tick —— 否则会提前露出“最后一个 tick → 下一个 tick”的连线，泄露未来价格。
            try:
                vt = min(max(int(view_time_ms), int(eng.times_msc[idx])), int(eng.times_msc[-1]))
                cursor_x = (vt - SERVER_OFFSET_MS) / 1000.0
            except Exception:
                pass
        # 遮罩覆盖 [最后一个已播出的 tick, 结束]，随 tick 到来才揭开下一段连线（曲线本身不再重画）
        self.mask.setRegion([tick_x, float(self.full_x[-1])])
        self.cursor.setPos(cursor_x)
        mid = eng.current_mid()
        bid = float(eng.bids[idx])
        ask = float(eng.asks[idx])
        self.bid_line.setPos(bid)
        self.ask_line.setPos(ask)
        acc = eng.account
        try:
            self._pull_be_cache = self._split_pull_be_positions(acc.positions)
            self._update_pull_be_enabled()
        except Exception:
            pass
        sig = self._marker_sig(acc)
        if getattr(self.plot.scene(), "dragItem", None) is None and sig != self._marker_signature:
            # 拖动标签过程中不重建（销毁被拖动的项会崩溃），松手后下一次 refresh 再重建
            self._marker_signature = sig
            self._rebuild_markers(acc)
        # 浮盈每帧更新：结构没变时也只改入场线标签的文字/颜色（以前只在重建时写一次，会显得“木讷”）
        self._update_position_profits(acc, mid)
        if self.density_cb.isChecked():
            self._refresh_density_bars()   # 活跃度也只画到当前回放位置
        if self.width_cb.isChecked():
            self._update_activity_curve()   # 线宽活跃度同样只到当前回放位置
        self.plot.setTitle(f"{eng.symbol} 回放  {idx + 1}/{eng.n} tick  价格 {mid:.2f}   买 {bid:.2f} / 卖 {ask:.2f}")

    def _update_position_profits(self, acc, mid=None):
        """回放持仓浮盈逐帧更新：只改入场线标签的文字/颜色，不重建线（和实盘快速路径一致）。"""
        try:
            refs = getattr(self, "_pos_refs", None) or []
            if not refs:
                return
            if mid is None:
                mid = float(self.engine.current_mid())
            cs = float(acc.contract_size)
            by_ticket = {int(r["ticket"]): r for r in refs}
            show_long = self.long_only.isChecked()
            show_short = self.short_only.isChecked()
            for p in acc.positions:
                if show_long and not show_short and not p.is_long:
                    continue
                if show_short and not show_long and p.is_long:
                    continue
                ref = by_ticket.get(int(p.ticket))
                if ref is None:
                    continue
                lbl = ref.get("entry_label")
                if lbl is None:
                    continue
                pnl = p.floating_profit(mid, cs)
                txt = f"× {p.volume} {pnl:+.2f}"
                try:
                    txt_changed = lbl.toPlainText() != txt
                except Exception:
                    txt_changed = True
                if txt_changed:
                    lbl.setText(txt)
                col = "#00e676" if pnl >= 0 else "#ff5252"
                if getattr(lbl, "_pull_pnl_color", None) != col:
                    lbl.setColor(QColor(col))
                    lbl._pull_pnl_color = col
                lbl.updatePosition()
        except Exception:
            pass

    def _rebuild_markers(self, acc):
        if getattr(self.plot.scene(), "dragItem", None) is not None:
            return   # 拖动标签中：不重建
        for l in self.pos_lines:
            _remove_plot_item(self.plot, l)
        self.pos_lines.clear()
        self._pos_refs = []
        for tag, _val in getattr(self, "_axis_tags", ()):
            try:
                tag.setParent(None)
                tag.deleteLater()
            except Exception:
                pass
        self._axis_tags = []
        self.arrow_items.clear()
        show_long = self.long_only.isChecked()
        show_short = self.short_only.isChecked()
        mid = self.engine.current_mid()
        cs = acc.contract_size
        pos_i = 0
        dir_entries = {True: [], False: []}   # 同方向持仓的 (开仓价, 手数)，用于算保本价
        for p in acc.positions:
            if show_long and not show_short and not p.is_long:
                continue   # 只做多：跳过多空
            if show_short and not show_long and p.is_long:
                continue   # 只做空：跳过多单
            color = "#00ff00" if p.is_long else "#ff0000"
            dir_entries[p.is_long].append((float(p.price_open), float(p.volume)))
            # SL 线（已设置才画）+ 可拖标签
            if p.sl > 0:
                sl = pg.InfiniteLine(angle=0, pos=p.sl, pen=pg.mkPen("#ff5252", width=1, style=Qt.DashLine, dash=[6, 4, 2, 4]))
                SLTPButton(sl, prefix="SL", profit_fn=lambda price, pp=p, ccs=cs: pp.floating_profit(price, ccs),
                           volume=p.volume, detail=True, move_line=True, color_by_profit=True,
                           on_finish=lambda price, pp=p: self._set_sltp(pp.ticket, "sl", price),
                           on_cancel=lambda pp=p: self._cancel_sltp(pp.ticket, "sl"),
                           position=0.975, color="#ff5252", fill="#1a1a1a",
                           anchors=[(1, 0.5), (1, 0.5)])
                sl.setZValue(2)
                self.plot.addItem(sl, ignoreBounds=True)
                self.pos_lines.append(sl)
            # TP 线（已设置才画）+ 可拖标签
            if p.tp > 0:
                tp = pg.InfiniteLine(angle=0, pos=p.tp, pen=pg.mkPen("#00e676", width=1, style=Qt.DashLine, dash=[6, 4, 2, 4]))
                SLTPButton(tp, prefix="TP", profit_fn=lambda price, pp=p, ccs=cs: pp.floating_profit(price, ccs),
                           volume=p.volume, detail=True, move_line=True, color_by_profit=True,
                           on_finish=lambda price, pp=p: self._set_sltp(pp.ticket, "tp", price),
                           on_cancel=lambda pp=p: self._cancel_sltp(pp.ticket, "tp"),
                           position=0.99, color="#00e676", fill="#1a1a1a",
                           anchors=[(1, 0.5), (1, 0.5)])
                tp.setZValue(2)
                self.plot.addItem(tp, ignoreBounds=True)
                self.pos_lines.append(tp)
            # 入场线 + 可点击标签：× 手数 浮盈（点击平仓）
            line = pg.InfiniteLine(angle=0, pos=p.price_open, pen=pg.mkPen(color, width=2))
            pnl = p.floating_profit(mid, cs)
            lbl_color = "#00e676" if pnl >= 0 else "#ff5252"   # 浮盈绿 / 浮亏红
            line.label = ClickableLabel(line, text=f"× {p.volume} {pnl:+.2f}",
                                        on_click=lambda pp=p: self._close_position(pp.ticket),
                                        position=0.95, color=lbl_color, fill="#1a1a1a",
                                        anchors=[(1, 0.5), (1, 0.5)])
            line.setZValue(2)
            self.plot.addItem(line, ignoreBounds=True)
            self.pos_lines.append(line)
            self._pos_refs.append({"ticket": int(p.ticket), "entry_label": line.label})
            # 指向箭头：入场价 → 本单的 SL / TP（多单时区分归属，按持仓错开 x）
            if p.sl > 0 or p.tp > 0:
                ar = PositionArrowItem(p.price_open, p.sl, p.tp, color,
                                       x_frac=PositionArrowItem.X_FRAC - pos_i * PositionArrowItem.STAGGER)
                ar.setZValue(2)
                self.plot.addItem(ar, ignoreBounds=True)
                ar.update_geom()
                self.pos_lines.append(ar)
                self.arrow_items.append(ar)
                pos_i += 1
            # SL 按钮（未设置才显示，拖动设置）
            if p.sl <= 0:
                SLTPButton(line, prefix="SL",
                           profit_fn=lambda price, pp=p, ccs=cs: pp.floating_profit(price, ccs),
                           on_finish=lambda price, pp=p: self._set_sltp(pp.ticket, "sl", price),
                           position=0.975, color="#ff5252", fill="#1a1a1a",
                           anchors=[(1, 0.5), (1, 0.5)])
            # TP 按钮（未设置才显示，拖动设置）
            if p.tp <= 0:
                SLTPButton(line, prefix="TP",
                           profit_fn=lambda price, pp=p, ccs=cs: pp.floating_profit(price, ccs),
                           on_finish=lambda price, pp=p: self._set_sltp(pp.ticket, "tp", price),
                           position=0.99, color="#00e676", fill="#1a1a1a",
                           anchors=[(1, 0.5), (1, 0.5)])
        # 同方向 ≥2 单：画“盈亏刚好为 0”的保本价水平线（多=绿，空=红）
        for dlong, ents in dir_entries.items():
            if len(ents) < 2:
                continue
            tot = sum(v for _, v in ents)
            if tot <= 0:
                continue
            be = sum(pr * v for pr, v in ents) / tot
            bcol = "#00e676" if dlong else "#ff5252"
            bline = pg.InfiniteLine(angle=0, pos=be,
                                    pen=pg.mkPen(bcol, width=2, style=Qt.DashLine, dash=[10, 5]))
            bline.setZValue(2)
            self.plot.addItem(bline, ignoreBounds=True)
            self.pos_lines.append(bline)
            self._add_axis_tag(f"{'多' if dlong else '空'}保本 {be:.2f}", bcol, be)
        for o in acc.orders:
            if show_long and not show_short and not o.is_buy:
                continue   # 只做多：跳过多空
            if show_short and not show_long and o.is_buy:
                continue   # 只做空：跳过多单
            color = "#00ff00" if o.is_buy else "#ff0000"
            line = pg.InfiniteLine(angle=0, pos=o.price, pen=pg.mkPen(color, width=2, style=Qt.DashLine))
            line.setZValue(2)
            self.plot.addItem(line, ignoreBounds=True)
            self.pos_lines.append(line)
            # 挂单拖拽按钮：拖动改挂单价格，松手生效
            order_type = ("买" if o.is_buy else "卖") + ("止损" if getattr(o, "is_stop", False) else "限价")
            SLTPButton(line, prefix=f"× {order_type} {o.volume}",
                       move_line=True,
                       on_finish=lambda price, oo=o: self._modify_order(oo.ticket, price),
                       on_cancel=lambda oo=o: self._cancel_order(oo.ticket),
                       position=0.95, color=color, fill="#1a1a1a",
                       anchors=[(1, 0.5), (1, 0.5)])
        for p, exit_price, profit, close_time in acc.deals:
            is_long = p.is_long
            color = "#00ff00" if is_long else "#ff0000"
            exit_color = "#90ee90" if is_long else "#ff0000"
            ex = (p.time_open - SERVER_OFFSET_MS) / 1000.0
            xx = (close_time - SERVER_OFFSET_MS) / 1000.0
            e_char = "▲" if is_long else "▼"
            x_char = "▼" if is_long else "▲"
            t1 = pg.TextItem(e_char, color=color, anchor=(0.5, 0.5))
            t1.setZValue(2)
            t1.setPos(ex, p.price_open)
            self.plot.addItem(t1, ignoreBounds=True)
            self.pos_lines.append(t1)
            t2 = pg.TextItem(x_char, color=exit_color, anchor=(0.5, 0.5))
            t2.setZValue(2)
            t2.setPos(xx, exit_price)
            self.plot.addItem(t2, ignoreBounds=True)
            self.pos_lines.append(t2)
            line = self.plot.plot([ex, xx], [p.price_open, exit_price],
                                  pen=pg.mkPen(color, width=1, style=Qt.DashLine))
            self.pos_lines.append(line)


class MainWindow(QMainWindow):
    TYPE_TEXT = {0: "多", 1: "空", 2: "买限价", 3: "卖限价", 4: "买止损", 5: "卖止损"}
    update_result = Signal(str, str)   # 后台更新线程 → 主线程（state, msg）

    def __init__(self):
        super().__init__()
        self.manager = SymbolManager()
        self.trader = Trader(symbol="XAUUSD")
        self.charts = {}
        self.alerts = []
        self.sltp_defaults = {}          # 每个品种单独的默认止损/止盈（点）：{symbol: {"sl": n, "tp": n}}
        self.sltp_global = {"sl": 0, "tp": 0}   # 全局默认（未单独设置的品种）
        self.volume_defaults = {}        # 手数（按品种记住）：{symbol: 手数}
        self.shortcut_keys = {k: d for k, _label, d in SHORTCUT_DEFS}   # 可自定义快捷键
        self.time_mode = "server"        # 时间显示：server=服务器时间(UTC+2) / local=本地时间
        self.calendar_events = []        # 经济日历（MQL5 脚本导出）
        self.cal_adapt = None            # 财经日历「专属」：None 或 "XAUUSD"（高亮该品种关键波动消息）
        self.favorites = []
        self.list_mode = "fav"   # 侧栏列表当前显示：收藏/搜索
        self.replay_engine = None
        self.replay_chart = None
        self.replay_playing = False
        self.simulation_mode = False
        self.last_chart = None
        self.setWindowTitle("PC 看图软件 — 纯价格路径")
        self.resize(1100, 620)

        self.mdi = QMdiArea()
        self.mdi.setViewMode(QMdiArea.ViewMode.TabbedView)   # 浏览器式标签页排列
        self.mdi.setDocumentMode(True)
        self.mdi.setTabsClosable(True)
        self.mdi.setTabsMovable(True)
        self.setCentralWidget(self.mdi)
        self.mdi.subWindowActivated.connect(self._on_sub_activated)
        self._setup_tabbar_hooks()
        self._build_menu()
        self._build_toolbar()
        self._build_sidebar()
        self._build_positions_panel()
        self._build_calendar_dock()
        self._add_dock_menu_actions()
        # 左下角归「左侧 dock 区」：左侧一列（交易品种/盈亏图表/财经日历…）可以一直通到窗口底部，
        # 底部 dock（订单/回放）只占图表下方、不再横跨左列下面 → 才有「左列通高 + 右下」这种布局。
        try:
            self.setCorner(Qt.Corner.BottomLeftCorner, Qt.DockWidgetArea.LeftDockWidgetArea)
        except Exception:
            pass

        self.status_timer = QTimer(self)
        self.status_timer.timeout.connect(self._refresh_status)
        self.status_timer.start(STATUS_MS)
        self._refresh_status()
        self._build_shortcuts()
        self._free_geo = {}            # 最近一次自由窗口布局的各图几何
        self._pending_chart_geo = {}   # 等 show 后再套用的自由窗口几何
        self._pending_detached = {}    # 等 show 后再脱离成独立窗口的
        self.restore_layout()
        self._refresh_replay_symbols()
        self._apply_time_mode_ui()
        self._apply_time_axes()
        self._reload_calendar()

        self.pos_panel_timer = QTimer(self)
        self.pos_panel_timer.timeout.connect(self._refresh_panels)
        self.pos_panel_timer.start(250)   # 订单表/盈亏图「浮动」更快刷新（本地按最新 tick 算）
        self._refresh_panels()

        self.alert_timer = QTimer(self)
        self.alert_timer.timeout.connect(self.check_alerts)
        self.alert_timer.start(1000)

        self.replay_timer = QTimer(self)
        self.replay_timer.setTimerType(Qt.PreciseTimer)   # Windows 默认 CoarseTimer 会把 33ms 取整到 ~47ms
        self.replay_timer.timeout.connect(self._replay_tick)

        # 检查更新：启动后自动查一次，之后每 10 分钟一次
        self._update_busy = False
        self._update_state = "idle"
        self.update_result.connect(self._on_update_result)
        self.update_timer = QTimer(self)
        self.update_timer.timeout.connect(self._check_updates)
        self.update_timer.start(10 * 60 * 1000)
        QTimer.singleShot(1500, self._check_updates)

    # ---------- 题头 ----------
    def _build_toolbar(self):
        tb = QToolBar("状态", self)
        tb.setObjectName("main_toolbar")
        tb.setMovable(False)
        self.addToolBar(tb)
        self.status_label = QLabel("")
        tb.addWidget(self.status_label)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(spacer)
        self.update_btn = QPushButton("检查更新")
        self.update_btn.setToolTip("检查 GitHub 上有没有新版本；有更新时点击自动更新"
                                   "（git clone 的走 git pull；ZIP 下载的走 deploy.py 的 ZIP 更新）")
        self.update_btn.clicked.connect(self._on_update_clicked)
        tb.addWidget(self.update_btn)
        self.connect_btn = QPushButton("连接")
        self.connect_btn.clicked.connect(self._toggle_connect)
        tb.addWidget(self.connect_btn)

    def _toggle_connect(self):
        if self.manager.connected:
            self.manager.disconnect()
        else:
            self.manager.connect()
        self._refresh_status()
        self._update_connect_btn()
        self._refresh_panels()

    def _update_connect_btn(self):
        self.connect_btn.setText("断开" if self.manager.connected else "连接")

    def _ensure_connected(self):
        if not self.manager.connected:
            self.manager.connect()
            self._update_connect_btn()
        return self.manager.connected

    def _refresh_status(self):
        acc = self.manager.account()
        if acc is not None:
            if session.terminal_trade_allowed():
                self.status_label.setText(f"账户 {acc.login}  连接 ✓")
            else:
                self.status_label.setText(f"账户 {acc.login}  连接 ✓  ⚠ 算法交易未开启（下单会失败：请在 MT5 终端点开「算法交易」按钮）")
        else:
            self.status_label.setText("未连接 MT5（请确认终端已登录）")

    # ---------- 检查更新 / 自动更新 ----------
    def _set_update_btn(self, text, kind="idle"):
        self.update_btn.setText(text)
        if kind == "available":
            self.update_btn.setStyleSheet(
                "QPushButton { background-color: #2e7d32; color: #ffffff; padding: 5px 14px; }"
                "QPushButton:hover { background-color: #388e3c; }")
        elif kind == "pulled":
            self.update_btn.setStyleSheet(
                "QPushButton { background-color: #1565c0; color: #ffffff; padding: 5px 14px; }")
        else:
            self.update_btn.setStyleSheet("")

    def _check_updates(self):
        if getattr(self, "_update_busy", False):
            return
        self._start_update_task("check")

    def _start_update_task(self, action):
        self._update_busy = True
        self.update_btn.setEnabled(False)
        self._set_update_btn("检查中…" if action == "check" else "更新中…")
        threading.Thread(target=self._update_thread_fn, args=(action,), daemon=True).start()

    def _update_thread_fn(self, action):
        try:
            if action == "check":
                state, msg = _update_check_worker()
            else:
                state, msg = _update_pull_worker()
        except Exception as e:
            state, msg = "error", str(e)
        try:
            self.update_result.emit(state, msg)
        except RuntimeError:
            pass

    def _on_update_result(self, state, msg):
        self._update_busy = False
        self.update_btn.setEnabled(True)
        if state == "available":
            self._update_state = "available"
            self._set_update_btn("有新的更新", "available")
            self.update_btn.setToolTip(msg + " · 点击自动更新")
            self.statusBar().showMessage("发现新版本：" + msg, 6000)
        elif state == "none":
            self._update_state = "none"
            self._set_update_btn("无更新")
            self.update_btn.setToolTip(msg)
        elif state == "pulled":
            self._update_state = "pulled"
            self._set_update_btn("已更新", "pulled")
            self.update_btn.setToolTip("更新完成，点击可重新检查")
            self.statusBar().showMessage("已更新到最新版本", 6000)
            self._offer_restart()
        else:
            self._update_state = "idle"
            self._set_update_btn("检查更新")
            self.update_btn.setToolTip(str(msg)[:300])
            self.statusBar().showMessage("检查更新失败：" + str(msg)[:120], 6000)

    def _on_update_clicked(self):
        if getattr(self, "_update_busy", False):
            return
        if getattr(self, "_update_state", "idle") == "available":
            self._start_update_task("pull")
        else:
            self._start_update_task("check")

    def _offer_restart(self):
        ret = QMessageBox.question(
            self, "更新完成",
            "代码已更新到最新版本。\n是否立即重启软件使更新生效？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if ret == QMessageBox.Yes:
            self._restart_app()

    def _restart_app(self):
        try:
            from PySide6.QtCore import QProcess
            res = QProcess.startDetached(sys.executable, sys.argv)
            ok = res[0] if isinstance(res, tuple) else bool(res)
        except Exception:
            ok = False
        if ok:
            self.close()
            QApplication.instance().quit()
        else:
            QMessageBox.information(self, "更新完成",
                                    "更新完成，请手动关闭后重新运行 chart_app.py 生效。")

    def _symbol_contract_size(self, symbol):
        """合约大小（缓存）：本地算浮动盈亏用。"""
        cache = getattr(self, "_contract_size_cache", None)
        if cache is None:
            cache = self._contract_size_cache = {}
        if symbol not in cache:
            try:
                si = self.manager.symbol_info(symbol)
                cache[symbol] = float(si.trade_contract_size) if si is not None else 1.0
            except Exception:
                cache[symbol] = 1.0
        return cache[symbol]

    def _local_floating_total(self):
        """本地按最新 tick 估算全部持仓的浮动盈亏（不再用 MT5 的 p.profit 字段，显示更新更快）。"""
        total = 0.0
        tc = {}
        try:
            for p in self.manager.all_positions():
                sym = p.symbol
                if sym not in tc:
                    try:
                        tc[sym] = self.manager.current_tick(sym)
                    except Exception:
                        tc[sym] = None
                tk = tc.get(sym)
                if tk is None:
                    total += float(getattr(p, "profit", 0.0) or 0.0)
                else:
                    total += local_position_profit(p, tk, self._symbol_contract_size(sym))
        except Exception:
            pass
        return total

    def _refresh_panels(self):
        self.refresh_positions_panel()
        self.refresh_history_panel()
        self._update_equity_curve()

    def _notify(self, msg):
        self.statusBar().showMessage(msg, 5000)
        self._refresh_panels()

    # ---------- 菜单栏 ----------
    def _build_menu(self):
        mb = QMenuBar(self)
        self.setMenuBar(mb)
        m_file = mb.addMenu("文件")
        m_file.addAction("退出", self.close)
        m_insert = mb.addMenu("插入")
        m_insert.addAction("搜索品种", lambda: self.search.setFocus())
        m_win = mb.addMenu("窗口")
        self.act_tabbed = m_win.addAction("标签页模式")
        self.act_tabbed.setCheckable(True)
        self.act_tabbed.setChecked(True)
        self.act_tabbed.toggled.connect(self._on_tabbed_toggled)
        m_win.addAction("平铺", self._tile_windows)
        m_win.addAction("级联", self._cascade_windows)
        m_win.addSeparator()
        self._dock_menu = m_win   # 面板显示开关（dock 建好后由 _add_dock_menu_actions 填）
        m_pers = mb.addMenu("个性化")
        m_pers.addAction("自动缩放(全图)", self._view_all)
        m_pers.addAction("默认止盈止损…", self._edit_default_sltp)
        m_pers.addAction("快捷键设定…", self._edit_shortcuts)
        m_time = m_pers.addMenu("时间显示")
        self.act_time_server = m_time.addAction("服务器时间 (UTC+2)")
        self.act_time_server.setCheckable(True)
        self.act_time_server.setChecked(True)
        self.act_time_server.triggered.connect(lambda: self._set_time_mode("server"))
        self.act_time_local = m_time.addAction("GMT+8")
        self.act_time_local.setCheckable(True)
        self.act_time_local.triggered.connect(lambda: self._set_time_mode("local"))

    def _view_all(self):
        cw = self._active_chart()
        if cw:
            cw.plot.getPlotItem().autoRange()

    def _add_dock_menu_actions(self):
        """窗口菜单 → 各面板显示开关（被 × 关掉后，从这里再调出来）。"""
        for dock in (self.symbols_dock, self.equity_dock, self.orders_dock, self.replay_dock,
                     self.calendar_dock):
            act = dock.toggleViewAction()
            act.setText(dock.windowTitle())
            self._dock_menu.addAction(act)

    # ---------- 财经日历（MQL5 CalendarExport 脚本导出的数据，服务器时间） ----------
    def _build_calendar_dock(self):
        dock = QDockWidget("财经日历", self)
        dock.setObjectName("calendar_dock")
        self.calendar_dock = dock
        dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable
                         | QDockWidget.DockWidgetClosable)
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(4)

        top = QHBoxLayout()
        top.setSpacing(6)
        top.addWidget(QLabel("日期"))
        self.calendar_date = QDateEdit(QDate.currentDate())
        self.calendar_date.setDisplayFormat("yyyy-MM-dd")
        self.calendar_date.setCalendarPopup(True)
        self.calendar_date.setToolTip("快速定位到某一天（滚动到那一天），不过滤")
        self.calendar_date.dateChanged.connect(self._on_calendar_date_changed)
        top.addWidget(self.calendar_date)
        btn_today = QPushButton("今天")
        btn_today.setToolTip("跳回今天（按当前「时间显示」模式的日期）")
        btn_today.clicked.connect(lambda: self._goto_calendar_today())
        top.addWidget(btn_today)
        self.calendar_high_cb = QCheckBox("只看中/高")
        self.calendar_high_cb.toggled.connect(self._refresh_calendar)
        top.addWidget(self.calendar_high_cb)
        btn_refresh = QPushButton("刷新")
        btn_refresh.setToolTip("重新读取 MQL5 脚本导出的 economic_calendar.tsv")
        btn_refresh.clicked.connect(self._reload_calendar)
        top.addWidget(btn_refresh)
        top.addWidget(QLabel("专属"))
        self.cal_adapt_combo = QComboBox()
        self.cal_adapt_combo.addItem("无", None)
        for _prof in CAL_ADAPT:
            self.cal_adapt_combo.addItem(_prof, _prof)
        self.cal_adapt_combo.setToolTip("高亮显示该品种的『关键波动』财经消息（与「只看中/高」互不影响）")
        self.cal_adapt_combo.currentIndexChanged.connect(self._on_cal_adapt_changed)
        top.addWidget(self.cal_adapt_combo)
        top.addStretch(1)
        self.calendar_info = QLabel("")
        self.calendar_info.setStyleSheet("color: #888888;")
        top.addWidget(self.calendar_info)
        lay.addLayout(top)

        self.calendar_table = QTableWidget(0, 7)
        self.calendar_table.setHorizontalHeaderLabels(["时间", "货币", "重要度", "事件", "实际", "预测", "前值"])
        hh = self.calendar_table.horizontalHeader()
        hh.setStretchLastSection(False)
        hh.setSectionResizeMode(QHeaderView.Interactive)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)   # 事件列：占满剩余宽度
        # 其余列按内容定宽（时间 00:00、货币 3 位、重要度、实际/预测/前值 如 €-14.013 B）
        fm = self.calendar_table.fontMetrics()
        for c, col_w in ((0, fm.horizontalAdvance("00:00") + 24),
                         (1, fm.horizontalAdvance("CNY") + 20),
                         (2, fm.horizontalAdvance("重要度") + 24),
                         (4, fm.horizontalAdvance("€-14.013 B") + 24),
                         (5, fm.horizontalAdvance("€-14.013 B") + 24),
                         (6, fm.horizontalAdvance("€-14.013 B") + 24)):
            self.calendar_table.setColumnWidth(c, col_w)
        self.calendar_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.calendar_table.verticalHeader().setVisible(False)
        self.calendar_table.cellDoubleClicked.connect(self._on_calendar_double_click)
        lay.addWidget(self.calendar_table)

        dock.setWidget(w)
        self.addDockWidget(Qt.BottomDockWidgetArea, dock)
        self.splitDockWidget(self.orders_dock, dock, Qt.Horizontal)   # 和订单同级：独立 dock（不 tab 化），可拖动
        # 导出文件被重新写（用户在 MT5 里跑 CalendarExport）→ 自动重载，不用手工点刷新
        self._cal_file_mtime = None
        self.calendar_timer = QTimer(self)
        self.calendar_timer.timeout.connect(self._maybe_reload_calendar)
        self.calendar_timer.start(3000)
        # 每 30 秒更新「现在」分隔行：已过事件变灰 / 下一个事件高亮 / 当前时间跟着走
        self.calendar_now_timer = QTimer(self)
        self.calendar_now_timer.timeout.connect(self._update_calendar_now)
        self.calendar_now_timer.start(30000)

    def _update_calendar_now(self):
        """只重画、不动滚动位置：刷新「现在」分隔行位置和各事件亮暗。"""
        try:
            sb = self.calendar_table.verticalScrollBar()
            pos = sb.value()
            self._cal_keep_scroll = True
            self._refresh_calendar()
            sb.setValue(pos)
            QTimer.singleShot(0, lambda: sb.setValue(min(pos, sb.maximum())))
        except Exception:
            pass

    def _reload_calendar(self):
        try:
            p = calendar_file_path()
            self._cal_file_mtime = os.path.getmtime(p) if os.path.exists(p) else None
        except Exception:
            self._cal_file_mtime = None
        self.calendar_events = load_economic_calendar()
        self._refresh_calendar()

    def _maybe_reload_calendar(self):
        try:
            p = calendar_file_path()
            m = os.path.getmtime(p) if os.path.exists(p) else None
        except Exception:
            m = None
        if m != getattr(self, "_cal_file_mtime", None):
            self._reload_calendar()

    def _cal_local_datetime(self, epoch_ms):
        """事件 epoch_ms（服务器墙钟的 epoch）→ 按当前「时间显示」模式的 datetime。"""
        if getattr(self, "time_mode", "server") == "local":
            return datetime.fromtimestamp((int(epoch_ms) - SERVER_OFFSET_MS) / 1000.0,
                                          tz=timezone.utc).astimezone(timezone(timedelta(hours=8)))
        return datetime.fromtimestamp(int(epoch_ms) / 1000.0, tz=timezone.utc)

    def _fmt_cal_time(self, epoch_ms):
        """服务器时间(当 UTC 读的 epoch) → 按当前时间模式显示 HH:MM。"""
        try:
            return self._cal_local_datetime(epoch_ms).strftime("%H:%M")
        except Exception:
            return ""

    def _refresh_calendar(self, *args):
        """重画整个日历列表：连续显示所有事件，每天前插一行日期分隔（日期框只负责滚动定位）。"""
        if not hasattr(self, "calendar_table"):
            return
        try:
            evs = list(self.calendar_events)
            if self.calendar_high_cb.isChecked():
                evs = [e for e in evs if e["importance"] >= 2]
            evs.sort(key=lambda e: e["epoch_ms"])
            # 当前时间（实时钟）→ 换算成「服务器墙钟」的 epoch 毫秒，和事件的 epoch_ms 同基准
            now_ms = int(time.time() * 1000) + SERVER_OFFSET_MS
            mode_lbl = "GMT+8" if getattr(self, "time_mode", "server") == "local" else "服务器 UTC+2"
            rows = []
            day_rows = {}
            day_counts = {}
            prev = None
            now_placed = False
            for e in evs:
                if not now_placed and e["epoch_ms"] > now_ms:
                    rows.append(("now", None))     # 「现在」分隔行插在最后一个已过事件之后
                    now_placed = True
                # 日期分组也要跟「时间显示」模式一致（GMT+8 模式下日期可能和服务器日期差一天）
                day = self._cal_local_datetime(e["epoch_ms"]).date()
                if day != prev:
                    rows.append(("day", day))
                    day_rows.setdefault(day.isoformat(), len(rows) - 1)
                    prev = day
                rows.append(("ev", e))
                day_counts[day] = day_counts.get(day, 0) + 1
            if not now_placed:
                rows.append(("now", None))
            tbl = self.calendar_table
            tbl.setUpdatesEnabled(False)   # 批量重画时先关刷新
            tbl.clearSpans()
            tbl.setRowCount(0)             # 必须先清空：直接对已有行的表 setItem 会卡死（Qt 表格老数据）
            tbl.setRowCount(len(rows))
            wk = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
            row_events = {}
            next_marked = False
            now_row_idx = None
            for r, (kind, obj) in enumerate(rows):
                if kind == "now":
                    now_row_idx = r
                    it = QTableWidgetItem(f"　─── 现在 {self._fmt_cal_time(now_ms)}（{mode_lbl}） ───")
                    it.setFlags(Qt.NoItemFlags)
                    it.setForeground(QColor("#ffd54f"))
                    f = it.font()
                    f.setBold(True)
                    it.setFont(f)
                    it.setBackground(QColor("#2a2300"))
                    it.setTextAlignment(Qt.AlignCenter)
                    tbl.setItem(r, 0, it)
                    tbl.setSpan(r, 0, 1, 7)
                    row_events[r] = None
                    continue
                if kind == "day":
                    it = QTableWidgetItem(f"  {obj.isoformat()}  {wk[obj.weekday()]}   （{day_counts[obj]} 条）")
                    it.setFlags(Qt.NoItemFlags)
                    it.setForeground(QColor("#4da6ff"))
                    f = it.font()
                    f.setBold(True)
                    it.setFont(f)
                    it.setBackground(QColor("#1a1a1a"))
                    tbl.setItem(r, 0, it)
                    tbl.setSpan(r, 0, 1, 7)
                    row_events[r] = None
                    continue
                e = obj
                imp = e.get("importance", 0)
                vals = [self._fmt_cal_time(e["epoch_ms"]), e.get("currency", ""),
                        CAL_IMPORTANCE_TEXT.get(imp, str(imp)),
                        e.get("event", ""),
                        format_calendar_value(e.get("actual", ""), e),
                        format_calendar_value(e.get("forecast", ""), e),
                        format_calendar_value(e.get("previous", ""), e)]
                for c, v in enumerate(vals):
                    it = QTableWidgetItem(str(v))
                    it.setTextAlignment((Qt.AlignLeft if c == 3 else Qt.AlignCenter) | Qt.AlignVCenter)
                    if c == 2:
                        it.setForeground(QColor("#ff5252" if imp >= 3 else ("#ffb300" if imp == 2 else "#9e9e9e")))
                    tbl.setItem(r, c, it)
                url = (e.get("source_url") or "").strip()
                if url:
                    tbl.item(r, 3).setToolTip(f"双击打开链接：{url}")
                    tbl.item(r, 3).setForeground(QColor("#80cbc4"))
                is_next = (e["epoch_ms"] > now_ms) and (not next_marked)
                if is_next:
                    next_marked = True
                lab = calendar_adapt_label(e, self.cal_adapt) if self.cal_adapt else None
                if lab:
                    # 专属关键波动消息 → 紫底高亮（和「现在」的黄、下一个的深绿都错开）
                    for c in range(7):
                        tbl.item(r, c).setBackground(QColor("#5a2a6e"))
                    tip0 = tbl.item(r, 3).toolTip()
                    tbl.item(r, 3).setToolTip(
                        (tip0 + "\n" if tip0 else "")
                        + f"专属 {self.cal_adapt}：{lab}（历史大波动概率高 → 谨慎）")
                elif e["epoch_ms"] <= now_ms:
                    for c in range(7):        # 已过的事件 → 变灰
                        tbl.item(r, c).setForeground(QColor("#6b6b6b"))
                elif is_next:
                    for c in range(7):        # 下一个事件 → 深绿底高亮
                        tbl.item(r, c).setBackground(QColor("#173a2a"))
                row_events[r] = e
            self._cal_now_row = now_row_idx
            self._cal_day_rows = day_rows
            self._cal_row_events = row_events
            if not self.calendar_events:
                self.calendar_info.setText("无数据 — 请在 MT5 里运行 CalendarExport 脚本（见 README）")
            else:
                self.calendar_info.setText("")
            tbl.setUpdatesEnabled(True)
            if getattr(self, "_cal_keep_scroll", False):
                self._cal_keep_scroll = False
            else:
                QTimer.singleShot(0, self._scroll_to_calendar_date)   # 等布局完成后滚到今天
        except Exception:
            try:
                self.calendar_table.setUpdatesEnabled(True)
            except Exception:
                pass

    def _on_calendar_date_changed(self, *args):
        self._scroll_to_calendar_date()

    def _on_cal_adapt_changed(self, *args):
        """切换财经日历「专属」：只改高亮（不改变「只看中/高」过滤、保持滚动位置）。"""
        try:
            self.cal_adapt = self.cal_adapt_combo.currentData()
            self._cal_keep_scroll = True
            self._refresh_calendar()
        except Exception:
            pass

    def _cal_today_date(self):
        """当前显示模式下的「今天」（server=服务器日期，local=GMT+8 日期）。"""
        try:
            now_ms = int(time.time() * 1000) + SERVER_OFFSET_MS
            return self._cal_local_datetime(now_ms).date()
        except Exception:
            return QDate.currentDate().toPython()

    def _goto_calendar_today(self):
        try:
            d = self._cal_today_date()
            self.calendar_date.setDate(QDate(d.year, d.month, d.day))
        except Exception:
            pass

    def _scroll_to_calendar_date(self):
        try:
            d = self.calendar_date.date().toPython().isoformat()
            r = getattr(self, "_cal_day_rows", {}).get(d)
            if self.calendar_date.date().toPython() == self._cal_today_date():
                rnow = getattr(self, "_cal_now_row", None)
                if rnow is not None:
                    r = max(0, rnow - 2)   # 今天：滚到「现在」附近（上面留两行已过的做参照）
            if r is not None:
                it = self.calendar_table.item(r, 0)
                if it is not None:
                    self.calendar_table.scrollToItem(it, QAbstractItemView.PositionAtTop)
        except Exception:
            pass

    def _on_calendar_double_click(self, row, col):
        e = getattr(self, "_cal_row_events", {}).get(row)
        if e is None:
            return
        url = (e.get("source_url") or "").strip()
        if not url:
            self.statusBar().showMessage("这条事件没有链接", 3000)
            return
        try:
            QDesktopServices.openUrl(QUrl(url))
        except Exception:
            pass

    def _set_time_mode(self, mode):
        self.time_mode = "local" if mode == "local" else "server"
        self._apply_time_mode_ui()
        self._apply_time_axes()
        self._refresh_calendar()

    def _apply_time_axes(self):
        """把「时间显示」模式应用到所有时间轴（品种窗口 / 回放 / 盈亏图表）+ 十字线时间。"""
        try:
            ax = getattr(self, "eq_axis", None)
            if ax is not None:
                ax.utcOffset = pg_utc_offset(self.time_mode)
                ax.picture = None
                ax.update()
        except Exception:
            pass
        for cw in list(getattr(self, "charts", {}).values()):
            try:
                cw.apply_time_mode(self.time_mode)
            except Exception:
                pass
        rc = getattr(self, "replay_chart", None)
        if rc is not None:
            try:
                rc.apply_time_mode(self.time_mode)
            except Exception:
                pass

    def _apply_time_mode_ui(self):
        try:
            self.act_time_server.setChecked(self.time_mode == "server")
            self.act_time_local.setChecked(self.time_mode == "local")
        except Exception:
            pass

    def _on_tabbed_toggled(self, on):
        if on:
            # 切到标签页前先记住当前自由布局（否则窗格铺满后几何就找不回来了）
            try:
                fg = self._capture_free_geo()
                if fg:
                    self._free_geo.update(fg)
            except Exception:
                pass
            self.mdi.setViewMode(QMdiArea.ViewMode.TabbedView)
            self._setup_tabbar_hooks()
        else:
            self.mdi.setViewMode(QMdiArea.ViewMode.SubWindowView)
            restored = False
            for s, c in list(self.charts.items()):
                try:
                    g = getattr(self, "_free_geo", {}).get(s)
                    if g and c.mdiArea() is not None:
                        c.setGeometry(int(g[0]), int(g[1]), int(g[2]), int(g[3]))
                        restored = True
                except Exception:
                    pass
            if not restored:
                self._arrange_subwindows()

    def _capture_free_geo(self):
        """记下自由窗口模式下的各图几何（只在非标签页模式下有意义）。"""
        fg = {}
        for s, c in list(self.charts.items()):
            try:
                if c.mdiArea() is None:
                    continue
                g = c.normalGeometry() if c.isMaximized() else c.geometry()
                if g.width() > 0 and g.height() > 0:
                    fg[s] = [int(g.x()), int(g.y()), int(g.width()), int(g.height())]
            except Exception:
                pass
        return fg

    def _apply_pending_chart_layout(self):
        """等主窗口 show / 停靠布局稳定之后，再套用自由窗口几何和「脱离标签页」状态。

        不能在建窗口时就 setGeometry：那时主窗口还没布局完，MDI 区域尺寸不对，
        ChartWindow.moveEvent 的 _clamp_to_mdi 会把位置夹回 (0,0)。
        """
        try:
            for sym, g in list((getattr(self, "_pending_detached", None) or {}).items()):
                cw = self.charts.get(sym)
                if cw is None or len(g) != 4 or cw.mdiArea() is None:
                    continue
                try:
                    self.mdi.removeSubWindow(cw)
                    cw.showNormal()
                    cw.setGeometry(int(g[0]), int(g[1]), int(g[2]), int(g[3]))
                    cw.show()
                    cw.raise_()
                except Exception:
                    pass
            self._pending_detached = {}
            if not self.act_tabbed.isChecked():
                area = self.mdi
                vw, vh = area.viewport().width(), area.viewport().height()
                if vw > 50 and vh > 50:
                    for sym, g in (getattr(self, "_pending_chart_geo", None) or {}).items():
                        cw = self.charts.get(sym)
                        if cw is None or cw.mdiArea() is None:
                            continue
                        try:
                            x, y, w, h = [int(round(float(v))) for v in g]
                            w = max(200, min(w, vw))
                            h = max(120, min(h, vh))
                            x = max(0, min(x, max(0, vw - w)))
                            y = max(0, min(y, max(0, vh - h)))
                            cw.setGeometry(x, y, w, h)
                        except Exception:
                            pass
            self._pending_chart_geo = {}
        except Exception:
            pass

    def _arrange_subwindows(self):
        """自由窗口模式：窗口比 MDI 区域小一圈并错开，横竖都能拖得动。"""
        area = self.mdi
        vp = area.viewport().rect()
        vw, vh = vp.width(), vp.height()
        wins = [w for w in area.subWindowList() if not w.isMinimized()]
        if not wins or vw < 50 or vh < 50:
            return
        w = min(max(int(vw * 0.62), 360), max(200, vw - 16))
        h = min(max(int(vh * 0.66), 260), max(150, vh - 16))
        for i, win in enumerate(wins):
            if win.isMaximized():
                win.showNormal()
            hint = win.minimumSizeHint()
            ww = min(max(w, hint.width()), vw)
            hh = min(max(h, hint.height()), vh)
            x = min(8 + i * 28, max(0, vw - ww))
            y = min(8 + i * 28, max(0, vh - hh))
            win.setGeometry(x, y, ww, hh)

    # ---------- 标签页脱离 / 复原 ----------
    def _setup_tabbar_hooks(self):
        """MDI 标签栏：右击菜单 + 拖出标签成为独立窗口。"""
        bar = self.mdi.findChild(QTabBar)
        if bar is None or getattr(self, "_tabbar", None) is bar:
            return
        self._tabbar = bar
        bar.installEventFilter(self)
        bar.setContextMenuPolicy(Qt.CustomContextMenu)
        bar.customContextMenuRequested.connect(self._on_tab_context_menu)

    def _subwindow_for_tab(self, index):
        bar = getattr(self, "_tabbar", None)
        if bar is None or index < 0 or index >= bar.count():
            return None
        title = bar.tabText(index)
        for w in self.mdi.subWindowList():
            if w.windowTitle() == title:
                return w
        return None

    def _on_tab_context_menu(self, pos):
        bar = getattr(self, "_tabbar", None)
        if bar is None:
            return
        sw = self._subwindow_for_tab(bar.tabAt(pos))
        if sw is None:
            return
        menu = QMenu(self)
        act = menu.addAction("脱离标签页（独立窗口，可拖到其它屏幕）")
        if menu.exec(bar.mapToGlobal(pos)) == act:
            self._detach_subwindow(sw)

    def eventFilter(self, obj, ev):
        if obj is getattr(self, "_tabbar", None):
            et = ev.type()
            if et == QEvent.Type.MouseButtonPress and ev.button() == Qt.LeftButton:
                self._tab_drag_idx = obj.tabAt(ev.position().toPoint())
                self._tab_drag_start = ev.position().toPoint()
                self._tab_drag_detached = False
            elif et == QEvent.Type.MouseMove and (ev.buttons() & Qt.LeftButton) and getattr(self, "_tab_drag_idx", -1) >= 0:
                p = ev.position().toPoint()
                moved = (p - getattr(self, "_tab_drag_start", p)).manhattanLength() > 20
                if moved and not obj.rect().contains(p):
                    idx = self._tab_drag_idx
                    self._tab_drag_idx = -1
                    self._tab_drag_detached = True
                    self._detach_tab(idx)
                    return True
            elif et == QEvent.Type.MouseButtonRelease:
                self._tab_drag_idx = -1
                if getattr(self, "_tab_drag_detached", False):
                    self._tab_drag_detached = False
                    return True
        return super().eventFilter(obj, ev)

    def _detach_tab(self, index):
        sw = self._subwindow_for_tab(index)
        if sw is not None:
            self._detach_subwindow(sw)

    def _detach_subwindow(self, sw):
        """把 MDI 子窗口脱离为独立顶层窗口（可拖到其它屏幕）。"""
        if sw is None or sw.mdiArea() is None:
            return
        geom = sw.geometry()
        self.mdi.removeSubWindow(sw)
        sw.showNormal()
        w = max(680, min(geom.width(), 1400) if geom.width() > 0 else 900)
        h = max(420, geom.height() if geom.height() > 0 else 600)
        cur = QCursor.pos()
        sw.resize(w, h)
        sw.move(max(0, cur.x() - 200), max(0, cur.y() - 60))
        sw.show()
        sw.raise_()
        sw.activateWindow()
        self.statusBar().showMessage("已脱离为独立窗口 · 右击窗口顶部工具条可「复原」", 5000)

    def _redock_subwindow(self, sw):
        """把独立窗口复原回 MDI 标签页。"""
        if sw is None or sw.mdiArea() is not None:
            return
        sw.hide()
        self.mdi.addSubWindow(sw)
        sw.show()
        self.mdi.setActiveSubWindow(sw)
        self.statusBar().showMessage("已复原（停靠回标签页）", 3000)

    def _tile_windows(self):
        if self.act_tabbed.isChecked():
            self.act_tabbed.setChecked(False)   # 先切到自由窗口模式再平铺
        self.mdi.tileSubWindows()

    def _cascade_windows(self):
        if self.act_tabbed.isChecked():
            self.act_tabbed.setChecked(False)
        self.mdi.cascadeSubWindows()

    # ---------- 快捷键 ----------
    def _shortcut_handlers(self):
        return {
            "long": self._on_long,
            "short": self._on_short,
            "close_long": self._on_close_long,
            "close_short": self._on_close_short,
            "pending_buy": self._on_pending_buy,
            "pending_sell": self._on_pending_sell,
            "cancel_buy_orders": self._on_cancel_buy_orders,
            "cancel_sell_orders": self._on_cancel_sell_orders,
            "vol_double": self._on_volume_double,
            "vol_half": self._on_volume_half,
            "play_pause": self._on_play_pause,
            "step_back": lambda: self._on_replay_step(-1),
            "step_fwd": lambda: self._on_replay_step(1),
        }

    def _build_shortcuts(self):
        handlers = self._shortcut_handlers()
        self._shortcuts = {}
        for key, _label, default in SHORTCUT_DEFS:
            seq = self.shortcut_keys.get(key, default)
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.ApplicationShortcut)
            sc.activated.connect(handlers[key])
            self._shortcuts[key] = sc
        self._refresh_shortcut_hints()

    def _apply_shortcuts(self):
        """把 self.shortcut_keys 应用到现有 QShortcut 上（改完立即生效）。"""
        for key, sc in getattr(self, "_shortcuts", {}).items():
            sc.setKey(QKeySequence(self.shortcut_keys.get(key, "") or ""))
        self._refresh_shortcut_hints()

    def _refresh_shortcut_hints(self):
        """让按钮 tooltip / 回放提示里显示的快捷键跟着当前设定走。"""
        kd = self.shortcut_keys.get("vol_double") or "—"
        kh = self.shortcut_keys.get("vol_half") or "—"
        for cw in list(self.charts.values()):
            try:
                cw.double_btn.setToolTip(f"手数 ×2（快捷键 {kd}）")
                cw.half_btn.setToolTip(f"手数 /2（快捷键 {kh}）")
            except Exception:
                pass
        try:
            rc = self.replay_chart
            if rc is not None:
                rc.double_btn.setToolTip(f"手数 ×2（快捷键 {kd}）")
                rc.half_btn.setToolTip(f"手数 /2（快捷键 {kh}）")
        except Exception:
            pass
        try:
            rh = getattr(self, "replay_hint", None)
            if rh is not None:
                arrow = {"Left": "←", "Right": "→", "Up": "↑", "Down": "↓"}
                kb = self.shortcut_keys.get("step_back") or "—"
                kf = self.shortcut_keys.get("step_fwd") or "—"
                rh.setText(f"{arrow.get(kb, kb)}/{arrow.get(kf, kf)} 单步"
                           f" · {self.shortcut_keys.get('play_pause') or '—'} 播放/暂停")
        except Exception:
            pass

    def _edit_shortcuts(self):
        """个性化 → 快捷键设定…：逐项绑定按键，立即生效并写入 layout 文件。"""
        dlg = QDialog(self)
        dlg.setWindowTitle("快捷键设定")
        lay = QVBoxLayout(dlg)
        form = QFormLayout()
        edits = {}
        for key, label, default in SHORTCUT_DEFS:
            ed = QKeySequenceEdit()
            ed.setKeySequence(QKeySequence(self.shortcut_keys.get(key, default)))
            edits[key] = ed
            form.addRow(label, ed)
        lay.addLayout(form)
        tip = QLabel("点输入框后按下新按键（可带 Ctrl / Alt / Shift）；留空 = 不用这个快捷键。同一按键不能绑两个动作。")
        tip.setWordWrap(True)
        lay.addWidget(tip)
        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel | QDialogButtonBox.RestoreDefaults)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)

        def restore_defaults():
            for k, _l, d in SHORTCUT_DEFS:
                edits[k].setKeySequence(QKeySequence(d))

        btns.button(QDialogButtonBox.RestoreDefaults).clicked.connect(restore_defaults)
        lay.addWidget(btns)

        # 录键时先禁用全局快捷键，避免按 W 直接把分时窗口里的"做多"触发出来
        for sc in getattr(self, "_shortcuts", {}).values():
            sc.setEnabled(False)
        try:
            while dlg.exec() == QDialog.DialogCode.Accepted:
                new_map = {k: edits[k].keySequence().toString() for k, _l, _d in SHORTCUT_DEFS}
                seen = {}
                conflict = None
                for k, label, _d in SHORTCUT_DEFS:
                    s = new_map[k]
                    if not s:
                        continue
                    if s in seen:
                        conflict = f"「{s}」被设给了两个动作：{seen[s]} 和 {label}"
                        break
                    seen[s] = label
                if conflict:
                    QMessageBox.warning(dlg, "快捷键冲突", conflict + "\n请改掉其中一个。")
                    continue
                self.shortcut_keys = new_map
                self._apply_shortcuts()
                self.save_layout()
                break
        finally:
            for sc in getattr(self, "_shortcuts", {}).values():
                sc.setEnabled(True)

    def _on_play_pause(self):
        if self._text_input_focused():
            return
        if self.replay_engine is None:
            return
        self.toggle_replay()

    def _text_input_focused(self):
        w = QApplication.focusWidget()
        return w is not None and isinstance(w, (QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QDateEdit))

    def _on_sub_activated(self, sw):
        if isinstance(sw, ChartWindow):
            self.last_chart = sw

    def _active_chart(self):
        w = QApplication.activeWindow()
        if isinstance(w, ChartWindow):
            return w          # 已脱离成独立窗口的图表
        sw = self.mdi.activeSubWindow()
        if isinstance(sw, ChartWindow):
            return sw
        return self.last_chart

    # ---------- 挂单快捷键（Alt+W/S 用鼠标价格；Alt+A/D 撤当前方向全部挂单） ----------
    def _chart_under_cursor(self):
        """鼠标下的图表（主图或回放图）；不在图表上返回 None。"""
        try:
            gpos = QCursor.pos()
            w = QApplication.widgetAt(gpos)
            while w is not None:
                if isinstance(w, (ChartWindow, ReplayChartWindow)) and w.isVisible():
                    return w
                w = w.parentWidget()
            cands = list(self.charts.values())
            if self.replay_chart is not None:
                cands.append(self.replay_chart)
            for c in reversed(cands):
                try:
                    if c is not None and c.isVisible() and c.rect().contains(c.mapFromGlobal(gpos)):
                        return c
                except Exception:
                    pass
        except Exception:
            pass
        return None

    def _chart_mouse_price(self, chart):
        """鼠标在图表『价格区域』时的价格；不在绘图区返回 None。"""
        try:
            gpos = QCursor.pos()
            vp = chart.plot.viewport()
            lp = vp.mapFromGlobal(gpos)
            if not vp.rect().contains(lp):
                return None
            scene_pos = chart.plot.mapToScene(lp)
            return float(chart.vb.mapSceneToView(scene_pos).y())
        except Exception:
            return None

    def _chart_current_price(self, chart):
        try:
            if isinstance(chart, ReplayChartWindow):
                return float(chart.engine.current_mid())
            tk = chart.manager.current_tick(chart.symbol)
            if tk is not None:
                return (float(tk.bid) + float(tk.ask)) / 2.0
        except Exception:
            pass
        return None

    def _on_pending_shortcut(self, is_buy):
        """Alt+W / Alt+S：按鼠标所在图表、鼠标价格挂多/空单。"""
        if self._text_input_focused():
            return
        chart = self._chart_under_cursor()
        if self.simulation_mode:
            # 回放模式绝不向真实账户发单：只允许在回放图表上用鼠标价挂模拟单
            if not isinstance(chart, ReplayChartWindow):
                self.statusBar().showMessage("挂单：回放模式下请把鼠标放在回放图表的价格区域", 3000)
                return
        elif not isinstance(chart, ChartWindow):
            self.statusBar().showMessage("挂单：请把鼠标放在图表的价格区域", 3000)
            return
        price = self._chart_mouse_price(chart)
        if price is None:
            self.statusBar().showMessage("挂单：鼠标需在图表价格区域内", 3000)
            return
        cur = self._chart_current_price(chart)
        if cur is None:
            cur = price
        mode_check = getattr(chart, "_pull_be_mode_on", None)
        if callable(mode_check) and mode_check():
            plan = chart._pull_be_calc(price, fresh=True)
            if not plan.get("ok"):
                self.statusBar().showMessage(f"限价拉保本：{plan.get('reason', '无法计算')}", 4000)
                return
            want_buy = bool(plan.get("is_long"))
            if want_buy != bool(is_buy):
                self.statusBar().showMessage(
                    "限价拉保本：鼠标在现价下方请按 Alt+W 挂买入限价，上方请按 Alt+S 挂卖出限价",
                    4000)
                return
            try:
                chart._pull_be_submit(plan)
            except Exception as e:
                self.statusBar().showMessage(f"限价拉保本挂单失败：{e}", 4000)
                return
            self.statusBar().showMessage(
                f"限价拉保本 {'买入' if want_buy else '卖出'}限价 {plan['volume']:.2f}手 @ "
                f"{plan['price']:.2f}，保本价 {plan['target']:.2f}（到价全组保本）", 4000)
            return
        is_stop = (price > cur) if is_buy else (price < cur)
        side = "买入" if is_buy else "卖出"
        kind = "止损" if is_stop else "限价"
        try:
            chart._submit_pending_order(price, is_buy=is_buy, is_stop=is_stop)
            self.statusBar().showMessage(f"挂单 {side}{kind} @ {price:.2f}", 3000)
        except Exception as e:
            self.statusBar().showMessage(f"挂单失败：{e}", 3000)

    def _on_pending_buy(self):
        self._on_pending_shortcut(True)

    def _on_pending_sell(self):
        self._on_pending_shortcut(False)

    def _cancel_pending_orders_shortcut(self, is_buy):
        """Alt+A / Alt+D：撤销全部多/空单挂单（回放模式撤模拟单；否则撤当前图表品种）。"""
        if self._text_input_focused():
            return
        chart = None
        if self.simulation_mode and self.replay_chart is not None:
            chart = self.replay_chart
        else:
            chart = self._chart_under_cursor()
            if not isinstance(chart, ChartWindow):
                chart = self._active_chart()
        if chart is None:
            self.statusBar().showMessage("撤挂单：没有可用图表", 3000)
            return
        try:
            chart._cancel_pending_orders(bool(is_buy))
        except Exception as e:
            self.statusBar().showMessage(f"撤挂单失败：{e}", 3000)

    def _on_cancel_buy_orders(self):
        self._cancel_pending_orders_shortcut(True)

    def _on_cancel_sell_orders(self):
        self._cancel_pending_orders_shortcut(False)

    # ---------- 默认止损/止盈（点） ----------
    def _sltp_for(self, symbol):
        d = self.sltp_defaults.get(symbol)
        if d is not None:
            return dict(d)
        return dict(self.sltp_global)

    def _remember_sltp(self, symbol, sl, tp):
        """图表窗口里改了「止损/止盈(点)」→ 按品种记住。"""
        self.sltp_defaults[symbol] = {"sl": int(sl), "tp": int(tp)}

    # ---------- 手数（按品种记住，重启不丢） ----------
    def _volume_for(self, symbol):
        v = self.volume_defaults.get(symbol)
        try:
            v = float(v)
        except Exception:
            return DEFAULT_VOLUME
        if v <= 0:
            return DEFAULT_VOLUME
        return v

    def _remember_volume(self, symbol, volume):
        try:
            self.volume_defaults[symbol] = float(volume)
        except Exception:
            pass

    def _edit_default_sltp(self):
        """个性化 → 默认止盈止损…：全局默认（未单独设置的品种用）。"""
        dlg = QDialog(self)
        dlg.setWindowTitle("默认止盈止损（点）")
        lay = QFormLayout(dlg)
        sl_spin = QSpinBox()
        sl_spin.setRange(0, 1000000)
        sl_spin.setSingleStep(10)
        sl_spin.setSuffix(" 点")
        tp_spin = QSpinBox()
        tp_spin.setRange(0, 1000000)
        tp_spin.setSingleStep(10)
        tp_spin.setSuffix(" 点")
        sl_spin.setValue(int(self.sltp_global.get("sl", 0)))
        tp_spin.setValue(int(self.sltp_global.get("tp", 0)))
        lay.addRow("止损", sl_spin)
        lay.addRow("止盈", tp_spin)
        note = QLabel("全局默认：新开品种 / 没单独设置过的品种使用（0 = 不设）。\n"
                      "在图表顶部控制条改过的品种按品种记忆，不会被这里覆盖。")
        note.setWordWrap(True)
        lay.addRow(note)
        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        lay.addRow(btns)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.sltp_global = {"sl": int(sl_spin.value()), "tp": int(tp_spin.value())}
            self._apply_global_sltp()
            self.save_layout()

    def _apply_global_sltp(self):
        """把新的全局默认推给还没单独设置的图表窗口（屏蔽信号，避免被记成单独设置）。"""
        for sym, cw in list(self.charts.items()):
            if sym in self.sltp_defaults:
                continue
            try:
                for spin, v in ((cw.sl_spin, self.sltp_global["sl"]), (cw.tp_spin, self.sltp_global["tp"])):
                    spin.blockSignals(True)
                    spin.setValue(int(v))
                    spin.blockSignals(False)
            except Exception:
                pass

    def _on_long(self):
        if self._text_input_focused():
            return
        if self.simulation_mode:
            self._replay_order("buy")
            return
        cw = self._active_chart()
        if cw:
            cw.execute_long()

    def _on_short(self):
        if self._text_input_focused():
            return
        if self.simulation_mode:
            self._replay_order("sell")
            return
        cw = self._active_chart()
        if cw:
            cw.execute_short()

    def _on_close(self):
        if self._text_input_focused():
            return
        if self.simulation_mode:
            self._replay_order("close")
            return
        cw = self._active_chart()
        if cw:
            cw.close_position()

    def _on_close_long(self):
        if self._text_input_focused():
            return
        if self.simulation_mode:
            self._replay_order("close_long")
            return
        self._close_all_side(True)

    def _on_close_short(self):
        if self._text_input_focused():
            return
        if self.simulation_mode:
            self._replay_order("close_short")
            return
        self._close_all_side(False)

    def _close_all_side(self, is_long):
        """全部多平 / 全部空平：只平当前图表品种的该方向持仓（不是全账户）。"""
        cw = self._active_chart()
        if cw is None:
            return
        sym = cw.symbol

        def work():
            pos = [p for p in self.manager.all_positions()
                   if p.symbol == sym and (p.type == 0) == is_long]
            ok = 0
            for p in pos:
                try:
                    r = self.trader.close(p.ticket)
                    if r.ok:
                        ok += 1
                except Exception:
                    pass
            return len(pos), ok

        def done(res, err):
            if err is not None:
                self.statusBar().showMessage(f"{sym} 全部{'多' if is_long else '空'}平 ✗ {err}", 5000)
                return
            n, ok = res
            if n == 0:
                self.statusBar().showMessage(f"{sym} 无该方向持仓", 3000)
            else:
                self.statusBar().showMessage(f"{sym} 全部{'多' if is_long else '空'}平 {ok}/{n}", 5000)
            for c in self.charts.values():
                try:
                    c.refresh_positions()
                except Exception:
                    pass
            self._refresh_panels()

        mt5_background().submit(work, done)

    def _on_volume_double(self):
        if self._text_input_focused():
            return
        if self.simulation_mode:
            if self.replay_chart is not None:
                self.replay_chart._double_volume()
            return
        cw = self._active_chart()
        if cw is not None:
            cw._double_volume()

    def _on_volume_half(self):
        if self._text_input_focused():
            return
        if self.simulation_mode:
            if self.replay_chart is not None:
                self.replay_chart._half_volume()
            return
        cw = self._active_chart()
        if cw is not None:
            cw._half_volume()

    # ---------- 左侧品种 ----------
    def _build_sidebar(self):
        dock = QDockWidget("交易品种", self)
        dock.setObjectName("symbols_dock")
        self.symbols_dock = dock
        dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable
                         | QDockWidget.DockWidgetClosable)
        container = QWidget()
        lay = QVBoxLayout(container)
        lay.setContentsMargins(0, 0, 0, 0)
        search_w = QWidget()
        search_lay = QVBoxLayout(search_w)
        search_lay.setContentsMargins(4, 4, 4, 4)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索品种…（回车）")
        self.search.returnPressed.connect(self._on_search)
        self.search.textChanged.connect(self._on_search_text_changed)
        search_lay.addWidget(self.search)
        self.listbox = QListWidget()
        self.listbox.itemDoubleClicked.connect(self._on_open)
        self.listbox.setContextMenuPolicy(Qt.CustomContextMenu)
        self.listbox.customContextMenuRequested.connect(self._list_context_menu)
        search_lay.addWidget(self.listbox)
        lay.addWidget(search_w, 1)
        dock.setWidget(container)
        self.addDockWidget(Qt.LeftDockWidgetArea, dock)

        # 盈亏图表：独立 dock（和 交易品种 / 订单 / 回放 同级，可拖动、可关闭）
        eq_dock = QDockWidget("盈亏图表", self)
        eq_dock.setObjectName("equity_dock")
        self.equity_dock = eq_dock
        eq_dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable
                            | QDockWidget.DockWidgetClosable)
        eq_w = QWidget()
        eq_lay = QVBoxLayout(eq_w)
        eq_lay.setContentsMargins(0, 0, 0, 0)
        # 第一行：模式（当天 / 回放模拟）+ 日历（点开选日期，看那一天）
        eq_top = QHBoxLayout()
        eq_top.setContentsMargins(4, 4, 4, 0)
        # 资金曲线副图（可切换：模拟回测 / 当天真实账户）
        self.equity_mode = QComboBox()
        self.equity_mode.addItem("当天", "today")   # 默认：真实账户当日盈亏
        self.equity_mode.addItem("模拟", "sim")
        self.equity_mode.currentIndexChanged.connect(self._on_equity_mode_changed)
        eq_top.addWidget(self.equity_mode, 1)
        self.equity_date = QDateEdit(QDate.currentDate())
        self.equity_date.setDisplayFormat("yyyy-MM-dd")
        self.equity_date.setCalendarPopup(True)
        self.equity_date.setMaximumDate(QDate.currentDate())
        self.equity_date.setToolTip("点开日历选一天，查看那一天的盈亏曲线")
        self.equity_date.dateChanged.connect(self._on_equity_date_changed)
        eq_top.addWidget(self.equity_date)
        eq_lay.addLayout(eq_top)
        self.equity_pnl_label = QLabel("")
        self.equity_pnl_label.setContentsMargins(6, 2, 6, 2)
        self.equity_pnl_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        eq_lay.addWidget(self.equity_pnl_label)
        eq_axis = DragZoomDateAxis(orientation="bottom", utcOffset=-2 * 3600)
        eq_axis.double_click_resets_auto = True
        self.eq_axis = eq_axis   # 给「个性化 → 时间显示」切换用
        eq_y_axis = DragZoomPriceAxis(orientation="left")
        eq_y_axis.double_click_resets_auto = True
        self.eq_y_axis = eq_y_axis
        self.equity_plot = pg.PlotWidget(axisItems={"bottom": eq_axis, "left": eq_y_axis})
        eq_axis.setToolTip("左键左右拖动 = 横向缩放；双击 = 恢复自动缩放")
        eq_y_axis.setToolTip("左键上下拖动 = 纵向缩放；双击 = 恢复自动缩放")
        self.equity_plot.setBackground("#0d0d0d")
        self.equity_plot.setLabel("left", "净值")
        self.equity_plot.setLabel("bottom", "时间")
        self.equity_plot.showGrid(x=True, y=True, alpha=0.15)
        self.equity_plot.setMinimumHeight(150)
        try:
            self.equity_plot.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        except Exception:
            pass
        self.equity_curve = self.equity_plot.plot([], [], pen=pg.mkPen("#00e676", width=1))
        self.equity_plot.getPlotItem().vb.enableAutoRange(axis="xy", enable=True)
        eq_lay.addWidget(self.equity_plot)
        eq_dock.setWidget(eq_w)
        self.addDockWidget(Qt.LeftDockWidgetArea, eq_dock)
        self.splitDockWidget(dock, eq_dock, Qt.Vertical)   # 放在「交易品种」下面

    def _on_search_text_changed(self, text):
        if not text.strip():
            self._show_favorites()

    def _on_search(self):
        kw = self.search.text().strip()
        if not kw:
            self._show_favorites()
            return
        if not self._ensure_connected():
            self.statusBar().showMessage("连接 MT5 失败", 3000)
            return
        self.list_mode = "search"
        self.listbox.clear()
        self.listbox.addItems(self.manager.search_symbols(kw))

    def _show_favorites(self):
        self.list_mode = "fav"
        self._refresh_fav_list()

    def _add_favorite(self, symbol):
        if symbol and symbol not in self.favorites:
            self.favorites.append(symbol)
            self._refresh_fav_list()
            self._refresh_replay_symbols()

    def _remove_favorite(self, symbol):
        if symbol in self.favorites:
            self.favorites.remove(symbol)
            self._refresh_fav_list()
            self._refresh_replay_symbols()

    def _refresh_fav_list(self):
        if self.list_mode != "fav":
            return
        self.listbox.clear()
        for sym in self.favorites:
            self.listbox.addItem(f"★ {sym}")

    def _refresh_replay_symbols(self):
        cur = self.replay_symbol.currentText()
        self.replay_symbol.clear()
        self.replay_symbol.addItems(self.favorites)
        if cur in self.favorites:
            self.replay_symbol.setCurrentText(cur)
        elif self.favorites:
            self.replay_symbol.setCurrentIndex(0)

    def _item_symbol(self, item):
        return item.text().lstrip("★ ").strip()

    def _list_context_menu(self, pos):
        item = self.listbox.itemAt(pos)
        if item is None:
            return
        symbol = self._item_symbol(item)
        menu = QMenu(self.listbox)
        if self.list_mode == "fav":
            act = menu.addAction(f"移除收藏 {symbol}")
        else:
            act = menu.addAction(f"加入收藏 {symbol}")
        chosen = menu.exec(self.listbox.viewport().mapToGlobal(pos))
        if chosen == act:
            if self.list_mode == "fav":
                self._remove_favorite(symbol)
            else:
                self._add_favorite(symbol)

    def _on_open(self, item):
        self._open_symbol(self._item_symbol(item))

    def _open_symbol(self, symbol):
        if not self._ensure_connected():
            self.statusBar().showMessage("连接 MT5 失败", 3000)
            return
        if symbol in self.charts:
            sw = self.charts[symbol]
            if sw.mdiArea() is not None:
                self.mdi.setActiveSubWindow(sw)   # 标签页模式下切到该标签
            sw.raise_()
            sw.activateWindow()
            return
        cw = ChartWindow(self.manager, symbol,
                         notify=self._notify,
                         add_alert=self.add_alert,
                         get_alerts=lambda: self.alerts,
                         sltp=self._sltp_for(symbol),
                         on_sltp_changed=lambda sl, tp, sym=symbol: self._remember_sltp(sym, sl, tp),
                         volume=self._volume_for(symbol),
                         on_volume_changed=lambda v, sym=symbol: self._remember_volume(sym, v))
        cw._mainwin = self
        cw.apply_time_mode(self.time_mode)
        cw.destroyed.connect(lambda *args, sym=symbol: self.charts.pop(sym, None))
        self.mdi.addSubWindow(cw)
        cw.show()
        self.charts[symbol] = cw

    # ---------- 布局缓存 ----------
    def save_layout(self):
        charts_geo = {}     # 自由窗口模式下的子窗口几何（相对 MDI 区域）
        detached_geo = {}   # 「脱离标签页」的独立窗口几何（屏幕坐标）
        try:
            tabbed = bool(self.act_tabbed.isChecked())
        except Exception:
            tabbed = True
        for s, c in list(self.charts.items()):
            try:
                if c.mdiArea() is None:
                    # 已脱离为独立顶层窗口
                    detached_geo[s] = [c.x(), c.y(), c.width(), c.height()]
                elif tabbed:
                    # 标签页模式下子窗口都是铺满的，几何没意义 → 保留上次自由布局的几何
                    g = getattr(self, "_free_geo", {}).get(s)
                    if g:
                        charts_geo[s] = list(g)
                else:
                    g = c.normalGeometry() if c.isMaximized() else c.geometry()
                    charts_geo[s] = [g.x(), g.y(), g.width(), g.height()]
            except RuntimeError:
                pass   # 已删除的窗口对象，跳过
        if not tabbed:
            try:
                self._free_geo.update(charts_geo)   # 记住最近一次的自由布局
            except Exception:
                pass
        active = None
        try:
            aw = self.mdi.activeSubWindow()
            for s, c in self.charts.items():
                if c is aw:
                    active = s
                    break
        except Exception:
            pass
        state = {
            "geometry": [self.x(), self.y(), self.width(), self.height()],
            "maximized": self.isMaximized(),
            "symbols": list(self.charts.keys()),
            "charts": charts_geo,
            "detached": detached_geo,
            "tabbed": tabbed,
            "active": active,
            "layout_version": 2,
            "favorites": self.favorites,
            "sltp_defaults": self.sltp_defaults,
            "sltp_global": self.sltp_global,
            "volume_defaults": self.volume_defaults,
            "shortcuts": self.shortcut_keys,
            "time_mode": self.time_mode,
            "dock_state": bytes(self.saveState()).hex(),
        }
        try:
            with open(LAYOUT_FILE, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def restore_layout(self):
        if not os.path.exists(LAYOUT_FILE):
            return
        try:
            with open(LAYOUT_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
            g = state.get("geometry")
            if g and len(g) == 4 and not state.get("maximized"):
                self.setGeometry(g[0], g[1], g[2], g[3])
            if state.get("maximized"):
                self.showMaximized()
            self.favorites = state.get("favorites", [])
            sltp_def = state.get("sltp_defaults")
            if isinstance(sltp_def, dict):
                self.sltp_defaults = {}
                for k, v in sltp_def.items():
                    if isinstance(v, dict):
                        self.sltp_defaults[k] = {"sl": int(v.get("sl", 0)), "tp": int(v.get("tp", 0))}
            sltp_g = state.get("sltp_global")
            if isinstance(sltp_g, dict):
                self.sltp_global = {"sl": int(sltp_g.get("sl", 0)), "tp": int(sltp_g.get("tp", 0))}
            vol_d = state.get("volume_defaults")
            if isinstance(vol_d, dict):
                self.volume_defaults = {}
                for k, v in vol_d.items():
                    try:
                        self.volume_defaults[k] = float(v)
                    except Exception:
                        pass
            sc = state.get("shortcuts")
            if isinstance(sc, dict):
                for k, v in sc.items():
                    if k in self.shortcut_keys:
                        self.shortcut_keys[k] = str(v)
                self._apply_shortcuts()
            tm = state.get("time_mode")
            if tm in ("server", "local"):
                self.time_mode = tm
                self._apply_time_mode_ui()
            # 标签页 / 自由窗口模式 + 自由窗口几何 + 脱离标签页的窗口
            tabbed = state.get("tabbed", True)
            self._free_geo = {}
            for sym, cg in (state.get("charts") or {}).items():
                if isinstance(cg, (list, tuple)) and len(cg) == 4:
                    try:
                        self._free_geo[sym] = [float(v) for v in cg]
                    except Exception:
                        pass
            self._pending_chart_geo = dict(self._free_geo)
            self._pending_detached = {}
            for sym, cg in (state.get("detached") or {}).items():
                if isinstance(cg, (list, tuple)) and len(cg) == 4:
                    try:
                        self._pending_detached[sym] = [float(v) for v in cg]
                    except Exception:
                        pass
            try:
                self.act_tabbed.blockSignals(True)
                self.act_tabbed.setChecked(bool(tabbed))
                self.act_tabbed.blockSignals(False)
                self.mdi.setViewMode(QMdiArea.ViewMode.TabbedView if tabbed
                                     else QMdiArea.ViewMode.SubWindowView)
            except Exception:
                pass
            for sym in state.get("symbols", []):
                self._open_symbol(sym)
            av = state.get("active")
            if av and av in self.charts:
                try:
                    self.mdi.setActiveSubWindow(self.charts[av])
                except Exception:
                    pass
            dock_hex = state.get("dock_state")
            if dock_hex:
                self.restoreState(QByteArray(bytes.fromhex(dock_hex)))
                if "layout_version" not in state:
                    # 仅旧版存档才做迁移（新版存档以用户拖出来的布局为准，不再强行改写）
                    try:
                        if self.replay_dock not in self.tabifiedDockWidgets(self.orders_dock):
                            self.tabifyDockWidget(self.orders_dock, self.replay_dock)
                            self.orders_dock.raise_()
                        # 旧布局里财经日历是和订单 tab 在一起的：现在要求独立 dock（不 tab 化，可拖动）
                        if (self.calendar_dock in self.tabifiedDockWidgets(self.orders_dock)
                                or self.calendar_dock in self.tabifiedDockWidgets(self.replay_dock)):
                            self.addDockWidget(Qt.BottomDockWidgetArea, self.calendar_dock)
                            self.splitDockWidget(self.orders_dock, self.calendar_dock, Qt.Horizontal)
                    except Exception:
                        pass
        except Exception:
            pass
        # restoreState 会把 corner 归属一起还原（之前存的 state 里左下角归底部区）→ 这里再设一次，
        # 保证「左列通高 + 底部 dock 只在图表下方」的布局生效（并随下次 saveState 存下去）。
        try:
            self.setCorner(Qt.Corner.BottomLeftCorner, Qt.DockWidgetArea.LeftDockWidgetArea)
        except Exception:
            pass
        self._refresh_fav_list()
        self._refresh_shortcut_hints()
        if self._pending_chart_geo or self._pending_detached:
            QTimer.singleShot(0, self._apply_pending_chart_layout)

    def closeEvent(self, event):
        self.save_layout()
        self.manager.disconnect()
        super().closeEvent(event)

    # ---------- 订单面板 ----------
    def _build_positions_panel(self):
        dock = QDockWidget("订单", self)
        dock.setObjectName("orders_dock")
        self.orders_dock = dock
        dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable
                         | QDockWidget.DockWidgetClosable)
        self.tabs = QTabWidget()
        self.pos_table = QTableWidget(0, 9)
        self.pos_table.setHorizontalHeaderLabels(["品种", "类型", "手数", "开仓价", "现价", "盈亏", "SL", "TP", ""])
        header = self.pos_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Stretch)
        header.setSectionResizeMode(8, QHeaderView.Fixed)
        self.pos_table.setColumnWidth(8, 34)
        self.pos_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.pos_table.verticalHeader().setVisible(False)
        self.tabs.addTab(self.pos_table, "当前")

        hist_w = QWidget()
        hist_lay = QVBoxLayout(hist_w)
        hist_lay.setContentsMargins(0, 0, 0, 0)
        self.history_table = QTableWidget(0, 8)
        self.history_table.setHorizontalHeaderLabels(["品种", "方向", "手数", "入场价", "离场价", "盈亏", "入场时间", "离场时间"])
        hh = self.history_table.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.Stretch)
        self.history_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.history_table.verticalHeader().setVisible(False)
        self.history_summary = QLabel("")
        hist_lay.addWidget(self.history_table)
        hist_lay.addWidget(self.history_summary)
        self.tabs.addTab(hist_w, "历史")

        alert_w = QWidget()
        alert_lay = QVBoxLayout(alert_w)
        alert_lay.setContentsMargins(0, 0, 0, 0)
        self.alert_table = QTableWidget(0, 4)
        self.alert_table.setHorizontalHeaderLabels(["品种", "方向", "价格", ""])
        ah = self.alert_table.horizontalHeader()
        ah.setSectionResizeMode(QHeaderView.Stretch)
        ah.setSectionResizeMode(3, QHeaderView.Fixed)
        self.alert_table.setColumnWidth(3, 34)
        self.alert_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.alert_table.verticalHeader().setVisible(False)
        alert_lay.addWidget(self.alert_table)
        self.tabs.addTab(alert_w, "预警")

        dock.setWidget(self.tabs)
        self.addDockWidget(Qt.BottomDockWidgetArea, dock)

        # 回放：独立 dock（与「订单」同级别），不再塞在订单的标签页里
        self.replay_dock = QDockWidget("回放", self)
        self.replay_dock.setObjectName("replay_dock")
        self.replay_dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable
                                     | QDockWidget.DockWidgetClosable)
        self.replay_dock.setWidget(self._build_replay_tab())
        self.addDockWidget(Qt.BottomDockWidgetArea, self.replay_dock)
        self.tabifyDockWidget(dock, self.replay_dock)
        dock.raise_()   # 默认显示「订单」页（回放页在旁边的 dock 标签上）

    def refresh_positions_panel(self):
        pos_rows = []     # (cells, ticket, is_long)
        order_rows = []   # (cells, ticket, is_long)
        account_info = None
        if self.simulation_mode and self.replay_engine is not None:
            acc = self.replay_engine.account
            account_info = acc
            mid = self.replay_engine.current_mid()
            for p in acc.positions:
                cells = [f"{p.symbol}_模拟", "多" if p.is_long else "空", f"{p.volume}",
                         f"{p.price_open}", f"{mid:.2f}", f"{p.floating_profit(mid, acc.contract_size):.2f}",
                         f"{p.sl}" if p.sl else "-", f"{p.tp}" if p.tp else "-"]
                pos_rows.append((cells, p.ticket, p.is_long))
            for o in acc.orders:
                otype = ("买" if o.is_buy else "卖") + ("止损" if getattr(o, "is_stop", False) else "限价")
                cells = [f"{o.symbol}_模拟", otype, f"{o.volume}",
                         f"{o.price}", "-", "-",
                         f"{o.sl}" if o.sl else "-", f"{o.tp}" if o.tp else "-"]
                order_rows.append((cells, o.ticket, o.is_buy))
        else:
            account_info = self.manager.account()
            _tc = {}
            for p in self.manager.all_positions():
                cur_price, prof = p.price_current, p.profit
                try:
                    sym = p.symbol
                    if sym not in _tc:
                        _tc[sym] = self.manager.current_tick(sym)
                    tk = _tc.get(sym)
                    if tk is not None:
                        # 现价 / 盈亏都在本地按最新 tick 算（MT5 的 p.profit / price_current 刷新有延迟）
                        cur_price = float(tk.bid) if p.type == 0 else float(tk.ask)
                        prof = local_position_profit(p, tk, self._symbol_contract_size(sym))
                except Exception:
                    pass
                cells = [p.symbol, self.TYPE_TEXT.get(p.type, str(p.type)), f"{p.volume}",
                         f"{p.price_open}", f"{cur_price}", f"{prof:.2f}",
                         f"{p.sl}" if p.sl else "-", f"{p.tp}" if p.tp else "-"]
                pos_rows.append((cells, p.ticket, p.type == 0))
            for o in self.manager.all_orders():
                cells = [o.symbol, self.TYPE_TEXT.get(o.type, str(o.type)), f"{o.volume_current}",
                         f"{o.price_open}", "-", "-",
                         f"{o.sl}" if o.sl else "-", f"{o.tp}" if o.tp else "-"]
                order_rows.append((cells, o.ticket, o.type % 2 == 0))

        has_info = account_info is not None
        sig = (
            bool(self.simulation_mode and self.replay_engine is not None),
            tuple(("p", ticket, bool(is_long)) for _, ticket, is_long in pos_rows),
            bool(has_info),
            tuple(("o", ticket, bool(is_long)) for _, ticket, is_long in order_rows),
        )
        expected = len(pos_rows) + len(order_rows) + (1 if has_info else 0)
        if (sig == getattr(self, "_pos_panel_sig", None)
                and self.pos_table.rowCount() == expected):
            try:
                r = 0
                for cells, ticket, is_long in pos_rows:
                    self._update_pos_row(r, cells, is_long)
                    r += 1
                if has_info:
                    self._update_account_info_row(r, account_info)
                    r += 1
                for cells, ticket, is_long in order_rows:
                    self._update_pos_row(r, cells, is_long)
                    r += 1
                return   # 持仓/挂单结构没变：原地改文字，不重建表格、不重建 × 按钮
            except Exception:
                pass
        self._pos_panel_sig = None
        self.pos_table.setRowCount(0)   # 先清空，避免残留按钮/跨列
        self.pos_table.clearSpans()
        self.pos_table.setRowCount(expected)
        r = 0
        for cells, ticket, is_long in pos_rows:
            self._fill_pos_row(r, cells, ticket, False, is_long)
            r += 1
        if has_info:
            self._fill_account_info_row(r, account_info)
            r += 1
        for cells, ticket, is_long in order_rows:
            self._fill_pos_row(r, cells, ticket, True, is_long)
            r += 1
        self._pos_panel_sig = sig

    def _fill_pos_row(self, r, cells, ticket, is_order, is_long):
        for c, val in enumerate(cells):
            item = QTableWidgetItem(val)
            item.setTextAlignment(Qt.AlignCenter | Qt.AlignVCenter)
            if c == 0:
                item.setForeground(QColor("#00c853" if is_long else "#ff5252"))
            elif c == 5:
                try:
                    v = float(str(val).replace(",", ""))
                    item.setForeground(QColor("#00c853" if v >= 0 else "#ff5252"))
                except (ValueError, AttributeError):
                    pass
            self.pos_table.setItem(r, c, item)
        btn = QPushButton("×")
        btn.setFixedSize(26, 22)
        btn.setStyleSheet("QPushButton { color: #cfcfcf; background-color: transparent; "
                          "border: none; font-size: 15px; font-weight: bold; padding: 0px; } QPushButton:hover { color: #ff5252; }")
        btn.setToolTip("平仓/撤单")
        btn.clicked.connect(lambda checked=False, tk=ticket, od=is_order: self._close_ticket(tk, od))
        self.pos_table.setCellWidget(r, 8, btn)

    def _update_pos_row(self, r, cells, is_long):
        """结构没变时原地更新一行文字/颜色（保留第 8 列的 × 按钮）。"""
        for c, val in enumerate(cells):
            item = self.pos_table.item(r, c)
            if item is None:
                raise RuntimeError("position cell missing")
            if item.text() != str(val):
                item.setText(str(val))
            if c == 0:
                item.setForeground(QColor("#00c853" if is_long else "#ff5252"))
            elif c == 5:
                try:
                    v = float(str(val).replace(",", ""))
                    item.setForeground(QColor("#00c853" if v >= 0 else "#ff5252"))
                except (ValueError, AttributeError):
                    pass

    def _account_info_text(self, acc):
        if hasattr(acc, "margin") and hasattr(acc, "margin_free"):
            return (f"余额 {acc.balance:.2f}    预付款 {acc.margin:.2f}    "
                    f"可用付款 {acc.margin_free:.2f}    预付款维持率 {acc.margin_level:.0f}%")
        mid = self.replay_engine.current_mid() if self.replay_engine else 0.0
        eq = acc.equity(mid)
        margin = acc.used_margin(mid)
        free = eq - margin
        level = (eq / margin * 100.0) if margin > 0 else 0.0
        return (f"余额 {acc.balance:.2f}    净值 {eq:.2f}    预付款 {margin:.2f}    "
                f"可用付款 {free:.2f}    预付款维持率 {level:.0f}%")

    def _update_account_info_row(self, r, acc):
        item = self.pos_table.item(r, 0)
        if item is None:
            raise RuntimeError("account info cell missing")
        text = self._account_info_text(acc)
        if item.text() != text:
            item.setText(text)

    def _fill_account_info_row(self, r, acc):
        item = QTableWidgetItem(self._account_info_text(acc))
        item.setFlags(Qt.NoItemFlags)
        item.setForeground(QColor("#4da6ff"))
        item.setTextAlignment(Qt.AlignCenter | Qt.AlignVCenter)
        self.pos_table.setItem(r, 0, item)
        self.pos_table.setSpan(r, 0, 1, 9)
        self.pos_table.setRowHeight(r, 26)

    def _close_ticket(self, ticket, is_order):
        if self.simulation_mode and self.replay_engine is not None:
            acc = self.replay_engine.account
            if is_order:
                self.replay_engine.add_action({"type": "cancel_order", "ticket": ticket})
            else:
                acc.close(ticket, self.replay_engine.current_mid(), self.replay_engine.current_time_ms())
            QTimer.singleShot(0, self._refresh_panels)   # 延迟刷新，避免销毁正在点击的按钮
            if self.replay_chart is not None:
                self.replay_chart.refresh()
            return
        def work():
            return self.trader.cancel(ticket) if is_order else self.trader.close(ticket)

        def done(r, err):
            if err is not None:
                self.statusBar().showMessage(f"{'撤单' if is_order else '平仓'} ✗ {err}", 5000)
                return
            self.statusBar().showMessage(f"{'撤单' if is_order else '平仓'} {'✓' if r.ok else '✗'} {r.retcode_text}", 5000)
            QTimer.singleShot(0, self._refresh_panels)
            for c in self.charts.values():
                try:
                    c.refresh_positions()
                except Exception:
                    pass

        mt5_background().submit(work, done)

    def refresh_history_panel(self):
        rows = []
        if self.simulation_mode and self.replay_engine is not None:
            acc = self.replay_engine.account
            for p, exit_price, profit, close_time in acc.deals:
                is_long = p.is_long
                t_in = datetime.fromtimestamp((p.time_open - SERVER_OFFSET_MS) / 1000.0, tz=timezone.utc).strftime("%H:%M:%S")
                t_out = datetime.fromtimestamp((close_time - SERVER_OFFSET_MS) / 1000.0, tz=timezone.utc).strftime("%H:%M:%S")
                rows.append([f"{p.symbol}_模拟", "多" if is_long else "空", f"{p.volume}",
                             f"{p.price_open}", f"{exit_price}", f"{profit:.2f}", t_in, t_out])
        else:
            for entry, exit_ in self.manager.today_all_deals():
                is_long = entry.type == 0
                t_in = datetime.fromtimestamp(entry.time, tz=timezone.utc).strftime("%H:%M:%S")
                t_out = datetime.fromtimestamp(exit_.time, tz=timezone.utc).strftime("%H:%M:%S")
                rows.append([entry.symbol, "多" if is_long else "空", f"{entry.volume}",
                             f"{entry.price}", f"{exit_.price}", f"{exit_.profit:.2f}", t_in, t_out])
        sig = tuple(tuple(str(v) for v in row) for row in rows)
        if sig == getattr(self, "_history_rows_sig", None):
            return   # 内容没变：不重建整张成交表（原来每 250ms 清空重填一次）
        self.history_table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, val in enumerate(row):
                item = QTableWidgetItem(val)
                item.setTextAlignment(Qt.AlignCenter | Qt.AlignVCenter)
                if c == 0:
                    item.setForeground(QColor("#00c853" if row[1] == "多" else "#ff5252"))
                elif c == 5:
                    item.setForeground(QColor("#00c853" if float(row[5]) >= 0 else "#ff5252"))
                self.history_table.setItem(r, c, item)
        n = len(rows)
        total = sum(float(r[5]) for r in rows)
        wins = sum(1 for r in rows if float(r[5]) > 0)
        win_rate = (wins / n * 100) if n else 0
        self.history_summary.setText(f"今日已平 {n} 笔   总盈亏 {total:+.2f}   胜率 {win_rate:.1f}%")
        self._history_rows_sig = sig

    # ---------- 价格预警 ----------
    def add_alert(self, symbol, price, above):
        self.alerts.append({"symbol": symbol, "price": price, "above": above, "active": True})
        self.refresh_alerts_panel()

    def remove_alert(self, index):
        if 0 <= index < len(self.alerts):
            self.alerts.pop(index)
            self.refresh_alerts_panel()

    def refresh_alerts_panel(self):
        active = [(i, a) for i, a in enumerate(self.alerts) if a["active"]]
        self.alert_table.setRowCount(len(active))
        for r, (i, a) in enumerate(active):
            vals = [a["symbol"], "上方" if a["above"] else "下方", f"{a['price']:.2f}"]
            for c, val in enumerate(vals):
                item = QTableWidgetItem(val)
                item.setTextAlignment(Qt.AlignCenter | Qt.AlignVCenter)
                if c == 0:
                    item.setForeground(QColor("#00c853" if a["above"] else "#ff5252"))
                self.alert_table.setItem(r, c, item)
            btn = QPushButton("×")
            btn.setFixedSize(26, 22)
            btn.setStyleSheet("QPushButton { color: #cfcfcf; background-color: transparent; "
                              "border: none; font-size: 15px; font-weight: bold; padding: 0px; } QPushButton:hover { color: #ff5252; }")
            btn.setToolTip("删除预警")
            btn.clicked.connect(lambda checked=False, idx=i: self.remove_alert(idx))
            self.alert_table.setCellWidget(r, 3, btn)

    def check_alerts(self):
        fired = []
        for a in self.alerts:
            if not a["active"]:
                continue
            tk = self.manager.current_tick(a["symbol"])
            if tk is None:
                continue
            mid = (float(tk.bid) + float(tk.ask)) / 2.0
            if (a["above"] and mid >= a["price"]) or ((not a["above"]) and mid <= a["price"]):
                a["active"] = False
                fired.append(a)
        if fired:
            self._fire_alerts(fired)
            self.refresh_alerts_panel()

    def _fire_alerts(self, fired):
        QApplication.beep()
        msg = "  ".join(f"{a['symbol']} {'突破上方' if a['above'] else '跌破下方'} {a['price']:.2f}" for a in fired)
        self.statusBar().showMessage(f"⚠ 预警触发 {msg}", 8000)

    # ---------- 历史回放 ----------
    def _build_replay_tab(self):
        w = QWidget()
        root = QHBoxLayout(w)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(14)

        # ================= 左列：回放参数（竖排表单） =================
        left = QVBoxLayout()
        left.setSpacing(4)
        left_title = QLabel("回放参数")
        left_title.setStyleSheet("color: #9e9e9e; font-weight: bold;")
        left.addWidget(left_title)
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(4)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.replay_symbol = QComboBox()
        self.replay_symbol.setMinimumWidth(120)
        self.replay_date = QDateEdit(QDate.currentDate())
        self.replay_date.setDisplayFormat("yyyy-MM-dd")
        self.replay_date.setCalendarPopup(True)
        self.replay_capital = QDoubleSpinBox()
        self.replay_capital.setRange(1, 1e9)
        self.replay_capital.setDecimals(2)
        self.replay_capital.setValue(10000.0)
        self.replay_capital.setFixedWidth(110)
        self.replay_leverage = QDoubleSpinBox()
        self.replay_leverage.setRange(1, 1000)
        self.replay_leverage.setValue(50.0)   # 默认杠杆 1:50
        self.replay_leverage.setFixedWidth(80)
        self.replay_leverage.setToolTip("回放账户的杠杆（默认 1:50）")
        self.replay_liquidation = QDoubleSpinBox()
        self.replay_liquidation.setRange(0, 100)
        self.replay_liquidation.setDecimals(0)
        self.replay_liquidation.setSingleStep(5)
        self.replay_liquidation.setValue(50.0)   # 默认资金保险值 50%
        self.replay_liquidation.setSuffix(" %")
        self.replay_liquidation.setFixedWidth(80)
        self.replay_liquidation.setToolTip("资金保险值：浮亏 ≥ 当前余额的该比例 → 强制平仓（0 = 不启用）")
        self.replay_slippage = QDoubleSpinBox()
        self.replay_slippage.setRange(0, 1000)
        self.replay_slippage.setDecimals(1)
        self.replay_slippage.setFixedWidth(70)
        self.replay_latency = QSpinBox()
        self.replay_latency.setRange(0, 60000)
        self.replay_latency.setFixedWidth(70)

        form.addRow("品种", self.replay_symbol)
        form.addRow("日期", self.replay_date)
        form.addRow("初始资金", self.replay_capital)
        form.addRow("杠杆", self.replay_leverage)
        form.addRow("强平保险值", self.replay_liquidation)
        form.addRow("滑点(点)", self.replay_slippage)
        form.addRow("延迟(ms)", self.replay_latency)
        left.addLayout(form)
        left.addStretch(1)
        root.addLayout(left, 0)

        # 竖分隔线：把「参数」和「播放控制」隔开
        sep = QFrame()
        sep.setFrameShape(QFrame.VLine)
        sep.setStyleSheet("background-color: #333333; border: none;")
        sep.setFixedWidth(1)
        root.addWidget(sep)

        # ================= 右列：播放控制 + 进度 =================
        right = QVBoxLayout()
        right.setSpacing(4)
        right_title = QLabel("播放控制")
        right_title.setStyleSheet("color: #9e9e9e; font-weight: bold;")
        right.addWidget(right_title)

        # ---- 播放设置：倍速 / 步进 / 提示 ----
        row1 = QHBoxLayout()
        row1.setSpacing(6)
        row1.addWidget(QLabel("倍速"))
        self.replay_speed = QComboBox()
        for s in [1, 2, 5, 10, 20, 50, 100, 200, 500]:
            self.replay_speed.addItem(f"{s}x", s)
        self.replay_speed.currentIndexChanged.connect(self._on_speed_changed)
        row1.addWidget(self.replay_speed)
        row1.addSpacing(16)
        row1.addWidget(QLabel("步进"))
        self.replay_step_combo = QComboBox()
        for k in [1, 10, 100, 1000]:
            self.replay_step_combo.addItem(f"{k}", k)
        self.replay_step_combo.setFixedWidth(70)
        self.replay_step_combo.setToolTip("←/→ 单步的 tick 步长")
        row1.addWidget(self.replay_step_combo)
        row1.addSpacing(16)
        hint = QLabel("←/→ 单步 · P 播放/暂停")
        self.replay_hint = hint
        hint.setStyleSheet("color: #888888;")
        row1.addWidget(hint)
        row1.addStretch(1)
        right.addLayout(row1)

        # ---- 播放按钮 ----
        row2 = QHBoxLayout()
        row2.setSpacing(6)
        self.replay_back_btn = QPushButton("◀ 后退")
        self.replay_back_btn.clicked.connect(lambda: self._replay_step(-1))
        self.replay_back_btn.setToolTip("单步后退（键盘 ←）")
        self.replay_btn = QPushButton("开始回放")
        self.replay_btn.clicked.connect(self.toggle_replay)
        self.replay_fwd_btn = QPushButton("前进 ▶")
        self.replay_fwd_btn.clicked.connect(lambda: self._replay_step(1))
        self.replay_fwd_btn.setToolTip("单步前进（键盘 →）")
        self.replay_stop_btn = QPushButton("停止")
        self.replay_stop_btn.clicked.connect(self.stop_replay)
        row2.addWidget(self.replay_back_btn)
        row2.addWidget(self.replay_btn)
        row2.addWidget(self.replay_fwd_btn)
        row2.addWidget(self.replay_stop_btn)
        row2.addStretch(1)
        right.addLayout(row2)

        # ---- 进度：全局 / 局部 ----
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(4)
        self.replay_slider = RangeSlider()
        self.replay_slider.setRange(0, 1000)
        self.replay_slider.setFocusPolicy(Qt.NoFocus)   # 避免抢 ←/→ 键（留给单步）
        self.replay_slider.sliderPressed.connect(self._on_slider_pressed)
        self.replay_slider.sliderMoved.connect(self._replay_seek_preview)
        self.replay_slider.sliderReleased.connect(self._replay_seek_commit)
        grid.addWidget(QLabel("全局"), 0, 0)
        grid.addWidget(self.replay_slider, 0, 1)

        self.replay_local_slider = QSlider(Qt.Horizontal)
        self.replay_local_slider.setRange(0, 1000)
        self.replay_local_slider.setFocusPolicy(Qt.NoFocus)   # 避免抢 ←/→ 键
        self.replay_local_slider.sliderPressed.connect(self._on_slider_pressed)
        self.replay_local_slider.sliderMoved.connect(self._replay_local_seek)
        self.replay_local_slider.sliderReleased.connect(self._replay_seek_commit)
        grid.addWidget(QLabel("局部"), 1, 0)
        grid.addWidget(self.replay_local_slider, 1, 1)
        grid.setColumnStretch(1, 1)
        right.addLayout(grid)

        self.replay_status = QLabel("未开始")
        right.addWidget(self.replay_status)
        right.addStretch(1)
        root.addLayout(right, 1)
        return w

    def _replay_step(self, direction):
        """键盘 ←/→（或按钮）单步回放：+1 前进，-1 后退（步长取「步进」下拉框）。"""
        eng = self.replay_engine
        if eng is None or eng.n == 0:
            return
        if self.replay_playing:
            self.pause_replay()
        try:
            step = int(self.replay_step_combo.currentData() or 1)
        except Exception:
            step = 1
        old = eng.idx
        new_idx = max(0, min(eng.n - 1, old + int(direction) * step))
        if new_idx == old:
            return
        if new_idx > old:
            # 前向：逐 tick 走（挂单/止盈止损正常结算）
            eng.advance_time(int(eng.times_msc[new_idx]), max_steps=new_idx - old)
        else:
            eng.rebuild(new_idx)   # 后退：按操作历史重建状态
        self.replay_slider.blockSignals(True)
        self.replay_slider.setValue(int(eng.idx / max(eng.n - 1, 1) * 1000))
        self.replay_slider.blockSignals(False)
        self._reset_replay_anchor()
        self._update_range_indicators()
        self._update_equity_curve()
        if self.replay_chart is not None:
            self.replay_chart.refresh()
        acc = eng.account
        mid = eng.current_mid()
        self._maybe_report_liquidation(acc)
        t = datetime.fromtimestamp((eng.current_time_ms() - SERVER_OFFSET_MS) / 1000.0, tz=timezone.utc)
        self.replay_status.setText(
            f"{t.strftime('%H:%M:%S')}  价格 {mid:.2f}  净值 {acc.equity(mid):.2f}  "
            f"浮盈 {acc.floating(mid):+.2f}  持仓 {len(acc.positions)}  [{eng.idx + 1}/{eng.n}]"
        )
        self._refresh_panels()

    def _maybe_report_liquidation(self, acc):
        """刚刚发生了资金保险值强平 → 状态栏提示一次。"""
        try:
            ev = getattr(acc, "liquidation_events", None) or []
            n = len(ev)
            seen = getattr(self, "_liq_seen", 0)
            if n < seen:          # 回退/重建后事件数变少，静默对齐
                self._liq_seen = n
                return
            if n > seen:
                self._liq_seen = n
                _t, _mid, fl = ev[-1]
                try:
                    pct = float(self.replay_liquidation.value())
                except Exception:
                    pct = 0.0
                self.statusBar().showMessage(
                    f"⚠ 触发资金保险值：浮亏 {fl:.2f} 超过余额的 {pct:.0f}% → 已强制平仓", 8000)
        except Exception:
            pass

    def _on_replay_step(self, direction):
        if self._text_input_focused():
            return
        self._replay_step(direction)

    def start_replay(self):
        if not self._ensure_connected():
            self.statusBar().showMessage("连接 MT5 失败，请确认终端已登录", 5000)
            return
        symbol = self.replay_symbol.currentText().strip().upper()
        if not symbol:
            self.statusBar().showMessage("请先收藏品种，再选择回放品种", 5000)
            return
        day_date = self.replay_date.date().toPython()
        date_str = day_date.strftime("%Y-%m-%d")
        ticks = self.manager.day_ticks(symbol, day_date)
        if ticks is None or len(ticks) == 0:
            self.statusBar().showMessage(f"{symbol} {date_str} 无数据", 5000)
            return
        tm = ticks["time_msc"].astype(np.int64)
        bid = ticks["bid"].astype(np.float64)
        ask = ticks["ask"].astype(np.float64)
        si = self.manager.symbol_info(symbol)
        contract_size = si.trade_contract_size if si else 1.0

        def make_account():
            return PaperAccount(
                capital=self.replay_capital.value(),
                leverage=self.replay_leverage.value(),
                slippage=self.replay_slippage.value(),
                latency_ms=self.replay_latency.value(),
                contract_size=contract_size,
                liquidation_pct=self.replay_liquidation.value(),
            )

        self.replay_engine = ReplayEngine(symbol, tm, bid, ask, make_account)
        self._liq_seen = 0
        self.simulation_mode = True
        self.replay_chart = ReplayChartWindow(
            self.replay_engine,
            sltp=self._sltp_for(symbol),
            on_sltp_changed=lambda sl, tp, sym=symbol: self._remember_sltp(sym, sl, tp),
            volume=self._volume_for(symbol),
            on_volume_changed=lambda v, sym=symbol: self._remember_volume(sym, v))
        self.replay_chart._mainwin = self
        self.replay_chart.apply_time_mode(self.time_mode)
        self.mdi.addSubWindow(self.replay_chart)
        self.replay_chart.on_close = self._on_replay_chart_destroyed
        self.replay_chart.show()
        self._update_equity_curve()   # 立即显示初始资金曲线
        self.replay_playing = True
        self.replay_btn.setText("暂停")
        self._reset_replay_anchor()
        self.replay_timer.start(REPLAY_FRAME_MS)
        self.statusBar().showMessage(f"开始回放 {symbol} {date_str}（{len(tm)} tick）· 已进入模拟模式", 5000)

    def pause_replay(self):
        self.replay_playing = False
        self.replay_timer.stop()
        self.replay_btn.setText("继续")

    def toggle_replay(self):
        if self.replay_engine is None:
            self.start_replay()
        elif self.replay_playing:
            self.pause_replay()
        else:
            self.replay_playing = True
            self.replay_btn.setText("暂停")
            self._reset_replay_anchor()
            self.replay_timer.start(REPLAY_FRAME_MS)

    def stop_replay(self):
        self.pause_replay()
        if self.replay_chart is not None:
            self.replay_chart.clear_drawn_rects()   # 结束回放：清掉回放里画的矩形
            self.replay_chart.close()
            self.replay_chart = None
        self.replay_engine = None
        self.simulation_mode = False
        self.replay_btn.setText("开始回放")
        self.replay_status.setText("已停止")
        self.replay_slider.setValue(0)
        self._refresh_panels()

    def _on_replay_chart_destroyed(self, *args):
        """用户点了回放标签页的关闭按钮：等同于停止回放，避免访问已销毁的窗口。"""
        self.pause_replay()
        self.replay_chart = None
        self.replay_engine = None
        self.simulation_mode = False
        self.replay_btn.setText("开始回放")
        self.replay_status.setText("已停止")
        self.replay_slider.setValue(0)
        self._refresh_panels()

    def _on_speed_changed(self):
        # 中途改倍速时重置锚点，新倍速从当前位置起算，不把之前的累积时间乘倍
        if self.replay_engine is not None and self.replay_playing:
            self._reset_replay_anchor()

    def _reset_replay_anchor(self):
        self._replay_anchor_real = time.monotonic()
        self._replay_anchor_time = float(self.replay_engine.current_time_ms())

    def _replay_tick(self):
        eng = self.replay_engine
        if eng is None or not self.replay_playing:
            return
        now = time.monotonic()
        # 逐帧增量推进（不是“锚点 + 总经过时间”），并限制单帧最多补 66ms 墙钟：
        # 某一帧被拖慢时只前进一小步，绝不把积压的几秒一次性跳过去（原来会出现“直接跳到那个时间段”）。
        last = getattr(self, "_replay_anchor_real", now)
        dt_ms = (now - last) * 1000.0
        self._replay_anchor_real = now
        if dt_ms < 0.0:
            dt_ms = 0.0
        elif dt_ms > REPLAY_MAX_STEP_MS:
            dt_ms = float(REPLAY_MAX_STEP_MS)
        speed = self.replay_speed.currentData() or 1
        target = int(getattr(self, "_replay_anchor_time", float(eng.current_time_ms())) + dt_ms * speed)
        self._replay_anchor_time = float(target)
        hit_limit = eng.advance_time(target, max_steps=200000)
        if hit_limit:
            # 极端高倍速/爆发 tick 时单帧到了 max_steps：丢弃积压而不是下一帧跳过去
            self._replay_anchor_time = float(eng.current_time_ms())
        self.replay_slider.blockSignals(True)
        self.replay_slider.setValue(int(eng.idx / max(eng.n - 1, 1) * 1000))
        self.replay_slider.blockSignals(False)
        mid = eng.current_mid()
        acc = eng.account
        self._maybe_report_liquidation(acc)
        t = datetime.fromtimestamp((eng.current_time_ms() - SERVER_OFFSET_MS) / 1000.0, tz=timezone.utc)
        self.replay_status.setText(
            f"{t.strftime('%H:%M:%S')}  价格 {mid:.2f}  净值 {acc.equity(mid):.2f}  "
            f"浮盈 {acc.floating(mid):+.2f}  持仓 {len(acc.positions)}"
        )
        if self.replay_chart is not None:
            self.replay_chart.refresh(view_time_ms=target)
        self._update_range_indicators()
        # 资金曲线/表格/持仓面板都不需要每帧刷新：约每 250ms 一次（_refresh_panels 内含 _update_equity_curve）
        # 原来 equity 每帧重建+重绘（约 3ms/帧），是回放卡顿的主要来源之一
        if now - getattr(self, "_replay_panel_ts", 0.0) >= 0.25:
            self._replay_panel_ts = now
            self._refresh_panels()
        if eng.idx >= eng.n - 1:
            self.pause_replay()
            if self.replay_chart is not None:
                self.replay_chart.clear_drawn_rects()   # 回放播到结束：清掉本次回放画的矩形
            self._refresh_panels()

    def _on_slider_pressed(self):
        if self.replay_playing:
            self.pause_replay()

    def _replay_seek_preview(self, value):
        eng = self.replay_engine
        if eng is None:
            return
        idx = int(value / 1000.0 * max(eng.n - 1, 1))
        eng.seek(idx)
        mid = eng.current_mid()
        self.replay_status.setText(f"定位 {idx + 1}/{eng.n}  价格 {mid:.2f}（松手后结算）")
        if self.replay_chart is not None:
            self.replay_chart.refresh()

    def _replay_seek_commit(self):
        eng = self.replay_engine
        if eng is None:
            return
        eng.rebuild(eng.idx)
        self._liq_seen = len(getattr(eng.account, "liquidation_events", None) or [])
        self._reset_replay_anchor()
        self._update_range_indicators()
        self._update_equity_curve()
        mid = eng.current_mid()
        acc = eng.account
        t = datetime.fromtimestamp((eng.current_time_ms() - SERVER_OFFSET_MS) / 1000.0, tz=timezone.utc)
        self.replay_status.setText(
            f"{t.strftime('%H:%M:%S')}  价格 {mid:.2f}  净值 {acc.equity(mid):.2f}  "
            f"浮盈 {acc.floating(mid):+.2f}  持仓 {len(acc.positions)}"
        )
        if self.replay_chart is not None:
            self.replay_chart.refresh()
        self._refresh_panels()

    def _replay_local_seek(self, value):
        """局部进度条：在当前可见时间区间内细致拉动。"""
        eng = self.replay_engine
        if eng is None or self.replay_chart is None:
            return
        vb = self.replay_chart.plot.getPlotItem().vb
        xmin, xmax = vb.viewRange()[0]
        full_x = self.replay_chart.full_x
        target_x = xmin + (value / 1000.0) * (xmax - xmin)
        idx = int(np.searchsorted(full_x, target_x))
        idx = max(0, min(idx, eng.n - 1))
        eng.seek(idx)
        self.replay_slider.blockSignals(True)
        self.replay_slider.setValue(int(idx / max(eng.n - 1, 1) * 1000))
        self.replay_slider.blockSignals(False)
        if self.replay_chart is not None:
            self.replay_chart.refresh()

    def _update_range_indicators(self):
        """更新全局高亮区间 + 局部进度条位置。"""
        if self.replay_engine is None or self.replay_chart is None:
            return
        eng = self.replay_engine
        full_x = self.replay_chart.full_x
        vb = self.replay_chart.plot.getPlotItem().vb
        xmin, xmax = vb.viewRange()[0]
        total = float(full_x[-1] - full_x[0])
        if total > 0:
            a = int((xmin - float(full_x[0])) / total * 1000)
            b = int((xmax - float(full_x[0])) / total * 1000)
            self.replay_slider.set_highlight(max(0, a), min(1000, b))
        current_x = (eng.current_time_ms() - SERVER_OFFSET_MS) / 1000.0
        if xmax > xmin:
            local_val = int((current_x - xmin) / (xmax - xmin) * 1000)
            self.replay_local_slider.blockSignals(True)
            self.replay_local_slider.setValue(max(0, min(1000, local_val)))
            self.replay_local_slider.blockSignals(False)

    def _update_equity_curve(self):
        self.equity_plot.setLabel("left", "盈亏")
        if self.equity_mode.currentData() == "today":
            self._update_today_equity()
        else:
            self._update_sim_equity()

    def _update_sim_equity(self):
        eng = self.replay_engine
        if eng is None:
            self.equity_curve.setData([], [])
            self.equity_pnl_label.setText("模拟：未开始回放")
            self.equity_pnl_label.setStyleSheet("")
            return
        acc = eng.account
        deals = sorted(acc.deals, key=lambda d: d[3])   # [(pos, exit_price, profit, close_time)]
        xs, ys = [], []
        running = 0.0
        if deals:
            first_x = (deals[0][3] - SERVER_OFFSET_MS) / 1000.0
            xs.append(first_x)
            ys.append(0.0)
        for _, _, profit, close_time in deals:
            running += profit
            xs.append((close_time - SERVER_OFFSET_MS) / 1000.0)
            ys.append(running)
        # 当前点：加上浮盈（作为"现在"单点，不逐 tick 实时跟踪）
        mid = eng.current_mid()
        floating = acc.floating(mid)
        current_x = (eng.current_time_ms() - SERVER_OFFSET_MS) / 1000.0
        xs.append(current_x)
        ys.append(running + floating)
        self.equity_curve.setData(xs, ys)
        total = running + floating
        col = "#00c853" if total >= 0 else "#ff5252"
        self.equity_pnl_label.setText(f"模拟盈亏 {total:+.2f}")
        self.equity_pnl_label.setStyleSheet(f"color: {col}; font-weight: bold;")

    def _update_today_equity(self):
        day = self._selected_equity_day()
        xs, ys, realized, floating = self._day_equity_curve(day)
        self.equity_curve.setData(xs, ys)
        total = realized + floating
        col = "#00c853" if total >= 0 else "#ff5252"
        today = QDate.currentDate().toPython()
        if day == today:
            txt = f"当日盈亏 {total:+.2f}  ·  已实现 {realized:+.2f} · 浮动 {floating:+.2f}"
        else:
            txt = f"{day.month}月{day.day}日 盈亏 {total:+.2f}  ·  已实现 {realized:+.2f}"
        self.equity_pnl_label.setText(txt)
        self.equity_pnl_label.setStyleSheet(f"color: {col}; font-weight: bold;")

    def _selected_equity_day(self):
        try:
            return self.equity_date.date().toPython()
        except Exception:
            return QDate.currentDate().toPython()

    def _equity_deals_for_day(self, day):
        """非今天：按日期取已平仓成交（缓存，免得每秒都去查 MT5）。"""
        cache = getattr(self, "_equity_day_cache", None)
        if cache is None:
            cache = self._equity_day_cache = {}
        key = day.isoformat()
        if key not in cache:
            try:
                cache[key] = list(self.manager.deals_for_day(day) or [])
            except Exception:
                cache[key] = []
        return cache[key]

    def _day_equity_curve(self, day):
        """真实账户某一天的当日盈亏曲线（阶梯累加；选今天时加当前浮盈）。
        返回 (xs, ys, 已实现盈亏, 浮动盈亏)。"""
        today = QDate.currentDate().toPython()
        if day == today:
            deals = sorted(self.manager.today_all_deals(), key=lambda p: p[1].time)
        else:
            deals = sorted(self._equity_deals_for_day(day), key=lambda p: p[1].time)
        xs, ys = [], []
        running = 0.0
        if deals:
            # 起点：当日第一笔订单的时间，盈亏 0
            first_x = (deals[0][1].time_msc - SERVER_OFFSET_MS) / 1000.0
            xs.append(first_x)
            ys.append(0.0)
        for _, exit_ in deals:
            running += exit_.profit
            xs.append((exit_.time_msc - SERVER_OFFSET_MS) / 1000.0)
            ys.append(running)
        floating = 0.0
        if day == today:
            floating = self._local_floating_total()   # 本地按最新 tick 算（比 MT5 的 p.profit 快）
            xs.append(time.time())
            ys.append(running + floating)
        return xs, ys, running, floating

    def _equity_reset_autorange(self):
        """换日期 / 换模式 → 重新自动缩放（之前手动拖过的视野也一起复位）。"""
        try:
            self.equity_plot.getPlotItem().vb.enableAutoRange(axis="xy", enable=True)
        except Exception:
            pass

    def _on_equity_date_changed(self, *args):
        self._equity_reset_autorange()
        self._update_equity_curve()

    def _on_equity_mode_changed(self):
        try:
            self.equity_date.setEnabled(self.equity_mode.currentData() == "today")
        except Exception:
            pass
        self._equity_reset_autorange()
        self._update_equity_curve()

    def _replay_order(self, direction):
        eng = self.replay_engine
        if eng is None:
            return
        rc = self.replay_chart
        vol = rc.volume_spin.value() if rc is not None else DEFAULT_VOLUME
        if direction == "buy":
            sl, tp = rc._default_sltp_prices(True, eng.current_mid()) if rc is not None else (0.0, 0.0)
            eng.add_action({"type": "buy", "volume": vol, "sl": sl, "tp": tp})
        elif direction == "sell":
            sl, tp = rc._default_sltp_prices(False, eng.current_mid()) if rc is not None else (0.0, 0.0)
            eng.add_action({"type": "sell", "volume": vol, "sl": sl, "tp": tp})
        elif direction == "close":
            eng.add_action({"type": "close", "volume": vol})
        elif direction == "close_long":
            eng.add_action({"type": "close_long"})
        elif direction == "close_short":
            eng.add_action({"type": "close_short"})
        if self.replay_chart is not None:
            self.replay_chart.refresh()
        self._refresh_panels()


def main():
    app = QApplication(sys.argv)
    app.setStyleSheet(DARK_QSS)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
