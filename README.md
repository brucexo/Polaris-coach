# Polaris-coach（北极星目标教练）

> **锁定核心目标北极星，挡住日常噪音，塑造言出必行的自己。**  
> 面向 OpenClaw、Hermes、Codex 等多 Agent 环境的个人目标对齐与晨间/晚间聚焦教练插件。

---

## 🌟 项目定位

**Polaris-coach** 不是一个普通的待办打卡器，而是一个帮助你**确保每日行动与核心目标高度绑定**的随身 AI 教练：

1. **北极星目标对齐**：所有每日任务必须挂钩本阶段的核心目标与高杠杆动作，主动识别并隔离与核心目标无关的日常噪音。
2. **源头三要素把关**：任何进入系统的任务均具备 `🎯 所属目标` + `📌 具体动作` + `🏁 今日完成标准（边界）`，彻底告别模糊待办。
3. **铁面记账员（读写分离）**：AI 负责正向身份赋能与选项对齐，受控程序负责备份并精准写入日记 `## 二、☀️ 今日聚焦`。
4. **防崩盘弹性机制**：支持晚起半日救场（Mini-Day）与盘中科学换挡，告别“计划赶不上变化导致全盘放弃”的挫败感。

---

## 📂 仓库目录结构

```text
Polaris-coach/
├── README.md                # 项目总览与使用指南
├── .gitignore               # Git 忽略规则（自动保护本地隐私与 _legacy_vault 保险箱）
├── docs/                    # 产品需求文档（PRD）、全貌档案、技术规格与演进计划
│   ├── README.md
│   ├── 01-PRD-晨间定稿系统.md
│   ├── 02-全貌档案.md
│   ├── 03-SPEC-晨间流程加固.md
│   └── 04-PLAN-晨间流程加固.md
├── plugin/                  # 插件核心源码
│   ├── openclaw.plugin.json # OpenClaw 插件清单
│   ├── package.json         # 包定义
│   ├── index.ts             # 插件注册入口
│   ├── hook-adapter.mjs     # 生命周期钩子适配器
│   └── normalizer.py        # 状态与协议校验引擎
├── fixtures/                # 测试基准状态样本（已脱敏）
│   ├── base-state.json
│   └── live-state.json
├── scripts/                 # 自动化脚本
│   └── run-tests.sh         # 全量自动化测试入口
└── tests/                   # Python 与 Node.js 自动化测试集
```

> 💡 **本地老资料说明**：整理前的所有原始文件与历史草稿均完整保存在本地 `_legacy_vault/` 目录中（已加入 `.gitignore`，仅保留在本地硬盘，随时可查阅）。

---

## 🧪 运行测试

```bash
./scripts/run-tests.sh
```
