---
name: option-analyzer
description: 美股期权实数拉取与三维情景计算器。当需要查询具体期权合约的真实买卖价/中价/成交量/持仓量/希腊字母、反推精确隐含波动率（IV）、测算盘前或延迟期权链重定价权利金、计算保本线、止盈所需正股价、时间衰减（Theta）矩阵或重大事件后 IV 压降压力测试时调用。纯 Python 标准库、零额外付费。
---

# 美股期权实数拉取与情景计算器（option-analyzer）

## 什么时候必须调用本工具
凡是与用户讨论具体美股期权合约（Call / Put）的报价、IV、保本线、盈亏比、止盈目标、盘前重定价或事件落地 IV 压降时，**先调用本工具取实数与精算矩阵，绝不靠心算估权利金、保本线或 IV**。

## 常用命令（在本技能目录内执行，全部子命令均支持 `--json`）

1. **查到期日与平值附近期权链**
   ```bash
   python3 scripts/option_analyzer.py chain <TICKER> [--expiry YYYY-MM-DD] [--type call|put|both] [--window 6] [--json]
   ```
2. **查单张合约实数、反推精确 IV 并核对官方希腊字母**
   ```bash
   python3 scripts/option_analyzer.py quote <TICKER> --expiry YYYY-MM-DD --strike <行权价> --type call|put [--json]
   ```
3. **生成完整三维情景精算（保本线 + 止盈反解 + 正股×时间 + 正股×IV压降）**
   ```bash
   python3 scripts/option_analyzer.py scenario <TICKER> --expiry YYYY-MM-DD --strike <行权价> --type call|put [--spot <假设正股价>] [--entry <计划/成本权利金>] [--iv 0.45] [--target-gain 0.80] [--budget <美元预算>] [--event-days 3] [--json]
   ```
4. **纯离线沙盘推演（自定义假设；`--dte` 与 `--expiry` 二选一，`--entry` 与 `--iv` 二选一即可）**
   ```bash
   python3 scripts/option_analyzer.py scenario <TICKER> --offline --strike <行权价> --type call|put --spot <正股价> --dte <剩余天数> --entry <权利金> [--iv 0.45] [--target-gain 0.80] [--json]
   ```
5. **工具自检**
   ```bash
   python3 scripts/option_analyzer.py selfcheck [--online] [--json]
   ```

## 核心防错机制与退出码

- **退出码规范**：
  - `0`：正常成功；
  - `2`：远端数据源不可达或查无指定合约——此时如实告知用户查不到，**绝不编造报价**；
  - `3`：命令行参数不合法、日期已过期、数值越界或报价超边界无法反推 IV——请检查并修正调用参数。
- **时间错配自动校正**：盘前/盘后/夜盘或盘中免费期权链存在延迟时，本工具会严格用「期权链锚定正股价 + 有效双边中价（单边或倒挂盘口自动拒算中价并回退末笔成交价）」反推精确基线 IV，再代入实时正股价做同口径重定价。
- **区分实查与估算**：向用户转述输出时，必须明确区分 `[实查]`（正股收盘/盘前价、期权 Bid/Ask/中价/成交量/持仓量、Nasdaq 官方 Greeks）与 `[模型测算]`（反推 IV、重定价估算、情景矩阵、止盈反解）。
- **风险体检提示必读**：若输出含 `ONE_SIDED_QUOTE`（单边缺价）、`CROSSED_QUOTE`（盘口倒挂）、`WIDE_SPREAD`（价差 ≥ 8%）、`VERY_SHORT_DTE`（≤ 14 天）或 `AMERICAN_EARLY_EXERCISE_BIAS`（美式深实值 Put 提前行权偏差），须在回复中醒目告知用户。

## 声明
本工具仅提供公开市场数据核对与 Black-Scholes 理论情景测算，不构成任何买卖建议。
