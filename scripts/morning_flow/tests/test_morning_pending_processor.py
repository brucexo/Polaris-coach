from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "morning_pending_processor.py"
# 真实日记模板：现场有就用现场的；没有就用仓库内的脱敏样本（2026-11-29 入库时补，任何机器都能跑）
_REAL_TEMPLATE = MODULE_PATH.parents[2] / "memory" / "daily-journal-template.md"
REAL_TEMPLATE_PATH = _REAL_TEMPLATE if _REAL_TEMPLATE.exists() else Path(__file__).resolve().parent / "fixtures" / "daily-journal-template.md"
SPEC = importlib.util.spec_from_file_location("morning_pending_processor", MODULE_PATH)
assert SPEC and SPEC.loader
processor = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = processor
SPEC.loader.exec_module(processor)


TEMPLATE = """# 📅 YYYY-MM-DD 日记

---

## 一、💤 睡眠

- 昨晚 __ 点睡 / 今早 __ 点起（约 __ 小时）

---

## 二、☀️ 今日聚焦

### 🐸 今天必须吃掉的青蛙

| 项目 | 内容 |
|:-----|:-----|
| 📌 任务 | ___ |
| 🎯 期望结果 | ___ |
| ✅ 实际结果 | ___ |
| 📝 复盘 | ___ |

### 🥈 优先事项 2

| 📌 任务 | ✅ 实际结果 | 备注（为什么是这个结果？） |
|:-----|:-----|:-----|
| ___ | ___ | ___ |

### 🥉 优先事项 3

| 📌 任务 | ✅ 实际结果 | 备注（为什么是这个结果？） |
|:-----|:-----|:-----|
| ___ | ___ | ___ |

---

## 三、📝 今日时间线

| 开始时间 | 事项 | 时长 |
|---|---|---|
| ___ | ___ | ___ |

---

## 四、📌 明日聚焦

### 🐸 青蛙
___

### 🥈 优先事项
___

### 🥉 优先事项
___

---

*🔄 最后更新：YYYY-MM-DD HH:MM*
"""


class MorningPendingProcessorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tempdir.name)
        (self.workspace / "memory").mkdir(parents=True)
        (self.workspace / "state" / "morning").mkdir(parents=True)
        (self.workspace / "memory" / "daily-journal-template.md").write_text(
            TEMPLATE,
            encoding="utf-8",
        )
        self.workspace_patch = mock.patch.object(processor, "WORKSPACE", self.workspace)
        self.workspace_patch.start()
        self.messages: list[str] = []
        self.file_captions: list[str] = []
        self.files: list[Path] = []
        self.message_patch = mock.patch.object(
            processor,
            "send_text",
            side_effect=lambda value, *_args, **_kwargs: self.messages.append(value) or {"ok": True},
        )
        self.message_patch.start()
        self.file_patch = mock.patch.object(
            processor,
            "send_file",
            # 2026-08-24：同步合并发送行为——完成回执作为 send_file 的 caption 发出，
            # 测试需要捕获 caption 才能断言正文。
            side_effect=lambda value, caption, *_args, **_kwargs: (
                self.files.append(value),
                self.file_captions.append(caption),
                {"ok": True},
            )[-1],
        )
        self.file_patch.start()

    def tearDown(self) -> None:
        self.file_patch.stop()
        self.message_patch.stop()
        self.workspace_patch.stop()
        self.tempdir.cleanup()

    def journal_path(self, date_str: str = "2026-07-19") -> Path:
        return self.workspace / "memory" / f"{date_str}-journal.md"

    def write_empty_journal(self, date_str: str = "2026-07-19") -> Path:
        path = self.journal_path(date_str)
        path.write_text(
            TEMPLATE.replace("YYYY-MM-DD", date_str),
            encoding="utf-8",
        )
        return path

    def make_confirmed_state(
        self,
        *,
        date_str: str = "2026-07-19",
        draft: dict | None = None,
        proposal_id: str = "M-20260719-TEST0001",
    ) -> tuple[Path, dict]:
        normalized = processor.normalize_draft_final(
            draft
            or {
                "frog": {"task": "完成晨间安全写入测试", "expected": "测试全部通过"},
                "p2": {"task": "整理著作权证据清单"},
                "p3": {"task": None, "mode": "buffer"},
            }
        )
        draft_hash = processor.compute_draft_hash(normalized)
        snapshot = processor.capture_journal_snapshot(date_str)
        state = {
            "date": date_str,
            "kind": "morning",
            "proposalId": proposal_id,
            "status": "confirmed",
            "draftFinal": normalized,
            "draftHash": draft_hash,
            "confirmedDraftHash": draft_hash,
            "confirmedAt": "2026-07-19T09:30:00+08:00",
            "journalPreHash": snapshot["journalHash"],
            "focusPreHash": snapshot["focusHash"],
            "journalExistedAtProposal": snapshot["exists"],
            "expiresAt": "2099-07-19T10:00:00+08:00",
        }
        path = self.workspace / "state" / "morning" / f"{proposal_id}.json"
        processor.write_json_atomic(path, state)
        return path, state

    def read_state(self, path: Path) -> dict:
        return json.loads(path.read_text(encoding="utf-8"))

    def audit_rows(self) -> list[dict]:
        path = self.workspace / "state" / "morning" / "audit.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def move_to_applying(
        self,
        path: Path,
        state: dict,
        *,
        candidate_already_written: bool,
    ) -> str:
        date_str = state["date"]
        draft = processor.normalize_draft_final(state["draftFinal"])
        candidate = processor.build_candidate_document(None, draft, date_str)
        expected_focus = processor.render_focus_section(draft)
        state.update(
            {
                "status": "applying",
                "journalPreApplyHash": None,
                "journalExistedAtApply": False,
                "candidatePostHash": processor.hash_bytes(candidate.encode("utf-8")),
                "candidateFocusHash": processor.hash_text(expected_focus),
                "diffPath": str(
                    self.workspace
                    / "state"
                    / "morning"
                    / "diffs"
                    / f"{state['proposalId']}.focus.diff"
                ),
                "backupPath": None,
            }
        )
        processor.write_json_atomic(path, state)
        if candidate_already_written:
            self.journal_path(date_str).write_text(candidate, encoding="utf-8")
        return candidate

    def test_draft_hash_is_stable_across_key_order_and_line_endings(self) -> None:
        left = {
            "frog": {"task": "任务 A\r\n第二行  ", "expected": "结果"},
            "p2": {"task": "任务 B"},
            "p3": {"mode": "buffer", "task": None},
        }
        right = {
            "p3": {"task": None, "mode": "buffer"},
            "p2": {"task": "任务 B"},
            "frog": {"expected": "结果", "task": "任务 A\n第二行"},
        }
        self.assertEqual(
            processor.compute_draft_hash(processor.normalize_draft_final(left)),
            processor.compute_draft_hash(processor.normalize_draft_final(right)),
        )

    def test_missing_journal_is_created_from_template_after_confirmation(self) -> None:
        path, state = self.make_confirmed_state()

        self.assertEqual(processor.process_confirmed(path, state), 0)

        journal = self.journal_path().read_text(encoding="utf-8")
        self.assertIn("| 📌 任务 | 完成晨间安全写入测试 |", journal)
        self.assertIn("| 🎯 期望结果 | 测试全部通过 |", journal)
        self.assertIn("| 整理著作权证据清单 | ___ | ___ |", journal)
        self.assertIn("| 不排第三件，留缓冲 | ___ | ___ |", journal)
        applied = self.read_state(path)
        self.assertEqual(applied["status"], "applied")
        self.assertTrue(applied["journalPath"].endswith("2026-07-19-journal.md"))
        diff = Path(applied["diffPath"]).read_text(encoding="utf-8")
        self.assertIn("-| 📌 任务 | ___ |", diff)
        self.assertIn("+| 📌 任务 | 完成晨间安全写入测试 |", diff)
        audit = self.audit_rows()[-1]
        self.assertEqual(audit["result"], "applied")
        self.assertEqual(audit["diffPath"], applied["diffPath"])
        self.assertEqual(len(self.files), 1)
        self.assertEqual(self.files[0], self.journal_path())
        # 2026-08-20 起完成回执与日记文件合并为一条带附件消息；2026-08-24
        # 同步旧断言：不再有独立 send_text，正文出现在 send_file 的 caption 里。
        self.assertEqual(len(self.messages), 0)
        self.assertEqual(len(self.file_captions), 1)
        self.assertIn("晨间日记已写入", self.file_captions[0])
        self.assertIn("今天只看这三件事", self.file_captions[0])
        self.assertEqual(applied["executionSummaryDelivery"]["reason"], "merged_into_completion_delivery")

    def test_existing_empty_journal_only_changes_focus_section(self) -> None:
        journal_path = self.write_empty_journal()
        before = journal_path.read_text(encoding="utf-8")
        before_parts = processor.split_focus_section(before)
        path, state = self.make_confirmed_state()

        processor.process_confirmed(path, state)

        after = journal_path.read_text(encoding="utf-8")
        after_parts = processor.split_focus_section(after)
        self.assertEqual(before_parts.before, after_parts.before)
        self.assertEqual(
            processor.strip_update_timestamp(before_parts.after),
            processor.strip_update_timestamp(after_parts.after),
        )
        self.assertNotEqual(before_parts.focus, after_parts.focus)

    def test_real_daily_template_is_supported_without_changing_other_sections(self) -> None:
        real_template = REAL_TEMPLATE_PATH.read_text(encoding="utf-8")
        (self.workspace / "memory" / "daily-journal-template.md").write_text(
            real_template,
            encoding="utf-8",
        )
        path, state = self.make_confirmed_state()
        before = real_template.replace("YYYY-MM-DD", "2026-07-19")

        processor.process_confirmed(path, state)

        after = self.journal_path().read_text(encoding="utf-8")
        before_parts = processor.split_focus_section(before)
        after_parts = processor.split_focus_section(after)
        self.assertEqual(before_parts.before, after_parts.before)
        self.assertEqual(
            processor.strip_update_timestamp(before_parts.after),
            processor.strip_update_timestamp(after_parts.after),
        )
        self.assertEqual(self.read_state(path)["status"], "applied")

    def test_existing_real_focus_is_not_overwritten(self) -> None:
        journal_path = self.write_empty_journal()
        original = journal_path.read_text(encoding="utf-8").replace(
            "| 📌 任务 | ___ |",
            "| 📌 任务 | 已有真实任务 |",
        )
        journal_path.write_text(original, encoding="utf-8")
        path, state = self.make_confirmed_state()

        processor.process_confirmed(path, state)

        self.assertEqual(journal_path.read_text(encoding="utf-8"), original)
        self.assertEqual(self.read_state(path)["status"], "stale")
        self.assertEqual(self.audit_rows()[-1]["result"], "stale")

    def test_focus_change_after_proposal_marks_state_stale(self) -> None:
        journal_path = self.write_empty_journal()
        path, state = self.make_confirmed_state()
        changed = journal_path.read_text(encoding="utf-8").replace(
            "| 📌 任务 | ___ |",
            "| 📌 任务 | 手动修改后的任务 |",
        )
        journal_path.write_text(changed, encoding="utf-8")

        processor.process_confirmed(path, state)

        self.assertEqual(journal_path.read_text(encoding="utf-8"), changed)
        current = self.read_state(path)
        self.assertEqual(current["status"], "stale")
        self.assertEqual(current["failureReason"], "focus_changed_after_proposal")

    def test_unrelated_section_change_is_preserved(self) -> None:
        journal_path = self.write_empty_journal()
        path, state = self.make_confirmed_state()
        changed = journal_path.read_text(encoding="utf-8").replace(
            "- 昨晚 __ 点睡 / 今早 __ 点起（约 __ 小时）",
            "- 昨晚 23 点睡 / 今早 7 点起（约 8 小时）",
        )
        journal_path.write_text(changed, encoding="utf-8")

        processor.process_confirmed(path, state)

        after = journal_path.read_text(encoding="utf-8")
        self.assertIn("昨晚 23 点睡", after)
        self.assertIn("完成晨间安全写入测试", after)
        self.assertEqual(self.read_state(path)["status"], "applied")

    def test_confirmation_hash_mismatch_does_not_write(self) -> None:
        journal_path = self.write_empty_journal()
        original = journal_path.read_text(encoding="utf-8")
        path, state = self.make_confirmed_state()
        state["confirmedDraftHash"] = "wrong-hash"
        processor.write_json_atomic(path, state)

        processor.process_confirmed(path, state)

        self.assertEqual(journal_path.read_text(encoding="utf-8"), original)
        self.assertEqual(self.read_state(path)["status"], "failed")
        self.assertEqual(self.audit_rows()[-1]["result"], "failed")

    def test_malformed_template_fails_without_creating_journal(self) -> None:
        (self.workspace / "memory" / "daily-journal-template.md").write_text(
            "# broken template\n",
            encoding="utf-8",
        )
        path, state = self.make_confirmed_state()

        processor.process_confirmed(path, state)

        self.assertFalse(self.journal_path().exists())
        self.assertEqual(self.read_state(path)["status"], "failed")

    def test_duplicate_execution_is_idempotent(self) -> None:
        path, state = self.make_confirmed_state()
        processor.process_confirmed(path, state)
        first_bytes = self.journal_path().read_bytes()

        processor.process_confirmed(path, state)

        self.assertEqual(self.journal_path().read_bytes(), first_bytes)
        applied_rows = [row for row in self.audit_rows() if row["result"] == "applied"]
        self.assertEqual(len(applied_rows), 1)

    def test_applied_state_closes_older_queued_candidate_messages(self) -> None:
        path, state = self.make_confirmed_state()
        state["outboundQueue"] = [
            {
                "id": "old-candidate",
                "purpose": "晨间候选",
                "message": "已经过时的候选",
                "status": "awaiting_wechat_recovery",
            }
        ]
        processor.write_json_atomic(path, state)

        processor.process_confirmed(path, state)

        queue = self.read_state(path)["outboundQueue"]
        self.assertEqual(queue[0]["status"], "superseded_terminal")
        self.assertEqual(queue[0]["closedByStatus"], "applied")

    def test_concurrent_processors_only_apply_once(self) -> None:
        path, state = self.make_confirmed_state()
        barrier = threading.Barrier(2)
        original_read = processor.read_json

        def synchronized_read(value: Path) -> dict:
            result = original_read(value)
            if result.get("status") == "confirmed":
                try:
                    barrier.wait(timeout=1)
                except threading.BrokenBarrierError:
                    pass
            return result

        with mock.patch.object(processor, "read_json", side_effect=synchronized_read):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: processor.process_confirmed(path, state), range(2)))

        self.assertEqual(results, [0, 0])
        self.assertEqual(self.read_state(path)["status"], "applied")
        applied_rows = [row for row in self.audit_rows() if row["result"] == "applied"]
        self.assertEqual(len(applied_rows), 1)


# ---- V1 collecting 路径测试已随 morning_reply_parser.py / process_collecting 一并退役（2026-08-15）----
# ---- 备份：AI Projects/morning-main-agent-v1/脚本备份/tests/test_morning_pending_processor-V1版.py ----
