# 晨间目标教练插件（Morning Focus Coach）· 重构交付与验证报告 (Walkthrough)

## 一、本次重构完成的核心升级

我们按照共同梳理定稿的**「正向身份认同教练 + 飞书原生交互按钮卡片 + 防崩盘半日救场/盘中换挡 + 一仓三原生插件（OpenClaw / Hermes / Codex）」**方案，完成了全量重构与验证：

### 1. 核心教练引擎与飞书交互卡片层（`core/`）
- **[core/engine.py](../core/engine.py)**：
  - **4 步初始化与苏格拉底式启发拆解（`/morning-init`）**：内置《最重要的事只有一件》四大经典任务配比流派（默认推荐 **模式②：双飞轮复利模式**），当用户点选「💡 我还没想透，请教练用倒推法启发我」时，通过焦点倒推问题引导用户生成结构化 `GOALS.md`。
  - **正向身份认同赋能（Identity-Based Coaching）**：所有卡片与日记聚焦段自动锚定“我是先做对的事、言出必行、能兑现给自己承诺的人”，并展示每项任务的 `🎯所属目标`、`🏁今日完成标准` 与 `💡正向收益`。
  - **防全面崩盘双救场机制（每天限改 2 次）**：
    - `🌤️ 晚起半日救场`（`activate_half_day_rescue`）：下午才开机时零指责心理卸载，自动把 #2、#3 转入缓冲，把 #1 浓缩为 **2 小时必能闭环的最小必胜动作**；
    - `🔄 盘中科学换挡`（`mid_day_pivot`）：支持 `📉 降级保底（调小完成标准）`、`🔀 换道止损（更换任务）`、`⏸️ 能量回血日（30分钟保底）`，写前自动备份原日记并安全覆盖 `## 二、☀️ 今日聚焦`（每天严格限改 2 次，超过后温柔引导使用 `补一条：xxx`）。
  - **平时记任务的源头三要素阀门（`capture_task`）** 与 **渐进式噪音画像记录（`record_noise`）**。
- **[core/cards.py](../core/cards.py)**：
  - 彻底绕过 `@openclaw/feishu` 不支持 `ask_user` 的限制，使用 OpenClaw 官方 `MessagePresentation`（`action: { type: "command", command: "morning:..." }` 按钮）构建真飞书彩色交互卡片，严格满足飞书卡片 `<= 20` 个按钮、标签 `<= 40` 字符的限制。
- **[core/cli.py](../core/cli.py)**：
  - 统一命令行与 JSON RPC 接口，供三大 Agent 插件与定时推送脚本调用。

---

### 2. 一仓三原生插件适配层（OpenClaw + Hermes + Codex）
- **OpenClaw 原生插件**（[openclaw.plugin.json](../openclaw.plugin.json)、[plugin/index.ts](../plugin/index.ts)、[plugin/hook-adapter.mjs](../plugin/hook-adapter.mjs)）：
  - 新增 `before_agent_reply` 钩子：直接拦截飞书卡片按钮回传的 `morning:*` 指令及 `补一条：...`，**0.1 秒内完成翻页/选定/安全写日记，无需等待大模型思考**；
  - 注册原生 `morning_coach` Tool 与 `reply_payload_sending` 钩子：自然语言/语音微调时由 AI 调工具确定性落账，并自动挂载飞书交互卡片。
- **Hermes 原生插件**（[plugin.yaml](../plugin.yaml)、[__init__.py](../__init__.py)）：
  - 实现 Hermes `register(ctx)` 规范，注册 `on_session_start` / `pre_llm_call` 北极星自动注入钩子与 `morning_coach` 原生工具。
- **Codex 原生插件 & 通用 MCP / Skill**（[.codex-plugin/plugin.json](../.codex-plugin/plugin.json)、[.mcp.json](../.mcp.json)、[mcp_server.py](../mcp_server.py)、[skills/morning-focus-coach/SKILL.md](../skills/morning-focus-coach/SKILL.md)）：
  - 零依赖 Stdio MCP Server 与配套教练 Skill，支持一键安装到 Codex、Hermes、Claude Code 等开发 Agent。
- **开源脱敏与一键安装**（[config.example.json](../config.example.json)、[.gitignore](../.gitignore)、[scripts/install.sh](../scripts/install.sh)、[scripts/feishu_push.py](../scripts/feishu_push.py)、[README.md](../README.md)）：
  - 彻底清除源码中的个人微信号、飞书 OpenID、Telegram ID 及硬编码本地路径。

---

## 二、自动化测试与验收结果

运行 `./scripts/run-tests.sh` 四大测试套件全部 100% 绿灯通过：

1. **① 教练核心引擎与飞书交互卡片/Hermes/Codex/隐私脱敏测试**（[tests/test_coach_engine.py](../tests/test_coach_engine.py)）：**7/7 通过**
   - 覆盖 4 步初始化问卷与苏格拉底启发卡片、飞书 `MessagePresentation` 卡片合规校验、点选与即时安全写日记（含备份）、下午开机半日救场模式、盘中科学换挡（每天限改 2 次 + 第 3 次拦截提示 `补一条`）、平时记任务源头三要素校验与噪音画像、Hermes/Codex MCP 接口、以及源码零个人隐私硬编码扫描。
2. **② OpenClaw 原生卡片直通钩子与 `morning_coach` 工具测试**（[tests/coach-plugin.test.mjs](../tests/coach-plugin.test.mjs)）：**3/3 通过**
   - 验证飞书信封剥离、`before_agent_reply` 钩子毫秒级响应飞书卡片按钮点击并写日记、`morning_coach` 工具调用与 `reply_payload_sending` 自动挂载卡片。
3. **③ 存量兼容场景测试**（[tests/test_scenarios.py](../tests/test_scenarios.py)）：**通过**
4. **④ 存量钩子单元与桥修复回归测试**（`hook-adapter.test.mjs` / `inject-scope.test.mjs` / `bridge-fix.test.mjs`）：**全部通过**
