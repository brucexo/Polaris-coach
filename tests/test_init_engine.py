#!/usr/bin/env python3
"""初始化引擎（PRD 第一幕）单元测试：4 步状态机 / GOALS.md 受控写入 / 影子隔离 / 卡片规范。"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("polaris_norm_init", ROOT / "plugin" / "normalizer.py")
assert _spec and _spec.loader
norm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(norm)


class InitEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name) / "workspace"
        (self.workspace / "state" / "morning").mkdir(parents=True)
        self.init_file = self.workspace / "state" / "morning" / "polaris-init.json"
        self.goals = self.workspace / "GOALS.md"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def req(self, prompt: str, mode: str = "live") -> dict:
        return {"action": "init", "mode": mode, "workspaceDir": str(self.workspace), "prompt": prompt}

    def turn(self, prompt: str, mode: str = "live") -> dict:
        return norm.dispatch_request(self.req(prompt, mode), "init")
    def set_goals(self, *goals: str) -> None:
        """模拟采访轮产出：reply_payload_sending 把模型归纳的候选存入初始化状态。"""
        state = json.loads(self.init_file.read_text(encoding="utf-8"))
        state["goals"] = list(goals)
        state["goalConfirmed"] = False
        self.init_file.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    def test_1_full_four_step_flow_writes_goals_md(self) -> None:
        r1 = self.turn("")
        self.assertEqual(r1["step"], 1)
        self.assertGreaterEqual(len(r1["presentation"]["blocks"]), 1)
        self.turn("初始化·开始采访")
        state = json.loads(self.init_file.read_text(encoding="utf-8"))
        self.assertTrue(state["awaitingInterview"])
        self.set_goals("把身体搞好", "工作上升一级")
        self.turn("初始化·确认目标")
        self.turn("初始化·选模式②")
        self.turn("初始化·早晚双时段")
        state = json.loads(self.init_file.read_text(encoding="utf-8"))
        self.assertEqual(state["step"], 4)
        self.assertEqual(state["methodology"], "dual_flywheel")
        r6 = self.turn("确认生成")
        self.assertTrue(r6["completed"])
        self.assertTrue(self.goals.exists())
        content = self.goals.read_text(encoding="utf-8")
        self.assertIn("# 🎯 核心目标与身份北极星", content)
        self.assertIn("把身体搞好", content)
        self.assertIn("工作上升一级", content)
        self.assertIn("双飞轮复利", content)
        self.assertNotIn("言出必行", content)
        self.assertNotIn("主业客户成交签约", content)
        ruler = norm.goals_ruler(self.init_file)
        self.assertEqual(ruler["methodology"], "dual_flywheel")

    def test_2_goals_md_backup_before_overwrite(self) -> None:
        self.goals.write_text("# 旧目标\n", encoding="utf-8")
        self.turn("初始化·开始采访")
        self.set_goals("旧目标替换测试")
        self.turn("初始化·确认目标")
        self.turn("初始化·选模式④")
        self.turn("初始化·仅早间")
        self.turn("确认生成")
        backups = list(self.workspace.glob("GOALS.md.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "# 旧目标\n")
        self.assertNotIn("# 旧目标", self.goals.read_text(encoding="utf-8"))

    def test_3_shadow_mode_never_writes_goals_md(self) -> None:
        # 影子模式的状态文件在 state/morning-v2-shadow/（与三件事影子状态同目录）
        self.turn("初始化·重新开始", mode="shadow")
        self.turn("初始化·选模式②", mode="shadow")
        self.turn("初始化·早晚双时段", mode="shadow")
        r = self.turn("确认生成", mode="shadow")
        self.assertFalse(r["completed"])
        self.assertTrue(r["shadowOnly"])
        self.assertFalse(self.goals.exists())
        shadow_init = self.workspace / "state" / "morning-v2-shadow" / "polaris-init.json"
        state = json.loads(shadow_init.read_text(encoding="utf-8"))
        self.assertTrue(state.get("shadowDryRun"))

    def test_4_decline_is_respected(self) -> None:
        r = self.turn("初始化·暂不")
        self.assertFalse(r["completed"])
        self.assertIsNone(r["presentation"])
        state = json.loads(self.init_file.read_text(encoding="utf-8"))
        self.assertTrue(state["declined"])

    def test_5_init_card_buttons_follow_command_spec(self) -> None:
        """与三件事卡片同一规范：按钮全部 action.type=command、标签<=40、每步<=4 个。"""
        prompts = ["", "初始化·开始采访", "初始化·选模式③", "初始化·早晚双时段"]
        for prompt in prompts:
            card = self.turn(prompt)["presentation"]
            buttons = [b for block in card["blocks"] if block["type"] == "buttons" for b in block["buttons"]]
            self.assertTrue(1 <= len(buttons) <= 4)
            for b in buttons:
                self.assertEqual(b["action"]["type"], "command")
                self.assertLessEqual(len(b["label"]), 40)
        # 拒绝后无卡片
        self.assertIsNone(self.turn("初始化·暂不")["presentation"])

    def test_6_ruler_requires_completion(self) -> None:
        self.turn("初始化·开始采访")
        self.set_goals("尺子测试目标")
        self.assertIsNone(norm.goals_ruler(self.init_file), "未确认/未完成前不提供尺子")
        self.turn("初始化·确认目标")
        self.turn("初始化·选模式②")
        self.turn("初始化·早晚双时段")
        self.turn("确认生成")
        self.assertIsNotNone(norm.goals_ruler(self.init_file))
    def test_7_goals_md_identity_line_is_well_formed(self) -> None:
        """回归：identity 默认值曾带「的人」，与模板叠加成「…的人的人」。"""
        self.turn("初始化·开始采访")
        self.set_goals("身份行测试目标")
        self.turn("初始化·确认目标")
        self.turn("初始化·选模式②")
        self.turn("初始化·早晚双时段")
        self.turn("确认生成")
        line = next(l for l in self.goals.read_text(encoding="utf-8").splitlines() if "定位" in l)
        self.assertNotIn("的人的人", line)
        self.assertIn("把精力花在最重要的事上", line)  # 中性默认，不含预设人设
        self.assertNotIn("言出必行", line)

    def test_8_user_text_is_direct_and_step_specific(self) -> None:
        """直答文案：每一步都有标题与流程条；拒绝分支无卡片；完成分支告知 GOALS.md。"""
        r1 = self.turn("")
        self.assertIn("教练初始化（1/4）", r1["userText"])
        self.assertTrue(r1["directReply"])
        self.assertIn("📊 流程｜", r1["userText"])
        self.turn("初始化·开始采访")
        self.set_goals("直答测试目标")
        self.turn("初始化·确认目标")
        r3 = self.turn("初始化·选模式②")
        self.assertIn("教练初始化（3/4）", r3["userText"])
        r4 = self.turn("初始化·早晚双时段")
        self.assertIn("核心目标尺子", r4["userText"])
        done = self.turn("确认生成")
        self.assertIn("初始化完成", done["userText"])
        self.assertIn("GOALS.md", done["userText"])
        again = self.turn("初始化·暂不")
        self.assertIn("先不初始化", again["userText"])
        self.assertIsNone(again["presentation"])


if __name__ == "__main__":
    unittest.main()
