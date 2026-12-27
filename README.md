# mt5bridge 接口文档

数据采集与交易执行两个独立模块，暴露稳定接口。**中间的分析模块只依赖本文件描述的接口**，改动分析逻辑不会影响这两个模块，反之亦然。

## 目录结构

```
D:\VS_Code_P\mt5\
├─ mt5bridge\            # 核心包（独立模块）
│  ├─ __init__.py        # 对外导出
│  ├─ session.py         # 共享连接与通用查询
│  ├─ collector.py       # 数据收集模块
│  └─ trader.py          # 交易执行模块
├─ run_collector.py      # 采集 CLI 入口
├─ run_trader.py         # 交易 CLI 入口
└─ tick_data\            # 采集落盘数据（按天分文件）
```

---

## 一、数据收集模块 `TickCollector`

### 1.1 数据结构 `Tick`

传给分析模块的实时单元（`on_tick` 回调的入参）：

| 字段 | 类型 | 含义 |
|------|------|------|
| `time_ms` | int | 当天毫秒 0~86,399,999（纯 24 小时） |
| `time_msc` | int | 服务器毫秒时间戳（跨天唯一，算频率/速度用） |
| `bid` | float | 买价（2 位小数） |
| `ask` | float | 卖价（2 位小数） |
| `side` | int | 0=BID 变化，1=ASK 变化，2=双方同时变 |
| `dt` | datetime | 本地时间（含日期，便于分组） |

### 1.2 构造与启动

```python
from mt5bridge import TickCollector

# 用法 A：纯采集落盘（后台写 CSV）
c = TickCollector(symbol="XAUUSD", data_dir="tick_data")
c.start()                 # 阻塞运行，Ctrl+C 停止

# 用法 B：采集 + 实时逐条回调给分析模块
def on_tick(tick):
    # tick 是 Tick 对象；这里做频率/速度/意愿分析
    ...

c = TickCollector(symbol="XAUUSD", on_tick=on_tick)
c.start()

# 用法 C：后台线程运行，随时 stop()
c = TickCollector(on_tick=on_tick)
c.start_in_thread()
...
c.stop()
```

- 构造参数：`symbol`（默认 `XAUUSD`）、`data_dir`（默认项目根 `tick_data`）、`poll_interval`（默认 0.2s）、`on_tick`（回调，可选）。
- 落盘格式：`tick_data/XAUUSD_<日期>.csv`，列 `time_ms,bid,ask,side`，价格 2 位小数，跨 0 点自动切新文件。
- 保证：不漏 tick、同毫秒多笔不丢、逐条写入。

---

## 二、交易执行模块 `Trader`

### 2.1 返回值 `OrderResult`

所有下单方法统一返回 `OrderResult`：

| 字段 | 含义 |
|------|------|
| `ok` | 是否成功（成交/部分成交/挂单成功） |
| `retcode` | 服务器返回码（10009=成交） |
| `retcode_text` | 可读文本 |
| `deal` / `order` | 成交编号 / 订单编号 |
| `volume` / `price` | 成交手数 / 价格 |

### 2.2 方法

```python
from mt5bridge import Trader

t = Trader(symbol="XAUUSD", magic=20261209, deviation=30)

# 市价开仓
t.buy(volume, sl=0, tp=0, comment="")     # 做多
t.sell(volume, sl=0, tp=0, comment="")    # 做空

# 平仓
t.close(ticket)                            # 平指定持仓
t.close_all()                              # 平全部

# 挂单
t.buy_limit(volume, price, sl, tp)         # 限价买
t.sell_limit(volume, price, sl, tp)        # 限价卖
t.buy_stop(volume, price, sl, tp)          # 止损买
t.sell_stop(volume, price, sl, tp)         # 止损卖

# 撤单 / 改单
t.cancel(ticket)                           # 撤挂单
t.set_sl_tp(ticket, sl, tp)                # 改持仓止损止盈

# 查询
t.positions()    # 持仓列表
t.orders()       # 挂单列表
t.account()      # 账户信息
t.tick()         # 最新 tick
t.symbol_info()  # 品种合约信息
```

