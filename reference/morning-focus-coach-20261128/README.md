# 归档：晨间目标教练（Morning Focus Coach）· 2026-11-28 被撤回的实现

> **这是什么**：2026-11-28 按产品主人确认的「初始化问卷 4 模块 + 正向人格引导 + 飞书按钮卡片」需求当场做出的一版实现，当晚 22:27 主人喊停（「先出 PRD 和流程图，确认后再开发」），AI 把代码全部撤回，只写了 PRD。
> **为什么在这里**：撤回时没有存档，代码一度只剩 Antigravity 对话记录里的 `write_file` 内容。2026-11-29 入库时从对话记录（`transcript_full.jsonl`）完整恢复，放在这里**防止再次丢失**，并作为实现「初始化」功能的参考。
> **状态**：⚠️ **未接入 v0.0.1「唯一主机 + 薄插头」架构，不参与运行与测试。** 要做初始化功能，以 `docs/05-PRD-晨间目标教练-五幕剧本.md` 第一幕为准，业务逻辑放进 `plugin/normalizer.py`，不要直接搬这里的 `core/`。

---

## 一、这里有什么

| 路径 | 是什么 | 恢复来源 |
|---|---|---|
| `core/engine.py` | 教练核心引擎（约 40 KB）：`handle_onboarding_action` 四步初始化、苏格拉底式倒推启发、`GOALS.md` 生成、半日救场、盘中换挡 | 对话记录 step 165 `write_file` |
| `core/cards.py` | 飞书 MessagePresentation 卡片（`action.type = "command"` 按钮）：初始化 1/4~4/4 卡、方法论卡、唤醒时间卡、终稿确认卡 | step 165 |
| `core/cli.py` | 命令直通：`/morning-init`、`/morning`、`/morning-halfday`、`/morning-pivot`、`morning:init:*` 按钮指令 | step 165 |
| `mcp_server.py` | 通用 MCP 服务（供 Codex / 其他 Agent 调用） | step 190 |
| `scripts/feishu_push.py` | 飞书直推脚本 | step 198 |
| `skills/morning-focus-coach/SKILL.md` | 通用薄插头技能说明（含「正向身份认同教练」三条沟通铁律） | step 190 |
| `tests/test_coach_engine.py` | 引擎/卡片/隐私守卫单元测试（**7 项全部通过**，在本目录运行 `python3 -m unittest tests/test_coach_engine.py`） | step 203 |
| `tests/coach-plugin.test.mjs` | 当时 `plugin/index.ts` 钩子的 Node 测试（**对应的 index.ts 未归档**，仅作行为参考） | step 203 |
| `config.example.json` | 教练配置示例（用户名、默认方法论、唤醒时间等） | step 160 |
| `manifests/openclaw.plugin.json.reference` | 当时的 OpenClaw 清单（含 `uiHints` 与初始化相关 `configSchema`），后缀 `.reference` 防止被插件加载器识别 | step 171 |
| `manifests/README-v0-20261128.md` | 当时的 README（描述这一版的功能） | step 198 |
| `manifests/hermes_root__init__.py.reference` | 当时的 Hermes 根入口（注册钩子与 `morning_coach` 工具），测试按路径加载 | step 190 |
| `docs/walkthrough-20261128.md` | 当时的交付与验收报告（Acceptance 列表） | Antigravity 工件 `walkthrough.md` |

未归档（已被 v0.0.1 同名文件取代，无需保留）：`package.json`、`plugin.yaml`、`.codex-plugin/plugin.json`、`.mcp.json`、`plugin/index.ts`、`scripts/install.sh`、`scripts/run-tests.sh`、`.gitignore`。

## 二、入库时做过的脱敏

- `tests/test_coach_engine.py` 的隐私守卫禁用清单里原本写着真实的家目录、微信号、飞书 open_id、Telegram id——已替换为占位符，并只检查归档中存在的文件（原版会因 `plugin/*.mjs` 未归档而报错）。
- `docs/walkthrough-20261128.md` 里的 `file://` 绝对路径链接已改为相对链接。
- `core/cards.py` / `config.example.json` 里的默认用户名「博哥」是产品主人在仓库其他文件（`plugin/`、`docs/01`、`docs/03`）中一贯使用的称呼，保持一致，未改动。

## 三、和 PRD 的对应关系

PRD 五幕（`docs/05-PRD-晨间目标教练-五幕剧本.md`）→ 这一版的落点：

| 幕 | PRD 内容 | 这一版 |
|---|---|---|
| 第一幕 | 首次初始化 / 每月目标问诊（4 步 → GOALS.md） | `core/engine.py::handle_onboarding_action` + `core/cards.py::build_onboarding_card` / `build_socratic_goal_card` |
| 第二幕 | 平时聊天记任务（源头防模糊） | 未实现（当时只做教练核心） |
| 第三幕 | 每日早/晚出题与拍板定稿 | 部分依赖当时旧的 `plugin/hook-adapter.mjs`（未归档） |
| 第四幕 | 防崩盘救场（半日救场 / 盘中换挡） | `core/engine.py::activate_half_day_rescue` / 盘中换挡（限改 2 次） |
| 第五幕 | 完成回执与日记聚焦段 | `core/cards.py` 的聚焦段模板（含 🎯所属目标 / 🏁完成标准 / 💡正向收益） |
