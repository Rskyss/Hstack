---
name: trade-journal
description: 个人自由交易复盘账本。当用户记录自己主观开仓、加仓、部分止盈、平仓结案、追加复盘笔记、补录历史成交单，或查看正股/期权分币种胜率、盈亏比及「守纪律 vs 破戒」对照复盘统计时调用。纯 Python 标准库，零外部依赖，数据独立存储在 TRADE_JOURNAL_HOME。
---

# 个人自由交易复盘账本（trade-journal）

## 什么时候必须调用本工具
- 用户告知刚买了某只股票或期权、加仓/减仓/平仓了某张单，需要入账留痕与锁死原定计划时；
- 用户希望复盘自己一段时间内的真实交易胜率、盈亏分布，或对照「按计划操作 vs 情绪破戒」分别赚亏了多少钱时；
- 用户提供历史成交单原文要求补录留档时（务必加 `--backfill` 标记，不污染实时纪律统计）。

## 状态目录与隐私红线
- 数据目录通过环境变量 `TRADE_JOURNAL_HOME` 或 `--home <目录>` 指定（未指定时默认 `~/.trade-journal/`）。
- **绝不把账本数据或导出文件写进本技能目录内部**（工具内置安全拦截并收敛目录/文件权限）；同步或分享技能时只传技能代码，严禁外传状态目录。
- 本工具纯记录与复盘，**绝不连接任何交易下单接口**。

## 常用命令（在本技能目录内执行，`--home` 与 `--json` 放在子命令前或后均可）

1. **新开仓（写死买入逻辑、认错线与期权保本/止盈锚点）**
   ```bash
   python3 scripts/trade_journal.py open <TICKER> --asset stock|call|put --qty <数量> --price <成交价> \
     --thesis "<买入核心逻辑>" --invalidation "<具体认错价位或证伪事件>" \
     [--currency USD|HKD|CNY] [--direction long|short] [--date YYYY-MM-DD] [--fee 0] \
     [--expiry YYYY-MM-DD --strike <行权价>] [--breakeven-spot <保本价>] \
     [--target-rule "<止盈规则>"] [--target-gain 0.80 | --target-premium <目标价>] \
     [--tags "标签1,标签2"] [--backfill] [--backfill-source "<来源>"] [--json]
   ```
2. **分批加仓 / 部分止盈减仓**
   ```bash
   python3 scripts/trade_journal.py add <TRADE_ID> --qty <数量> --price <价格> [--date YYYY-MM-DD] [--fee 0] [--note "<说明>"]
   python3 scripts/trade_journal.py trim <TRADE_ID> --qty <数量> --price <价格> [--date YYYY-MM-DD] [--fee 0] [--note "<说明>"]
   ```
3. **清仓结案与强制复盘**
   ```bash
   python3 scripts/trade_journal.py close <TRADE_ID> --price <平仓价> \
     --reason target_hit|stop_loss|thesis_changed|early_panic|held_past_stop|expired_worthless \
     --followed-plan yes|no --lesson "<一句话复盘教训>" [--date YYYY-MM-DD] [--fee 0]
   ```
4. **查看持仓 / 单笔详情 / 追加复盘笔记 / 软作废误录单**
   ```bash
   python3 scripts/trade_journal.py list [--status open|closed|void|all] [--asset stock|option|all] [--ticker <代码>] [--scope live|backfill|all]
   python3 scripts/trade_journal.py show <TRADE_ID>
   python3 scripts/trade_journal.py note <TRADE_ID> --text "<笔记内容>" [--date YYYY-MM-DD]
   python3 scripts/trade_journal.py void <TRADE_ID> --reason "<误录原因>"
   ```
5. **复盘体检统计（「守纪律 vs 破戒」对照 + 严格分币种 + 补录隔离）**
   ```bash
   python3 scripts/trade_journal.py stats [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--scope split|live|backfill|all]
   ```
6. **原子备份导出与隔离自检**
   ```bash
   python3 scripts/trade_journal.py export --output /path/to/backup.json [--force]
   python3 scripts/trade_journal.py selfcheck [--json]
   ```

## 核心纪律、财务口径与退出码
- **开仓即锁死 & 时间线单调**：`initial_plan`（逻辑、认错线、保本价、目标价）一经写入永不可覆写；`add`/`trim`/`close` 日期必须单调不减（如漏录中间仓位应先 `void` 后按顺序重录）；`note` 可记录开仓前调研或结案后事后复盘。
- **精准摊销与多空方向**：开仓手续费按每次减仓/平仓比例摊入已实现盈亏，避免部分平仓收益率扭曲；做空（`short`）收益率按开仓名义本金/权利金口径计算；`--target-gain` 与 `--target-premium` 互斥。
- **严禁混币与污染**：USD / HKD / CNY 严格分币种汇总；`--backfill` 历史补录单默认与实时记录分桶统计，且补录须严格依据用户提供的成交记录原文，不得估算编造价格。
- **退出码**：`0` 正常成功；`2` 账本文件损坏/结构缺失/读写失败/自检失败；`3` 参数错误、交易不存在、缺少必填逻辑/认错线/教训或日期/数量非法。

## 声明
本工具仅用于个人交易留痕与纪律复盘统计，不构成任何买卖建议。
