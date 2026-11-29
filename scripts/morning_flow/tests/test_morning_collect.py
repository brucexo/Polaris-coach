from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "morning_collect.py"
SPEC = importlib.util.spec_from_file_location("morning_collect", MODULE_PATH)
assert SPEC and SPEC.loader
collect = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = collect
SPEC.loader.exec_module(collect)


class MorningCollectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tempdir.name) / "state" / "morning"
        self.v2_config = Path(self.tempdir.name) / "state" / "morning-main-agent-v2-live.json"
        self.patch = mock.patch.object(collect, "STATE_DIR", self.state_dir)
        self.config_patch = mock.patch.object(collect, "V2_LIVE_CONFIG", self.v2_config)
        self.patch.start()
        self.config_patch.start()

    def tearDown(self) -> None:
        self.config_patch.stop()
        self.patch.stop()
        self.tempdir.cleanup()

    def result(self) -> dict:
        return {
            "reason": "测试依据",
            "proposal": {
                "frog": {"A": "任务一 A", "B": "任务一 B"},
                "p2": {"A": "任务二 A", "B": "任务二 B"},
                "p3": {"A": "任务三 A", "B": "任务三 B"},
            },
        }

    def test_initial_pending_keeps_internal_id_and_starts_at_version_one(self) -> None:
        result = self.result()
        path = collect.write_pending(result)
        state = json.loads(path.read_text(encoding="utf-8"))

        self.assertRegex(state["proposalId"], r"^M-\d{8}-[A-F0-9]{8}$")
        self.assertIn("【晨间计划｜等你拍板】", state["prompt"])
        self.assertEqual(result["proposalId"], state["proposalId"])
        self.assertEqual(state["status"], "awaiting_delivery")
        self.assertEqual(state["draftVersion"], 1)
        self.assertNotEqual(state.get("replyOwner"), "main_agent_v2")

    def test_v2_live_pilot_marks_new_pending_for_main_agent_ownership(self) -> None:
        today = collect.now_shanghai().strftime("%Y-%m-%d")
        self.v2_config.parent.mkdir(parents=True, exist_ok=True)
        self.v2_config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "enabledDates": [today],
                    "ownerSenderId": "owner-live@example",
                }
            ),
            encoding="utf-8",
        )

        path = collect.write_pending(self.result())
        state = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(state["schemaVersion"], 1)
        self.assertEqual(state["mode"], "live")
        self.assertEqual(state["stateRevision"], 1)
        self.assertEqual(state["replyOwner"], "main_agent_v2")
        self.assertEqual(state["visibleReplyOwner"], "main_agent_v2")
        self.assertEqual(state["ownerSenderId"], "owner-live@example")
        self.assertEqual(state["v2Pilot"]["mode"], "live")
        self.assertIn("Main Agent 会直接和你聊天确认", state["prompt"])

    def test_applied_day_is_not_recreated_by_a_duplicate_collect_run(self) -> None:
        original_result = self.result()
        path = collect.write_pending(original_result)
        state = json.loads(path.read_text(encoding="utf-8"))
        state["status"] = "applied"
        path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

        duplicate_result = self.result()
        collect.write_pending(duplicate_result)
        unchanged = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(unchanged["status"], "applied")
        self.assertEqual(duplicate_result["proposalId"], state["proposalId"])

    def test_awaiting_delivery_is_not_recreated_by_a_duplicate_collect_run(self) -> None:
        original_result = self.result()
        path = collect.write_pending(original_result)
        state = json.loads(path.read_text(encoding="utf-8"))
        state["outboundQueue"] = [{"id": "outbound-existing", "status": "awaiting_wechat_recovery"}]
        path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

        duplicate_result = self.result()
        collect.write_pending(duplicate_result)
        unchanged = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(unchanged["outboundQueue"][0]["id"], "outbound-existing")
        self.assertEqual(duplicate_result["proposalId"], state["proposalId"])

    @mock.patch("builtins.print")
    def test_main_delivers_explicitly_and_suppresses_cron_announce(self, print_mock: mock.Mock) -> None:
        with (
            mock.patch.object(collect, "build_prompt", return_value="prompt"),
            mock.patch.object(collect, "call_llm", return_value=self.result()),
            mock.patch.object(collect, "deliver_pending", return_value={"ok": True, "route": "primary"}) as deliver,
        ):
            exit_code = collect.main()

        self.assertEqual(exit_code, 0)
        deliver.assert_called_once()
        print_mock.assert_called_once_with("NO_REPLY")


if __name__ == "__main__":
    unittest.main()


class GoalsRulerTests(unittest.TestCase):
    """出题员读 GOALS.md：有目标时硬性挂钩，无目标时不编造。"""

    def test_goals_blocks_without_file_tell_model_not_to_invent(self) -> None:
        block, rule = collect.goals_prompt_blocks("")
        self.assertIn("尚未初始化", block)
        self.assertIn("不要编造目标", rule)

    def test_goals_blocks_distill_only_goal_sections(self) -> None:
        goals_md = (
            "# 🎯 核心目标与身份北极星 (GOALS.md)\n\n"
            "## 🌟 我是谁\n- 我是言出必行的人\n\n"
            "## 🚀 本阶段核心目标\n1. 主业成交与回款\n2. AI 商业化 MVP\n\n"
            "## 🎯 每日高杠杆动作\n  1. 催签约与尾款\n  2. 做 AI 工具最小闭环\n\n"
            "## 📐 每日三件事规划流派：双飞轮复利\n- 不该出现在提示词里的流派细节\n"
        )
        block, rule = collect.goals_prompt_blocks(goals_md)
        self.assertIn("主业成交与回款", block)
        self.assertIn("催签约与尾款", block)
        self.assertNotIn("言出必行", block)        # 身份段不进提示词
        self.assertNotIn("流派细节", block)        # 流派段不进提示词
        self.assertIn("最高优先级", rule)
        self.assertIn("与核心目标无关", rule)

    def test_build_prompt_includes_goals_block(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "GOALS.md").write_text("## 🚀 本阶段核心目标\n1. 测试目标\n", encoding="utf-8")
            with mock.patch.object(collect, "WORKSPACE", ws), mock.patch.object(
                collect, "current_board_tasks", return_value="看板为空"
            ):
                prompt = collect.build_prompt()
        self.assertIn("【本阶段核心目标与每日高杠杆动作", prompt)
        self.assertIn("测试目标", prompt)
        self.assertIn("目标挂钩铁律", prompt)
        self.assertIn("主人", prompt)  # 称呼不再写死
