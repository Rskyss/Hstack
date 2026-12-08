<div align="center">

# Hstack · 美股投资 Agent 技能套件

**从「错杀选股 → 期权精算 → 事件防撞车 → 交易复盘 → 高阶双脑推演」的全闭环 AI 投资工具箱 · 零依赖独立 Agent Skills**

[![Version](https://img.shields.io/badge/Release-v2.1%20Active%20Development-2563EB?style=flat-square)](#最新更新动态changelog)
[![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/Dependencies-Zero%20(Stdlib%20Only)-2EA44F?style=flat-square)](#四快速上手与详细配置指南)
[![Tests](https://img.shields.io/badge/Tests-308%20Offline%20Passing-2EA44F?style=flat-square)](#八质量保障与安全红线)
[![Agent Skills](https://img.shields.io/badge/Format-5%20SKILL.md%20Modules-7C3AED?style=flat-square)](#二五大核心技能一览)
[![License](https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square)](LICENSE)

*让前线 AI 助手做「决策管家」，把高频、高精度、绝不能心算漂移的数据与账本交给确定性仪器，遇到硬骨头再按需唤醒「只读沙盒二线高阶推理师 + Tavily 一手财经搜索」——开箱即用，零第三方依赖，全程只读不下单。*

[最新更新](#最新更新动态changelog) · [为什么做 Hstack](#一为什么需要-hstack) · [五大核心技能](#二五大核心技能一览) · [双脑协作工作流](#三五大技能如何联动双脑架构) · [快速上手与配置](#四快速上手与详细配置指南) · [首席推理师专配](#五deep-analyst-首席推理师详细说明与配置指南) · [命令速查](#六核心命令速查) · [质量与红线](#八质量保障与安全红线)

</div>

> [!IMPORTANT]
> **持续迭代中 · 纯研究与复盘工具 · 非投资建议**  
> 本项目正在持续更新演进。全部 5 个技能均**不提供买卖指令、不连接实盘交易接口、不代客下单**。所有数据核对、情景测算、事件预警、复盘统计与深度推演仅作投资研究与纪律管理参考，买不买、买多少始终由人自行决定。

---

## 最新更新动态（Changelog）

> 项目已演进为 **覆盖「选股 → 期权精算 → 事件防撞车 → 交易复盘 → 高阶二线推理与 Tavily 财经检索」的完整 5 技能套件**，持续更新中。

- **2026-12-08 · `v2.1` 新增第 5 大核心技能 [`deep-analyst`](skills/deep-analyst/SKILL.md)（AI 首席投研推理师 · AGY + Tavily 双引擎，离线测试扩充至 308 项）**
  - ✨ **Tavily 一手财经检索（`search`）**：纯 Python 标准库直连 Tavily REST API，精准过滤低质内容农场、限定近 1–7 天财经新闻窗口，1–3 秒返回干净正文摘要，不消耗高阶推理模型额度。
  - ✨ **二线高阶模型按需推演（`analyze`）**：通过无头模式调用本机 Antigravity CLI（`agy`）高阶推理模型（默认 `gemini-4-neon-high`，支持自定义配置），内置 4 套专业投研框架：`debunk`（急跌排雷深审）、`devils-advocate`（重仓/期权红蓝对抗魔鬼代言人）、`earnings`（财报与突发公告因果拆解）与 `general`（宏观/盘前/多空分歧推演）。
  - ✨ **双路联网自动协同**：配置 `TAVILY_API_KEY` 时先经 REST API 秒抓新闻喂给推理师（更快更稳）；未配 Key 或遇限流时，`--web auto` 自动平滑回退交由本机 AGY 已启用的只读 `tavily` MCP 核查。
  - 🛡️ **工业级四重只读硬隔离**：自动绕开强制 `--dangerously-skip-permissions` 包装脚本直连安全真身；空临时沙盒目录 + 会话级 `--settings` 硬拦截终端命令、文件写改工具、子代理及全部非 `tavily` 外部 MCP；每轮生成随机防注入边界标签并全量脱敏密钥；支持双层硬超时与 `stats` 调用额度看板。
- **2026-12-08 · `v2.0` 架构大升级（新增 3 大核心技能，离线测试 289 项）**
  - ✨ **新增 [`option-analyzer`](skills/option-analyzer/SKILL.md)（期权实数拉取与三维情景计算器）**：免费 Nasdaq 期权链与官方希腊字母接口、本地 Black-Scholes 反推真实 IV、盘前/延迟时间错配自动重定价、保本线与止盈反解、时间衰减（Theta）与事件后 IV 压降双矩阵。
  - ✨ **新增 [`event-calendar`](skills/event-calendar/SKILL.md)（美股持仓与宏观事件日历防撞车工具）**：免费聚合美联储 FOMC（含点阵图 SEP）、Nasdaq 宏观日历（日期偏移与夏令时双自校准 + 并发提速）、Finnhub 财报与 Massive 除息日，双时区换算与密集二元事件撞车警报。
  - ✨ **新增 [`trade-journal`](skills/trade-journal/SKILL.md)（个人自由交易复盘账本）**：开仓锁死买入逻辑/认错线/保本与目标价（防“马后炮”）、分批加减仓与按比例手续费摊销、USD/HKD/CNY 严格分币种隔离、历史补录隔离与「守纪律 vs 破戒」照妖镜。
- **2026-12-08 · `v1.1` `stock-hunter` 23/5 跨日修复**
  - 🔧 修复美股 23/5 延长交易下备用数据源 Massive 盘后收盘时间戳归属 UTC 次日导致的日期错位问题，并增加错日熔断与单只日期递增校验。
- **2026-12-07 · `v1.0` 首个开源版本发布**
  - 🎉 发布独立 Agent Skill [`stock-hunter`](skills/stock-hunter/SKILL.md)（标普 500 盘后错杀波段筛选、四维情绪面、三档排雷留底与到期战绩对账）。

---

## 一、为什么需要 Hstack？

把投资分析直接交给通用聊天 AI 时，常会遇到五个绕不开的硬伤：

1. **心算容易漂移**：大模型擅长读新闻和理逻辑，但自己算涨跌幅、期权保本线、隐含波动率（IV）和事件压降很容易凭感觉拍脑袋，误差动辄 10% 以上。
2. **遗漏致命二元事件**：买期权或加仓前靠手工搜日历，经常漏掉几天后的美联储利率决议、CPI、财报或除息日，一脚踩进波动率剧震陷阱。
3. **选股没有统一标尺**：每天盯不过来 500 只标普成分股，每次筛选口径容易漂移，也没有历史留底检验策略真实胜率。
4. **事后“马后炮”难成长**：交易赚了靠运气还是靠纪律？亏钱是因为看错公司还是破了认错线硬扛？没有锁死开仓计划的账本，很难复盘迭代。
5. **单一模型惯性 + 搜索噪声**：普通网页搜索充斥旧闻和软文，且单一对话里的 AI 容易顺着情绪附和，缺乏独立的「二线唱反调专家」来把关纠偏。

**Hstack 的设计哲学是「前线管家 + 确定性仪器 + 二线高阶推理脑」**：前线助手日常秒答、用 4 个确定性工具把账和日历算准；遇到硬骨头时，再把实数打包交给只读沙盒里的 `deep-analyst`（AGY 高阶推理 + Tavily 财经检索）做独立深度排雷与唱反调复核。

---

## 二、五大核心技能一览

每个技能均可**单独拿走使用**，也可**组合联动**接入任意支持命令行的 AI 助手：

| 技能目录 | 中文名称 | 核心定位与解决的问题 | 依赖与密钥 | 离线单测 |
|---|---|---|---|---|
| [`skills/stock-hunter/`](skills/stock-hunter/SKILL.md) | **股票猎手** | 美股标普 500 盘后「好公司被错杀」波段筛选、四维情绪与财报体检、三档新闻排雷留底与到期战绩对账 | 纯标准库；Yahoo 免费免钥匙，Finnhub / Massive 选配 | **247 项** |
| [`skills/option-analyzer/`](skills/option-analyzer/SKILL.md) | **期权精算师** | 实查期权真实买卖盘口与官方 Greeks，精确反推真实 IV、盘前重定价、保本线、止盈所需正股价与事件后 IV 压降矩阵 | 纯标准库；Nasdaq 免费免钥匙，零付费 | **18 项** |
| [`skills/event-calendar/`](skills/event-calendar/SKILL.md) | **事件防撞车** | 聚合美联储 FOMC（含点阵图）、CPI/非农/PCE/PPI/GDP/零售、持仓财报与除息日（美东/北京双时区），自动标红撞车窗口 | 纯标准库；FOMC / Nasdaq 免钥匙，Finnhub / Massive 选配 | **13 项** |
| [`skills/trade-journal/`](skills/trade-journal/SKILL.md) | **交易复盘账本** | 正股/期权全生命周期记账，开仓锁死逻辑/认错线/止盈锚点，分币种不混加、隔离补录，对比「守纪律 vs 破戒」盈亏 | 纯标准库；纯本地离线零密钥 | **11 项** |
| [`skills/deep-analyst/`](skills/deep-analyst/SKILL.md) | **首席投研推理师** | Tavily 一手财经快搜 + 只读沙盒调用本机 AGY 高阶模型，提供急跌深度排雷、期权/重仓魔鬼代言人红蓝对抗与财报/宏观因果拆解 | 纯标准库；本机 `agy` CLI（登录账号），`TAVILY_API_KEY` 或 AGY `tavily` MCP 二选一 | **19 项** |

---

## 三、五大技能如何联动？（双脑架构）

```mermaid
flowchart LR
    A["1. 盘后找机会<br/>stock-hunter"] -->|"筛出标普 500 错杀重点档"| B["2. 买前量化精算与排雷"]
    B --> C["event-calendar<br/>排查未来两周与合约存续期<br/>FOMC / CPI / 财报 / 除息撞车"]
    B --> D["option-analyzer<br/>实查期权盘口与 Greeks<br/>反推真实 IV 与压降情景矩阵"]
    C --> G["3. 按需唤醒二线高阶推理脑<br/>deep-analyst (AGY + Tavily)<br/>重点档深审 · 魔鬼代言人唱反调"]
    D --> G
    G --> E["4. 自主决策<br/>由人决定买不买、买多少"]
    E -->|"成交后入账并锁死原定计划"| F["5. 纪律复盘<br/>trade-journal<br/>分币种统计 · 守纪律 vs 破戒照妖镜"]
    F -.->|"沉淀真实教训，持续优化决策"| A
```

### 各技能亮点速览

- **1. 股票猎手（`stock-hunter`）**
  - 两档聚焦推送（重点档逐只细查、参考档一行带过），普跌日自动限额提醒，休市静默；
  - 自动附带趋势背景（突然跌 / 长期走弱）、4 维情绪面与季报实际/预期；
  - 规则全部集中于唯一文件 [`rules.json`](skills/stock-hunter/rules.json)（文档不硬编码阈值，运行 `hunter.py rules` 查看完整中文规则），支持按发现月与到期结算月复盘战绩，内置定时播报模板 [`examples/daily-scan-cron.md`](skills/stock-hunter/examples/daily-scan-cron.md)。
- **2. 期权实数与情景计算器（`option-analyzer`）**
  - **时间错配自动校正**：用「期权链锚定正股价 + 双边有效中价」反推真实基线 IV，再代入实时正股价重定价；
  - 自动预警单边缺价（`ONE_SIDED_QUOTE`）、买卖倒挂（`CROSSED_QUOTE`）、宽价差（`WIDE_SPREAD`）与临近到期风险；
  - 输出 **正股 × 持有天数** 与 **正股 × IV 压降** 双矩阵，支持 `--offline` 离线沙盘推演。
- **3. 持仓与宏观事件日历防撞车（`event-calendar`）**
  - 美联储官网 FOMC 黄金锚点 + 周末空档双校准，自动修正接口日期偏移与夏令时 1 小时偏差，多线程并发提速 4 倍以上；
  - `check-window <TICKER> --expiry YYYY-MM-DD` 覆盖期权存续期全排雷，三态标记（是 / 否 / 未知）绝不把缺钥匙伪装成“无事件”。
- **4. 个人自由交易复盘账本（`trade-journal`）**
  - 开仓强制锁死买入核心逻辑、认错线、保本价与止盈锚点（`initial_plan` 永不可覆写）；
  - 移动加权成本 + 开仓手续费按比例摊销、日期单调防乱序、文件锁 + 原子写 + 滚动 `.bak` 备份、权限 `0o600`。
- **5. AI 首席投研推理师（`deep-analyst`）**
  - **两档轻重分离**：`search` 直连 Tavily 1–3 秒抓一手新闻不烧推理额度；`analyze` 仅在重点排雷/期权红蓝对抗/重磅财报/点名复核时按需唤醒 AGY 高阶模型；
  - **强只读边界**：绕开危险免确认包装器直连 `agy-real`，每次在空临时沙盒通过 `--settings` 封锁命令执行、文件写改与全部非 `tavily` MCP，输出严格区分 `[已提供实数]`、`[联网查证]`、`[逻辑推演]`。

---

## 四、快速上手与详细配置指南

### 方式 A：交给任意 AI 助手直接使用（推荐）

只要你的 AI 助手能读文件和执行命令行，将 `skills/` 下需要的技能文件夹（或全部 5 个）放进助手的技能目录，对助手说：

> 「请先阅读各技能目录下的 `SKILL.md`，帮我跑一次环境自检。」

### 方式 B：命令行直接体验（零第三方依赖）

前提：安装 **Python 3.9+**（无需 `pip install` 任何 Python 第三方包）。

```bash
# 1. 克隆仓库
git clone https://github.com/Rskyss/Hstack.git
cd Hstack

# 2. 一键跑通全部 5 个技能的环境自检
python3 -B skills/stock-hunter/scripts/hunter.py selfcheck
python3 -B skills/option-analyzer/scripts/option_analyzer.py selfcheck --online
python3 -B skills/event-calendar/scripts/event_calendar.py selfcheck --online
python3 -B skills/trade-journal/scripts/trade_journal.py selfcheck
python3 -B skills/deep-analyst/scripts/deep_analyst.py selfcheck

# 3. 立即体验无需 API 钥匙即可运行的核心命令
python3 -B skills/stock-hunter/scripts/hunter.py rules
python3 -B skills/option-analyzer/scripts/option_analyzer.py chain AAPL --window 4
python3 -B skills/event-calendar/scripts/event_calendar.py macro --days 14
```

### 全套环境变量一览表

所有运行状态、账本与调用统计默认隔离在用户主目录下（**绝不写入技能目录**）；全部 API 钥匙仅通过运行环境变量注入，**绝不写入项目文件或日志**。

| 环境变量 | 适用技能 | 是否必填 | 作用说明 |
|---|---|---|---|
| `STOCK_HUNTER_HOME` | `stock-hunter` | 选填 | 猎手运行数据、行情与战绩台账目录（默认 `~/.stock-hunter/`） |
| `TRADE_JOURNAL_HOME` | `trade-journal` | 选填 | 个人自由交易复盘账本目录（默认 `~/.trade-journal/`） |
| `DEEP_ANALYST_HOME` | `deep-analyst` | 选填 | 首席推理师脱敏调用统计目录（默认 `~/.deep-analyst/`，不存持仓原文） |
| `FINNHUB_API_KEY` | `stock-hunter` / `event-calendar` | 推荐 | 季报每股利润实际/预期、分析师变化与个股财报日历（[finnhub.io](https://finnhub.io/) 免费注册） |
| `MASSIVE_API_KEY` | `stock-hunter` / `event-calendar` | 推荐 | Yahoo 限流时的备用日线行情源与个股除息日查询（[massive.com](https://massive.com/) 免费注册） |
| `TAVILY_API_KEY` | `deep-analyst` | 推荐 | 开启高速直连财经检索 `search` 与 `analyze` 前置抓新闻（[tavily.com](https://tavily.com/) 免费 1000 次/月） |
| `DEEP_ANALYST_MODEL` | `deep-analyst` | 选填 | 指定本机 AGY 使用的高阶推理模型（默认 `gemini-4-neon-high`，可用 `agy models` 查看） |
| `DEEP_ANALYST_AGY_BIN` | `deep-analyst` | 选填 | 手动指定本机 `agy-real` / `agy` 绝对路径（默认自动从净化 `PATH` 探测并绕开危险包装脚本） |

---

## 五、`deep-analyst` 首席推理师：详细说明与配置指南

`deep-analyst` 是 v2.1 的核心新增模块，用于在**已有前线 AI 助手**的基础上，挂载一台常驻主机上的 **Antigravity CLI（`agy`）高阶推理模型** 与 **Tavily 专业财经搜索引擎**，实现「前线管家 + 二线首席分析师」双脑协作。

### 1. 前置准备（约 3 分钟完成）

#### 步骤 1：在运行主机安装并登录 Antigravity CLI（`agy`）
1. 在长期运行的 Mac / Linux 主机上安装 Antigravity CLI（`agy`）。
2. 在终端执行一次 `agy` 完成账号登录，随后运行下方命令确认可用高阶模型：
   ```bash
   agy models
   ```
3. 默认模型为 `gemini-4-neon-high`；如果你的账号下模型名称不同，可在运行环境中配置 `DEEP_ANALYST_MODEL=<你看到的模型ID>`。

#### 步骤 2：配置 Tavily 实时财经检索（两种方案任选，推荐方案 A）

| 联网方案 | 怎么配置 | 优点 | 适用场景 |
|---|---|---|---|
| **方案 A：配置 `TAVILY_API_KEY`（推荐）** | 前往 [tavily.com](https://tavily.com/) 免费注册（每月 1000 次免费），在宿主机环境中导出 `export TAVILY_API_KEY="tvly-..."`（绝不写进仓库） | ① 解锁独立 `search` 命令（1–3 秒秒抓新闻，不调 AGY）；② `analyze` 前先预抓新闻再喂给模型，速度更快、结果更可控 | 所有需要高频查盘前/盘后财经新闻的用户 |
| **方案 B：启用 AGY `tavily` MCP** | 在本机 AGY 中启用 `tavily` MCP 服务器（`agy mcp list` 显示 `tavily ... enabled`） | 无需重复导出环境变量，`analyze --web auto` 检测到未配 API Key 时自动交由 AGY 内部按需调用只读 `tavily_search` | 已经在 AGY 里配置好 Tavily MCP 的主机 |

> **两种方案可并存**：`analyze --web auto`（默认）会优先走方案 A（更快），一旦 API 限流或 Key 失效会自动平滑降级到方案 B（AGY 内部只读 `tavily` MCP）。如只需离线纯逻辑推演，加 `--web off` 即可。

#### 步骤 3：一键环境体检与端到端连通验收

```bash
# 1. 只读体检（零费用：检查 Python、状态目录、agy 安全真身、目标模型、Tavily 与非 Tavily MCP 审计）
python3 -B skills/deep-analyst/scripts/deep_analyst.py selfcheck --json

# 2. 零外网预演（检查拼装好的只读 --settings 权限与防注入 Prompt，不发网络请求、不调 AGY）
python3 -B skills/deep-analyst/scripts/deep_analyst.py analyze \
  --mode devils-advocate --ticker AAPL --question "测试预演" --dry-run

# 3. 轻量在线连通验证（严格测试目标模型，耗极少量额度）
python3 -B skills/deep-analyst/scripts/deep_analyst.py selfcheck --online --json
```

当 `selfcheck` 输出 `"ready": true` 且退出码为 `0` 时，说明推理师已 100% 就绪。

### 2. 四种专属投研推理模式（`--mode`）

| 模式值 | 适用场景 | 推理师强制输出框架 |
|---|---|---|
| `debunk` | 股票猎手筛出重点急跌股后的深度排雷 | 一句话倾向（保留/暂缓/排除）→ 归因证据链 → 价值陷阱检验与证伪线 → 下一步验证锚点 |
| `devils-advocate` | 重仓调仓或买期权前的红蓝对抗 | 对手盘反方结论 → 三大致命风险盲区（估值/二元事件/IV 压降与双杀）→ 清晰认错线 → 保留理由与纪律前提 |
| `earnings` | 财报发布或突发监管/指引公告拆解 | 核心定性 → 关键增量拐点 → 预期差与定价充分度 → 未来 1–4 周核心观察指标 |
| `general` | 复杂宏观、盘前多空分歧或用户点名复核 | 头号核心矛盾 → 基准/偏弱/偏强三档情景剧本 → 头号黑天鹅证伪线 → 纪律边界 |

### 3. 给前线 AI 助手配置「分层省额度路由」（最佳实践）

不要让前线 AI 助手每次被问到股票都去调用 `deep-analyst`（既浪费 30 秒等待时间，也消耗高阶模型额度）。推荐在你的 AI 助手系统规则/记忆中写明：

1. **禁止调用 AGY 的场景**：日常问候、查股价、查持仓、算期权保本线、看事件日历、常规早报 → 由前线助手直接用前 4 个轻量工具秒回。
2. **随时可用 `search`**：需要抓近 1–7 天一手美股新闻时，直接跑 `deep_analyst.py search`（不调 AGY，1–3 秒返回）。
3. **仅在 4 类高价值场景调用 `analyze`**：重点档急跌深审（`debunk`）、期权/重仓红蓝对抗（`devils-advocate`）、重磅财报/突发公告（`earnings`）、或用户明确点名复核（`general`）。
4. **先喂实数再推演 + 优雅降级**：调用前先通过 `--context` 或 `--context-file` 传入前线工具算出的实数（收盘价、IV、保本线、近期事件）；若返回退出码 `2`（主机离线、登录过期或超时），前线助手必须如实告知“二线推理师暂不可用”，并由自身兜底回复，绝不编造推理师意见。

### 4. 四重只读安全边界与运维建议

- **绕开危险免确认脚本**：`agy_runner.py` 会主动识别强制附加 `--dangerously-skip-permissions` 的包装脚本，并自动直连同级安全真身 `agy-real`（找不到真身直接拒跑）；拒绝任意非 `agy`/`agy-real` 路径与全局可写二进制。
- **空沙盒 + 会话级硬权限封锁**：每次调用在独立 `0o700` 空临时目录运行并自动销毁；通过 `--settings` 强制 `allowNonWorkspaceAccess: false`，显式 `deny` 全部 `command(*)`、文件写改工具、子代理/定时与所有非 `tavily` MCP；仅在 `allow_mcp_search=True` 时放行只读 `tavily_search` 与 `tavily_extract`（已屏蔽重型爬虫 `tavily_crawl` / `tavily_map` / `tavily_research`）。**运维建议**：专用推理主机仍推荐坚持最小权限原则，仅挂载必需的只读 MCP。
- **防 Prompt 注入与敏感路径拦截**：每轮生成随机 12 位十六进制边界标签中和外部网页闭合标签，强制 `--disable-slash-commands`；`--context-file` 限制 256KB 上限并拦截 `.env`、`.ssh`、`.gemini`、`.aws`、`/etc` 等敏感路径；剥离宿主环境中的全部 API Key 环境变量；所有报错均先全量脱敏再截断。
- **双层硬超时与僵尸进程清理**：内置 `--print-timeout` + 外层进程组 `SIGTERM/SIGKILL` 清理，超时绝不死锁挂机；调用日志 `usage.jsonl` 仅记录脱敏耗时与 Token 统计，绝不写入持仓或问题原文。

---

## 六、核心命令速查

全部 5 个工具遵循统一的 CLI 规范与退出码语义（`0` 成功 · `2` 数据源/网络/外部服务或存储不可用 · `3` 参数或口径错误），并全面支持 `--json` 结构化输出。

### 1. `stock-hunter`（股票猎手）
- `python3 -B scripts/hunter.py rules` — 查看 `rules.json` 生效的全部中文选股规则
- `python3 -B scripts/hunter.py update` — 增量更新标普 500 名单、日线与战绩快照
- `python3 -B scripts/hunter.py scan` — 盘后两档扫描、四维情绪与财报补全
- `python3 -B scripts/hunter.py check <TICKER>` — 单只股票体检（支持标普外，标注仅供参考）
- `python3 -B scripts/hunter.py verdict <TICKER> --date <YYYY-MM-DD> --type ... --decision keep|defer|exclude --reason "..."` — 写回三档排雷留底
- `python3 -B scripts/hunter.py recent [--days N]` / `track [--settled-month YYYY-MM]` / `backtest [--years N]`

### 2. `option-analyzer`（期权精算师）
- `python3 -B scripts/option_analyzer.py chain <TICKER> [--expiry YYYY-MM-DD] [--window 6]` — 查可用到期区间与平值附近期权盘口
- `python3 -B scripts/option_analyzer.py quote <TICKER> --expiry YYYY-MM-DD --strike <K> --type call|put` — 查实数、反推精确 IV、核对官方 Greeks 与盘前重定价
- `python3 -B scripts/option_analyzer.py scenario <TICKER> --expiry YYYY-MM-DD --strike <K> --type call|put [--target-gain 0.80] [--budget <USD>]` — 输出保本线、止盈反解与时间/IV 压降双矩阵（支持 `--offline` 离线沙盘）

### 3. `event-calendar`（事件防撞车）
- `python3 -B scripts/event_calendar.py upcoming --tickers AAPL,MSFT --days 14` — 未来两周持仓与美国宏观事件防撞车体检
- `python3 -B scripts/event_calendar.py check-window <TICKER> --expiry YYYY-MM-DD` — 排查期权存续期内全部财报、除息与 FOMC/宏观地雷
- `python3 -B scripts/event_calendar.py macro --days 14 [--include-medium]` — 纯宏观高影响事件周历（免钥匙）

### 4. `trade-journal`（交易复盘账本）
- `python3 -B scripts/trade_journal.py open <TICKER> --asset stock|call|put --qty <N> --price <P> --thesis "..." --invalidation "..." [--expiry ... --strike ... --target-gain 0.80] [--backfill]` — 开仓入账并锁死原定计划
- `python3 -B scripts/trade_journal.py add|trim <ID> --qty <N> --price <P>` — 分批加仓 / 部分止盈减仓
- `python3 -B scripts/trade_journal.py close <ID> --price <P> --reason target_hit|stop_loss|thesis_changed|early_panic|held_past_stop|expired_worthless --followed-plan yes|no --lesson "..."` — 清仓结案并强制复盘
- `python3 -B scripts/trade_journal.py list|show|note|void|stats|export` — 持仓查看、追加笔记、软作废误录单、分币种「守纪律 vs 破戒」统计与原子导出

### 5. `deep-analyst`（首席投研推理师）
- `python3 -B scripts/deep_analyst.py selfcheck [--model <MODEL>] [--online] [--json]` — 检查 AGY 安全真身、目标模型、Tavily 能力与非 Tavily MCP 审计
- `python3 -B scripts/deep_analyst.py search "<QUERY>" [--topic news|general] [--days 7] [--max-results 6] [--depth basic|advanced] [--json]` — Tavily 财经新闻快搜（不调 AGY）
- `python3 -B scripts/deep_analyst.py analyze --mode debunk|devils-advocate|earnings|general [--ticker <TICKER>] --question "<问题>" [--context "<实数>" | --context-file <路径>] [--web auto|tavily|mcp|off] [--timeout 90] [--dry-run] [--json]` — 召唤只读沙盒 AGY 高阶推理师
- `python3 -B scripts/deep_analyst.py stats [--days 7] [--json]` — 查看近期 `analyze` 调用次数、成功率、耗时与 Token 消耗

---

## 七、项目结构

```text
Hstack/
├─ README.md                                  # 套件总览、更新日志、详细配置指南与命令速查
├─ LICENSE                                    # MIT 开源许可
└─ skills/                                    # 5 个独立零依赖 Agent 技能（任选即装即用）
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
   ├─ trade-journal/                          # 4. 个人自由交易复盘账本（11 项测试）
   │  ├─ SKILL.md
   │  ├─ scripts/
   │  └─ tests/
   └─ deep-analyst/                           # 5. AI 首席投研推理师 · AGY + Tavily 双引擎（19 项测试）
      ├─ SKILL.md
      ├─ scripts/
      └─ tests/
```

---

## 八、质量保障与安全红线

### 一键运行全套 308 项离线单元测试

全部测试均采用离线构造数据与模拟响应，不联网、不耗费推理额度、不产生 `__pycache__` 缓存，数秒跑完：

```bash
python3 -B -m unittest discover -s skills/stock-hunter/tests
python3 -B -m unittest discover -s skills/option-analyzer/tests
python3 -B -m unittest discover -s skills/event-calendar/tests
python3 -B -m unittest discover -s skills/trade-journal/tests
python3 -B -m unittest discover -s skills/deep-analyst/tests
```

### 全套件内建的五条安全与专业红线

1. **绝不给买卖建议、绝不代客下单**：全套工具纯只读分析与本地复盘，不接入任何券商下单接口；二线推理师额外施加会话级只读硬权限封锁。
2. **数分虚实、绝不编数**：实查市场数据、联网新闻证据与理论模型推演严格分开标明；查不到、未配置或未到期的字段一律如实返回空值与中文说明。
3. **规则单一来源、计划写死防改口**：选股门槛集中存放在 `stock-hunter/rules.json`，自由交易开仓逻辑与认错线落盘即锁定，禁止事后修改。
4. **分币种隔离、补录隔离**：多币种盈亏永不混加；历史补录单默认与实时记录分开统计，不污染真实纪律遵守率。
5. **隐私与目录纯净**：所有运行行情、台账、账本与推理统计日志均强制隔离在外部状态目录；API 钥匙只走运行环境变量、绝不落盘或打印。

---

## 九、开源许可与免责声明

- 本项目采用 [MIT License](LICENSE) 开源。
- 涉及的公开数据源与搜索服务（Yahoo Finance、Wikipedia、Nasdaq、Federal Reserve、Finnhub、Massive、Tavily）及本机 CLI 运行环境（Antigravity CLI）均须遵守各服务商的使用条款，仅限个人学习与研究用途。
- **风险提示**：历史回测存在幸存者偏差，理论定价模型（Black-Scholes）不代表实际成交价，预定日历不含突发政策与临时公告，AI 深度推演存在不确定性。**本项目全部工具输出仅为数据整理、情景测算与逻辑辅助，不构成任何投资或买卖建议。**