---

## 三、共享会话 `session`（一般无需直接调用）

```python
from mt5bridge import connect, disconnect, symbol_info, account_info, current_tick, is_trading_allowed
```

`collector` 与 `trader` 内部已自动处理连接；分析模块如需账户/品种信息，可调用这些函数或直接 `Trader().account()`。

---

## 四、分析模块对接示例（中间层，可随意改动）

```python
from mt5bridge import TickCollector, Trader

trader = Trader()          # 执行模块实例
state = {"last_msc": None}

def on_tick(t):
    # --- 你的分析逻辑，随便改，不影响 collector/trader ---
    if state["last_msc"] is not None:
        dt_ms = t.time_msc - state["last_msc"]   # 频率/速度
        # ... 计算信号 ...
        if signal == "buy":
            r = trader.buy(0.01, sl=..., tp=...)
            print(r.retcode_text)
    state["last_msc"] = t.time_msc

TickCollector(symbol="XAUUSD", on_tick=on_tick).start()
```

---

## 五、CLI 入口

```bash
# 采集（后台常驻）
python run_collector.py XAUUSD

# 交易
python run_trader.py buy 0.01
python run_trader.py sell 0.01
python run_trader.py close <ticket>
python run_trader.py limit buy <price> 0.01
python run_trader.py cancel <ticket>
python run_trader.py positions
```

> 旧的 `collect_ticks.py` / `trade.py` 为历史脚本，已由本包取代。

---

## 六、看图 / 回放软件（chart_app.py）

### 快速开始（clone → 运行）

```bash
git clone https://github.com/SLK-xlw/MT5_Price-Tracking.git
cd MT5_Price-Tracking
python -m pip install -r requirements.txt
python chart_app.py
```

需要：Windows 10/11、Python 3.10+（64 位，开发者用的是 3.14），以及本机已安装并登录的 MT5 终端（`MetaTrader5` 的 Python 包只有 Windows 版）。仓库为 private 时，需要先在 GitHub 的 Settings → Collaborators 里把对方加为协作者（或把仓库改成 public）。

#### 在另一台电脑部署（朋友电脑）

1. 装 Python（python.org 下载 64 位安装包，勾选 *Add python.exe to PATH*）；
2. 装 Git for Windows（git-scm.com；`git clone` 要用。**用 ZIP 下载 + `deploy.py` 的话可以不装 Git**，见下）；
3. 装 MT5 终端并登录账户；
4. 执行上面 4 条命令；
5. 环境自检：`py check_env.py`（或 `python check_env.py`）——打印 Python 版本 / 路径、各依赖是否装好、git 版本；
6. `py chart_app.py` 启动。

#### ZIP 下载的副本：一键部署 / 更新（不用 git）

从 GitHub 点「Download ZIP」得到的文件夹**没有 `.git`**，不能走 `git fetch/pull` —— 用仓库里的 **`deploy.py`**（独立部署/更新程序，随代码一起在 ZIP 里），它**只覆盖程序文件，保留本机数据**（`tick_data/`、`chart_layout.json`、`chart_rects.json`、`chart_update.json`、`chart_zip_version.json`）。**不需要装 Git**，只用 Python。

