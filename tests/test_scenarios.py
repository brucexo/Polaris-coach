#!/usr/bin/env python3
"""晨间定稿系统·八场景测试（R3 保险丝）。

这是什么：把"现在的正确行为"锁进测试的场景套件。SPEC 第六节定义了八个
    场景，按 04-PLAN 分批补齐——每补一个，加固工程的保险丝就多一根。
给谁看：施工的人（你＋AI）。动 plugin/ 现役代码前后各跑一遍；红＝停工，
    先回滚再定位，不许带红往下施工（施工总则 2）。
怎么用：python3 plugin/tests/test_scenarios.py -v（单跑八场景）
        ./run-tests.sh（连同其余测试套，一条命令）

原理：验收员 plugin/normalizer.py 是纯函数——喂 JSON 请求进、吐决定出。
每个场景在临时目录构造状态文件副本＋请求参数（绝不碰真实日记和真实状态，
PLAN 风险表第一条），断言决定＋状态变化＋（接入通知底座后）微信通知。

进度（对应 04-PLAN 进度打勾）：
  场景 1 正常确认 ............ ✅ 已锁（批次 0，本文件）
  场景 2 太早（M01）......... ⬜ 批次 3a 接入通知路由后补
  场景 3 过期→续期（M03）..... ⬜ 批次 3b 后补
  场景 4 过期→重新生成 ....... ⬜ 批次 3b 后补
  场景 5 内容被改（M04）...... ⬜ 批次 3a 后补
  场景 6 轮次错位（M05）...... ⬜ 批次 3a 后补
  场景 7 重复确认（M06）...... ⬜ 批次 4 后补
  场景 8 当日补记（M07）...... ⬜ 批次 3c 后补
"""

from __future__ import annotations

import copy
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO_ROOT / "plugin" if (REPO_ROOT / "plugin").exists() else REPO_ROOT
sys.path.insert(0, str(PLUGIN_DIR))

import normalizer  # noqa: E402

# ---------------------------------------------------------------------------
# 隔离世界：每个场景一套临时 workspace（状态副本＋日记模板副本），测完即焚
# ---------------------------------------------------------------------------

BASE_DATE = "2026-09-25"
PROPOSAL_ID = "M-20260925-TEST"
OWNER_ID = "owner-boge-test"

# 早上 8:00 生成器的三件事候选（第三件 B＝留缓冲，是日常最常见的形态）
PROPOSAL = {
    "frog": {"A": "写晨间加固进度报告", "B": "改周会汇报稿", "C": "自定义"},
    "p2": {"A": "整理报销单据", "B": "回复合作方邮件", "C": "自定义"},
    "p3": {"A": "整理周报初稿", "B": "不排第三件，留缓冲", "C": "自定义"},
}

# 聚焦段用占位清单（与 normalizer.PLACEHOLDERS 逐字对齐），模拟"日记模板已建、
# 还没有真内容"的冻结时刻——快照应判定 focusHasRealContent=False
TEMPLATE_JOURNAL = (
    "# {date} 日记\n"
    "\n"
    "## 一、🌙 开场\n"
    "\n"
    "## 二、☀️ 今日聚焦\n"
    "- 今日青蛙：\n"
    "- 优先事项 2：\n"
    "- 优先事项 3：\n"
    "（预留）\n"
    "\n"
    "## 三、📝 记录\n"
)

# live 模式对 AI 可见回复有硬性校验（normalizer.validate_visible_reply），
# 以下三段文案逐条满足现行规矩：📊 流程条＋执行者说明＋settle 须复述三件事
# 与确认口令＋finalize 须说明安全写入器，且不带"已写入日记"类抢跑表述。
UPDATE_VISIBLE = (
    "当前版本：第一件 写晨间加固进度报告；第二件 回复合作方邮件；"
    "第三件不安排（留缓冲）。90 秒内不再改动就自动收拢。\n"
    "📊 流程｜✅生成 → ✅选择 → ☑️收拢等待90秒 → ⬜确认 → ⬜写入 → ⬜完成\n"
    "📊 执行者｜Main Agent 接收你的选择；normalizer.py 校验并更新底稿。"
)
SETTLE_VISIBLE = (
    "⏰ 系统已收拢：三件事冻结如下——第一件 写晨间加固进度报告；"
    "第二件 回复合作方邮件；第三件 不安排（留缓冲）。"
    "回复\"确认定稿\"即可定稿。\n"
    "📊 流程｜✅生成 → ✅选择 → ✅收拢 → ⬜确认 → ⬜写入 → ⬜完成\n"
    "📊 执行者｜钩子内防抖计时器：90秒无新消息触发收拢；normalizer.py 冻结待确认稿。"
)
FINALIZE_VISIBLE = (
    "好的，收到\"确认定稿\"。交给安全写入器处理，写完回你。\n"
    "📊 流程｜✅生成 → ✅选择 → ✅收拢 → ✅确认 → ⬜写入 → ⬜完成\n"
    "📊 执行者｜Main Agent 接收确认；normalizer.py 校验定稿；"
    "morning_pending_processor.py 安全写入器动笔。"
)


