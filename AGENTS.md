# AGENTS.md — Polaris-coach

北极星目标教练（v0.0.1）：每天早上用 3 道选择题（A/B/C/D）确定「今日三件事」，AI 只负责对齐与确认，受控程序（safe writer）负责写入日记 `## 二、☀️ 今日聚焦`。兼容 OpenClaw、Hermes、Pi、DSH、Codex CLI。

## 架构原则：唯一主机 + 多平台薄插头

- **`plugin/normalizer.py` 是唯一主机**：状态查找、提示词注入、飞书卡片生成、证据校验、契约（`MORNING_V2_CONTRACT`）剥离、定稿写入都在这里。所有业务逻辑改这里。
- `plugin/adapters/{hermes,pi,dsh,codex}/` 是薄插头（约 50~90 行），**100% 委托给 normalizer.py**，不得在插头里复制业务逻辑。JS/TS 插头共用 `plugin/adapters/bridge-client.mjs`。新增平台规范见 `plugin/adapters/README.md`。
- OpenClaw 入口：`plugin/index.ts`（源码）→ `plugin/index.mjs`（已提交的编译产物，`package.json` 的 `main` 指向它，**改 index.ts 后必须同步 index.mjs**）；生命周期钩子在 `plugin/hook-adapter.mjs`。
- 根级清单需版本一致（当前 0.0.1）：`package.json`、`openclaw.plugin.json`、`plugin.yaml`、`__init__.py`（Hermes 根入口）、`.codex-plugin/`。有一致性测试（`tests/test_teaching_consistency.py`、`tests/test_real_corpus.py`），改版本号需同步所有清单。
- 单宿主原则：同一台机器只启用一个平台，避免多个宿主抢同一份状态文件。

## 命令

```bash
./scripts/run-tests.sh          # 全量测试（等价 npm test）：Python 场景套件 + unittest + node --test
python3 tests/test_scenarios.py                       # 场景套件
python3 -m unittest tests/test_real_corpus.py tests/test_teaching_consistency.py
node --test tests/hook-adapter.test.mjs tests/inject-scope.test.mjs tests/integration.test.mjs tests/bridge-fix.test.mjs
python3 -m unittest discover -s scripts/morning_flow/tests -p "test_morning_*.py"   # 晨间流程脚本
python3 -m unittest tests/test_privacy_guard.py                                     # 隐私守卫
./scripts/install.sh --target openclaw   # openclaw | hermes | pi | dsh | codex（openclaw 可加 --with-flow-scripts）
```

提交前必须保证 `./scripts/run-tests.sh` 全绿。

## 目录

- `docs/`：PRD（01）、全貌档案（02）、SPEC 晨间流程加固（03）、PLAN（04）、教练体验 PRD 五幕剧本（05，含初始化问卷需求，尚未实现）。改行为前先读 SPEC。
- `plugin/`：钩子 `hook-adapter.mjs` 与唯一主机 `normalizer.py`（检查员 / 验收员）。
- `scripts/morning_flow/`：插件运行时依赖的晨间流程脚本（出题 `morning_collect.py`、投递 `morning_delivery.py`、收拢计时 `morning_settle_timer.py` / 看门狗、安全写入器 `morning_pending_processor.py`、`gateway_send.mjs`、路径解析 `_paths.py`）。路径默认 `~/.openclaw/...`，收件人 ID 只从环境变量读，**不得写死**。`install.sh --with-flow-scripts` 可把它们补进 OpenClaw 工作区（只补缺失、不覆盖）。
- `reference/morning-focus-coach-20261128/`：11-28 被撤回的「晨间目标教练」实现归档（含四步初始化与 GOALS.md 生成），**仅供参考，未接入架构**；做初始化功能时看它和 `docs/05`，逻辑仍放进 `normalizer.py`。
- `fixtures/`：已脱敏的测试状态样本。
- `tests/`：Python 与 Node 测试；`test_privacy_guard.py` 为仓库级隐私守卫（真实路径 / 账号 ID 一律不得入库）。
- `_legacy_vault/`、`.zcode/`：本地资料/沙盒配置，已在 `.gitignore`，**不要读取、修改或提交**。

## 约束与注意事项

- **读写分离**：未经用户明确「确认定稿」，绝不写日记；写入前必须备份原日记；只改 `## 二、☀️ 今日聚焦` 段。不要绕过 safe writer 直接写日记。
- Live 模式只允许更新明确由 V2 拥有的晨间 pending 文件；Shadow 模式必须完全隔离。
- **隐私**：不得提交 `config.json`、`config.local.yaml`、`GOALS.md`、`state/`、`logs/`、`backups/`、`history/`、`*.bak`、`*.log`（均在 `.gitignore`）。测试数据必须脱敏。
- `normalizer.py` 使用 `fcntl` 文件锁，仅限 POSIX；状态文件写入用临时文件 + 原子替换，保持该模式。
- 飞书卡片按钮使用 `action.type = "command"`（`@openclaw/feishu` MessagePresentation 规范），不要换成 `ask_user`。
- 代码注释、文档、用户可见文案以中文为主，保持现有风格；提交信息采用 `type(scope): subject`（如 `fix(openclaw): ...`）。
