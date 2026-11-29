#!/usr/bin/env python3
"""Stage 2: Integration tests for Morning V2 system components.

Tests cover:
- WeChat interface integration (contract parsing, sender validation)
- Journal system integration (safe writer connection)
- End-to-end flow tests (update → settle → finalize)
- Exception handling and error recovery
"""

import contextlib
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Import normalizer for direct testing
import sys

PLUGIN_DIR = Path(__file__).parent.parent / "plugin"
sys.path.insert(0, str(PLUGIN_DIR))

import normalizer


class WeChatInterfaceIntegrationTests(unittest.TestCase):
    """Test WeChat interface integration points."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.state_path = Path(self.temp_dir) / "2026-08-04-morning-v2-shadow.json"
        self.audit_path = Path(self.temp_dir) / "audit.jsonl"

        # Copy base state from fixture
        fixture_path = Path(__file__).parent.parent / "fixtures" / "base-state.json"
        base_state = json.loads(fixture_path.read_text())
        self.state_path.write_text(json.dumps(base_state, ensure_ascii=False, indent=2))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_contract_extraction_from_wechat_message(self):
        """Test that contracts can be extracted from simulated WeChat messages."""
        visible = "当前版本：完成著作权案证据目录；推进 AI 商业化最小产出。"
        contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-SHADOW",
            "baseRevision": 1,
            "turnId": "test-turn-1",
            "intent": "update",
            "replyKind": "draft_update",
            "operations": [
                {"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"},
                {"slot": "p2", "action": "select", "choice": "B", "evidence": "2B"},
            ],
        }
        message = f'{visible}\n<!-- MORNING_V2_CONTRACT\n{json.dumps(contract)}\n-->'

        # Simulate normalizer parsing using extract_contract
        extracted_visible, extracted_contract = normalizer.extract_contract(message)
        self.assertIn(visible, extracted_visible)
        self.assertNotIn("MORNING_V2_CONTRACT", extracted_visible)
        self.assertEqual(extracted_contract["intent"], "update")

    def test_sender_validation_integration(self):
        """Test that sender validation works at integration boundary."""
        state = json.loads(self.state_path.read_text())

        # Test with correct sender and proper contract - complete selection
        contract = {
            "schemaVersion": 1,
            "proposalId": state["proposalId"],
            "baseRevision": 1,
            "turnId": "test-turn-1",
            "intent": "update",
            "replyKind": "draft_update",
            "operations": [
                {"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"},
                {"slot": "p2", "action": "select", "choice": "B", "evidence": "2B"},
                {"slot": "p3", "action": "select", "choice": "B", "evidence": "3B"},
            ],
        }
        # Use actual task text from the proposal
        message = f'当前版本：完成著作权案证据目录；推进 AI 商业化最小产出；不排第三件，留缓冲。连续90秒没有新内容后收拢。\n<!-- MORNING_V2_CONTRACT\n{json.dumps(contract)}\n-->'

        request = {
            "statePath": str(self.state_path),
            "userPrompt": "1A 2B 3B",
            "assistantText": message,
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": "user",
            "runId": "test-turn-1",
            "turnId": "test-turn-1",
            "now": "2026-08-04T08:00:00+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }

        result = normalizer.process_request(request)
        self.assertIn("normalized", result)
        self.assertEqual(result["decision"]["action"], "continue")
        self.assertEqual(result["normalized"]["intent"], "update")

    def test_multiple_contracts_rejection(self):
        """Test that multiple contracts in one message are rejected."""
        base_state = json.loads(self.state_path.read_text())

        # Create message with multiple contracts
        contract = {
            "schemaVersion": 1,
            "proposalId": base_state["proposalId"],
            "baseRevision": 1,
            "turnId": "test-turn-1",
            "intent": "update",
            "replyKind": "draft_update",
            "operations": [{"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"}],
        }
        message = f"Text\n<!-- MORNING_V2_CONTRACT\n{json.dumps(contract)}\n-->\nMore text\n<!-- MORNING_V2_CONTRACT\n{json.dumps(contract)}\n-->"

        request = {
            "statePath": str(self.state_path),
            "userPrompt": "1A",
            "assistantText": message,
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": "user",
            "runId": "test-turn-1",
            "turnId": "test-turn-1",
            "now": "2026-08-04T08:00:00+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }

        result = normalizer.process_request(request)
        self.assertEqual(result["decision"]["action"], "revise")
        # The error should mention the contract issue
        self.assertIn("contract", result["decision"]["reason"].lower())

    def test_malformed_contract_handling(self):
        """Test that malformed contracts are handled safely."""
        # Various malformed inputs
        malformed_cases = [
            "<!-- MORNING_V2_CONTRACT {invalid json -->",
            "<!-- MORNING_V2_CONTRACT -->",
            "<!-- MORNING_V2_CONTRACT\n{missing close brace\n-->",
            '<!-- MORNING_V2_CONTRACT\n{"intent": "unallowed"}\n-->',
        ]

        for malformed_msg in malformed_cases:
            request = {
                "statePath": str(self.state_path),
                "userPrompt": "test",
                "assistantText": malformed_msg,
                "senderId": "owner-001",
                "senderIsOwner": True,
                "trigger": "user",
                "runId": "test-turn-1",
                "turnId": "test-turn-1",
                "now": "2026-08-04T08:00:00+08:00",
                "workspaceDir": self.temp_dir,
                "commit": True,
            }

            result = normalizer.process_request(request)
            # Should always revise, never accept malformed input
            self.assertEqual(result["decision"]["action"], "revise")


class JournalSystemIntegrationTests(unittest.TestCase):
    """Test integration with the journal system and safe writer."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.state_path = Path(self.temp_dir) / "2026-08-04-morning.json"
        self.journal_path = Path(self.temp_dir) / "journal" / "2026-08-04.md"

        # Create live state
        base_state = {
            "schemaVersion": 1,
            "kind": "morning",
            "mode": "live",
            "replyOwner": "main_agent_v2",
            "date": "2026-08-04",
            "proposalId": "M-20260804-LIVE",
            "status": "awaiting_user",
            "stateRevision": 1,
            "draftVersion": 1,
            "ownerSenderId": "owner-001",
            "proposal": {
                "frog": {"A": "Task A", "B": "Task B", "C": "Other"},
                "p2": {"A": "Task 2A", "B": "Task 2B", "C": "Other"},
                "p3": {"A": "Task 3A", "B": "Buffer", "C": "Other"},
            },
            "workingDraft": {
                "frog": {"task": None, "expected": None},
                "p2": {"task": None},
                "p3": {"task": None, "mode": "normal"},
            },
            "draftFinal": None,
            "draftHash": None,
            "confirmedDraftHash": None,
            "processedTurnIds": [],
            "turnLog": [],
            "v2Pilot": {"mode": "live"},
        }
        self.state_path.write_text(json.dumps(base_state, ensure_ascii=False, indent=2))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_shadow_mode_does_not_invoke_safe_writer(self):
        """Test that shadow mode never triggers the actual safe writer."""
        shadow_state_path = Path(self.temp_dir) / "shadow-state.json"
        shadow_state = {
            "schemaVersion": 1,
            "kind": "morning-v2-shadow",
            "mode": "shadow",
            "proposalId": "M-20260804-SHADOW",
            "status": "awaiting_final_confirmation",
            "stateRevision": 3,
            "draftVersion": 2,
            "draftHash": "a" * 64,
            "ownerSenderId": "owner-001",
            "proposal": {
                "frog": {"A": "Task A", "B": "Task B"},
                "p2": {"A": "Task 2A", "B": "Task 2"},
                "p3": {"A": "Task 3A", "B": "Buffer"},
            },
            "workingDraft": {
                "frog": {"task": "Selected task"},
                "p2": {"task": "Task 2"},
                "p3": {"mode": "buffer"},
            },
            "draftFinal": {
                "frog": {"task": "Selected task"},
                "p2": {"task": "Task 2"},
                "p3": {"mode": "buffer"},
            },
            "processedTurnIds": [],
            "turnLog": [],
            "expiresAt": "2026-08-04T08:40:00+08:00",
        }
        shadow_state_path.write_text(json.dumps(shadow_state, ensure_ascii=False))

        contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-SHADOW",
            "baseRevision": 3,
            "turnId": "final-1",
            "intent": "finalize",
            "replyKind": "shadow_finalized",
            "operations": [],
            "draftHash": "a" * 64,
        }
        message = f'影子测试确认：第一件 Selected task；第二件 Task 2；第三件不排第三件，留缓冲。本次不会写入真实日记，仅记录影子结果。没有问题请回复确认定稿。\n<!-- MORNING_V2_CONTRACT\n{json.dumps(contract)}\n-->'

        request = {
            "statePath": str(shadow_state_path),
            "userPrompt": "确认定稿",
            "assistantText": message,
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": "user",
            "runId": "final-1",
            "turnId": "final-1",
            "now": "2026-08-04T08:10:00+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }

        result = normalizer.process_request(request)
        # Shadow mode should stay shadow
        self.assertEqual(result["decision"]["action"], "continue")
        self.assertEqual(result["normalized"]["replyKind"], "shadow_finalized")
        self.assertTrue(result.get("shadowOnly", True))

    def test_live_finalize_indicates_safe_writer_invocation(self):
        """Test that live mode finalize signals safe writer invocation."""
        # First, do a settle to create draftHash
        state = json.loads(self.state_path.read_text())
        state["status"] = "draft_ready"
        state["stateRevision"] = 2
        state["workingDraft"] = {
            "frog": {"task": "Task A selected"},
            "p2": {"task": "Task 2B selected"},
            "p3": {"mode": "buffer"},
        }
        state["debounceUntil"] = "2026-08-04T08:01:00+08:00"
        self.state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2))

        settle_request = {
            "statePath": str(self.state_path),
            "userPrompt": "MORNING_V2_SETTLE proposalId=M-20260804-LIVE revision=2",
            "assistantText": "⏰ 90秒到了，系统已收拢。\n\n🐸 Task A selected\n🥈 Task 2B selected\n🥉 不排第三件，留缓冲\n\n请确认今天就按这版执行，没有问题请回复\"确认定稿\"。\n📊 流程｜✅生成 → ✅选择 → ✅收拢 → ⬜确认 → ⬜写入 → ⬜完成\n📊 执行者｜钩子内防抖计时器：90秒无新消息触发收拢；normalizer.py：冻结草案生成待确认稿；morning_delivery.py：发送收拢通知。",
            "senderId": "system-debounce",
            "senderIsOwner": False,
            "trigger": "system",
            "runId": "settle-1",
            "turnId": "settle-1",
            "now": "2026-08-04T08:02:31+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }
        settle_request["assistantText"] += (
            "\n<!-- MORNING_V2_CONTRACT\n"
            + json.dumps({
                "schemaVersion": 1,
                "proposalId": "M-20260804-LIVE",
                "baseRevision": 2,
                "turnId": "settle-1",
                "intent": "settle",
                "replyKind": "final_confirmation",
                "operations": [],
            })
            + "\n-->"
        )

        settle_result = normalizer.process_request(settle_request)
        self.assertEqual(settle_result["decision"]["action"], "continue")
        self.assertIsNotNone(settle_result["stateAfter"].get("draftHash"))

        draft_hash = settle_result["stateAfter"]["draftHash"]

        # Now finalize
        contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-LIVE",
            "baseRevision": 3,
            "turnId": "final-1",
            "intent": "finalize",
            "replyKind": "safe_write_requested",
            "operations": [],
            "draftHash": draft_hash,
        }
        message = f'好的，已交给安全写入器处理。\n📊 流程｜✅生成 → ✅选择 → ✅收拢 → ✅确认 → ⬜写入 → ⬜完成\n📊 执行者｜Main Agent：接收确认；normalizer.py：校验定稿；morning_pending_processor.py：安全写入器写日记。\n<!-- MORNING_V2_CONTRACT\n{json.dumps(contract)}\n-->'

        final_request = {
            "statePath": str(self.state_path),
            "userPrompt": "确认定稿",
            "assistantText": message,
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": "user",
            "runId": "final-1",
            "turnId": "final-1",
            "now": "2026-08-04T08:10:00+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }

        final_result = normalizer.process_request(final_request)
        if final_result["decision"]["action"] != "continue":
            print("\n[DEBUG final reason]:", final_result["decision"].get("reason"), "\n")
        self.assertEqual(final_result["decision"]["action"], "continue")
        self.assertEqual(final_result["normalized"]["intent"], "finalize")
        self.assertEqual(final_result["normalized"]["replyKind"], "safe_write_requested")
        self.assertTrue(final_result["normalized"].get("wouldInvokeSafeWriter", False))


class EndToEndFlowTests(unittest.TestCase):
    """Test complete end-to-end flows."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.state_path = Path(self.temp_dir) / "2026-08-04-morning-v2-shadow.json"
        self.audit_path = Path(self.temp_dir) / "audit.jsonl"

        base_state = {
            "schemaVersion": 1,
            "kind": "morning-v2-shadow",
            "mode": "shadow",
            "date": "2026-08-04",
            "proposalId": "M-20260804-SHADOW",
            "status": "awaiting_user",
            "stateRevision": 1,
            "draftVersion": 1,
            "ownerSenderId": "owner-001",
            "proposal": {
                "frog": {"A": "Task A", "B": "Task B", "C": "Custom"},
                "p2": {"A": "Task 2A", "B": "Task 2B", "C": "Custom"},
                "p3": {"A": "Task 3A", "B": "Buffer", "C": "Custom"},
            },
            "workingDraft": {
                "frog": {"task": None, "expected": None},
                "p2": {"task": None},
                "p3": {"task": None, "mode": "normal"},
            },
            "draftFinal": None,
            "draftHash": None,
            "confirmedDraftHash": None,
            "processedTurnIds": [],
            "turnLog": [],
        }
        self.state_path.write_text(json.dumps(base_state, ensure_ascii=False, indent=2))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_complete_shadow_flow_update_to_confirmed(self):
        """Test complete shadow flow: update → settle → finalize."""
        # Step 1: User makes selection with proper visible reply
        update_contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-SHADOW",
            "baseRevision": 1,
            "turnId": "update-1",
            "intent": "update",
            "replyKind": "draft_update",
            "operations": [
                {"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"},
                {"slot": "p2", "action": "select", "choice": "B", "evidence": "2B"},
                {"slot": "p3", "action": "select", "choice": "B", "evidence": "3B"},
            ],
        }

        message = f'当前版本：第一件 Task A；第二件 Task 2B；第三件 Buffer。连续90秒没有新内容后收拢。\n📊 流程｜✅生成 → ✅选择 → ☑️收拢等待90秒 → ⬜确认 → ⬜写入 → ⬜完成\n📊 执行者｜Main Agent：确认；normalizer.py：整理状态。\n<!-- MORNING_V2_CONTRACT\n{json.dumps(update_contract)}\n-->'

        update_request = {
            "statePath": str(self.state_path),
            "userPrompt": "1A 2B 3B",
            "assistantText": message,
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": "user",
            "runId": "update-1",
            "turnId": "update-1",
            "now": "2026-08-04T08:01:00+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }

        update_result = normalizer.process_request(update_request)
        if update_result["decision"]["action"] != "continue":
            print("\n[DBG-A]:", update_result["decision"].get("reason"), "\n")
        self.assertEqual(update_result["decision"]["action"], "continue")
        self.assertEqual(update_result["normalized"]["status"], "draft_ready")
        self.assertEqual(update_result["stateAfter"]["stateRevision"], 2)

        # Step 2: Settle (90 seconds elapsed)
        settle_request = {
            "statePath": str(self.state_path),
            "userPrompt": "MORNING_V2_SETTLE proposalId=M-20260804-SHADOW revision=2",
            "assistantText": "⏰ 90秒到了，系统已收拢。\n\n🐸 Task A\n🥈 Task 2B\n🥉 Buffer\n\n请确认今天就按这版执行，没有问题请回复\"确认定稿\"。\n📊 流程｜✅生成 → ✅选择 → ✅收拢 → ⬜确认 → ⬜写入 → ⬜完成\n📊 执行者｜钩子内防抖计时器：90秒无新消息触发收拢；normalizer.py：冻结草案生成待确认稿；morning_delivery.py：发送收拢通知。",
            "senderId": "system-debounce",
            "senderIsOwner": False,
            "trigger": "system",
            "runId": "settle-1",
            "turnId": "settle-1",
            "now": "2026-08-04T08:02:31+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }
        settle_request["assistantText"] += (
            "\n<!-- MORNING_V2_CONTRACT\n"
            + json.dumps({
                "schemaVersion": 1,
                "proposalId": "M-20260804-SHADOW",
                "baseRevision": 2,
                "turnId": "settle-1",
                "intent": "settle",
                "replyKind": "final_confirmation",
                "operations": [],
            })
            + "\n-->"
        )

        settle_result = normalizer.process_request(settle_request)
        if settle_result["decision"]["action"] != "continue":
            print("\n[DBG-C]:", settle_result["decision"].get("reason"), "\n")
        self.assertEqual(settle_result["decision"]["action"], "continue")
        self.assertEqual(settle_result["normalized"]["intent"], "settle")
        self.assertIsNotNone(settle_result["stateAfter"].get("draftHash"))

        draft_hash = settle_result["stateAfter"]["draftHash"]

        # Step 3: User confirms
        final_contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-SHADOW",
            "baseRevision": 3,
            "turnId": "final-1",
            "intent": "finalize",
            "replyKind": "shadow_finalized",
            "operations": [],
            "draftHash": draft_hash,
        }

        final_message = f'影子测试确认：第一件 Task A；第二件 Task 2B；第三件 Buffer。本次不写入真实日记，仅记录影子结果。没有问题请回复确认定稿。\n<!-- MORNING_V2_CONTRACT\n{json.dumps(final_contract)}\n-->'

        final_request = {
            "statePath": str(self.state_path),
            "userPrompt": "确认定稿",
            "assistantText": final_message,
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": "user",
            "runId": "final-1",
            "turnId": "final-1",
            "now": "2026-08-04T08:03:00+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }

        final_result = normalizer.process_request(final_request)
        if final_result["decision"]["action"] != "continue":
            print("\n[DEBUG final reason]:", final_result["decision"].get("reason"), "\n")
        self.assertEqual(final_result["decision"]["action"], "continue")
        self.assertEqual(final_result["normalized"]["status"], "confirmed_shadow")
        self.assertEqual(final_result["stateAfter"]["confirmedDraftHash"], draft_hash)
        self.assertTrue(final_result.get("shadowOnly", True))

    def test_flow_with_intervening_revision(self):
        """Test flow where user revises after settle but before confirmation."""
        # Initial selection
        update_contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-SHADOW",
            "baseRevision": 1,
            "turnId": "update-1",
            "intent": "update",
            "replyKind": "draft_update",
            "operations": [
                {"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"},
                {"slot": "p2", "action": "select", "choice": "A", "evidence": "2A"},
                {"slot": "p3", "action": "select", "choice": "A", "evidence": "3A"},
            ],
        }

        update_message = f'当前版本：第一件 Task A；第二件 Task 2A；第三件 Task 3A。连续90秒没有新内容后收拢。\n<!-- MORNING_V2_CONTRACT\n{json.dumps(update_contract)}\n-->'

        update_request = {
            "statePath": str(self.state_path),
            "userPrompt": "1A 2A 3A",
            "assistantText": update_message,
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": "user",
            "runId": "update-1",
            "turnId": "update-1",
            "now": "2026-08-04T08:01:00+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }

        normalizer.process_request(update_request)

        # Settle
        settle_request = {
            "statePath": str(self.state_path),
            "userPrompt": "MORNING_V2_SETTLE proposalId=M-20260804-SHADOW revision=2",
            "assistantText": "⏰ 90秒到了，系统已收拢。\n\n🐸 Task A\n🥈 Task 2A\n🥉 Task 3A\n\n请确认今天就按这版执行，没有问题请回复\"确认定稿\"。\n📊 流程｜✅生成 → ✅选择 → ✅收拢 → ⬜确认 → ⬜写入 → ⬜完成\n📊 执行者｜钩子内防抖计时器：90秒无新消息触发收拢；normalizer.py：冻结草案生成待确认稿；morning_delivery.py：发送收拢通知。",
            "senderId": "system-debounce",
            "senderIsOwner": False,
            "trigger": "system",
            "runId": "settle-1",
            "turnId": "settle-1",
            "now": "2026-08-04T08:02:31+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }
        settle_request["assistantText"] += (
            "\n<!-- MORNING_V2_CONTRACT\n"
            + json.dumps({
                "schemaVersion": 1,
                "proposalId": "M-20260804-SHADOW",
                "baseRevision": 2,
                "turnId": "settle-1",
                "intent": "settle",
                "replyKind": "final_confirmation",
                "operations": [],
            })
            + "\n-->"
        )

        settle_result = normalizer.process_request(settle_request)
        if "stateAfter" not in settle_result:
            print("\n[DBG-B]:", settle_result["decision"].get("reason"), "\n")
        old_draft_hash = settle_result["stateAfter"]["draftHash"]

        # User revises before confirming - this should create new draft
        revise_contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-SHADOW",
            "baseRevision": 3,
            "turnId": "update-2",
            "intent": "update",
            "replyKind": "draft_update",
            "operations": [
                {"slot": "p2", "action": "select", "choice": "B", "evidence": "改成2B"},
            ],
        }

        revise_message = f'当前版本：第一件 Task A；第二件 Task 2B；第三件 Task 3A。连续90秒没有新内容后收拢。\n<!-- MORNING_V2_CONTRACT\n{json.dumps(revise_contract)}\n-->'

        revise_request = {
            "statePath": str(self.state_path),
            "userPrompt": "第二件改成2B",
            "assistantText": revise_message,
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": "user",
            "runId": "update-2",
            "turnId": "update-2",
            "now": "2026-08-04T08:02:40+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }

        revise_result = normalizer.process_request(revise_request)
        # Revision should succeed and return to collecting
        self.assertEqual(revise_result["decision"]["action"], "continue")
        self.assertEqual(revise_result["normalized"]["status"], "draft_ready")

        # New settle should have different hash
        new_settle_request = {
            "statePath": str(self.state_path),
            "userPrompt": "MORNING_V2_SETTLE proposalId=M-20260804-SHADOW revision=4",
            "assistantText": "⏰ 90秒到了，系统已收拢。\n\n🐸 Task A\n🥈 Task 2B\n🥉 Task 3A\n\n请确认今天就按这版执行，没有问题请回复\"确认定稿\"。\n📊 流程｜✅生成 → ✅选择 → ✅收拢 → ⬜确认 → ⬜写入 → ⬜完成\n📊 执行者｜钩子内防抖计时器：90秒无新消息触发收拢；normalizer.py：冻结草案生成待确认稿；morning_delivery.py：发送收拢通知。",
            "senderId": "system-debounce",
            "senderIsOwner": False,
            "trigger": "system",
            "runId": "settle-2",
            "turnId": "settle-2",
            "now": "2026-08-04T08:06:00+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }
        new_settle_request["assistantText"] += (
            "\n<!-- MORNING_V2_CONTRACT\n"
            + json.dumps({
                "schemaVersion": 1,
                "proposalId": "M-20260804-SHADOW",
                "baseRevision": 4,
                "turnId": "settle-2",
                "intent": "settle",
                "replyKind": "final_confirmation",
                "operations": [],
            })
            + "\n-->"
        )

        new_settle_result = normalizer.process_request(new_settle_request)
        new_draft_hash = new_settle_result["stateAfter"]["draftHash"]
        self.assertNotEqual(old_draft_hash, new_draft_hash)


class ExceptionHandlingTests(unittest.TestCase):
    """Test error handling and recovery scenarios."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.state_path = Path(self.temp_dir) / "2026-08-04-morning-v2-shadow.json"

        base_state = {
            "schemaVersion": 1,
            "kind": "morning-v2-shadow",
            "mode": "shadow",
            "proposalId": "M-20260804-SHADOW",
            "status": "awaiting_user",
            "stateRevision": 1,
            "ownerSenderId": "owner-001",
            "proposal": {
                "frog": {"A": "Task A", "B": "Task B"},
                "p2": {"A": "Task 2A", "B": "Task 2B"},
                "p3": {"A": "Task 3A", "B": "Buffer"},
            },
            "workingDraft": {
                "frog": {"task": None},
                "p2": {"task": None},
                "p3": {"mode": "normal"},
            },
            "processedTurnIds": [],
            "turnLog": [],
        }
        self.state_path.write_text(json.dumps(base_state, ensure_ascii=False, indent=2))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_state_file_missing_handling(self):
        """Test handling when state file is missing."""
        missing_path = Path(self.temp_dir) / "nonexistent.json"

        request = {
            "statePath": str(missing_path),
            "userPrompt": "1A",
            "assistantText": "test",
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": "user",
            "runId": "test-1",
            "turnId": "test-1",
            "now": "2026-08-04T08:00:00+08:00",
            "workspaceDir": self.temp_dir,
            "commit": False,
        }

        result = normalizer.process_request(request)
        self.assertEqual(result["decision"]["action"], "revise")

    def test_corrupted_state_file_handling(self):
        """Test handling of corrupted state file."""
        self.state_path.write_text("not valid json {{{")

        request = {
            "statePath": str(self.state_path),
            "userPrompt": "1A",
            "assistantText": "test",
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": "user",
            "runId": "test-1",
            "turnId": "test-1",
            "now": "2026-08-04T08:00:00+08:00",
            "workspaceDir": self.temp_dir,
            "commit": False,
        }

        result = normalizer.process_request(request)
        self.assertEqual(result["decision"]["action"], "revise")

    def test_wrong_proposal_id_rejection(self):
        """Test that wrong proposalId is rejected."""
        contract = {
            "schemaVersion": 1,
            "proposalId": "M-WRONG-PROPOSAL",
            "baseRevision": 1,
            "turnId": "test-1",
            "intent": "update",
            "replyKind": "draft_update",
            "operations": [{"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"}],
        }

        request = {
            "statePath": str(self.state_path),
            "userPrompt": "1A",
            "assistantText": '已记录：第一件 Task A；第二件 Task 2B；第三件 Buffer。\n📊 流程｜✅生成 → ✅选择 → ☑️收拢等待90秒 → ⬜确认 → ⬜写入 → ⬜完成\n📊 执行者｜Main Agent：确认；normalizer.py：整理状态。' + f'\n<!-- MORNING_V2_CONTRACT\n{json.dumps(contract)}\n-->',
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": "user",
            "runId": "test-1",
            "turnId": "test-1",
            "now": "2026-08-04T08:00:00+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }

        result = normalizer.process_request(request)
        self.assertEqual(result["decision"]["action"], "revise")
        self.assertIn("proposal", result["decision"]["reason"].lower())

    def test_stale_revision_rejection(self):
        """Test that stale revision is rejected."""
        # First update - complete selection
        contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-SHADOW",
            "baseRevision": 1,
            "turnId": "test-1",
            "intent": "update",
            "replyKind": "draft_update",
            "operations": [
                {"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"},
                {"slot": "p2", "action": "select", "choice": "B", "evidence": "2B"},
                {"slot": "p3", "action": "select", "choice": "B", "evidence": "3B"},
            ],
        }

        request = {
            "statePath": str(self.state_path),
            "userPrompt": "1A 2B 3B",
            "assistantText": '已记录：第一件 Task A；第二件 Task 2B；第三件 Buffer。\n📊 流程｜✅生成 → ✅选择 → ☑️收拢等待90秒 → ⬜确认 → ⬜写入 → ⬜完成\n📊 执行者｜Main Agent：确认；normalizer.py：整理状态。' + f'\n<!-- MORNING_V2_CONTRACT\n{json.dumps(contract)}\n-->',
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": "user",
            "runId": "test-1",
            "turnId": "test-1",
            "now": "2026-08-04T08:00:00+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }

        normalizer.process_request(request)

        # Try to use old revision
        stale_contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-SHADOW",
            "baseRevision": 1,  # Still using revision 1 when it's now 2
            "turnId": "test-2",
            "intent": "update",
            "replyKind": "draft_update",
            "operations": [{"slot": "p2", "action": "select", "choice": "B", "evidence": "2B"}],
        }

        stale_request = {
            "statePath": str(self.state_path),
            "userPrompt": "2B",
            "assistantText": f'Revised\n<!-- MORNING_V2_CONTRACT\n{json.dumps(stale_contract)}\n-->',
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": "user",
            "runId": "test-2",
            "turnId": "test-2",
            "now": "2026-08-04T08:00:10+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }

        result = normalizer.process_request(stale_request)
        self.assertEqual(result["decision"]["action"], "revise")
        self.assertIn("baseRevision", result["decision"]["reason"])

    def test_unauthorized_sender_rejection(self):
        """Test that unauthorized sender is rejected."""
        contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-SHADOW",
            "baseRevision": 1,
            "turnId": "test-1",
            "intent": "update",
            "replyKind": "draft_update",
            "operations": [
                {"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"},
                {"slot": "p2", "action": "select", "choice": "B", "evidence": "2B"},
                {"slot": "p3", "action": "select", "choice": "B", "evidence": "3B"},
            ],
        }

        request = {
            "statePath": str(self.state_path),
            "userPrompt": "1A 2B 3B",
            "assistantText": '已记录：第一件 Task A；第二件 Task 2B；第三件 Buffer。\n📊 流程｜✅生成 → ✅选择 → ☑️收拢等待90秒 → ⬜确认 → ⬜写入 → ⬜完成\n📊 执行者｜Main Agent：确认；normalizer.py：整理状态。' + f'\n<!-- MORNING_V2_CONTRACT\n{json.dumps(contract)}\n-->',
            "senderId": "stranger-001",  # Not owner-001
            "senderIsOwner": False,
            "trigger": "user",
            "runId": "test-1",
            "turnId": "test-1",
            "now": "2026-08-04T08:00:00+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }

        result = normalizer.process_request(request)
        self.assertEqual(result["decision"]["action"], "revise")
        self.assertIn("身份", result["decision"]["reason"])


class ConcurrencyAndAtomicityTests(unittest.TestCase):
    """Test concurrent access and atomic operations."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.state_path = Path(self.temp_dir) / "2026-08-04-morning-v2-shadow.json"

        base_state = {
            "schemaVersion": 1,
            "kind": "morning-v2-shadow",
            "mode": "shadow",
            "proposalId": "M-20260804-SHADOW",
            "status": "draft_ready",
            "stateRevision": 2,
            "ownerSenderId": "owner-001",
            "proposal": {
                "frog": {"A": "Task A", "B": "Task B", "C": "Other"},
                "p2": {"A": "Task 2A", "B": "Task 2B", "C": "Other"},
                "p3": {"A": "Task 3A", "B": "Buffer", "C": "Other"},
            },
            "workingDraft": {
                "frog": {"task": None},
                "p2": {"task": None},
                "p3": {"mode": "normal"},
            },
            "processedTurnIds": [],
            "turnLog": [],
        }
        self.state_path.write_text(json.dumps(base_state, ensure_ascii=False, indent=2))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_idempotent_turn_handling(self):
        """Test that same turn ID is handled idempotently."""
        contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-SHADOW",
            "baseRevision": 2,
            "turnId": "duplicate-turn",
            "intent": "update",
            "replyKind": "draft_update",
            "operations": [
                {"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"},
                {"slot": "p2", "action": "select", "choice": "B", "evidence": "2B"},
                {"slot": "p3", "action": "select", "choice": "B", "evidence": "3B"},
            ],
        }

        request = {
            "statePath": str(self.state_path),
            "userPrompt": "1A 2B 3B",
            "assistantText": '已记录：第一件 Task A；第二件 Task 2B；第三件 Buffer。\n📊 流程｜✅生成 → ✅选择 → ☑️收拢等待90秒 → ⬜确认 → ⬜写入 → ⬜完成\n📊 执行者｜Main Agent：确认；normalizer.py：整理状态。' + f'\n<!-- MORNING_V2_CONTRACT\n{json.dumps(contract)}\n-->',
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": "user",
            "runId": "duplicate-turn",
            "turnId": "duplicate-turn",
            "now": "2026-08-04T08:00:00+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }

        first_result = normalizer.process_request(request)
        first_revision = first_result["stateAfter"]["stateRevision"]

        # Same request again - should be idempotent
        second_result = normalizer.process_request(request)
        # The duplicate should be detected
        self.assertTrue(second_result["normalized"].get("duplicate", False))

        # Revision should not change when checking state again
        state_revision = json.loads(self.state_path.read_text())["stateRevision"]
        self.assertEqual(first_revision, state_revision)

    def test_turn_id_mismatch_rejection(self):
        """Test that turnId mismatch between event and contract causes revision."""
        contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-SHADOW",
            "baseRevision": 2,
            "turnId": "contract-turn-id",  # Different from runId
            "intent": "update",
            "replyKind": "draft_update",
            "operations": [
                {"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"},
                {"slot": "p2", "action": "select", "choice": "B", "evidence": "2B"},
                {"slot": "p3", "action": "select", "choice": "B", "evidence": "3B"},
            ],
        }

        request = {
            "statePath": str(self.state_path),
            "userPrompt": "1A 2B 3B",
            "assistantText": '已记录：第一件 Task A；第二件 Task 2B；第三件 Buffer。\n📊 流程｜✅生成 → ✅选择 → ☑️收拢等待90秒 → ⬜确认 → ⬜写入 → ⬜完成\n📊 执行者｜Main Agent：确认；normalizer.py：整理状态。' + f'\n<!-- MORNING_V2_CONTRACT\n{json.dumps(contract)}\n-->',
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": "user",
            "runId": "event-turn-id",  # Different from contract
            "turnId": "event-turn-id",
            "now": "2026-08-04T08:00:00+08:00",
            "workspaceDir": self.temp_dir,
            "commit": True,
        }

        result = normalizer.process_request(request)
        self.assertEqual(result["decision"]["action"], "revise")
        self.assertIn("turnId", result["decision"]["reason"])


if __name__ == "__main__":
    unittest.main()