- **最省事**：双击 **`deploy.bat`**（或在本目录 cmd 里 `py deploy.py`）→ 检查 GitHub 最新 main → 问你要不要更新 → 更新完提示重启 `chart_app.py`（`deploy.bat` 已处理中文编码，窗口最后会暂停留着看结果）；
- **用本地 ZIP 更新**（朋友把新 ZIP 发过来 / 自己下载了新 ZIP）：把 ZIP **拖到 `deploy.bat` 上**，或 `py deploy.py --zip 新版.zip`；
- `py deploy.py --check`：只检查有没有新版；`--deps`：更新后顺便 `pip install -r requirements.txt`；`--run`：更新完启动 `chart_app.py`；`--dir D:\xxx`：更新指定目录（默认 deploy.py 所在目录）；
- **private 仓库的在线更新**需要 GitHub token（没有 token 就只会得到 404）：GitHub → Settings → Developer settings → Personal access tokens → **Fine-grained tokens** → 新建，只选这个仓库 → Repository permissions → **Contents: Read-only** → 复制 token，然后 `py deploy.py --token github_pat_xxx`（等价于手写 `chart_update.json`：`{"github_token": "github_pat_xxx"}`）。把仓库设为 public 就免 token；
- **共享文件夹/本地有新版 ZIP**：在 `chart_update.json` 写 `{"zip_path": "D:\\共享\\MT5_Price-Tracking-main.zip"}` → 检查更新会比对这个 ZIP 的 sha256，不一样就显示「有新的更新」，点一下就用它更新（`deploy.py --check` 同样有效）；
- **软件内「检查更新」对 ZIP 副本现在也能用**：没有 `.git`（或没装 git）时自动改用 `deploy.py` 的 ZIP 更新路径（读上面的 `chart_update.json`）；`git clone` 的副本照旧 `git fetch` / `git pull`；
- 旧 ZIP 里还没有 `deploy.py` 的：先让作者发一份带 `deploy.py` + `deploy.bat` 的新 ZIP，解压覆盖到旧目录即可（旧数据文件没在 ZIP 里，不受影响），之后就能用上面这些方式更新了。

**开发机实际环境**：Python 3.14.2 64 位（`F:\Python\python.exe`，`py` 默认指向它）、PySide6 6.12.1、pyqtgraph 0.14.0、numpy 2.4.1、pandas 2.3.3、MetaTrader5 5.0.5488。`requirements.txt` 写的是最低版本：PySide6>=6.6、pyqtgraph>=0.13、numpy>=1.26、pandas>=2.0、MetaTrader5>=5.0.45。

**注意**：同一台电脑若装了多个 Python，`python` 和 `py` 可能不是同一个（本机 `python` 是 3.11 没装依赖，`py` 是 3.14 装了依赖）。哪个装了依赖就用哪个；`py -0p` 列出所有版本，`py check_env.py` 第一行会打印当前用的是哪个。

依赖安装（Windows，需本机已登录 MT5 终端）：

```bash
pip install -r requirements.txt
```

运行：

```bash
python chart_app.py
```

说明：

