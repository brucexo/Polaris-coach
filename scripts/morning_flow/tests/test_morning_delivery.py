from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "morning_delivery.py"
SPEC = importlib.util.spec_from_file_location("morning_delivery", MODULE_PATH)
assert SPEC and SPEC.loader
delivery = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = delivery
SPEC.loader.exec_module(delivery)


def completed(returncode: int, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class MorningDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        # 安全阀（2026-11-29 入库时补）：任何用例都不得真实拉起 `openclaw agent …`。
        # 实锤：delivery.py 的 Poeecelwpen 触发器若未被 moecelwk，跑测试会在真实飞书主会话里启动 agent 轮次。
        poecelwpen_patch = mock.patch.object(delivery.subprocess, "Popen")
        self.poecelwpen = poecelwpen_patch.start()
        self.poecelwpen.return_value.pid = 424242
        self.poecelwpen.return_value.poecelwll.return_value = None
        self.addCleanup(poecelwpen_patch.stop)
        # 收件人与环境变量解耦：用例内固定为占位值，不依赖 MORNING_PRIMARY_TARGET / MORNING_FALLBACK_TARGET
        self.enterContext(mock.patch.dict(delivery.PRIMARY, {"target": "feishu-test-target"}))
        self.enterContext(mock.patch.dict(delivery.FALLBACK, {"target": "telegram-test-target"}))

        self.tempdir = tempfile.TemporaryDirectory()
        self.path = Path(self.tempdir.name) / "2026-08-02-morning.json"
        self.write_state()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def write_state(self, **updates: object) -> None:
        state = {
            "date": "2026-08-02",
            "kind": "morning",
            "proposalId": "M-20260802-TEST0001",
            "status": "awaiting_delivery",
            "prompt": "【晨间计划｜待选择】\n测试候选",
            "buffer": [],
        }
        state.update(updates)
        self.path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    def read_state(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_weixin_account_environment_override_wins(self) -> None:
        account_id = delivery.resolve_weixin_account_id(
            state_dir=Path(self.tempdir.name),
            explicit_account="custom-account",
        )

        self.assertEqual(account_id, "custom-account")

    def test_weixin_account_uses_the_only_credential_backed_account(self) -> None:
        weixin_dir = Path(self.tempdir.name) / "openclaw-weixin"
        accounts_dir = weixin_dir / "accounts"
        accounts_dir.mkdir(parents=True)
        (weixin_dir / "accounts.json").write_text(
            json.dumps(["stale-account", "active-account"]),
            encoding="utf-8",
        )
        (accounts_dir / "stale-account.json").write_text("{}", encoding="utf-8")
        (accounts_dir / "active-account.json").write_text(
            json.dumps({"token": "test-token"}),
            encoding="utf-8",
        )

        account_id = delivery.resolve_weixin_account_id(
            state_dir=Path(self.tempdir.name),
            explicit_account="",
        )

        self.assertEqual(account_id, "active-account")

    @mock.patch.object(delivery.subprocess, "run")
    def test_primary_success_moves_to_awaiting_user_without_fallback(self, run: mock.Mock) -> None:
        run.return_value = completed(0, '{"ok":true}')

        result = delivery.deliver_pending(self.path)

        self.assertTrue(result["ok"])
        self.assertEqual(result["route"], "primary")
        self.assertEqual(run.call_count, 1)
        state = self.read_state()
        self.assertEqual(state["status"], "awaiting_user")
        self.assertTrue(state["initialDelivery"]["ok"])
        self.assertEqual(len(state["initialDelivery"]["attempts"]), 1)

    @mock.patch.object(delivery.time, "sleep", return_value=None)
    @mock.patch.object(delivery.subprocess, "run")
    def test_prepare_failed_retries_three_times_then_feishu_recovery_notice(self, run: mock.Mock, _sleep: mock.Mock) -> None:
        run.side_effect = [
            completed(1, stderr="sendMessage ret=-2 errmsg=prepare failed"),
            completed(1, stderr="sendMessage ret=-2 errmsg=prepare failed"),
            completed(1, stderr="sendMessage ret=-2 errmsg=prepare failed"),
            completed(0, '{"ok":true}'),
        ]

        result = delivery.deliver_pending(self.path)

        self.assertFalse(result["ok"])
        self.assertEqual(result["route"], "awaiting_wechat_recovery")
        self.assertEqual(result["primary"]["attemptCount"], 3)
        self.assertEqual(result["primary"]["classification"], "channel_prepare_failed")
        self.assertEqual(run.call_count, 4)
        state = self.read_state()
        self.assertEqual(state["status"], "awaiting_delivery")
        self.assertEqual(len(state["outboundQueue"]), 1)
        reminder_command = run.call_args_list[3].args[0]
        reminder_text = reminder_command[reminder_command.index("--message") + 1]
        self.assertIn("恢复晨间消息", reminder_text)
        self.assertNotIn("测试候选", reminder_text)

    @mock.patch.object(delivery.time, "sleep", return_value=None)
    @mock.patch.object(delivery.subprocess, "run")
    def test_prepare_failed_retry_then_success_delivers(self, run: mock.Mock, _sleep: mock.Mock) -> None:
        run.side_effect = [
            completed(1, stderr="sendMessage ret=-2 errmsg=prepare failed"),
            completed(0, '{"ok":true}'),
        ]

        result = delivery.deliver_pending(self.path)

        self.assertTrue(result["ok"])
        self.assertEqual(result["route"], "primary")
        self.assertEqual(result["primary"]["attemptCount"], 2)
        self.assertEqual(run.call_count, 2)
        state = self.read_state()
        self.assertEqual(state["status"], "awaiting_user")

    @mock.patch.object(delivery.time, "sleep", return_value=None)
    @mock.patch.object(delivery.subprocess, "run")
    def test_network_failure_has_bounded_retries(self, run: mock.Mock, _sleep: mock.Mock) -> None:
        run.side_effect = [
            completed(1, stderr="fetch failed: ECONNRESET"),
            completed(0, '{"ok":true}'),
        ]

        result = delivery.deliver_pending(self.path)

        self.assertEqual(result["route"], "primary")
        self.assertEqual(result["primary"]["attemptCount"], 2)
        self.assertEqual(run.call_count, 2)

    @mock.patch.object(delivery.time, "sleep", return_value=None)
    @mock.patch.object(delivery.subprocess, "run")
    def test_both_channels_failed_keeps_awaiting_delivery(self, run: mock.Mock, _sleep: mock.Mock) -> None:
        run.side_effect = [
            completed(1, stderr="sendMessage ret=-2 errmsg=prepare failed"),
            completed(1, stderr="sendMessage ret=-2 errmsg=prepare failed"),
            completed(1, stderr="sendMessage ret=-2 errmsg=prepare failed"),
            completed(1, stderr="invalid feishu target"),
        ]

        result = delivery.deliver_pending(self.path)

        self.assertFalse(result["ok"])
        self.assertEqual(result["route"], "unnotified_wechat_recovery")
        state = self.read_state()
        self.assertEqual(state["status"], "awaiting_delivery")
        self.assertFalse(state["initialDelivery"]["ok"])
        # 3 次微信尝试 + 1 次飞书降级提醒，全部记入 attempts
        self.assertEqual(len(state["initialDelivery"]["attempts"]), 4)

    @mock.patch.object(delivery.subprocess, "run")
    def test_successful_delivery_is_idempotent(self, run: mock.Mock) -> None:
        run.return_value = completed(0, '{"ok":true}')
        delivery.deliver_pending(self.path)
        run.reset_mock()

        result = delivery.deliver_pending(self.path)

        self.assertTrue(result["ok"])
        self.assertEqual(run.call_count, 0)

    @mock.patch.object(delivery.time, "sleep", return_value=None)
    @mock.patch.object(delivery.subprocess, "run")
    def test_pending_recovery_does_not_repeat_feishu_notice(self, run: mock.Mock, _sleep: mock.Mock) -> None:
        run.side_effect = [
            completed(1, stderr="sendMessage ret=-2 errmsg=prepare failed"),
            completed(1, stderr="sendMessage ret=-2 errmsg=prepare failed"),
            completed(1, stderr="sendMessage ret=-2 errmsg=prepare failed"),
            completed(0, '{"ok":true}'),
        ]
        delivery.deliver_pending(self.path)
        run.reset_mock()

        result = delivery.deliver_pending(self.path)

        self.assertTrue(result["skipped"])
        self.assertEqual(result["reason"], "already_waiting_for_wechat_recovery")
        self.assertEqual(run.call_count, 0)

    @mock.patch.object(delivery.subprocess, "run")
    def test_inbound_triggered_recovery_only_retries_wechat(self, run: mock.Mock) -> None:
        run.return_value = completed(0, '{"ok":true}')
        state = self.read_state()
        state["outboundQueue"] = [
            {
                "id": "outbound-test",
                "purpose": "晨间候选",
                "message": state["prompt"],
                "status": "awaiting_wechat_recovery",
                "recoveryAttempts": [],
            }
        ]
        self.path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

        result = delivery.recover_outbound_queue(self.path)

        self.assertTrue(result["ok"])
        state = self.read_state()
        self.assertEqual(state["status"], "awaiting_user")
        self.assertEqual(len(state["recoveryDeliveries"]), 1)
        self.assertTrue(state["recoveryDeliveries"][0]["ok"])
        self.assertEqual(state["outboundQueue"][0]["status"], "delivered_to_wechat")

    @mock.patch.object(delivery.time, "sleep", return_value=None)
    @mock.patch.object(delivery.subprocess, "run")
    def test_failed_workflow_message_is_queued_but_not_copied_to_feishu(self, run: mock.Mock, _sleep: mock.Mock) -> None:
        run.side_effect = [
            completed(1, stderr="sendMessage ret=-2 errmsg=prepare failed"),
            completed(1, stderr="sendMessage ret=-2 errmsg=prepare failed"),
            completed(1, stderr="sendMessage ret=-2 errmsg=prepare failed"),
            completed(0, '{"ok":true}'),
        ]
        secret_body = "这是只应该出现在微信里的最终复述"

        result = delivery.send_or_queue(self.path, secret_body, "晨间最终复述")

        self.assertFalse(result["ok"])
        state = self.read_state()
        self.assertEqual(state["outboundQueue"][0]["message"], secret_body)
        reminder_command = run.call_args_list[3].args[0]
        reminder_text = reminder_command[reminder_command.index("--message") + 1]
        self.assertNotIn(secret_body, reminder_text)
        self.assertIn("恢复晨间消息", reminder_text)

    @mock.patch.object(delivery.subprocess, "run")
    def test_recovery_replays_multiple_messages_to_wechat_in_order(self, run: mock.Mock) -> None:
        run.side_effect = [completed(0, '{"ok":true}'), completed(0, '{"ok":true}')]
        state = self.read_state()
        state["outboundQueue"] = [
            {
                "id": "outbound-one",
                "purpose": "即时回执",
                "message": "第一条积压消息",
                "status": "awaiting_wechat_recovery",
                "recoveryAttempts": [],
            },
            {
                "id": "outbound-two",
                "purpose": "最终复述",
                "message": "第二条积压消息",
                "status": "awaiting_wechat_recovery",
                "recoveryAttempts": [],
            },
        ]
        self.path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

        result = delivery.recover_outbound_queue(self.path)

        self.assertTrue(result["ok"])
        sent_messages = []
        for call in run.call_args_list:
            command = call.args[0]
            sent_messages.append(command[command.index("--message") + 1])
        self.assertTrue(sent_messages[0].startswith("第一条积压消息"))
        self.assertTrue(sent_messages[1].startswith("第二条积压消息"))
        self.assertTrue(all("运行机制｜" in message for message in sent_messages))
        self.assertTrue(
            all(item["status"] == "delivered_to_wechat" for item in self.read_state()["outboundQueue"])
        )

    @mock.patch.object(delivery.subprocess, "run")
    def test_media_delivery_uses_document_path_and_caption(self, run: mock.Mock) -> None:
        run.return_value = completed(0, '{"ok":true}')
        journal = Path(self.tempdir.name) / "2026-08-02-journal.md"
        journal.write_text("# journal", encoding="utf-8")

        result = delivery.send_media_or_queue(
            self.path,
            journal,
            "【晨间日记｜文件送达】",
            "晨间日记文件",
        )

        self.assertTrue(result["ok"])
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--media") + 1], str(journal))
        caption = command[command.index("--message") + 1]
        self.assertTrue(caption.startswith("【晨间日记｜文件送达】"))
        self.assertIn("morning_pending_processor.py", caption)
        self.assertIn("morning_delivery.py", caption)
        self.assertEqual(run.call_args.kwargs["timeout"], delivery.MEDIA_CLI_TIMEOUT_SECONDS)


    @mock.patch.object(delivery.time, "sleep", return_value=None)
    @mock.patch.object(delivery, "reconcile_delivery_event", return_value=None)
    @mock.patch.object(delivery.subprocess, "run")
    def test_media_timeout_is_not_blindly_retried_or_queued(
        self,
        run: mock.Mock,
        _reconcile: mock.Mock,
        _sleep: mock.Mock,
    ) -> None:
        run.side_effect = delivery.subprocess.TimeoutExpired(
            cmd=["openclaw", "message", "send"],
            timeout=delivery.MEDIA_CLI_TIMEOUT_SECONDS,
        )
        journal = Path(self.tempdir.name) / "2026-08-02-journal.md"
        journal.write_text("# journal", encoding="utf-8")

        result = delivery.send_media_or_queue(
            self.path,
            journal,
            "【晨间日记｜文件送达】",
            "晨间日记文件",
        )

        # 文件类消息超时是「不确定」而非「失败」：可能已送达，绝不自动重发，也不进补发队列
        self.assertFalse(result["ok"])
        self.assertEqual(result["route"], "delivery_unknown")
        self.assertTrue(result["requiresExplicitResend"])
        self.assertEqual(result["primary"]["attemptCount"], 1)
        self.assertEqual(run.call_count, 1)
        self.assertNotIn("outboundQueue", self.read_state())

    @mock.patch.object(
        delivery,
        "reconcile_delivery_event",
        return_value={"success": True, "recordedAt": "2026-08-02T08:00:01+08:00"},
    )
    @mock.patch.object(delivery.subprocess, "run")
    @mock.patch.object(delivery.time, "sleep", return_value=None)
    def test_text_timeout_uses_message_sent_success_without_retry(
        self,
        _sleep: mock.Mock,
        run: mock.Mock,
        _reconcile: mock.Mock,
    ) -> None:
        run.side_effect = delivery.subprocess.TimeoutExpired(
            cmd=["openclaw", "message", "send"],
            timeout=delivery.CLI_TIMEOUT_SECONDS,
        )

        result = delivery.send_channel(delivery.PRIMARY, "测试正文", "晨间即时收件回执")

        self.assertTrue(result["ok"])
        self.assertEqual(result["classification"], "weixin_api_success")
        self.assertEqual(result["attemptCount"], 1)
        self.assertEqual(result["attempts"][0]["confirmationSource"], "message_sent_hook")
        self.assertEqual(run.call_count, 1)


    @mock.patch.object(delivery.time, "sleep", return_value=None)
    @mock.patch.object(delivery, "reconcile_delivery_event", return_value=None)
    @mock.patch.object(delivery.subprocess, "run")
    def test_text_timeout_retries_then_fallback_notice_and_queues(
        self,
        run: mock.Mock,
        _reconcile: mock.Mock,
        _sleep: mock.Mock,
    ) -> None:
        # 2026-11-01 主渠道切飞书后的路由：文字超时按网络故障有界重试（3 次）→ 兜底提醒 → 进待发队列
        run.side_effect = [
            delivery.subprocess.TimeoutExpired(cmd=["openclaw", "message", "send"], timeout=delivery.CLI_TIMEOUT_SECONDS), delivery.subprocess.TimeoutExpired(cmd=["openclaw", "message", "send"], timeout=delivery.CLI_TIMEOUT_SECONDS), delivery.subprocess.TimeoutExpired(cmd=["openclaw", "message", "send"], timeout=delivery.CLI_TIMEOUT_SECONDS),
            completed(0, '{"ok":true}'),
        ]

        result = delivery.send_or_queue(self.path, "测试正文", "晨间即时收件回执")

        self.assertFalse(result["ok"])
        self.assertEqual(result["route"], "awaiting_wechat_recovery")
        self.assertEqual(result["primary"]["attemptCount"], 3)
        self.assertTrue(result["reminder"]["ok"])
        self.assertEqual(run.call_count, 4)
        queue = self.read_state()["outboundQueue"]
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["message"], "测试正文")
        self.assertEqual(queue[0]["status"], "awaiting_wechat_recovery")
        # 飞书不是会话补发渠道：不唤醒主会话
        self.assertTrue(result["sessionRecovery"]["skipped"])

    @mock.patch.object(delivery.time, "sleep", return_value=None)
    @mock.patch.object(delivery, "reconcile_delivery_event", return_value=None)
    @mock.patch.object(delivery.subprocess, "run")
    def test_initial_timeout_falls_back_and_second_call_skips(
        self,
        run: mock.Mock,
        _reconcile: mock.Mock,
        _sleep: mock.Mock,
    ) -> None:
        # 首投超时：3 次有界重试 → 兜底提醒 → 进待发队列；第二次调用不重复投递
        run.side_effect = [
            delivery.subprocess.TimeoutExpired(cmd=["openclaw", "message", "send"], timeout=delivery.CLI_TIMEOUT_SECONDS), delivery.subprocess.TimeoutExpired(cmd=["openclaw", "message", "send"], timeout=delivery.CLI_TIMEOUT_SECONDS), delivery.subprocess.TimeoutExpired(cmd=["openclaw", "message", "send"], timeout=delivery.CLI_TIMEOUT_SECONDS),
            completed(0, '{"ok":true}'),
        ]

        first = delivery.deliver_pending(self.path)

        self.assertFalse(first["ok"])
        self.assertEqual(first["route"], "awaiting_wechat_recovery")
        self.assertEqual(first["primary"]["attemptCount"], 3)
        self.assertTrue(first["reminder"]["ok"])
        self.assertTrue(first["outboundId"])
        self.assertTrue(first["sessionRecovery"]["skipped"])
        state = self.read_state()
        self.assertEqual(state["initialDelivery"]["route"], "awaiting_wechat_recovery")
        self.assertEqual(state["status"], "awaiting_delivery")
        self.assertEqual(state["outboundQueue"][0]["status"], "awaiting_wechat_recovery")

        second = delivery.deliver_pending(self.path)
        self.assertTrue(second["skipped"])
        self.assertEqual(second["reason"], "already_waiting_for_wechat_recovery")
        self.assertEqual(run.call_count, 4)

    def test_delivery_ledger_reconciles_weixin_only_by_exact_content_hash(self) -> None:
        # 台账对账只服务微信（gateway 通道异步、结果不明）；飞书走 CLI 同步 JSON，不对账
        ledger = Path(self.tempdir.name) / "weixin-delivery-events.jsonl"
        weixin = {"channel": "openclaw-weixin", "account": "default", "target": "wechat-target"}
        outgoing = delivery.with_runtime_trace("测试正文", "晨间即时收件回执")
        digest = __import__("hashlib").sha256(outgoing.encode("utf-8")).hexdigest()
        ledger.write_text(
            json.dumps(
                {
                    "recordedAt": "2026-08-02T08:00:01+08:00",
                    "channel": "openclaw-weixin",
                    "target": "wechat-target",
                    "success": True,
                    "contentHash": digest,
                }
            )
            + "\n",
            encoding="utf-8",
        )

        with mock.patch.object(delivery, "DELIVERY_LEDGER", ledger):
            matched = delivery.reconcile_delivery_event(
                weixin, outgoing, "2026-08-02T08:00:00+08:00", wait_seconds=0
            )
            not_matched = delivery.reconcile_delivery_event(
                weixin, outgoing + "不同内容", "2026-08-02T08:00:00+08:00", wait_seconds=0
            )
            feishu_skipped = delivery.reconcile_delivery_event(
                delivery.PRIMARY, outgoing, "2026-08-02T08:00:00+08:00", wait_seconds=0
            )

        self.assertTrue(matched["success"])
        self.assertIsNone(not_matched)
        self.assertIsNone(feishu_skipped)

    @mock.patch.object(delivery.subprocess, "run")
    def test_media_network_error_is_also_treated_as_delivery_unknown(self, run: mock.Mock) -> None:
        run.side_effect = [
            completed(1, stderr="fetch failed: ECONNRESET"),
            completed(0, '{"ok":true}'),
        ]
        journal = Path(self.tempdir.name) / "2026-08-02-journal.md"
        journal.write_text("# journal", encoding="utf-8")

        result = delivery.send_media_or_queue(
            self.path,
            journal,
            "【晨间日记｜文件送达】",
            "晨间日记文件",
        )

        self.assertEqual(result["route"], "delivery_unknown")
        self.assertEqual(result["primary"]["attemptCount"], 1)
        self.assertEqual(run.call_count, 1)

    def test_runtime_trace_lists_the_scripts_that_participated(self) -> None:
        traces = {
            "morning_initial": (
                "morning-flow.lobster",
                "morning_collect.py",
                "planka_morning_snapshot.py",
                "morning_delivery.py",
            ),
            "晨间即时收件回执": (
                "normalizer.py",
                "morning_delivery.py",
            ),
            "晨间日记文件": (
                "morning_pending_processor.py",
                "morning_delivery.py",
            ),
        }
        for purpose, names in traces.items():
            with self.subTest(purpose=purpose):
                message = delivery.with_runtime_trace("测试正文", purpose)
                self.assertEqual(message.count(delivery.TRACE_MARKER), 1)
                self.assertEqual(delivery.runtime_trace(purpose).count("\n"), 0)
                for name in names:
                    self.assertIn(name, message)

                replayed = delivery.with_runtime_trace(message, purpose)
                self.assertEqual(replayed.count(delivery.TRACE_MARKER), 1)

    @mock.patch.object(delivery.subprocess, "run")
    def test_terminal_recovery_skips_old_candidate_but_sends_completion_notice(self, run: mock.Mock) -> None:
        run.return_value = completed(0, '{"ok":true}')
        state = self.read_state()
        state["status"] = "applied"
        state["outboundQueue"] = [
            {
                "id": "old-candidate",
                "purpose": "晨间候选",
                "message": "过时候选",
                "status": "awaiting_wechat_recovery",
            },
            {
                "id": "completion-summary",
                "purpose": "晨间执行摘要",
                "message": "今日执行摘要",
                "status": "awaiting_wechat_recovery",
            },
        ]
        self.path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

        result = delivery.recover_outbound_queue(self.path)

        self.assertTrue(result["ok"])
        self.assertEqual(run.call_count, 1)
        queue = self.read_state()["outboundQueue"]
        self.assertEqual(queue[0]["status"], "superseded_terminal")
        self.assertEqual(queue[1]["status"], "delivered_to_wechat")


if __name__ == "__main__":
    unittest.main()