class MorningWorld:
    """一个场景的隔离世界：临时 workspace＋状态文件＋请求发射器。

    状态文件一律走真实路径逐步推进（选三件→收拢→确认），不手捏中间态，
    保证测的就是生产链路本身。
    """

    def __init__(self, date: str = BASE_DATE, proposal_id: str = PROPOSAL_ID):
        self.date = date
        self.proposal_id = proposal_id
        self._tmp = tempfile.mkdtemp(prefix="morning-scenario-")
        self.workspace = Path(self._tmp)
        self.state_path = self.workspace / "state" / "morning" / f"{date}-morning.json"
        self.journal_path = self.workspace / "memory" / f"{date}-journal.md"
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.journal_path.parent.mkdir(parents=True, exist_ok=True)
        self.journal_path.write_text(
            TEMPLATE_JOURNAL.format(date=date), encoding="utf-8"
        )

    def destroy(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    # -- 状态构造 -----------------------------------------------------------

    def seed_fresh_morning(self) -> None:
        """写一份 live 模式的开局状态（8:00 生成器跑完、等你选三件）。"""
        state = {
            "schemaVersion": 1,
            "kind": "morning",
            "mode": "live",
            "replyOwner": "main_agent_v2",
            "date": self.date,
            "proposalId": self.proposal_id,
            "status": "awaiting_user",
            "stateRevision": 1,
            "draftVersion": 1,
            "ownerSenderId": OWNER_ID,
            "proposal": copy.deepcopy(PROPOSAL),
            "workingDraft": {
                "frog": {"task": None, "expected": None},
                "p2": {"task": None},
                "p3": {"task": None, "mode": "normal"},
            },
            "draftFinal": None,
            "draftHash": None,
            "confirmedDraftHash": None,
            "confirmedAt": None,
            "expiresAt": None,
            "debounceUntil": None,
            "processedTurnIds": [],
            "turnLog": [],
        }
        self.state_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def state_on_disk(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def _current_revision(self) -> int:
        return int(self.state_on_disk()["stateRevision"])

    # -- 请求发射 -----------------------------------------------------------

    def send(
        self,
        *,
        turn_id: str,
        now: str,
        user_prompt: str,
        visible: str,
        contract: dict,
        trigger: str = "user",
        sender_is_owner: bool = True,
    ) -> dict:
        contract = {
            "schemaVersion": 1,
            "proposalId": self.proposal_id,
            **contract,
        }
        assistant_text = (
            f"{visible}\n<!-- MORNING_V2_CONTRACT\n"
            f"{json.dumps(contract, ensure_ascii=False)}\n-->"
        )
        request = {
            "statePath": str(self.state_path),
            "userPrompt": user_prompt,
            "assistantText": assistant_text,
            "senderId": OWNER_ID if sender_is_owner else "stranger-001",
            "senderIsOwner": sender_is_owner,
            "trigger": trigger,
            "runId": turn_id,
            "turnId": turn_id,
            "now": now,
            "workspaceDir": str(self.workspace),
            "commit": True,
        }
        return normalizer.process_request(request)

    # -- 三步真实链路（后续场景 2-7 复用）------------------------------------

    def select_three(self, *, turn_id: str, now: str, user_prompt: str = "1A 2B 3B") -> dict:
        """第 1 步：选齐三件（第三件选 B＝留缓冲）→ 状态应到 draft_ready。"""
        return self.send(
            turn_id=turn_id,
            now=now,
            user_prompt=user_prompt,
            visible=UPDATE_VISIBLE,
            contract={
                "baseRevision": self._current_revision(),
                "turnId": turn_id,
                "intent": "update",
                "replyKind": "draft_update",
                "operations": [
                    {"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"},
                    {"slot": "p2", "action": "select", "choice": "B", "evidence": "2B"},
                    {"slot": "p3", "action": "select", "choice": "B", "evidence": "3B"},
                ],
            },
        )

    def freeze(self, *, turn_id: str, now: str) -> dict:
        """第 2 步：90 秒安静后系统收拢冻结 → awaiting_final_confirmation。"""
        revision = self._current_revision()
        return self.send(
            turn_id=turn_id,
            now=now,
            trigger="system",
            user_prompt=f"MORNING_V2_SETTLE proposalId={self.proposal_id} revision={revision}",
            visible=SETTLE_VISIBLE,
            contract={
                "baseRevision": revision,
                "turnId": turn_id,
                "intent": "settle",
                "replyKind": "final_confirmation",
                "operations": [],
            },
        )

    def confirm(self, *, turn_id: str, now: str, draft_hash: str) -> dict:
        """第 3 步：用户发"确认定稿" → 应唤起安全写入员。"""
        return self.send(
            turn_id=turn_id,
            now=now,
            user_prompt="确认定稿",
            visible=FINALIZE_VISIBLE,
            contract={
                "baseRevision": self._current_revision(),
                "turnId": turn_id,
                "intent": "finalize",
                "replyKind": "safe_write_requested",
                "operations": [],
                "draftHash": draft_hash,
            },
        )


# ---------------------------------------------------------------------------
# 场景本体
# ---------------------------------------------------------------------------


class Scenario1NormalConfirm(unittest.TestCase):
    """场景 1｜正常确认（SPEC 六）：冻结后 1 小时确认。

    构造：走真实链路到冻结（选三件→90 秒收拢），1 小时后发"确认定稿"
    （远小于"当天 24 点有效"的窗口，同时锁定 9-24 事故后 600 分钟的放宽）。
    断言：continue；状态→confirmed；唤起安全写入器；确认被完整记账；
    冻结时已给日记拍快照；磁盘状态文件原子落盘为 confirmed；日记零改动。

    "无微信通知"的锁法：现行架构里微信通知只挂在打回（revise）分支，
    continue 即无事可发；批次 2 接入通知底座后，此处补对通知出口的直接断言。
    """

    def setUp(self):
        self.world = MorningWorld()
        self.addCleanup(self.world.destroy)
        self.world.seed_fresh_morning()

    def test_frozen_then_confirm_one_hour_later_reaches_confirmed(self):
        # 第 1 轮：选三件 → draft_ready，起 90 秒倒计时
        r1 = self.world.select_three(turn_id="turn-update", now="2026-09-25T08:05:00+08:00")
        self.assertEqual(r1["decision"]["action"], "continue")
        self.assertEqual(r1["normalized"]["status"], "draft_ready")
        self.assertIsNotNone(r1["stateAfter"]["debounceUntil"])

        # 第 2 轮：90 秒安静期满，系统收拢冻结
        r2 = self.world.freeze(turn_id="turn-settle", now="2026-09-25T08:06:31+08:00")
        self.assertEqual(r2["decision"]["action"], "continue")
        self.assertEqual(r2["normalized"]["status"], "awaiting_final_confirmation")
        state2 = r2["stateAfter"]
        draft_hash = state2["draftHash"]
        self.assertTrue(draft_hash)
        self.assertTrue(state2["expiresAt"])
        # 冻结即拍日记快照（写入员对账依据）：模板已建、占位不算真内容
        self.assertTrue(state2["journalExistedAtProposal"])
        self.assertFalse(state2["focusHadRealContentAtProposal"])
        self.assertIsNotNone(state2["journalPreHash"])

        # 第 3 轮：冻结 1 小时后确认 → continue，唤起安全写入员
        confirm_now = "2026-09-25T09:06:31+08:00"
        r3 = self.world.confirm(turn_id="turn-confirm", now=confirm_now, draft_hash=draft_hash)
        self.assertEqual(r3["decision"]["action"], "continue")
        self.assertEqual(r3["normalized"]["status"], "confirmed")
        self.assertTrue(r3["normalized"]["wouldInvokeSafeWriter"])

        # 确认被完整记账：指纹、时刻、防重流水
        state3 = r3["stateAfter"]
        self.assertEqual(state3["confirmedDraftHash"], draft_hash)
        self.assertEqual(state3["confirmedAt"], confirm_now)
        self.assertIn("turn-confirm", state3["processedTurnIds"])
        # 冻结稿原样保留（写入员拿它动笔），有效期不被确认动作改动
        self.assertEqual(state3["draftFinal"]["frog"]["task"], "写晨间加固进度报告")
        self.assertEqual(state3["draftFinal"]["p2"]["task"], "回复合作方邮件")
        self.assertEqual(state3["draftFinal"]["p3"], {"task": None, "mode": "buffer"})
        self.assertEqual(state3["expiresAt"], state2["expiresAt"])

        # 磁盘状态文件已原子落盘为 confirmed（revision 1→2→3→4）
        on_disk = self.world.state_on_disk()
        self.assertEqual(on_disk["status"], "confirmed")
        self.assertEqual(on_disk["stateRevision"], 4)

        # 日记一个字没动：验收员只管验收，动笔的是写入员（不在本场景链路里）
        self.assertEqual(
            self.world.journal_path.read_text(encoding="utf-8"),
            TEMPLATE_JOURNAL.format(date=BASE_DATE),
        )


if __name__ == "__main__":
    unittest.main()