- 启动后不自动连接，打开品种 / 搜索 / 回放时才连接 MT5；
- 顶栏「画矩形」进入画图模式（**开启时按钮变成绿色 `✓ 画矩形`**，再点一次关闭），图上拖动即可画矩形；双击矩形选中（描边 + 四角手柄），选中拖动能移动矩形，拖手柄能改尺寸；右键选中的矩形可「删除 / 无限向右延伸 / **换色…**」——「换色…」打开选色对话框，**只给当前选中的那个矩形换填充色**（保留原来的半透明透明度，只换色相），颜色随矩形存进 `chart_rects.json` 的 `color` 字段，重启后还在；**矩形不再按天清除**：`chart_rects.json` 按品种长期保存（旧版按日期的数据首次读取会自动合并去重迁移）；
- 顶栏勾选「活跃度」按 5 秒桶统计 tick 数，柱状带贴在窗口底部显示（回放时只统计到当前回放位置，不泄露未来）；
- 顶栏勾选「活跃度线宽」：价格路径按 5 秒桶活跃度调线宽 / 透明度（密集段粗亮，稀疏段细淡），同样回放时只算到当前回放位置；
- 实时水平线：青色 = 买价（bid）、橙色 = 卖价（ask），标题栏同时显示 买 / 卖 数值；
- 「盈亏图表」dock 默认显示「当天」（真实账户当日盈亏曲线），可切换为「模拟」；旁边带**日历**（日期框点开选任意一天 → 看那一天的分时盈亏曲线）；上方显示**当天盈亏数字**（当日盈亏 / 已实现 / 浮动，盈利绿、亏损红）；
- 挂单线标签（如「× 买限价 0.01」）可拖动：拖到新价位松手即修改挂单价格；点标签上的 × 直接撤掉该挂单（模拟窗口同样支持，回放可回滚）；
- 持仓箭头：每个持仓从入场价用竖向箭头指向它自己的 SL / TP（多单时能分辨哪个止盈止损属于哪张单）；
- 同方向多单 ≥2 单 / 同方向空单 ≥2 单时，自动画该方向「盈亏刚好为 0」的保本价水平线（多单=绿、空单=红），并在右侧价格轴上挂同色价签（如「多保本 3636.99」）；只有 1 单时不显示；
- 回放：`←` / `→` 单步后退/前进（步长可在「步进」下拉框选 1/10/100/1000 tick），`P` 播放/暂停，也有「◀ 后退 / 前进 ▶」按钮；**回放（模拟盘）的订单表格底部也会显示 预付款 / 可用付款 / 预付款维持率**（预付款按 `手数 × 合约大小 × 现价 ÷ 杠杆` 估算，用回放面板的「杠杆」参数（默认 1:50）；无持仓时为 0）；**回放可设「强平保险值 %」（默认 50%，0=不启用）**：浮亏 ≥ 当前余额 × 该% 时自动强制平仓（全部持仓），状态栏提示「触发资金保险值」，回滚/重建也会重现强平；**回放是独立的底部 dock 窗口**（和「订单」同级，底部标签「订单｜回放」可切换/拖动/拖出），不再塞在订单的标签页里（订单 dock 只有 当前 / 历史 / 预警 三个标签）；**回放面板是左右布局**：左列「回放参数」（品种 / 日期 / 初始资金 / 杠杆 / 滑点 / 延迟 竖排表单），竖分隔线，右列「播放控制」（倍速 / 步进 / 提示 → 播放按钮 → 全局 / 局部进度条 → 状态），参数和控制分开不挤在一起；
- 快捷键（默认值，可在 **「个性化 → 快捷键设定…」** 里按自己喜好改、可带 Ctrl/Alt/Shift、留空=不用；设置存 chart_layout.json）：`W` 做多、`S` 做空、`A` 全部多平、`D` 全部空平（A/D 只平当前图表品种，不是全账户）、`Q` 手数 ×2、`E` 手数 ÷2、`P` 回放播放/暂停、`←`/`→` 回放单步；
- 默认止盈止损（点）：每个图表顶部控制条「止损 / 止盈」输入框（单位：点，0=不设，**按品种记住**）；W/S 市价单、右键挂单、回放里的市价单都会自动带上换算好的 SL/TP；「个性化 → 默认止盈止损…」设全局默认（新开品种 / 没单独设置的品种使用，不会覆盖已单独设置的品种）；
- 手数（每笔手数）也**按品种记住**：在某个品种窗口改过「手数」（含 Q/E ×2、÷2）→ 存在 `chart_layout.json` 的 `volume_defaults`，重启 / 重开该品种自动带回上次的值（回放窗口共用同一品种的手数）；
- 经济日历「财经日历」dock（**独立 dock，和「订单」「回放」同级、可拖动，不再是底部 tab**）：数据来自 **MT5 自带经济日历** —— 把 `mql5/CalendarExport.mq5` 放进 MT5 的 `MQL5\Scripts`，在 MT5「导航器 → 脚本」里运行 `CalendarExport`（**默认导出前 180 天 / 后 14 天**，脚本输入「导出前几天」可改），它会写到 `%APPDATA%\MetaQuotes\Terminal\Common\Files\economic_calendar.tsv`；文件一更新软件 **3 秒内自动重载**（也有「刷新」按钮）。**时间 = 交易服务器时间（UTC+2，与图表 x 轴同一基准）**；**连续列表**：所有事件按时间排开，每天前插一行日期分隔（如 `2026-12-21 星期一 （13 条）`）；日期框只是**快速定位**（滚动到那天），不过滤；选「今天」时直接滚到「现在」行附近；**「现在」分隔行**按当前时间（与时间显示模式一致：服务器 UTC+2 或 GMT+8）插在时间轴中，**已过的事件变灰、下一个即将公布的事件深绿底高亮**；每 30 秒自动更新（不改变滚动位置）；「只看中/高」可筛掉低重要度；列为 时间/货币/重要度/事件/实际/预测/前值；**双击事件行 → 用浏览器打开该事件的链接**（`source_url`，MQL5 事件自带；需重新跑一次新版 CalendarExport 才有该列）；没文件时面板会提示运行脚本；**实际/预测/前值按 MT5 的显示方式格式化**：原始 long ÷ 1e6 → 保留 `digits` 位小数，`unit` 决定单位（`%`、货币符号如 €/£/$ 放前面…），`multiplier` 决定量级后缀（K/M/B/T，前有空格）—— 需重跑新版 CalendarExport（多导出 unit/multiplier/digits/currency_symbol 四列）；旧 TSV 没有这些列时退回显示原始整数；
- 时间显示：**个性化 → 时间显示 →「服务器时间 (UTC+2)」/「GMT+8」** 可切换（存 `chart_layout.json` 的 `time_mode`），切换后财经日历的时间列立刻跟着变；GMT+8 按固定 UTC+8 换算；**品种窗口 / 回放窗口 / 盈亏图表的 x 轴时间 + 十字线时间也一起跟着这个设置走**（修复：pyqtgraph 0.14 的 `DateAxisItem.utcOffset` 符号是反的——之前传 +7200 实际显示成 UTC−2，和两个模式都对不上，现在传 `-offset`：服务器模式显示 UTC+2、GMT+8 模式显示 UTC+8）；
- 空档合并（品种窗口）：自动从已加载的数据里找**休市/休盘空档**（相邻数据时间间隔 > 30 分钟，周末、每日休市、午休都算）→ 压成 10 分钟的显示宽度；**按每个品种自己的数据自动判断，不用逐个适配**；x 轴刻度经逆映射仍显示真实时间/日期（落在空档里的拥挤刻度自动去掉）；十字线时间也用真实时间；回放窗口暂未压缩；
- 财经日历**「专属」下拉**（在「刷新」后面，目前只有 **XAUUSD**）：选中 → 把基于 2026 全年波动统计筛出的 XAUUSD 关键波动消息（非农就业 / CPI / PPI / ISM 制造业 / FOMC / JOLTS / ADP / 零售销售 / 初请失业金，定义在 `CAL_ADAPT`，按 `event_code` 或去空格小写后的中文事件名匹配）**整行紫底高亮**（`#5a2a6e`，和「现在」的黄、下一个的深绿错开）+ 悬停提示；与「只看中/高」互不影响（可叠加筛选）；
- 品种窗口工具栏 **LOD 后面新增「启动财经日历」勾选框（默认开）**：有适配的品种显示「启动财经日历」，没有适配的显示「无财经日历」（禁用）；勾选时在该品种适配的关键消息时刻画**垂直红色虚线** + 顶部红色名称标签（只画视野内的；可见事件 >30 个时只画线不写字）；取消勾选即隐藏；**回放窗口工具栏同样有「启动财经日历」勾选框（默认开）**，同样画红色虚线 + 名称（回放图上也能看到当日关键消息）；
- 历史行情 LOD（品种窗口，**按视野按需加载——只看/只取窗口内的数据，不预读没用到的日期**）：**当天永远是 LOD0 = tick 价格路径**；历史：**LOD0 = tick 价格路径（放大看细节，视野 ≤2h）→ LOD1 = M1（≤8h）→ LOD2 = M5（≤3天）→ LOD3 = M15（更宽）**；每次只拉当前视野附近（前后各 50% 缓冲）的数据（tick 用 `copy_ticks_range`，K 线用 `copy_rates_range`）；蜡烛只画视野内的（CandleItem 按视野 searchsorted 截取），视野内 >3000 根自动退化成收盘价折线；休市日默认取最后 1 小时历史（tick 路径，用最后 tick 时间）；每日竖虚线只在视野 ≤14 天时画（且只画视野内的日期）；标题显示当前 LOD（如 `历史 LOD2 M5 282 根`）；顶栏「活跃度线宽」后面有 **LOD 下拉**：`自动`（默认，按上面的跨度规则随缩放切换）/ `LOD0 tick` / `LOD1 M1` / `LOD2 M5` / `LOD3 M15` —— 选了固定级别后整张图（含当天）只显示该级别、不再随缩放改变；
- 窗口：子窗口默认是浏览器式标签页（可拖动排序，点标签 ✕ 关闭）；「窗口」菜单可切换「标签页模式 / 平铺 / 级联」；取消「标签页模式」进入自由窗口时，窗口会错开排成较小尺寸（上下左右都能拖），拖动被限制在 MDI 区域内，最大化也只填满该区域；dock 分隔条加宽高亮，方便拖边界；
- 面板布局：**交易品种 / 盈亏图表 / 订单 / 回放** 都是独立的 dock 窗口（同一级别，可自由拖动/拖出/再停靠）；每个 dock 标题栏右上角有 × 可关闭；关掉后在题头「窗口」菜单里勾选同名项就能再调出来（菜单勾选状态跟着面板显示/隐藏自动变）；位置和开关状态随布局保存；
- 标签页可**拖出**（拖出标签栏）变成独立窗口，或右击标签 →「脱离标签页」；独立窗口可拖到其它屏幕，右击窗口顶部工具条 →「复原（停靠回主窗口标签页）」；
- 窗口布局保存修复：**标签页模式 / 自由窗口模式也跟着存**（`tabbed`）；自由窗口模式下各图的位置和大小存在 `charts`（标签页模式时子窗口几何都是铺满，不再用它覆盖自由布局——会记住上次的自由布局，切回来/重启后原样恢复）；等主窗口 show、布局稳定后才套用几何（避免 `_clamp_to_mdi` 在布局前把位置夹回 (0,0)）；**脱离标签页的独立窗口也保存**（`detached`，屏幕坐标，重启后照样是独立窗口）；当前激活的标签也记住（`active`）；旧版存档才做的 dock 迁移（回放/财经日历）加了版本判断，新版存档以用户自己拖的布局为准，不再被强行改回去；
- `tick_data/`、`chart_rects.json`、`chart_layout.json` 属于本机数据 / 运行状态，未纳入 git，运行后自动生成（克隆后首次打开品种/回放时，会自动从本机 MT5 拉取当天 tick 数据）；
- 顶栏「检查更新」按钮：启动后自动检查 GitHub 有没有新提交——**有 `.git` 的 clone 副本**用 `git fetch` 查，点击后 `git pull --ff-only`；**ZIP 下载的副本（没有 `.git`，或电脑没装 git）自动改用 `deploy.py` 的 ZIP 更新**（读 `chart_update.json`：`zip_path` / `github_token`，见「ZIP 下载的副本：一键部署 / 更新」）——有更新显示绿色「有新的更新」，点击就下载 ZIP 覆盖程序文件（保留本机数据）并询问是否立即重启生效；没有则显示「无更新」；之后每 10 分钟自动复查一次；

