# Polaris-coach 薄插头（Thin Adapters）接入规范

> **核心原则：一机多薄插头，单宿主独立运行。**
> - **唯一主机（[`plugin/normalizer.py`](../normalizer.py)）**：包揽状态定位（含跨零点 48h 回看）、协议提示词拼装、证据与合规校验、状态机流转、契约注释剥离 100% 的核心逻辑。
> - **各平台薄插头（`plugin/adapters/*`）**：每个平台插头控制在 **50～90 行代码**以内，只做“把宿主事件递进主机、把主机决定拿回宿主”的极薄转接，**严禁在插头里编写业务规则**。
> - **运行方式**：使用时只挑其中 **1 个平台**安装启用（切勿多平台同时双开抢同一份状态文件）。

---

## 一、主机的 4 个标准动作（所有插头统一调这 4 个入口）

无论是通过 Python 同进程 `import normalizer`（如 Hermes），还是通过 [`bridge-client.mjs`](./bridge-client.mjs) / CLI `python3 plugin/normalizer.py --action <action>`（如 OpenClaw、Pi、DSH、Codex），所有插头只与主机的以下 4 个标准动作通信：

| 动作名 (`action`) | 用途 | 输入字段 | 输出字段 |
|---|---|---|---|
| `prepare` | 入站检查与提示词注入（在调大模型前触发） | `mode`, `stateRoot`/`statePath`, `sessionKey`, `senderId`, `expectedSenderId`, `turnId`, `prompt`, `trigger` | `active`, `injectAllowed`, `senderIsOwner`, `statePath`, `prependContext` |
| `process` | 终审校验与状态推进（从回复末尾提取 `MORNING_V2_CONTRACT`） | `statePath`, `userPrompt`, `assistantText`, `senderId`, `senderIsOwner`, `turnId`, `commit` | `decision` (`continue` / `revise`), `normalized`, `stateAfter`, `visibleText` |
| `commit_tool` | 显式工具提交契约（适合无出站文本剥离钩子的平台） | `stateRoot`/`statePath`, `userPrompt`, `visibleText`, `contract` (`intent`, `replyKind`, `operations`, `draftHash`) | 同 `process` |
| `strip` | 出站文本净化（发送给用户前剥离机器契约注释） | `content` | `content`, `changed`, `cancel` |

---

## 二、已内置的 5 大平台插头一览

| 平台 | 插头目录 / 文件 | 语言与接入机制 | 代码行数 |
|---|---|---|---|
| **OpenClaw** | [`plugin/openclaw.plugin.json`](../openclaw.plugin.json) + [`plugin/index.ts`](../index.ts) + [`plugin/hook-adapter.mjs`](../hook-adapter.mjs) | `definePluginEntry` + `before_prompt_build` / `before_agent_finalize` / `message_sending` / `agent_end` | 主力完整版 |
| **Hermes Agent** | [`plugin/adapters/hermes/plugin.yaml`](./hermes/plugin.yaml) + [`__init__.py`](./hermes/__init__.py) | Python 原生同进程 `import normalizer` + `pre_llm_call` / `post_llm_call` + `polaris_morning_commit` Tool | ~90 行 |
| **Pi (`pi-coding-agent`)** | [`plugin/adapters/pi/index.ts`](./pi/index.ts) | `ExtensionAPI` (`pi.on('before_agent_start' \| 'turn_end')` + `pi.registerTool`) → `bridge-client.mjs` | ~65 行 |
| **DSH (`@deepseek-ai/dsh`)** | [`plugin/adapters/dsh/index.ts`](./dsh/index.ts) | Cordis 插件 (`ctx.on('agent/before-prompt' \| 'agent/before-finalize' \| 'message/sending')`) → `bridge-client.mjs` | ~60 行 |
| **Codex CLI (`@openai/codex`)** | [`plugin/adapters/codex/plugin.json`](./codex/plugin.json) + [`SKILL.md`](./codex/skills/polaris-coach/SKILL.md) | `plugin.json` + 通用 `SKILL.md` 直接调 `normalizer.py --action prepare\|commit-tool` | ~50 行 |

---

## 三、以后新增任何新 Agent 平台，怎么写一个新薄插头？

只需 3 步（不超过 60 行代码）：
1. 在 `plugin/adapters/<new-agent>/` 下新建该平台的官方清单文件。
2.如果是 **JS/TS 平台**，直接 `import { prepareTurn, processTurn, commitToolCall, stripOutboundContract } from "../bridge-client.mjs"`；如果是 **Python 平台**，直接加载 `plugin/normalizer.py` 并调用 `prepare_turn` / `dispatch_request`。
3. 把平台的“调模型前事件”接到 `prepareTurn`，把“模型回复后事件或 Tool 调用”接到 `processTurn` / `commitToolCall` 即可。
