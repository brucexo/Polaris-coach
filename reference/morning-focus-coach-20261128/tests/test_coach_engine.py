#!/usr/bin/env python3
"""Comprehensive test suite for Morning Focus Coach (Core Engine, Feishu Cards, Hermes & Codex adapters)."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.engine import MorningCoachEngine  # noqa: E402
from core.cli import execute_rpc, handle_quick_command  # noqa: E402
import importlib.util as _ilu  # noqa: E402
from importlib.machinery import SourceFileLoader as _SFL  # noqa: E402

# 2026-11-29 归档：Hermes 根入口以 .reference 后缀存放（避免被插件加载器识别），按路径加载
_hermes_path = REPO_ROOT / "manifests" / "hermes_root__init__.py.reference"
_spec = _ilu.spec_from_file_location("hermes_root_entry", _hermes_path, loader=_SFL("hermes_root_entry", str(_hermes_path)))
hermes_plugin = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(hermes_plugin)
sys.modules["__init__"] = hermes_plugin  # mcp_server.py 以包名方式引用根入口，归档里用别名顶上
import mcp_server  # noqa: E402


class TestMorningFocusCoach(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="morning-coach-test-")
        self.workspace = Path(self._tmp)
        self.engine = MorningCoachEngine(
            workspace_dir=self.workspace,
            now_iso="2026-11-28T08:05:00+08:00",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _assert_feishu_presentation_valid(self, presentation: dict) -> None:
        """Verify card strictly obeys @openclaw/feishu FEISHU_PRESENTATION_CAPABILITIES."""
        self.assertIsInstance(presentation, dict)
        self.assertTrue(presentation.get("title"))
        self.assertIn(presentation.get("tone"), ("neutral", "info", "success", "warning", "danger"))
        blocks = presentation.get("blocks", [])
        self.assertTrue(len(blocks) > 0)
        total_buttons = 0
        for blk in blocks:
            if blk.get("type") == "buttons":
                btns = blk.get("buttons", [])
                for btn in btns:
                    total_buttons += 1
                    self.assertLessEqual(len(btn["label"]), 40, f"Button label too long for Feishu: {btn['label']}")
                    self.assertEqual(btn.get("action", {}).get("type"), "command")
                    self.assertTrue(btn["action"].get("command"))
        self.assertLessEqual(total_buttons, 20, "Feishu card exceeds 20 button limit")

    def test_1_onboarding_4_steps_and_socratic_inspiration_generates_goals_md(self) -> None:
        # Step 1: start onboarding
        r1 = handle_quick_command(self.engine, "morning:init:start")
        self.assertTrue(r1["handled"])
        self.assertEqual(r1["state"]["step"], 1)
        self._assert_feishu_presentation_valid(r1["presentation"])

        # Step 1 -> 2: pick dual_flywheel methodology
        r2 = handle_quick_command(self.engine, "morning:init:mode:dual_flywheel")
        self.assertEqual(r2["state"]["step"], 2)
        self.assertEqual(r2["state"]["methodology"], "dual_flywheel")
        self._assert_feishu_presentation_valid(r2["presentation"])

        # Step 2 -> 3: pick evening + morning schedule
        r3 = handle_quick_command(self.engine, "morning:init:schedule:evening_and_morning")
        self.assertEqual(r3["state"]["step"], 3)
        self._assert_feishu_presentation_valid(r3["presentation"])

        # Step 3a: user asks coach for Socratic inspiration ("我还没想透，请教练启发我")
        r3_inspire = handle_quick_command(self.engine, "morning:init:inspire")
        self.assertTrue(r3_inspire["state"]["needsInspiration"])
        self.assertIn("焦点倒推问题", r3_inspire["text"])
        self._assert_feishu_presentation_valid(r3_inspire["presentation"])

        # Step 3b -> 4: select inspired high-leverage preset
        r4 = handle_quick_command(self.engine, "morning:init:goal_preset:dual_core")
        self.assertEqual(r4["state"]["step"], 4)
        self._assert_feishu_presentation_valid(r4["presentation"])

        # Step 4 -> finish: writes GOALS.md
        r_fin = handle_quick_command(self.engine, "morning:init:finish")
        self.assertTrue(r_fin["state"]["completed"])
        self.assertTrue(self.engine.goals_path.exists())
        goals_text = self.engine.goals_path.read_text(encoding="utf-8")
        self.assertIn("双飞轮复利模式", goals_text)
        self.assertIn("言出必行", goals_text)

    def test_2_feishu_card_pick_and_instant_safe_journal_write(self) -> None:
        # Open today's card
        card_res = handle_quick_command(self.engine, "morning:card")
        self.assertTrue(card_res["handled"])
        self._assert_feishu_presentation_valid(card_res["presentation"])

        # Pick frog B and p2 B via Feishu button commands
        p1 = handle_quick_command(self.engine, "morning:pick:frog:B")
        self.assertEqual(p1["state"]["selectedCodes"]["frog"], "B")
        p2 = handle_quick_command(self.engine, "morning:pick:p2:B")
        self.assertEqual(p2["state"]["selectedCodes"]["p2"], "B")

        # Confirm and write to journal
        c_res = handle_quick_command(self.engine, "morning:confirm")
        self.assertTrue(c_res["ok"])
        self.assertEqual(c_res["kind"], "confirmed_write")
        self._assert_feishu_presentation_valid(c_res["presentation"])

        jp = self.engine.journal_path()
        self.assertTrue(jp.exists())
        journal_content = jp.read_text(encoding="utf-8")
        self.assertIn("## 二、☀️ 今日聚焦", journal_content)
        self.assertIn("深度跟进2位老客户复购或转介绍", journal_content)
        self.assertIn("今日完成标准", journal_content)
        self.assertIn("## 一、🌙 开场", journal_content)
        self.assertIn("## 三、📝 记录", journal_content)

    def test_3_late_wake_half_day_rescue_mode(self) -> None:
        # User wakes up at 14:35 PM and triggers half-day rescue
        late_engine = MorningCoachEngine(
            workspace_dir=self.workspace,
            now_iso="2026-11-28T14:35:00+08:00",
        )
        res = handle_quick_command(late_engine, "morning:rescue:halfday")
        self.assertTrue(res["ok"])
        self.assertEqual(res["kind"], "half_day_rescue")
        state = res["writeResult"]["state"]
        self.assertTrue(state["halfDayMode"])
        self.assertIn("半日微缩必胜版", state["selected"]["frog"]["doneCriteria"])
        self.assertIn("半日救场", state["selected"]["p2"]["task"])
        journal_text = late_engine.journal_path().read_text(encoding="utf-8")
        self.assertIn("半日救场模式", journal_text)

    def test_4_mid_day_pivot_and_max_2_daily_amends_limit(self) -> None:
        # Initial confirm write (writeCount=1, amendCount=0)
        r0 = handle_quick_command(self.engine, "morning:confirm")
        self.assertTrue(r0["ok"])
        self.assertEqual(r0["writeResult"]["amendCount"], 0)
        self.assertEqual(r0["writeResult"]["remainingAmends"], 2)

        # 1st mid-day pivot: downgrade completion criteria (amendCount=1, remaining=1)
        r1 = handle_quick_command(self.engine, "morning:pivot:downgrade")
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["writeResult"]["amendCount"], 1)
        self.assertEqual(r1["writeResult"]["remainingAmends"], 1)
        self.assertTrue(r1["writeResult"]["backupPath"])
        self.assertTrue(Path(r1["writeResult"]["backupPath"]).exists())

        # 2nd mid-day pivot: swap task (amendCount=2, remaining=0)
        r2 = handle_quick_command(self.engine, "morning:pivot:swap")
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["writeResult"]["amendCount"], 2)
        self.assertEqual(r2["writeResult"]["remainingAmends"], 0)

        # 3rd mid-day pivot on same day -> blocked by maxDailyAmends=2!
        r3 = handle_quick_command(self.engine, "morning:pivot:minimal")
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["kind"], "max_amends")
        self.assertIn("补一条", r3["text"])

        # But "补一条" (append_note) still works anytime!
        note_res = self.engine.append_note("补一条：下午临时帮张总审完了补充协议")
        self.assertTrue(note_res["ok"])
        journal_text = self.engine.journal_path().read_text(encoding="utf-8")
        self.assertIn("### 今日补充", journal_text)
        self.assertIn("下午临时帮张总审完了补充协议", journal_text)

    def test_5_upstream_3_element_task_capture_valve_and_noise_profile(self) -> None:
        # Missing goalTag and doneCriteria -> coach prompts for clarification
        incomplete = self.engine.capture_task(task="弄一下阿罗哈的事情")
        self.assertFalse(incomplete["ok"])
        self.assertTrue(incomplete["needsClarification"])
        self.assertEqual(len(incomplete["missingFields"]), 2)

        # Complete 3-element task -> saved to BACKLOG.md
        complete = self.engine.capture_task(
            task="起草阿罗哈年度财务顾问合同",
            goal_tag="🎯目标A·20万业绩成交",
            done_criteria="发出PDF合同并约好周五面签",
        )
        self.assertTrue(complete["ok"])
        self.assertFalse(complete["needsClarification"])
        backlog_text = (self.workspace / "BACKLOG.md").read_text(encoding="utf-8")
        self.assertIn("[🎯目标A·20万业绩成交] 起草阿罗哈年度财务顾问合同", backlog_text)
        self.assertIn("发出PDF合同并约好周五面签", backlog_text)

        # Progressive noise recording
        n1 = handle_quick_command(self.engine, "morning:noise:perfectionism")
        self.assertTrue(n1["ok"])
        self.assertIn("低效完美主义", n1["noiseResult"]["coachTip"])

    def test_6_hermes_and_codex_mcp_plugin_adapters(self) -> None:
        # Hermes plugin registration
        ctx = MagicMock()
        hermes_plugin.register(ctx)
        self.assertTrue(ctx.register_hook.called)
        self.assertTrue(ctx.register_tool.called)

        # Codex / generic MCP server initialize + tools/list + tools/call
        init_resp = mcp_server.handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "morning-focus-coach")

        list_resp = mcp_server.handle_mcp_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = list_resp["result"]["tools"]
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["name"], "morning_coach")

        call_resp = mcp_server.handle_mcp_request({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "morning_coach",
                "arguments": {"action": "north_star", "workspaceDir": str(self.workspace)},
            },
        })
        self.assertFalse(call_resp["result"]["isError"])
        self.assertIn("今日北极星", call_resp["result"]["content"][0]["text"])

    def test_7_zero_hardcoded_personal_privacy_in_source_files(self) -> None:
        """Ensure core, plugin, and adapters contain zero hardcoded personal paths or IDs."""
        # 2026-11-29 归档：禁用清单里的真实值已移除（入库即泄露），仓库级守卫见
        # tests/test_privacy_guard.py；本用例保留结构，仅作占位说明。
        forbidden = [
            "/home/" + "<user>",
            "<wechat_id>",
            "<feishu_open_id>",
            "<telegram_chat_id>",
        ]
        check_files = [
            REPO_ROOT / "core" / "engine.py",
            REPO_ROOT / "core" / "cards.py",
            REPO_ROOT / "core" / "cli.py",
            REPO_ROOT / "plugin" / "index.ts",
            REPO_ROOT / "plugin" / "hook-adapter.mjs",
            REPO_ROOT / "plugin" / "normalizer.py",
            REPO_ROOT / "__init__.py",
            REPO_ROOT / "mcp_server.py",
            REPO_ROOT / "config.example.json",
        ]
        # 归档只保留了 core/ 与 MCP 部分；未归档的文件跳过
        check_files = [path for path in check_files if path.exists()]
        for path in check_files:
            text = path.read_text(encoding="utf-8")
            for token in forbidden:
                self.assertNotIn(token, text, f"Privacy leak '{token}' found in {path}")


if __name__ == "__main__":
    unittest.main()