### 常见问题

- **下单报 `CLIENT_DISABLES_AT`（10027）**：MT5 终端的「算法交易」开关没打开。请在终端顶部工具栏点「算法交易」按钮（打开后顶栏状态会正常显示 `连接 ✓`，否则显示 `⚠ 算法交易未开启`）。
- **顶栏「检查更新」在 ZIP 副本里提示 GitHub 404 / 401 / 403**：private 仓库的在线更新要 GitHub token —— `py deploy.py --token github_pat_xxx`（细粒度 token，只给这个仓库 Contents: Read-only），或把仓库改 public；也可以不联网，直接把新版 ZIP 拖到 `deploy.bat` 上更新（见「ZIP 下载的副本：一键部署 / 更新」）；
- **提示「ZIP 版更新器 deploy.py 不可用」**：这是旧 ZIP（里面还没有 `deploy.py`）——让作者发一份带 `deploy.py` / `deploy.bat` 的新 ZIP，解压覆盖到旧目录（本地数据文件不在 ZIP 里，不会丢），之后就能用「检查更新」了；
- **仍提示「该目录不是 git 仓库」**：说明还在跑旧版 `chart_app.py`（新版对 ZIP 副本会自动走 `deploy.py` 的 ZIP 更新，不会再报这个）。用新版 ZIP 覆盖一次即可。
