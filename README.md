<div align="center">

# Hstack · 美股投资 Agent 技能套件

**从「错杀选股 → 期权精算 → 事件防撞车 → 交易复盘」的全闭环 AI 投资工具箱 · 零依赖独立 Agent Skills**

[![Version](https://img.shields.io/badge/Release-v2.0%20Active%20Development-2563EB?style=flat-square)](#最新更新动态changelog)
[![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/Dependencies-Zero%20(Stdlib%20Only)-2EA44F?style=flat-square)](#四3-步极速上手)
[![Tests](https://img.shields.io/badge/Tests-289%20Offline%20Passing-2EA44F?style=flat-square)](#七质量保障与安全红线)
[![Agent Skills](https://img.shields.io/badge/Format-4%20SKILL.md%20Modules-7C3AED?style=flat-square)](#二四大核心技能一览)
[![License](https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square)](LICENSE)

*让 AI 助手做「决策管家」，把高频、高精度、绝不能心算漂移的数据与账本交给确定性工具——开箱即用，零第三方依赖，全程只读不下单。*

[最新更新](#最新更新动态changelog) · [为什么做 Hstack](#一为什么需要-hstack) · [四大核心技能](#二四大核心技能一览) · [协作工作流](#三四大技能如何联动) · [3 步极速上手](#四3-步极速上手) · [命令速查](#五核心命令速查) · [质量与红线](#七质量保障与安全红线)

</div>

> [!IMPORTANT]
> **持续迭代中 · 纯研究与复盘工具 · 非投资建议**  
> 本项目正在持续更新演进。全部 4 个技能均**不提供买卖指令、不连接实盘交易接口、不代客下单**。所有数据核对、情景测算、事件预警与复盘统计仅作投资研究与纪律管理参考，买不买、买多少始终由人自行决定。

---

## 最新更新动态（Changelog）

> 项目已从最初的单一选股技能升级为 **覆盖「选股 → 期权精算 → 事件防撞车 → 交易复盘」的完整 4 技能套件**，持续更新中。

- **2026-12-08 · `v2.0` 架构大升级（新增 3 大核心技能，离线测试扩充至 289 项）**
  - ✨ **新增 [`option-analyzer`](skills/option-analyzer/SKILL.md)（期权实数拉取与三维情景计算器）**：接入免费 Nasdaq 期权链与官方希腊字母接口，本地 Black-Scholes 毫秒级精确反推真实隐含波动率（IV），自动校正盘前/盘后/延迟期权链的时间错配重定价，一键输出保本线、止盈反解表、时间衰减（Theta）矩阵与重大事件 IV 压降压力测试表。
  - ✨ **新增 [`event-calendar`](skills/event-calendar/SKILL.md)（美股持仓与宏观事件日历防撞车工具）**：免费四源聚合美联储官网 FOMC（含点阵图 SEP）、Nasdaq 宏观日历（内置日期偏移与夏令时双自动校准，支持多线程并发提速）、Finnhub 个股财报与 Massive 除息日，自动换算美东/北京双时区并拉响密集二元事件撞车警报。
  - ✨ **新增 [`trade-journal`](skills/trade-journal/SKILL.md)（个人自由交易复盘账本）**：支持正股与期权开仓、分批加减仓、清仓复盘与软作废，开仓即锁死买入逻辑/认错线/保本与目标价（防事后“马后炮”），按比例摊销开仓手续费、严格分币种（USD/HKD/CNY）不混加、隔离历史补录单，一键输出「守纪律操作 vs 破戒操作」胜率与盈亏照妖镜。
  - 🛡️ **安全与隔离加固**：所有技能保持纯 Python 3.9+ 标准库零外部依赖；状态数据与个人账本完全隔离在外部独立目录，内置目录写入护栏与文件锁防损坏。
- **2026-12-08 · `v1.1` `stock-hunter` 23/5 跨日修复**
  - 🔧 修复美股开启 23/5 延长交易后，备用数据源 Massive 接口将盘后收盘时间戳归属至 UTC 次日导致的日期错位问题，并新增大面积错日熔断与单只行情日期递增校验。
- **2026-12-07 · `v1.0` 首个开源版本发布**
  - 🎉 发布独立 Agent Skill [`stock-hunter`](skills/stock-hunter/SKILL.md)（标普 500 盘后错杀波段筛选、四维客观情绪面、三档排雷留底、全周期与按到期结算月战绩对账）。

---

## 一、为什么需要 Hstack？

把投资分析直接交给通用聊天 AI 时，常会遇到四个绕不开的硬伤：

1. **心算容易漂移**：大模型擅长读新闻和理逻辑，但自己算涨跌幅、期权保本线、隐含波动率（IV）和事件压降很容易凭感觉拍脑袋，误差动辄 10% 以上。
2. **遗漏致命二元事件**：买期权或加仓前靠手工搜日历，经常漏掉几天后的美联储利率决议、CPI、财报或除息日，一脚踩进波动率剧震陷阱。
3. **选股没有统一标尺**：每天盯不过来 500 只标普成分股，问 AI 每次筛选口径都会漂移，也没有历史留底去检验方法到底赚不赚钱。
4. **事后“马后炮”难成长**：交易赚了靠运气还是靠纪律？亏钱是因为看错公司还是破了认错线硬扛？没有锁死开仓计划的账本，很难真正复盘迭代。

**Hstack 的设计哲学是「管家大脑 + 专业仪器」**：AI 助手负责读新闻、串逻辑、陪你讨论；Hstack 的 4 个零依赖标准化工具（均配备 [`SKILL.md`](skills/stock-hunter/SKILL.md) 规范说明书）负责全部确定性的筛选、精算、防撞车预警与账本留痕。

---

## 二、四大核心技能一览

每个技能均可**单独拿走使用**，也可**组合联动**接入任意支持命令行的 AI 助手：

| 技能目录 | 中文名称 | 核心定位与解决的问题 | 依赖与密钥 | 离线单测 |
|---|---|---|---|---|
| [`skills/stock-hunter/`](skills/stock-hunter/SKILL.md) | **股票猎手** | 美股标普 500 盘后「好公司被错杀」波段筛选、四维情绪与财报体检、三档新闻排雷留底与到期战绩对账 | 纯标准库；Yahoo 免费免钥匙，Finnhub / Massive 选配 | **247 项** |
| [`skills/option-analyzer/`](skills/option-analyzer/SKILL.md) | **期权精算师** | 实查期权真实买卖盘口与官方 Greeks，精确反推真实 IV、盘前重定价、保本线、止盈所需正股价与事件后 IV 压降矩阵 | 纯标准库；Nasdaq 免费免钥匙，零付费 | **18 项** |
| [`skills/event-calendar/`](skills/event-calendar/SKILL.md) | **事件防撞车** | 聚合美联储 FOMC（含点阵图）、CPI/非农/PCE/PPI/GDP/零售、持仓财报与除息日（美东/北京双时区），自动标红撞车窗口 | 纯标准库；FOMC / Nasdaq 免钥匙，Finnhub / Massive 选配 | **13 项** |
| [`skills/trade-journal/`](skills/trade-journal/SKILL.md) | **交易复盘账本** | 正股/期权全生命周期记账，开仓锁死逻辑/认错线/止盈锚点，分币种不混加、隔离补录，对比「守纪律 vs 破戒」盈亏 | 纯标准库；纯本地离线零密钥 | **11 项** |

---

## 三、四大技能如何联动？

```mermaid
flowchart LR
    A["1. 盘后找机会<br/>stock-hunter"] -->|"筛出标普 500 错杀重点档<br/>AI 联网排雷写回留底"| B["2. 买前排雷与精算"]
    B --> C["event-calendar<br/>排查未来两周与合约存续期<br/>FOMC / CPI / 财报 / 除息撞车"]
    B --> D["option-analyzer<br/>实查期权盘口与 Greeks<br/>反推真实 IV 与压降情景矩阵"]
    C --> E["3. 自主决策与记录<br/>由人决定买不买、买多少"]
    D --> E
    E -->|"成交后入账并锁死原定计划"| F["4. 纪律复盘<br/>trade-journal<br/>分币种统计 · 守纪律 vs 破戒照妖镜"]
    F -.->|"沉淀真实教训，持续优化决策"| A
```

### 各技能亮点速览

- **1. 股票猎手（`stock-hunter`）**
  - 两档聚焦推送（重点档逐只细查、参考档一行带过），普跌日自动限额提醒，休市静默；
  - 自动附带趋势背景（突然跌 / 长期走弱）、4 维情绪面（大盘与 VIX、11 大行业板块对比、相对跌幅初判、分析师看多家数月度变化）与季报实际/预期；
  - 规则全部集中于唯一文件 [`rules.json`](skills/stock-hunter/rules.json)（文档不硬编码阈值，运行 `hunter.py rules` 随时查看完整中文规则），支持按发现月与到期结算月复盘战绩，并内置通用定时播报模板 [`examples/daily-scan-cron.md`](skills/stock-hunter/examples/daily-scan-cron.md)。
- **2. 期权实数与情景计算器（`option-analyzer`）**
  - **时间错配自动校正**：盘前/盘后或免费期权链有延迟时，严格用「期权链锚定正股价 + 双边有效中价」反推真实基线 IV，再代入当前实时正股价重定价，绝不拿盘前价硬套昨日收盘权利金；
  - 自动识别单边缺价（`ONE_SIDED_QUOTE`）、买卖倒挂（`CROSSED_QUOTE`）、宽价差磨损（`WIDE_SPREAD`）与临近到期时间损耗风险；
  - 同时输出 **正股 × 持有天数** 与 **正股 × IV 压降（事件落地压力测试）** 两张精确矩阵，清晰暴露“正股小涨但事件后 IV 回落反亏钱”的隐性风险，支持纯离线沙盘推演。
- **3. 持仓与宏观事件日历防撞车（`event-calendar`）**
  - 美联储官网 FOMC 黄金锚点 + 周末空档双自校准，自动修复公开接口日期偏移与夏令时 1 小时偏差，多线程并发提速 4 倍以上；
  - 专设 `check-window <TICKER> --expiry YYYY-MM-DD` 期权存续期全排雷命令，三态标记（是 / 否 / 未知）绝不把缺钥匙或截断伪装成“无事件”，对存续期超 30 天未官宣财报主动提醒留意季度财报窗口。
- **4. 个人自由交易复盘账本（`trade-journal`）**
  - 开仓强制填写买入核心逻辑与具体认错线（`initial_plan` 写死永不覆盖），期权自动锁死保本价（带 `>=`/`<=` 盈利方向）与目标权利金；
  - 移动加权成本法支持分批建仓与分批止盈，开仓手续费按每次减仓比例精确摊销，日期严格单调防乱序录单；
  - 文件锁 + 原子落盘 + 原子滚动备份（`.bak`），隐私文件权限收敛 `0o600`，严格禁止把个人交易数据写进技能产品目录内部。

---

## 四、3 步极速上手

### 方式 A：交给任意 AI 助手直接使用（推荐）

只要你的 AI 助手能读文件和执行命令行，直接将 `skills/` 下你需要的技能文件夹（或全部 4 个）放入助手的技能目录，对助手说：

> 「请先阅读各技能目录下的 `SKILL.md`，帮我跑一次环境自检。」

每个技能的 `SKILL.md` 都写清了触发场景、命令参数、退出码与防错红线，助手读取即可规范调用。

### 方式 B：命令行直接体验（零第三方依赖）

前提：安装 **Python 3.9+**（无需 `pip install` 任何包）。

```bash
# 1. 克隆仓库
git clone https://github.com/Rskyss/Hstack.git
cd Hstack

# 2. 一键跑通 4 个技能的离线自检（免钥匙即可体验核心能力）
python3 -B skills/stock-hunter/scripts/hunter.py selfcheck
python3 -B skills/option-analyzer/scripts/option_analyzer.py selfcheck --online
python3 -B skills/event-calendar/scripts/event_calendar.py selfcheck --online
python3 -B skills/trade-journal/scripts/trade_journal.py selfcheck

# 3. 试试无需任何 API 钥匙即可运行的核心命令
python3 -B skills/stock-hunter/scripts/hunter.py rules
python3 -B skills/option-analyzer/scripts/option_analyzer.py chain AAPL --window 4
python3 -B skills/event-calendar/scripts/event_calendar.py macro --days 14
```

### 可选环境变量（全套数据源均可免费个人注册）

所有运行状态与个人数据默认隔离在用户主目录下（绝不写入产品目录）；API 钥匙仅从环境变量读取，绝不写入任何文件或日志。

| 环境变量 | 适用技能 | 是否必填 | 作用说明 |
|---|---|---|---|
| `STOCK_HUNTER_HOME` | `stock-hunter` | 选填 | 猎手运行数据、行情与战绩台账目录（默认 `~/.stock-hunter/`） |
| `TRADE_JOURNAL_HOME` | `trade-journal` | 选填 | 个人自由交易复盘账本目录（默认 `~/.trade-journal/`） |
| `FINNHUB_API_KEY` | `stock-hunter` / `event-calendar` | 推荐 | 季报每股利润实际/预期、分析师变化与个股财报日历（[finnhub.io](https://finnhub.io/) 免费注册）；不配也能运行，对应项诚实标「未配置」 |
| `MASSIVE_API_KEY` | `stock-hunter` / `event-calendar` | 推荐 | Yahoo 限流时的备用日线行情源与个股除息日查询（[massive.com](https://massive.com/) 免费注册）；不配亦可降级运行 |

---

## 五、核心命令速查

全部 4 个工具遵循统一的 CLI 规范与退出码语义（`0` 成功 · `2` 数据源/存储不可用 · `3` 参数或口径错误），并全面支持 `--json` 结构化输出。

### 1. `stock-hunter`（股票猎手）
- `python3 scripts/hunter.py rules` — 查看 `rules.json` 生效的全部中文选股规则
- `python3 scripts/hunter.py update` — 增量更新标普 500 名单、日线与战绩快照
- `python3 scripts/hunter.py scan` — 盘后两档扫描、四维情绪与财报补全
- `python3 scripts/hunter.py check <TICKER>` — 单只股票体检（支持标普外，标注仅供参考）
- `python3 scripts/hunter.py verdict <TICKER> --date <YYYY-MM-DD> --type ... --decision keep|defer|exclude --reason "..."` — 写回三档排雷留底
- `python3 scripts/hunter.py recent [--days N]` / `track [--settled-month YYYY-MM]` / `backtest [--years N]`

### 2. `option-analyzer`（期权精算师）
- `python3 scripts/option_analyzer.py chain <TICKER> [--expiry YYYY-MM-DD] [--window 6]` — 查可用到期区间与平值附近期权盘口
- `python3 scripts/option_analyzer.py quote <TICKER> --expiry YYYY-MM-DD --strike <K> --type call|put` — 查实数、反推精确 IV、核对官方 Greeks 与盘前重定价
- `python3 scripts/option_analyzer.py scenario <TICKER> --expiry YYYY-MM-DD --strike <K> --type call|put [--target-gain 0.80] [--budget <USD>]` — 输出保本线、止盈反解与时间/IV 压降双矩阵（支持 `--offline` 离线沙盘）

### 3. `event-calendar`（事件防撞车）
- `python3 scripts/event_calendar.py upcoming --tickers AAPL,MSFT --days 14` — 未来两周持仓与美国宏观事件防撞车体检
- `python3 scripts/event_calendar.py check-window <TICKER> --expiry YYYY-MM-DD` — 排查期权存续期内全部财报、除息与 FOMC/宏观地雷
- `python3 scripts/event_calendar.py macro --days 14 [--include-medium]` — 纯宏观高影响事件周历（免钥匙）

### 4. `trade-journal`（交易复盘账本）
- `python3 scripts/trade_journal.py open <TICKER> --asset stock|call|put --qty <N> --price <P> --thesis "..." --invalidation "..." [--expiry ... --strike ... --target-gain 0.80] [--backfill]` — 开仓入账并锁死原定计划
- `python3 scripts/trade_journal.py add|trim <ID> --qty <N> --price <P>` — 分批加仓 / 部分止盈减仓
- `python3 scripts/trade_journal.py close <ID> --price <P> --reason target_hit|stop_loss|thesis_changed|early_panic|held_past_stop|expired_worthless --followed-plan yes|no --lesson "..."` — 清仓结案并强制复盘
- `python3 scripts/trade_journal.py list|show|note|void|stats|export` — 持仓查看、追加笔记、软作废误录单、分币种「守纪律 vs 破戒」统计与原子导出

---

## 六、项目结构

```text
Hstack/
├─ README.md                                  # 套件总览、更新日志与快速上手
├─ LICENSE                                    # MIT 开源许可
└─ skills/                                    # 4 个独立零依赖 Agent 技能（任选即装即用）
   ├─ stock-hunter/                           # 1. 标普 500 错杀波段筛选、排雷与战绩（247 项测试）
   │  ├─ SKILL.md
   │  ├─ rules.json                           # 唯一规则配置文件
   │  ├─ examples/daily-scan-cron.md          # 通用定时播报接入模板
   │  ├─ scripts/
   │  └─ tests/
   ├─ option-analyzer/                        # 2. 期权实数拉取、IV 反推与情景矩阵（18 项测试）
   │  ├─ SKILL.md
   │  ├─ scripts/
   │  └─ tests/
   ├─ event-calendar/                         # 3. 持仓与宏观事件日历防撞车（13 项测试）
   │  ├─ SKILL.md
   │  ├─ scripts/
   │  └─ tests/
   └─ trade-journal/                          # 4. 个人自由交易复盘账本（11 项测试）
      ├─ SKILL.md
      ├─ scripts/
      └─ tests/
```

---

## 七、质量保障与安全红线

### 一键运行全套 289 项离线单元测试

全部测试均采用离线构造数据与模拟响应，不联网、不产生 `__pycache__` 缓存，数秒跑完：

```bash
python3 -B -m unittest discover -s skills/stock-hunter/tests
python3 -B -m unittest discover -s skills/option-analyzer/tests
python3 -B -m unittest discover -s skills/event-calendar/tests
python3 -B -m unittest discover -s skills/trade-journal/tests
```

### 全套件内建的五条安全与专业红线

1. **绝不给买卖建议、绝不代客下单**：全套工具纯只读分析与本地复盘，不接入任何券商下单接口。
2. **数分虚实、绝不编数**：实查市场数据与理论模型推算严格分开标明；查不到、未配置或未到期的字段一律如实返回空值与中文说明。
3. **规则单一来源、计划写死防改口**：选股门槛集中存放在 `stock-hunter/rules.json`，自由交易开仓逻辑与认错线落盘即锁定，禁止事后修改。
4. **分币种隔离、补录隔离**：多币种盈亏永不混加；历史补录单默认与实时记录分开统计，不污染真实纪律遵守率。
5. **隐私与目录纯净**：所有运行行情、台账、账本均强制隔离在外部状态目录；API 钥匙只走运行环境变量、绝不落盘或打印。

---

## 八、开源许可与免责声明

- 本项目采用 [MIT License](LICENSE) 开源。
- 涉及的免费公开数据源（Yahoo Finance、Wikipedia、Nasdaq、Federal Reserve、Finnhub、Massive）均须遵守各服务商的使用条款，仅限个人学习与研究用途。
- **风险提示**：历史回测存在幸存者偏差，理论定价模型（Black-Scholes）不代表实际成交价，预定日历不含突发政策与临时公告。**本项目全部工具输出仅为数据整理与情景测算，不构成任何投资或买卖建议。**
