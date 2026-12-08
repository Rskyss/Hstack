---
name: deep-analyst
description: AI 首席美股投研推理师（AGY 无头高阶模型 + Tavily 财经检索双引擎）。用于在股票急跌深度排雷、重仓或期权开仓前红蓝对抗唱反调、财报与突发事件因果拆解、复杂盘面多空推演，以及快速检索近几天一手财经新闻时调用。纯 Python 标准库，采用会话级只读权限封锁与空沙盒目录隔离，严禁修改文件与下单。
---

# AI 首席美股投研推理师（deep-analyst）

## 一、定位与分层调度原则（防乱烧额度）

本工具是**二线深度投研专家与财经新闻检索引擎**，不是日常闲聊工具。主控 agent 应严格遵守分层原则：

- **直接用 `search`（轻量快速、不调 AGY）**：需要检索最近 1–7 天的一手美股财经新闻、财报摘要或突发公告时，直接走 Tavily REST API（需配 `TAVILY_API_KEY`），1–3 秒返回干净正文。
- **按需召唤 `analyze`（二线高阶推理，耗时约 25–70 秒）**：仅在以下 4 类高价值场景调用，日常查价、简单早报或普通问答不要调用：
  1. `debunk`：股票筛选出现重点急跌候选，需深挖“是情绪错杀还是基本面价值陷阱”；
  2. `devils-advocate`：重仓调仓或期权开仓前，作为**魔鬼代言人专门唱反调挑刺**、排查盲区与逻辑证伪线；
  3. `earnings`：财报发布或突发监管/指引公告后的因果拆解与预期差评估；
  4. `general`：复杂宏观与多空分歧盘面，或用户明确点名需要高阶模型第二意见。

---

## 二、环境变量与隔离红线

- `DEEP_ANALYST_HOME`：统计日志状态目录（默认 `~/.deep-analyst/`，权限 `0o700`/`0o600`），**严禁设置到本技能目录内部**或系统根目录/家目录/临时根目录；仅记录 `analyze` 推理的耗时、模式与 Token 统计，绝不落盘用户持仓上下文原文。
- `DEEP_ANALYST_MODEL`（可选）：指定 AGY 使用的高阶模型名（默认 `gemini-4-neon-high`；可先运行 `agy models` 查看本机可用模型）。
- `DEEP_ANALYST_AGY_BIN`（可选）：仅接受绝对路径或裸名 `agy` / `agy-real`，强制校验常规安全文件与属主；若检测到强制附加 `--dangerously-skip-permissions` 的包装脚本，工具会自动绕开并直连同级 `agy-real` 真身。
- `TAVILY_API_KEY`（推荐，tavily.com 免费 1000 次/月）：开启独立高速 `search` 与 `analyze` 前置新闻预抓；未配置时，`analyze --web auto` 会自动回退交由本机 AGY 已启用的 `tavily` MCP 联网核查。
- **绝不把任何 API Key、账号密码写进项目文件、同步目录或 `--context` 参数**。

---

## 三、常用命令（在本技能目录内执行，`--home` 与 `--json` 位置任意）

1. **环境自检（检查 AGY 安全二进制、目标模型可用性、Tavily 能力与非 Tavily MCP 审计）**
   ```bash
   python3 -B scripts/deep_analyst.py selfcheck [--model gemini-4-neon-high] [--online] [--json]
   ```
2. **Tavily 财经新闻快搜（不调 AGY，1–3 秒出结果）**
   ```bash
   python3 -B scripts/deep_analyst.py search "NVDA earnings guidance news" --topic news --days 7 --max-results 6 [--json]
   ```
3. **召唤 AGY 高阶推理师做深度复核（先打包脱敏后的前线实数再调用）**
   ```bash
   python3 -B scripts/deep_analyst.py analyze \
     --mode devils-advocate \
     --ticker TSM \
     --question "评估当前买入远期 Call 的主要风险与认错线" \
     --context-file /tmp/facts.txt \
     [--web auto|tavily|mcp|off] [--model gemini-4-neon-high] [--timeout 90] [--json]
   ```
4. **零外网预演检查（只看拼装好的安全权限、命令与 Prompt，不发网络请求、不调 AGY）**
   ```bash
   python3 -B scripts/deep_analyst.py analyze --mode debunk --ticker WSM --question "急跌排雷复核" --dry-run
   ```
5. **查看近期 `analyze` 推理调用次数与额度统计**
   ```bash
   python3 -B scripts/deep_analyst.py stats --days 7 [--json]
   ```

---

## 四、多层只读安全隔离、运维边界与退出码

- **空沙盒目录 + 禁止越界读盘**：每次调用 `agy-real -p` 均在独立空临时目录运行并自动销毁，同时通过会话级 `--settings` 强制 `allowNonWorkspaceAccess: false`。
- **会话级硬权限封锁**：通过 `--settings` 强制 `deny` 全部终端命令（`command(*)` / `run_command`）、文件写改工具、子代理/定时工具以及所有非 `tavily` 外部 MCP（如代码托管、浏览器、数据库等）；当 `allow_mcp_search=True` 时仅放行只读 `tavily_search` 与 `tavily_extract`。**安全运维建议**：仍推荐在专用主机上仅启用最小必需的只读 MCP，坚持纵深防御。
- **防 Prompt 注入与脱敏**：每次调用生成随机边界标签并中和外部网页中的伪造闭合标签，强制关闭 `--disable-slash-commands`；上下文文件拦截 `.env`/`.ssh`/`/etc` 等敏感路径且全量脱敏常见密钥；剥离宿主环境变量中的全部券商与外部 API Key。
- **双层硬超时与优雅降级**：支持 `--print-timeout` + 进程组强制终止（防僵尸进程与管道死锁）；遇到退出码 `2`（主机离线、AGY 登录过期或超时）时，主控 agent 须如实告知用户二线推理师暂不可用，并用自身能力兜底回答，**绝不编造推理师结论**。
- **退出码规范**：`0` 正常成功；`2` 运行时/联网/AGY 故障或自检未就绪（含目标模型不在可用列表）；`3` 参数错误、状态目录越界、敏感文件被拒或模型与 `--effort` 档位冲突。

---

## 声明
本工具仅提供公开新闻线索与 AI 深度推演参考，不构成任何买卖建议；所有交易决策由用户本人承担。
