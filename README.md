# Polaris-coach（北极星目标教练） `v0.0.1`

> **锁定核心目标北极星，挡住日常噪音，每天早上用 3 道选择题塑造言出必行的自己。**  
> 兼容 **OpenClaw、Hermes Agent、Pi、DSH、Codex CLI** 五大 AI 平台（一机多薄插头 · 单宿主独立运行）。

---

## 💡 一、为什么你需要 Polaris-coach？（它解决什么痛点？）

大多数人做每日计划时，都会陷入以下 **4 个恶性循环**：

1. **行动与核心目标脱节（被噪音带跑）**：明明本月的北极星目标是“把业绩从 10 万拉到 20 万”或“跑通 AI 商业化”，结果一整天都在应付无关的临时请托、低效社交和琐碎杂事，到了月底核心目标寸步未进。
2. **早起面对空白日记大脑卡壳**：早上刚醒精力有限，看到空白的待办清单还要从头回忆和思考“今天干啥”，还没开工心力就耗掉了一半。
3. **普通 AI 记账“嘴上答应、笔下乱写”**：你跟普通 AI 聊了半天计划，它嘴上说“已帮你写进日记”，其实要么没写、要么写成了没有完成标准的模糊废话（如“跟进张总”——到底做到哪一步算完？）。
4. **计划赶不上变化就全面崩盘**：某天睡懒觉到下午两点才起，或者做了一半发现原计划是个深坑，看着早上定的庞大计划做不完，干脆产生挫败感彻底摆烂。

---

## 🎁 二、Polaris-coach 能给你带来什么？

**Polaris-coach** 不是一个冷冰冰的打卡催办器，而是你随身的**「目标对齐教练 + 铁面记账员」**：

- 🎯 **拿北极星目标当尺子**：每天从你前两三天的日记与看板中筛选高杠杆动作，优先把你的固定时间和精力锁在能直接产生结果的事情上（1 只核心大青蛙 + 1 个重要推进项 + 1 个弹性缓冲位）。
- 🐸 **把复杂规划变成 30 秒选择题**：每天早上主动端上 3 道 `A / B / C / D` 选择题，不论是在飞书点一下按钮，还是随手回一句 `1A 2B 3B`，30 秒即可完成开局。
- 🛡️ **铁面记账员（AI 动嘴，受控程序动笔）**：严格执行读写分离——AI 只负责陪你选定和对齐完成标准；只有当你明确拍板「确认定稿」后，受控写入程序才自动备份原日记并精准写入 `## 二、☀️ 今日聚焦`，绝不丢字、绝不谎报。
- 🌟 **正向身份塑造与柔性兜底**：支持「第三件留白缓冲」与盘中「补一条」追加，用每一次对核心青蛙的兑现，塑造那个**“先做对的事、言出必行”**的自己。

---

## 🎬 三、安装后，你每天的使用体验是什么样的？

### 🌅 第一步：早上 08:00 收到「今日三件事选择题」
你打开飞书或微信（或在终端唤醒 Agent），教练已经翻完你近期的日记与看板，给你端上今天最重要的 3 道选择题：
- **🐸 第一件（唯一核心青蛙）**：A. 完成著作权案证据目录 / B. 处理客户账目收尾 / C. 自定义
- **🥈 第二件（重要推进项）**：A. 整理 Planka 看板 / B. 推进 AI 商业化最小产出 / C. 自定义
- **🥉 第三件（弹性缓冲位）**：A. 处理轻量收尾事项 / B. 不排第三件，留缓冲

### ⚡ 第二步：点一下按钮或回一句话选定
- **在飞书上**：直接点击卡片上的 **`[1A ...]`** 或 **`[⚡ 推荐组合 (1A 2A 3B)]`** 按钮；
- **在微信或终端里**：随手输入 `1A 2B 3B`，或者口述 `“第一件改成下午跟高总敲定合同报价，2B，第三件不排”`。
- 主机内核 `normalizer.py` 毫秒级校验你的原话证据并锁定草案，防止 AI 曲解或编造你的计划。

### ✍️ 第三步：拍板定稿，铁面写入日记
收拢完成后，你点击卡片上的 **`[✅ 确认定稿·写入今日日记]`**（或回复 `确认定稿`），安全写入器自动备份原日记并将今日三件事写入日记聚焦段。全天执行过程中如有突发收获，随时发送 `补一条：xxx` 即可安全追加到日记末尾。

---

## 🚀 四、3 分钟快速安装指南（直接从 GitHub 安装）

> ⚠️ **单宿主使用原则**：Polaris-coach 采用「一机多薄插头」设计，兼容以下 5 大平台。**平时使用时，请只选择你主用的 1 个平台安装启用**，不要在多个平台同时开启抢同一份状态文件。

### 方式 A：各平台原生 GitHub 直装命令

