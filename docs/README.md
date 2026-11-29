# Polaris-coach · 项目目录

> **这是什么**：北极星目标教练（每天早上 3 道选择题定「今日三件事」，确认后只写日记的「今日聚焦」段）的目录地图。
> **给谁看**：几年后的你（或任何 AI）。进这个目录先读这份，再按需深入。
> **一句话现状（2026-11-29）**：v0.0.1 是「唯一主机 + 多平台薄插头」架构；运行时依赖的晨间流程脚本、初始化问卷（PRD 第一幕）、出题读 GOALS.md、飞书卡片接线当日完成。**第三幕（晚 21:30 预演）与第四幕（半日救场 / 盘中换挡）未做。**

---

## 一、权威文档（看这些）

| 文件 | 是什么 | 什么时候看 |
|---|---|---|
| `01-PRD-晨间定稿系统.md` | 标准：三件事定稿流程应该做成什么样（F1–F9＋产品五原则） | 想改需求、判断"该不该做"时 |
| `02-全貌档案.md` | 图纸：系统现在实际怎么跑、坏了怎么查 | 动代码前、排障时 |
| `03-SPEC-晨间流程加固.md` | 方案：九条通知文案＋台账＋三机制 | 施工时照着写 |
| `04-PLAN-晨间流程加固.md` | 排期：六批次施工顺序、验收里程碑 | 每个施工会话前后 |
| `05-PRD-晨间目标教练-五幕剧本.md` | 需求：首次初始化问卷、教练人格、防崩盘救场的完整交互剧本（**第一幕已实现**，第三/四幕未做） | 要做「救场」功能、改教练话术时 |

编号即推荐阅读顺序：01 目标 → 02 现状 → 03 方案 → 04 排期 → 05 待做的新需求。

## 二、代码与工具

| 位置 | 是什么 |
|---|---|
| `plugin/` | 插件核心：`normalizer.py`【唯一主机】状态查找 / 提示词注入 / 卡片生成 / 证据校验 / 定稿写入；`hook-adapter.mjs` OpenClaw 钩子；`index.ts` → `index.mjs`（改 ts 必须同步 mjs）；`adapters/` 各平台薄插头 |
| `scripts/morning_flow/` | 插件运行时依赖的晨间流程脚本：`morning_collect.py` 出题、`morning_delivery.py` 投递、`morning_settle_timer.py` + `morning_settle_watchdog.py` 收拢、`morning_pending_processor.py` 安全写入器、`gateway_send.mjs`、`_paths.py` 路径解析、`morning-flow.lobster` 定时任务模板 |
| `scripts/morning_flow/tests/` | 上述脚本的单元测试（38 项，含 5 项标注"待更新"的跳过） |
| `scripts/install.sh` | 一键挂载到指定平台；`--with-flow-scripts` 把流程脚本补进 OpenClaw 工作区 |
| `scripts/run-tests.sh` | 全量测试：① 场景 ② 清单一致性 ③ Node ④ 流程脚本 ⑤ 隐私守卫 |
| `tests/` | Python 与 Node 测试；`test_privacy_guard.py` 禁止真实路径 / 账号 ID 入库 |
| `fixtures/` | 已脱敏的测试状态样本 |
| `reference/morning-focus-coach-20261128/` | 归档：11-28 按需求做出、当晚被撤回的「晨间目标教练」实现（四步初始化 / GOALS.md / 飞书卡片 / 半日救场），**未接入架构，仅供参考** |

## 三、这套系统由谁组成（别再只装"检查员"）

```
早上 8:00 定时任务 ─→ morning_collect.py 出题 ─→ morning_delivery.py 发飞书
        │
你回复 1A 2B 3B ─→ hook-adapter.mjs + normalizer.py 校验、更新状态
        │
选齐三件 ─→ morning_settle_timer.py 90 秒后收拢 ─→ morning_delivery.py 通知"可以确认"
        │
你说「确认定稿」─→ normalizer.py 四查 ─→ morning_pending_processor.py 备份日记、只写「今日聚焦」段
```

`plugin/` 只是中间两步的"检查员"；前后四步都在 `scripts/morning_flow/`。所以现场必须同时有两者，且 `morning_settle_timer.py` 要能找到 `normalizer.py`（默认找 `~/.openclaw/plugins/morning-main-agent-v2/`，可用 `MORNING_PLUGIN_DIR` 指定）。

## 三点五、初始化与目标尺子怎么串起来

```
你对机器人说「初始化」
   → hook-adapter 识别触发词 → normalizer --action init（4 步状态机，确定性推进）
   → 你点卡片按钮 / 回口令 → 第 4 步点「确认生成」
   → normalizer 把 GOALS.md 写到工作区根（旧文件自动备份；影子模式只演练不写）
   → 第二天早上 8:00，morning_collect.py 读 GOALS.md 作为出题的唯一尺子
   → 第一件（青蛙）必须挂靠核心目标；与目标无关的事只能进第三件或不排
```

- 初始化状态文件：`state/morning/polaris-init.json`（影子模式在 `state/morning-v2-shadow/`）
- GOALS.md 位置：工作区根（可用 `POLARIS_GOALS_FILE` 指定）；出题员只取其中「核心目标」「高杠杆动作」两段
- 重新校准：再说一句「初始化」即可，旧 GOALS.md 会留 `GOALS.md.bak-时间戳` 备份

## 四、三条铁规矩

1. 改 `plugin/` 里的代码前先跑 `./scripts/run-tests.sh`，改完再跑，全绿才算完；
2. 改完代码：同步更新 `02-全貌档案.md` 对应小节（图纸必须跟现实一致）；
3. 隐私：真实家目录、飞书 / 微信 / Telegram 账号 ID 一律不得写进仓库（隐私守卫测试会拦），运行期通过环境变量注入。
