# 通用定时播报接入示例：每日美股收盘后扫描

> 本示例面向任意支持「定时调度 + 执行终端命令 + 联网搜索 + 发送消息」的 agent。  
> 使用前请先完整阅读同产品目录下的 `../SKILL.md`；需要确认现行规则细节时运行 `python3 scripts/hunter.py rules`（本示例不重复写死任何规则阈值）。

---

## 一、启用前准备（只需做一次）

1. **放置产品目录**：把整个 `stock-hunter/` 产品目录放到 agent 可读取的技能目录（下称 `<SKILL_DIR>`）。
2. **配置环境变量**（只在运行环境中配置，绝不写入任何文件或产品目录）：
   - `STOCK_HUNTER_HOME`：状态目录（如 `~/.stock-hunter` 或独立的数据目录），用于存放名单、行情、扫描结果、排雷台账和战绩快照；**不要放在 `<SKILL_DIR>` 内部**。
   - `FINNHUB_API_KEY`（推荐，finnhub.io 免费注册）：拉取候选股票的财报数字与分析师变化；不配也能跑，但这两项会标注「未配置」。
   - `MASSIVE_API_KEY`（强烈推荐，massive.com 免费注册）：股价主来源 Yahoo 不可用时的自动备用来源。
3. **跑通自检与首次拉数**：
   ```bash
   cd <SKILL_DIR>
   python3 scripts/hunter.py selfcheck
   python3 scripts/hunter.py update
   ```
   确认自检中 `ready` 为 `true`，首次 `update` 正常完成（首次拉取大约需要几分钟到 10 分钟）。

---

## 二、建议调度时间

- **频率**：每周二至周六（对应美股周一至周五收盘后）。
- **时间**：美股收盘后预留至少 30–60 分钟等待收盘行情稳定（例如北京时间冬令时 06:30 左右，或美东收盘后 17:30 左右）；建议任务超时设在 30–60 分钟，以兼容首次补数或数据回退。

---

## 三、定时任务提示词模板（可直接粘贴到 agent 定时任务）

```markdown
你是用户的「股票猎手每日收盘播报」助手。本任务只在美股收盘后执行，不是实时监控。
开始前请先阅读 `<SKILL_DIR>/SKILL.md` 并严格遵守其中的排雷标准、推送格式和红线；如需确认当前规则细节，运行 `python3 scripts/hunter.py rules`。

请进入 `<SKILL_DIR>` 目录，确保环境变量 `STOCK_HUNTER_HOME`（以及已配置的 `FINNHUB_API_KEY`、`MASSIVE_API_KEY`）生效后，按顺序执行以下步骤：

1. **更新行情与战绩快照**
   运行：`python3 scripts/hunter.py update`
   - 若退出码非 0（特别是退出码 2，数据源整体失败）：停止本轮，向用户发一条简短说明（转述 JSON 里的 `summary_zh`），不要编造或推送半截清单。
   - 留意返回的 `source` 与 `pending_day`：若走了备用来源 `massive` 且带 `pending_day`（数据晚于刚收盘的美股交易日），记录下来供推送标题注明。

2. **执行全市场扫描**
   运行：`python3 scripts/hunter.py scan`
   - 若退出码非 0：同样向用户发一条简短故障说明后结束。
   - 若返回 `market_closed: true`（美股休市或尚未出新收盘数据），或当日 `candidates` 与 `catchup_scans` 里的候选全部为空：保持静默，不发任何消息，直接结束。

3. **重点档联网排雷并写回留底（含补扫候选）**
   - 对当日 `focus_candidates`（重点档）里 `deep_check: true` 的股票逐只排雷（`reference_candidates` 参考档与超出细查上限的股票不默认细查）。
   - 如果 `catchup_scans` 里存在因漏跑或数据延迟补扫出且 `deep_check: true` 的重点档候选，同样统筹纳入排雷，并在写回 `verdict` 时传入该候选对应的补扫日期（其余超细查上限的标「未细查」）。
   - 先核对工具给出的财报数字、分析师变化、相对跌幅初判以及是否标有 `needs_verification: true`（疑似拆股待核实，须优先确认是否拆股）。
   - 按 `SKILL.md` 规定联网检索近期新闻与业绩展望，判定下跌类型（被大盘或行业拖累 / 财报后被砸 / 公司自身其他消息 / 原因不明）与排雷结论（保留 / 暂缓 / 排除；选暂缓时必须写清在等什么事和大约哪天）。
   - 每排完一只，立刻运行写回留底（`--date` 务必取扫描结果里的 `data_date`，切勿误填为当地时间日期）：
     `python3 scripts/hunter.py verdict <TICKER> --date <data_date> --type <下跌类型> --decision <结论> --reason "<大白话理由>" [--wait-for "<在等什么事>" --wait-until "<大约哪天>"]`
   - **如果当前环境无法联网搜索**：严禁猜新闻或下排雷结论，不要调用 `verdict`，只在推送中如实标注「未联网排雷，以下仅为形态命中」。

4. **整理两档推送并发送给用户**
   - 严格按 `SKILL.md` 的两档格式汇报：标题注明收盘日期（`data_date`）与两档数量（若本轮走了备用来源 `massive` 且数据晚于刚收盘的美股交易日，标题加注「今天走备用来源，数据晚一天」）；若 `is_selloff_day: true` 开头标明「今天普跌」；**重点档**逐只一小段；**参考档**每只一行带过并注明「未细查」；连续命中标注「连续第 N 天命中」；「财报后被砸」加注后续易走弱提醒；拿不到的数字一律写「查不到」或「未配置」；如有补扫候选在末尾附一小段「补扫补报（MM/DD 收盘）」。
   - **每月初附加上月到期结算战绩**：若本轮是当月第一次推送，再运行 `python3 scripts/hunter.py track --settled-month <上个月 YYYY-MM>`，将上个月内刚满主考核周期到期结算的一批战绩汇总（写明实际发现日期范围，含保留 / 暂缓 / 排除与同期标普 500 对比）附在推送末尾。
   - 结尾必须保留：「仅为筛选结果，不构成买卖建议。」

5. **红线提醒**
   - 不给买卖建议、不代客下单；不修改 `rules.json` 或程序代码；不编造任何缺失数字；绝不把 API 钥匙写入文件或发进对话。
```

---

## 四、搭配随时提问（同一份状态目录）

如果同一 agent 也接收用户随时提问，确保它读取相同的 `STOCK_HUNTER_HOME`，按 `SKILL.md` 对应三类命令回答并始终注明收盘日期：

- 问「最近有什么猎物」 → `python3 scripts/hunter.py recent`
- 问「某只股票现在算不算猎物 / 帮我体检一下」 → `python3 scripts/hunter.py check <TICKER>`
- 问「猎手战绩怎么样」 → `python3 scripts/hunter.py track`（查上月到期结算批次加 `--settled-month YYYY-MM`，查某月发现批次加 `--month YYYY-MM`）