1. **OpenClaw（推荐主力宿主）**：
   ```bash
   openclaw plugins install --force --accept-capabilities git:https://github.com/brucexo/Polaris-coach.git
   ```
2. **Hermes Agent**：
   ```bash
   git clone https://github.com/brucexo/Polaris-coach.git ~/.hermes/plugins/polaris-coach
   ```
3. **Pi (`pi-coding-agent`)**：
   ```bash
   git clone https://github.com/brucexo/Polaris-coach.git ~/.pi/agent/extensions/polaris-coach
   ```
4. **Codex CLI**：
   ```bash
   git clone https://github.com/brucexo/Polaris-coach.git ~/.codex/plugins/polaris-coach
   ```

### 方式 B：克隆仓库后用一键脚本挂载到指定平台

```bash
git clone https://github.com/brucexo/Polaris-coach.git
cd Polaris-coach

# 任选 1 个你使用的平台执行：
./scripts/install.sh --target openclaw   # 可选：openclaw | hermes | pi | dsh | codex
```

---

## 📱 五、飞书交互卡片与 OpenClaw 配置说明

### 1. 飞书交互卡片需不需要额外配置？
- **插件侧（已内置，零代码配置）**：`plugin/normalizer.py` 已原生内置符合 `@openclaw/feishu` 官方规范的 `MessagePresentation` 交互卡片生成器（采用 `action.type = "command"` 按钮，完美绕过飞书不支持 `ask_user` 弹窗的限制）。
- **飞书开放平台后台（仅需确认 1 个开关）**：
  - 如果你平时只看卡片、打字/语音回复 `1A 2B 3B`，**飞书后台无需任何额外设置**；
  - 如果你想在飞书里**直接用手指点击卡片上的按钮**，请登录 [飞书开放平台](https://open.feishu.cn/) → 进入你的机器人应用 → **「事件与回调」→「回调配置」** → 选择 **「使用长连接接收回调（WebSocket）」** 并添加 **`card.action.trigger`（卡片回传交互）**。

### 2. OpenClaw `~/.openclaw/openclaw.json` 配置示例

在 OpenClaw 中启用本插件时，请声明 Hook 权限与你的状态目录（也可直接在 OpenClaw Control UI 界面中根据本插件自带的中文表单提示填写）：

```json
{
  "plugins": {
    "entries": {
      "morning-main-agent-v2": {
        "enabled": true,
        "hooks": {
          "allowConversationAccess": true,
          "allowPromptInjection": true
        },
        "config": {
          "mode": "live",
          "stateRoot": "/home/your-user/.openclaw/workspace/state/morning",
          "flowScriptsDir": "/home/your-user/.openclaw/workspace/scripts/morning_flow",
          "expectedSenderId": "your_wechat_or_feishu_id",
          "settleScheduler": "cron",
          "ackEnabled": true
        }
      }
    }
  }
}
```

---

## 🏗️ 六、开发者架构总览（唯一主机 + 多平台薄插头）

```text
Polaris-coach/
├── README.md                # 用户产品指南与 GitHub 安装手册
├── package.json             # 根级包清单（v0.0.1，支持 OpenClaw / Pi 直接从 GitHub 安装）
├── openclaw.plugin.json     # 根级 OpenClaw 插件清单（v0.0.1，含 configSchema 与中文 uiHints）
├── plugin.yaml & __init__.py# 根级 Hermes 插件清单与入口（v0.0.1）
├── .codex-plugin/           # 根级 Codex 插件清单（v0.0.1）
├── docs/                    # PRD、全貌档案、技术规格（SPEC）与施工计划（PLAN）
├── plugin/                  # 插件核心源码
│   ├── normalizer.py        # 【唯一主机】状态查找 / 提示词注入 / 飞书卡片生成 / 证据校验 / 契约剥离
│   ├── index.ts             # OpenClaw 插件入口
│   ├── hook-adapter.mjs     # OpenClaw 生命周期钩子与后台收拢服务
│   └── adapters/            # 多平台薄插头（每个 50~90 行，100% 委托给 normalizer.py）
│       ├── README.md        # 薄插头开发规范（新增任何新 Agent 仅需 3 步）
│       ├── bridge-client.mjs# JS/TS 薄插头共用主机通信桥
│       ├── hermes/          # Hermes Agent 原生 Python 薄插头
│       ├── pi/              # Pi (pi-coding-agent) TypeScript 薄插头
│       ├── dsh/             # DeepSeek Harness (Cordis) 薄插头
│       └── codex/           # OpenAI Codex CLI 薄插头与 SKILL.md
├── fixtures/                # 测试基准状态样本（已脱敏）
├── scripts/                 # install.sh（一键安装）与 run-tests.sh（全量测试）
└── tests/                   # 84 项 Python 与 Node.js 自动化测试集
```

### 运行全量自动化测试
```bash
./scripts/run-tests.sh
```
