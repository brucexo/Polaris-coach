from __future__ import annotations

import ast
import importlib.util
import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin"
FIXTURE = ROOT / "fixtures" / "base-state.json"
SPEC = importlib.util.spec_from_file_location("morning_v2_stress", PLUGIN / "normalizer.py")
NORMALIZER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(NORMALIZER)


def reply(visible: str, contract: dict) -> str:
    return (
        f"{visible}\n<!-- MORNING_V2_CONTRACT\n"
        f"{json.dumps(contract, ensure_ascii=False)}\n-->"
    )


class MorningV2StaticSafetyTests(unittest.TestCase):
    def test_manifest_has_no_auto_activation_and_explicit_modes(self) -> None:
        manifest = json.loads((PLUGIN / "openclaw.plugin.json").read_text(encoding="utf-8"))
        self.assertNotIn("enabledByDefault", manifest)
        self.assertNotIn("activation", manifest)
        mode = manifest["configSchema"]["properties"]["mode"]
        self.assertEqual(sorted(mode["enum"]), ["live", "shadow"])

    def test_package_contains_the_single_normalizer_used_by_adapter(self) -> None:
        package = json.loads((PLUGIN / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(package["openclaw"]["extensions"], ["./index.ts"])
        self.assertTrue((PLUGIN / "normalizer.py").is_file())
        adapter = (PLUGIN / "hook-adapter.mjs").read_text(encoding="utf-8")
        self.assertIn('resolve(MODULE_DIR, "normalizer.py")', adapter)
        self.assertFalse((ROOT / "normalizer.py").exists())

    def test_normalizer_has_no_network_client_or_live_processor_import(self) -> None:
        source = (PLUGIN / "normalizer.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = {
            alias.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        imported.update(
            node.module.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        )
        self.assertFalse(
            imported.intersection(
                {
                    "morning_delivery",
                    "morning_pending_processor",
                    "morning_reply_parser",
                    "requests",
                    "urllib",
                    "subprocess",
                }
            )
        )

    def test_live_side_effects_are_limited_to_settle_and_safe_writer(self) -> None:
        sources = "\n".join(
            path.read_text(encoding="utf-8")
            for path in [PLUGIN / "normalizer.py", PLUGIN / "hook-adapter.mjs", PLUGIN / "index.ts"]
        )
        self.assertNotIn("hooks/morning-pending-buffer", sources)
        # Debounce settle notifies the user via morning_delivery (08-15 design);
        # the real journal write stays exclusively in the safe writer.
        self.assertIn("morning_pending_processor.py", sources)
        self.assertIn("MORNING_V2_SETTLE", sources)
        self.assertIn("晨间收拢通知", sources)


class MorningV2LivePilotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp_dir.name) / "workspace"
        self.state_dir = self.workspace / "state" / "morning"
        self.memory_dir = self.workspace / "memory"
        self.state_dir.mkdir(parents=True)
        self.memory_dir.mkdir(parents=True)
        self.state_path = self.state_dir / "2026-08-04-morning.json"
        self.journal_path = self.memory_dir / "2026-08-04-journal.md"
        self.journal_path.write_text(
            "\n".join(
                [
                    "# 2026-08-04",
                    "",
                    "## 一、晨间记录",
                    "",
                    "## 二、☀️ 今日聚焦",
                    "",
                    "- 今日青蛙：",
                    "- 优先事项 2：",
                    "- 优先事项 3：",
                    "",
                    "## 三、晚上复盘",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        state = json.loads(FIXTURE.read_text(encoding="utf-8"))
        state.update(
            {
                "kind": "morning",
                "mode": "live",
                "proposalId": "M-20260804-LIVE",
                "replyOwner": "main_agent_v2",
                "visibleReplyOwner": "main_agent_v2",
                "v2Pilot": {"enabled": True, "mode": "live"},
            }
        )
        self.state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def request(
        self,
        *,
        user_prompt: str,
        visible: str,
        contract: dict,
        turn_id: str,
        trigger: str = "user",
        now: str = "2026-08-04T08:01:00+08:00",
    ) -> dict:
        return {
            "statePath": str(self.state_path),
            "workspaceDir": str(self.workspace),
            "userPrompt": user_prompt,
            "assistantText": reply(visible, contract),
            "senderId": "owner-001",
            "senderIsOwner": True,
            "trigger": trigger,
            "runId": turn_id,
            "turnId": turn_id,
            "now": now,
            "commit": True,
        }

    def test_live_update_settle_finalize_hands_off_to_safe_writer(self) -> None:
        update_contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-LIVE",
            "baseRevision": 1,
            "turnId": "live-update",
            "intent": "update",
            "replyKind": "draft_update",
            "operations": [
                {"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"},
                {"slot": "p2", "action": "select", "choice": "B", "evidence": "2B"},
                {"slot": "p3", "action": "select", "choice": "B", "evidence": "3B"},
            ],
        }
        update = NORMALIZER.process_request(
            self.request(
                user_prompt="1A 2B 3B",
                visible=(
                    "当前版本：完成著作权案证据目录；推进 AI 商业化最小产出；不排第三件，留缓冲。连续90秒没有新内容后收拢。\n"
                    "📊 流程｜✅生成 → ✅选择 → ☑️收拢等待90秒 → ⬜确认 → ⬜写入 → ⬜完成\n"
                    "📊 执行者｜Main Agent：跟你确认；before_agent_finalize Hook：拦截最终回复；normalizer.py：整理状态；openclaw cron：90秒后收拢。"
                ),
                contract=update_contract,
                turn_id="live-update",
            )
        )
        self.assertEqual(update["decision"]["action"], "continue")
        self.assertFalse(update["shadowOnly"])
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "draft_ready")
        self.assertEqual(state["stateRevision"], 2)

        settle_contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-LIVE",
            "baseRevision": 2,
            "turnId": "live-settle",
            "intent": "settle",
            "replyKind": "final_confirmation",
            "operations": [],
        }
        settle = NORMALIZER.process_request(
            self.request(
                user_prompt="MORNING_V2_SETTLE proposalId=M-20260804-LIVE revision=2",
                visible=(
                    "请确认今天就按这版执行：完成著作权案证据目录；推进 AI 商业化最小产出；不排第三件，留缓冲。没有问题请回复“确认定稿”。\n"
                    "📊 流程｜✅生成 → ✅选择 → ✅收拢 → ☑️确认 → ⬜写入 → ⬜完成\n"
                    "📊 执行者｜openclaw cron：90秒后触发收拢；Main Agent：复述最终版；normalizer.py：锁定待确认状态。"
                ),
                contract=settle_contract,
                turn_id="live-settle",
                trigger="system",
                now="2026-08-04T08:03:00+08:00",
            )
        )
        self.assertEqual(settle["decision"]["action"], "continue")
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "awaiting_final_confirmation")
        self.assertEqual(state["stateRevision"], 3)
        self.assertEqual(state["journalPath"], str(self.journal_path))
        self.assertFalse(state["focusHadRealContentAtProposal"])

        finalize_contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-LIVE",
            "baseRevision": 3,
            "turnId": "live-finalize",
            "intent": "finalize",
            "replyKind": "safe_write_requested",
            "draftHash": state["draftHash"],
            "operations": [],
        }
        finalized = NORMALIZER.process_request(
            self.request(
                user_prompt="确认定稿",
                visible=(
                    "收到确认，我把这版交给安全写入器处理。完成后会发回执。\n"
                    "📊 流程｜✅生成 → ✅选择 → ✅收拢 → ✅确认 → ☑️写入 → ⬜完成\n"
                    "📊 执行者｜Main Agent：收到确认；normalizer.py：把状态改为 confirmed；morning_pending_processor.py：安全写入日记。"
                ),
                contract=finalize_contract,
                turn_id="live-finalize",
                now="2026-08-04T08:04:00+08:00",
            )
        )
        self.assertEqual(finalized["decision"]["action"], "continue")
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "confirmed")
        self.assertEqual(state["confirmedDraftHash"], finalize_contract["draftHash"])
        self.assertEqual(state["v2Pilot"]["safeWriter"]["invoked"], False)

    def test_live_reply_without_progress_footer_is_revised(self) -> None:
        contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-LIVE",
            "baseRevision": 1,
            "turnId": "live-no-footer",
            "intent": "update",
            "replyKind": "draft_update",
            "operations": [
                {"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"},
                {"slot": "p2", "action": "select", "choice": "B", "evidence": "2B"},
                {"slot": "p3", "action": "select", "choice": "B", "evidence": "3B"},
            ],
        }
        result = NORMALIZER.process_request(
            self.request(
                user_prompt="1A 2B 3B",
                visible="当前版本：完成著作权案证据目录；推进 AI 商业化最小产出；不排第三件，留缓冲。连续90秒没有新内容后收拢。",
                contract=contract,
                turn_id="live-no-footer",
            )
        )

        self.assertEqual(result["decision"]["action"], "revise")
        self.assertIn("📊 流程｜", result["decision"]["reason"])
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["stateRevision"], 1)


class MorningV2StressTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.temp_dir.name) / "2026-08-04-morning-v2-shadow.json"
        shutil.copyfile(FIXTURE, self.state_path)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def unrelated_request(self, turn_id: str, *, commit: bool) -> dict:
        contract = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-SHADOW",
            "baseRevision": 1,
            "turnId": turn_id,
            "intent": "unrelated",
            "replyKind": "normal_chat",
            "operations": [],
        }
        return {
            "statePath": str(self.state_path),
            "userPrompt": "普通聊天",
            "assistantText": reply("普通回复。", contract),
            "senderId": "owner-001",
            "senderIsOwner": True,
            "runId": turn_id,
            "turnId": turn_id,
            "now": "2026-08-04T08:01:00+08:00",
            "commit": commit,
        }

    def test_five_hundred_dry_runs_stay_below_hook_budget(self) -> None:
        started = time.perf_counter()
        for index in range(500):
            result = NORMALIZER.process_request(self.unrelated_request(f"dry-{index}", commit=False))
            self.assertEqual(result["decision"]["action"], "continue")
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 5.0)
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["stateRevision"], 1)

    def test_thirty_two_concurrent_writers_allow_one_revision_winner(self) -> None:
        barrier = threading.Barrier(32)
        results: list[str] = []
        results_lock = threading.Lock()

        def worker(index: int) -> None:
            turn_id = f"writer-{index}"
            evidence = f"任务{index}"
            contract = {
                "schemaVersion": 1,
                "proposalId": "M-20260804-SHADOW",
                "baseRevision": 1,
                "turnId": turn_id,
                "intent": "update",
                "replyKind": "needs_input",
                "operations": [
                    {
                        "slot": "frog",
                        "action": "replace",
                        "value": evidence,
                        "evidence": evidence,
                    }
                ],
            }
            request = {
                "statePath": str(self.state_path),
                "userPrompt": evidence,
                "assistantText": reply("已记录第一件，还缺第二件和第三件。", contract),
                "senderId": "owner-001",
                "senderIsOwner": True,
                "runId": turn_id,
                "turnId": turn_id,
                "now": "2026-08-04T08:01:00+08:00",
                "commit": True,
            }
            barrier.wait()
            action = NORMALIZER.process_request(request)["decision"]["action"]
            with results_lock:
                results.append(action)

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(32)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(results.count("continue"), 1)
        self.assertEqual(results.count("revise"), 31)
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["stateRevision"], 2)
        self.assertEqual(len(state["processedTurnIds"]), 1)


if __name__ == "__main__":
    unittest.main()
