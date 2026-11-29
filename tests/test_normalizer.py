from __future__ import annotations

import copy
import importlib.util
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "base-state.json"
SPEC = importlib.util.spec_from_file_location(
    "morning_v2_normalizer", ROOT / "plugin" / "normalizer.py"
)
NORMALIZER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(NORMALIZER)


def machine_reply(visible: str, contract: dict) -> str:
    return (
        f"{visible}\n\n<!-- MORNING_V2_CONTRACT\n"
        f"{json.dumps(contract, ensure_ascii=False)}\n-->"
    )


class MorningV2NormalizerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.temp_dir.name) / "2026-08-04-morning-v2-shadow.json"
        shutil.copyfile(FIXTURE, self.state_path)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def state(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def contract(self, intent: str = "update", *, turn_id: str = "turn-1", **extra) -> dict:
        reply_kinds = {
            "update": "draft_update",
            "clarify": "clarification",
            "unrelated": "normal_chat",
            "settle": "final_confirmation",
            "finalize": "shadow_finalized",
        }
        value = {
            "schemaVersion": 1,
            "proposalId": "M-20260804-SHADOW",
            "baseRevision": self.state()["stateRevision"],
            "turnId": turn_id,
            "intent": intent,
            "replyKind": reply_kinds[intent],
            "operations": [],
        }
        value.update(extra)
        return value

    def request(
        self,
        contract: dict,
        visible: str,
        user_prompt: str,
        *,
        turn_id: str | None = None,
        sender_is_owner: bool = True,
        sender_id: str = "owner-001",
        trigger: str = "user",
        now: str = "2026-08-04T08:01:00+08:00",
        commit: bool = True,
    ) -> dict:
        return NORMALIZER.process_request(
            {
                "statePath": str(self.state_path),
                "userPrompt": user_prompt,
                "assistantText": machine_reply(visible, contract),
                "senderId": sender_id,
                "senderIsOwner": sender_is_owner,
                "trigger": trigger,
                "runId": turn_id or contract.get("turnId"),
                "turnId": turn_id or contract.get("turnId"),
                "now": now,
                "commit": commit,
            }
        )

    def full_operations(self) -> list[dict]:
        return [
            {"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"},
            {"slot": "p2", "action": "select", "choice": "B", "evidence": "2B"},
            {"slot": "p3", "action": "select", "choice": "B", "evidence": "3B"},
        ]

    def full_visible(self) -> str:
        return (
            "当前版本：完成著作权案证据目录；推进 AI 商业化最小产出；"
            "不排第三件，留缓冲。连续90秒没有新内容后再生成待确认稿。"
        )

    def test_origin_session_gateway_owner_label_passes_with_owner_flag(self) -> None:
        """2026-10-18 事故回归：网关把机主身份归一成 senderId="gateway-owner"，
        与台账 ownerSenderId 字面不一致。origin 会话内钩子侧 senderIsOwner=true
        （会话键含机主 ID，双侧小写）必须放行；senderIsOwner=false 且 ID 不匹配
        必须仍然拦截——安全边界不因本修复放宽。（当日 12:22 实锤：面板答案轮
        三件契约被「主人身份校验」整笔打回，收拢静默停摆。）"""
        state = self.state()
        state["originSessionKeys"] = [
            "agent:main:openclaw-weixin:direct:owner-001@im.wechat"
        ]
        self.state_path.write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8"
        )

        def run(sender_is_owner: bool) -> dict:
            return NORMALIZER.process_request(
                {
                    "statePath": str(self.state_path),
                    "userPrompt": "1A 2B 3B",
                    "assistantText": machine_reply(
                        self.full_visible(), self.contract(operations=self.full_operations())
                    ),
                    "senderId": "gateway-owner",
                    "senderIsOwner": sender_is_owner,
                    "sessionKey": "agent:main:openclaw-weixin:direct:OWNER-001@im.wechat",
                    "trigger": "user",
                    "runId": "turn-1",
                    "turnId": "turn-1",
                    "now": "2026-08-04T08:01:00+08:00",
                    "commit": False,
                }
            )

        result = run(sender_is_owner=True)
        self.assertEqual(result["decision"]["action"], "continue")
        blocked = run(sender_is_owner=False)
        self.assertEqual(blocked["decision"]["action"], "revise")
        self.assertIn("主人身份校验", blocked["decision"]["reason"])

    def commit_full_draft(self) -> dict:
        contract = self.contract(operations=self.full_operations())
        result = self.request(contract, self.full_visible(), "1A 2B 3B")
        self.assertEqual(result["decision"]["action"], "continue")
        return self.state()

    def settle_full_draft(self) -> dict:
        state = self.commit_full_draft()
        contract = self.contract(
            "settle",
            turn_id="settle-1",
            baseRevision=state["stateRevision"],
        )
        visible = (
            "请确认：完成著作权案证据目录；推进 AI 商业化最小产出；"
            "不排第三件，留缓冲。没有问题请回复确认定稿。"
        )
        prompt = f"MORNING_V2_SETTLE proposalId={state['proposalId']} revision={state['stateRevision']}"
        result = self.request(
            contract,
            visible,
            prompt,
            trigger="system",
            sender_is_owner=False,
            sender_id="",
            now="2026-08-04T08:02:31+08:00",
        )
        self.assertEqual(result["decision"]["action"], "continue")
        return self.state()

    def assert_revise_without_state_change(self, result: dict, before: dict) -> None:
        self.assertEqual(result["decision"]["action"], "revise")
        self.assertEqual(self.state(), before)

    def test_full_selection_enters_collecting(self) -> None:
        contract = self.contract(operations=self.full_operations())
        result = self.request(contract, self.full_visible(), "1A 2B 3B")
        state = self.state()
        self.assertEqual(result["decision"]["action"], "continue")
        self.assertEqual(state["status"], "draft_ready")
        self.assertEqual(state["stateRevision"], 2)
        self.assertEqual(state["draftVersion"], 2)
        self.assertEqual(state["workingDraft"]["frog"]["task"], "完成著作权案证据目录")
        self.assertEqual(state["workingDraft"]["p3"]["mode"], "buffer")
        self.assertEqual(state["debounceUntil"], "2026-08-04T08:02:30+08:00")

    def test_custom_replacement_and_expected_standard(self) -> None:
        prompt = "第一件改成整理庭审材料，做到目录和证据一一对应；2A；3A"
        operations = [
            {
                "slot": "frog",
                "action": "replace",
                "value": "整理庭审材料",
                "evidence": "第一件改成整理庭审材料",
            },
            {
                "slot": "frog.expected",
                "action": "set",
                "value": "目录和证据一一对应",
                "evidence": "做到目录和证据一一对应",
            },
            {"slot": "p2", "action": "select", "choice": "A", "evidence": "2A"},
            {"slot": "p3", "action": "select", "choice": "A", "evidence": "3A"},
        ]
        contract = self.contract(operations=operations)
        visible = (
            "当前版本：整理庭审材料，完成标准是目录和证据一一对应；"
            "整理 Planka 看板；处理一个轻量收尾事项。90秒后收拢。"
        )
        result = self.request(contract, visible, prompt)
        self.assertEqual(result["decision"]["action"], "continue")
        self.assertEqual(self.state()["workingDraft"]["frog"]["expected"], "目录和证据一一对应")

    def test_incomplete_update_names_missing_slot(self) -> None:
        contract = self.contract(
            replyKind="needs_input",
            operations=[{"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"}],
        )
        result = self.request(contract, "已记录第一件，还缺第二件和第三件。", "1A")
        self.assertEqual(result["decision"]["action"], "continue")
        self.assertEqual(self.state()["status"], "awaiting_user")
        self.assertEqual(self.state()["needsClarification"]["missing"], ["第二件", "第三件"])

    def test_incomplete_update_without_missing_slot_revises(self) -> None:
        before = self.state()
        contract = self.contract(
            replyKind="needs_input",
            operations=[{"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"}],
        )
        result = self.request(contract, "收到。", "1A")
        self.assert_revise_without_state_change(result, before)

    def test_invalid_evidence_revises(self) -> None:
        before = self.state()
        contract = self.contract(
            operations=[{"slot": "frog", "action": "select", "choice": "A", "evidence": "1B"}]
        )
        result = self.request(contract, "还缺第二件。", "1A")
        self.assert_revise_without_state_change(result, before)

    def test_invalid_slot_revises(self) -> None:
        before = self.state()
        contract = self.contract(
            operations=[{"slot": "p4", "action": "replace", "value": "X", "evidence": "X"}]
        )
        result = self.request(contract, "还缺第一件。", "X")
        self.assert_revise_without_state_change(result, before)

    def test_select_c_keeps_slot_open_and_asks_for_custom(self) -> None:
        contract = self.contract(
            replyKind="needs_input",
            operations=[{"slot": "frog", "action": "select", "choice": "C", "evidence": "1C"}],
        )
        result = self.request(contract, "第一件你选了自定义——想放什么？还缺第二件。", "1C")
        self.assertEqual(result["decision"]["action"], "continue")
        state = self.state()
        self.assertEqual(state["status"], "awaiting_user")
        self.assertIsNone(state["workingDraft"]["frog"]["task"])
        self.assertEqual(state["needsClarification"]["missing"], ["第一件", "第二件", "第三件"])

    def test_select_two_then_buffer_third_enters_collecting(self) -> None:
        """两件确定、第三件说"不排" → 草案即完整，进入90秒收拢。"""
        contract = self.contract(
            replyKind="needs_input",
            operations=[
                {"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"},
                {"slot": "p2", "action": "select", "choice": "A", "evidence": "2A"},
            ],
        )
        result = self.request(contract, "第一件和第二件收到，还缺第三件。", "1A 2A")
        self.assertEqual(result["decision"]["action"], "continue")
        self.assertEqual(self.state()["status"], "awaiting_user")

        base_revision = self.state()["stateRevision"]
        contract = self.contract(
            replyKind="draft_update",
            operations=[{"slot": "p3", "action": "buffer", "evidence": "第三件不排"}],
            turn_id="turn-2",
        )
        contract["baseRevision"] = base_revision
        result = self.request(
            contract,
            "当前版本：完成著作权案证据目录；整理 Planka 看板；不排第三件，留缓冲。90秒后收拢。",
            "第三件不排",
        )
        self.assertEqual(result["decision"]["action"], "continue")
        state = self.state()
        self.assertEqual(state["status"], "draft_ready")
        self.assertEqual(state["workingDraft"]["p3"]["mode"], "buffer")
        self.assertEqual(state["debounceUntil"], "2026-08-04T08:02:30+08:00")


    def test_write_claim_negation_exemption(self) -> None:
        """0816 实测：『在它回报写入完成之前，我不声称已写入』必须豁免；真抢跑必须拒。"""
        state = self.settle_full_draft()
        contract = self.contract(
            "finalize",
            turn_id="turn-9",
            baseRevision=state["stateRevision"],
            draftHash=state["draftHash"],
            replyKind="shadow_finalized",
        )
        visible_ok = (
            "请确认：完成著作权案证据目录；推进 AI 商业化最小产出；"
            "不排第三件，留缓冲。没有问题请回复确认定稿。"
            "影子模式：未真实写入。在它回报写入完成之前，我不声称已写入。"
            "写入完成后我再跟你确认；现在不声称已写入。"
        )
        result = self.request(contract, visible_ok, "确认定稿", turn_id="turn-9")
        self.assertEqual(result["decision"]["action"], "continue")
        self.assertEqual(self.state()["status"], "confirmed_shadow")

    def test_write_claim_premature_still_rejected(self) -> None:
        state = self.settle_full_draft()
        contract = self.contract(
            "finalize",
            turn_id="turn-9",
            baseRevision=state["stateRevision"],
            draftHash=state["draftHash"],
            replyKind="shadow_finalized",
        )
        visible_bad = (
            "请确认：完成著作权案证据目录；推进 AI 商业化最小产出；"
            "不排第三件，留缓冲。没有问题请回复确认定稿。"
            "影子模式：测试，未真实写入。已经安全写入日记，请查收。"
        )
        before = self.state()
        result = self.request(contract, visible_bad, "确认定稿", turn_id="turn-9")
        self.assertEqual(result["decision"]["action"], "revise")
        self.assertIn("声称已写入", result["decision"]["reason"])
        self.assertEqual(self.state(), before)

    def test_replace_with_task_alias_still_fills_slot(self) -> None:
        """0816 实测翻车现场回归：模型把 value 写成 task，内容合法就应收下。"""
        contract = self.contract(
            replyKind="needs_input",
            operations=[
                {"slot": "frog", "action": "select", "choice": "A", "evidence": "1a2a3C"},
                {"slot": "p2", "action": "select", "choice": "A", "evidence": "1a2a3C"},
                {"slot": "p3", "action": "select", "choice": "C", "evidence": "1a2a3C"},
            ],
        )
        result = self.request(contract, "前两件收到，第三件想放什么？", "1a2a3C")
        self.assertEqual(result["decision"]["action"], "continue")
        self.assertEqual(self.state()["status"], "awaiting_user")

        base_revision = self.state()["stateRevision"]
        contract = self.contract(
            replyKind="draft_update",
            operations=[
                {
                    "slot": "p3",
                    "action": "replace",
                    "task": "把报销的清单以及发票准备好",  # 字段名口误：应为 value
                    "evidence": "P3设置成把报销的清单以及发票准备好",
                }
            ],
            turn_id="turn-2",
        )
        contract["baseRevision"] = base_revision
        result = self.request(
            contract,
            "三件齐：完成著作权案证据目录；整理 Planka 看板；把报销的清单以及发票准备好。90秒后收拢。",
            "P3设置成把报销的清单以及发票准备好",
        )
        self.assertEqual(result["decision"]["action"], "continue")
        state = self.state()
        self.assertEqual(state["status"], "draft_ready")
        self.assertEqual(state["workingDraft"]["p3"]["task"], "把报销的清单以及发票准备好")
        self.assertEqual(state["debounceUntil"], "2026-08-04T08:02:30+08:00")

    def test_select_c_then_replace_fills_custom_slot(self) -> None:
        self.request(
            self.contract(
                replyKind="needs_input",
                operations=[{"slot": "frog", "action": "select", "choice": "C", "evidence": "1C"}],
            ),
            "第一件你选了自定义——想放什么？还缺第二件。",
            "1C",
        )
        base_revision = self.state()["stateRevision"]
        contract = self.contract(
            replyKind="needs_input",
            operations=[
                {
                    "slot": "frog",
                    "action": "replace",
                    "value": "准备报销清单和发票",
                    "evidence": "第一件改成准备报销清单和发票",
                }
            ],
            turn_id="turn-2",
        )
        contract["baseRevision"] = base_revision
        result = self.request(
            contract,
            "第一件：准备报销清单和发票。还缺第二件和第三件。",
            "第一件改成准备报销清单和发票",
        )
        self.assertEqual(result["decision"]["action"], "continue")
        self.assertEqual(self.state()["workingDraft"]["frog"]["task"], "准备报销清单和发票")

    def test_buffer_action_only_allowed_for_third_slot(self) -> None:
        before = self.state()
        contract = self.contract(
            operations=[{"slot": "p2", "action": "buffer", "evidence": "第二件留缓冲"}]
        )
        result = self.request(contract, "还缺第一件。", "第二件留缓冲")
        self.assert_revise_without_state_change(result, before)

    def test_clarification_commits_without_changing_draft(self) -> None:
        before = self.state()
        question = "你说的‘先处理一下’是指第一件还是第二件？"
        contract = self.contract(
            "clarify",
            clarificationQuestion=question,
            possibleInterpretations=["第一件", "第二件"],
        )
        result = self.request(contract, question, "先处理一下")
        self.assertEqual(result["decision"]["action"], "continue")
        state = self.state()
        self.assertEqual(state["workingDraft"], before["workingDraft"])
        self.assertEqual(state["stateRevision"], 2)
        self.assertEqual(state["needsClarification"]["question"], question)

    def test_clarification_requires_exact_question_in_visible_reply(self) -> None:
        before = self.state()
        contract = self.contract("clarify", clarificationQuestion="你指哪一件？")
        result = self.request(contract, "我没听懂。", "先处理一下")
        self.assert_revise_without_state_change(result, before)

    def test_unrelated_message_does_not_mutate_state(self) -> None:
        before = self.state()
        contract = self.contract("unrelated")
        result = self.request(contract, "上海今天可能有雨，出门记得带伞。", "今天天气怎么样")
        self.assertEqual(result["decision"]["action"], "continue")
        self.assertFalse(result["normalized"]["stateChanged"])
        self.assertEqual(self.state(), before)

    def test_missing_contract_revises(self) -> None:
        before = self.state()
        result = NORMALIZER.process_request(
            {
                "statePath": str(self.state_path),
                "userPrompt": "1A",
                "assistantText": "收到。",
                "turnId": "turn-1",
                "commit": True,
            }
        )
        self.assert_revise_without_state_change(result, before)

    def test_multiple_contracts_revise(self) -> None:
        before = self.state()
        contract = self.contract("unrelated")
        text = machine_reply("正常聊天", contract) + machine_reply("重复", contract)
        result = NORMALIZER.process_request(
            {
                "statePath": str(self.state_path),
                "userPrompt": "聊天",
                "assistantText": text,
                "senderIsOwner": True,
                "turnId": "turn-1",
                "commit": True,
            }
        )
        self.assert_revise_without_state_change(result, before)

    def test_malformed_contract_json_revises(self) -> None:
        before = self.state()
        result = NORMALIZER.process_request(
            {
                "statePath": str(self.state_path),
                "assistantText": "回复\n<!-- MORNING_V2_CONTRACT\n{bad json}\n-->",
                "turnId": "turn-1",
                "commit": True,
            }
        )
        self.assert_revise_without_state_change(result, before)

    def test_oversized_user_prompt_revises_without_state_change(self) -> None:
        before = self.state()
        contract = self.contract("unrelated")
        result = self.request(contract, "普通回复。", "x" * 20_001)
        self.assert_revise_without_state_change(result, before)

    def test_oversized_assistant_reply_revises_without_state_change(self) -> None:
        before = self.state()
        contract = self.contract("unrelated")
        assistant = machine_reply("x" * 100_001, contract)
        result = NORMALIZER.process_request(
            {
                "statePath": str(self.state_path),
                "userPrompt": "普通聊天",
                "assistantText": assistant,
                "senderIsOwner": True,
                "turnId": "turn-1",
                "runId": "turn-1",
                "commit": True,
            }
        )
        self.assert_revise_without_state_change(result, before)

    def test_oversized_evidence_revises_without_state_change(self) -> None:
        before = self.state()
        evidence = "x" * 501
        contract = self.contract(
            replyKind="needs_input",
            operations=[
                {"slot": "frog", "action": "replace", "value": "任务", "evidence": evidence}
            ],
        )
        result = self.request(contract, "已记录，还缺第二件和第三件。", evidence)
        self.assert_revise_without_state_change(result, before)

    def test_wrong_proposal_id_revises(self) -> None:
        before = self.state()
        contract = self.contract("unrelated", proposalId="M-WRONG")
        result = self.request(contract, "正常回复。", "普通聊天")
        self.assert_revise_without_state_change(result, before)

    def test_stale_revision_revises(self) -> None:
        before = self.state()
        contract = self.contract("unrelated", baseRevision=0)
        result = self.request(contract, "正常回复。", "普通聊天")
        self.assert_revise_without_state_change(result, before)

    def test_turn_id_mismatch_revises(self) -> None:
        before = self.state()
        contract = self.contract("unrelated", turn_id="turn-1")
        result = self.request(contract, "正常回复。", "普通聊天", turn_id="turn-2")
        self.assert_revise_without_state_change(result, before)

    def test_unauthorized_sender_revises(self) -> None:
        before = self.state()
        contract = self.contract("unrelated")
        result = self.request(
            contract,
            "正常回复。",
            "普通聊天",
            sender_is_owner=False,
            sender_id="intruder",
        )
        self.assert_revise_without_state_change(result, before)

    def test_agent_cannot_claim_real_journal_write(self) -> None:
        before = self.state()
        contract = self.contract(
            operations=[{"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"}],
            replyKind="needs_input",
        )
        result = self.request(contract, "已写入日记，还缺第二件。", "1A")
        self.assert_revise_without_state_change(result, before)

    def test_settle_before_90_seconds_revises(self) -> None:
        state = self.commit_full_draft()
        before = copy.deepcopy(state)
        contract = self.contract("settle", turn_id="settle-1")
        prompt = f"MORNING_V2_SETTLE proposalId={state['proposalId']} revision={state['stateRevision']}"
        result = self.request(
            contract,
            "完成著作权案证据目录；推进 AI 商业化最小产出；不排第三件，留缓冲。请确认定稿。",
            prompt,
            trigger="system",
            sender_is_owner=False,
            now="2026-08-04T08:02:00+08:00",
        )
        self.assert_revise_without_state_change(result, before)

    def test_due_settle_creates_hash_bound_final_draft(self) -> None:
        state = self.settle_full_draft()
        self.assertEqual(state["status"], "awaiting_final_confirmation")
        self.assertEqual(len(state["draftHash"]), 64)
        self.assertEqual(state["draftFinal"], state["workingDraft"])
        self.assertEqual(state["expiresAt"], "2026-08-04T10:02:31+08:00")

    def test_settle_system_revision_must_match(self) -> None:
        state = self.commit_full_draft()
        before = copy.deepcopy(state)
        contract = self.contract("settle", turn_id="settle-1")
        prompt = f"MORNING_V2_SETTLE proposalId={state['proposalId']} revision=1"
        result = self.request(
            contract,
            "完成著作权案证据目录；推进 AI 商业化最小产出；不排第三件，留缓冲。请确认定稿。",
            prompt,
            trigger="system",
            sender_is_owner=False,
            now="2026-08-04T08:02:31+08:00",
        )
        self.assert_revise_without_state_change(result, before)

    def test_bare_confirmation_is_not_finalize(self) -> None:
        state = self.settle_full_draft()
        before = copy.deepcopy(state)
        contract = self.contract(
            "finalize",
            turn_id="final-1",
            draftHash=state["draftHash"],
        )
        result = self.request(contract, "影子测试收到，本轮没有真实写入。", "好")
        self.assert_revise_without_state_change(result, before)

    def test_finalize_hash_must_match(self) -> None:
        state = self.settle_full_draft()
        before = copy.deepcopy(state)
        contract = self.contract("finalize", turn_id="final-1", draftHash="0" * 64)
        result = self.request(contract, "影子测试收到，本轮没有真实写入。", "确认定稿")
        self.assert_revise_without_state_change(result, before)

    def test_explicit_finalize_stays_shadow_only(self) -> None:
        state = self.settle_full_draft()
        contract = self.contract(
            "finalize",
            turn_id="final-1",
            draftHash=state["draftHash"],
        )
        result = self.request(contract, "影子测试确认通过，本轮没有真实写入。", "确认定稿")
        state = self.state()
        self.assertEqual(result["decision"]["action"], "continue")
        self.assertTrue(result["normalized"]["wouldInvokeSafeWriter"])
        self.assertEqual(state["status"], "confirmed_shadow")
        self.assertFalse(state["shadowResult"]["invoked"])
        self.assertFalse(any(Path(self.temp_dir.name).glob("*-journal.md")))

    def test_expired_finalize_revises(self) -> None:
        state = self.settle_full_draft()
        before = copy.deepcopy(state)
        contract = self.contract("finalize", turn_id="final-1", draftHash=state["draftHash"])
        result = self.request(
            contract,
            "影子测试收到，本轮没有真实写入。",
            "确认定稿",
            now="2026-08-04T10:03:00+08:00",
        )
        self.assert_revise_without_state_change(result, before)

    def test_duplicate_turn_is_idempotent(self) -> None:
        contract = self.contract(
            replyKind="needs_input",
            operations=[{"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"}],
        )
        first = self.request(contract, "已记录，还缺第二件和第三件。", "1A")
        after_first = self.state()
        second_contract = copy.deepcopy(contract)
        second_contract["baseRevision"] = after_first["stateRevision"]
        second = self.request(second_contract, "已记录，还缺第二件和第三件。", "1A")
        self.assertEqual(first["decision"]["action"], "continue")
        self.assertEqual(second["decision"]["action"], "continue")
        self.assertTrue(second["normalized"]["duplicate"])
        self.assertEqual(self.state(), after_first)

    def test_live_state_kind_is_refused(self) -> None:
        state = self.state()
        state["kind"] = "morning"
        state["mode"] = "live"
        self.state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = self.state()
        contract = self.contract("unrelated")
        result = self.request(contract, "普通回复。", "普通聊天")
        self.assert_revise_without_state_change(result, before)

    def test_corrupt_state_revision_fails_safely(self) -> None:
        state = self.state()
        state["stateRevision"] = "broken"
        self.state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = self.state()
        contract = self.contract("unrelated", baseRevision=1)
        result = self.request(contract, "普通回复。", "普通聊天")
        self.assert_revise_without_state_change(result, before)

    def test_invalid_debounce_timestamp_fails_safely(self) -> None:
        state = self.state()
        state["status"] = "draft_ready"
        state["workingDraft"] = {
            "frog": {"task": "完成著作权案证据目录", "expected": None},
            "p2": {"task": "推进 AI 商业化最小产出"},
            "p3": {"task": None, "mode": "buffer"},
        }
        state["debounceUntil"] = "not-a-time"
        self.state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = self.state()
        contract = self.contract("settle", turn_id="settle-1")
        prompt = f"MORNING_V2_SETTLE proposalId={state['proposalId']} revision={state['stateRevision']}"
        result = self.request(
            contract,
            "完成著作权案证据目录；推进 AI 商业化最小产出；不排第三件，留缓冲。请确认定稿。",
            prompt,
            trigger="system",
            sender_is_owner=False,
        )
        self.assert_revise_without_state_change(result, before)

    def test_terminal_shadow_state_rejects_new_update(self) -> None:
        state = self.state()
        state["status"] = "confirmed_shadow"
        self.state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = self.state()
        contract = self.contract(
            replyKind="needs_input",
            operations=[{"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"}],
        )
        result = self.request(contract, "已记录，还缺第二件和第三件。", "1A")
        self.assert_revise_without_state_change(result, before)

    def test_concurrent_stale_writers_only_one_commits(self) -> None:
        base = self.state()
        contracts = [
            self.contract(
                turn_id="turn-a",
                replyKind="needs_input",
                operations=[{"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"}],
            ),
            self.contract(
                turn_id="turn-b",
                replyKind="needs_input",
                operations=[{"slot": "frog", "action": "select", "choice": "B", "evidence": "1B"}],
            ),
        ]
        results: list[dict] = []
        barrier = threading.Barrier(2)

        def worker(contract: dict, prompt: str) -> None:
            barrier.wait()
            results.append(
                self.request(
                    contract,
                    "已记录第一件，还缺第二件和第三件。",
                    prompt,
                    turn_id=contract["turnId"],
                )
            )

        threads = [
            threading.Thread(target=worker, args=(contracts[0], "1A")),
            threading.Thread(target=worker, args=(contracts[1], "1B")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        actions = sorted(result["decision"]["action"] for result in results)
        self.assertEqual(actions, ["continue", "revise"])
        state = self.state()
        self.assertEqual(state["stateRevision"], base["stateRevision"] + 1)
        self.assertEqual(len(state["processedTurnIds"]), 1)

    def test_malformed_contract_fuzz_never_mutates_state(self) -> None:
        before = self.state()
        samples = [
            "",
            "{}",
            "[]",
            "null",
            '{"schemaVersion":1}',
            '{"schemaVersion":"x","proposalId":[]}',
            '{"schemaVersion":1,"proposalId":"M-20260804-SHADOW","baseRevision":1,"turnId":"turn-1","intent":"hack","replyKind":"normal_chat"}',
        ]
        for index in range(70):
            samples.append("{" + ("x" * index) + "}")
        for sample in samples:
            assistant = f"可见回复\n<!-- MORNING_V2_CONTRACT\n{sample}\n-->"
            result = NORMALIZER.process_request(
                {
                    "statePath": str(self.state_path),
                    "userPrompt": "普通聊天",
                    "assistantText": assistant,
                    "senderIsOwner": True,
                    "turnId": "turn-1",
                    "runId": "turn-1",
                    "commit": True,
                }
            )
            self.assertEqual(result["decision"]["action"], "revise")
            self.assertEqual(self.state(), before)


if __name__ == "__main__":
    unittest.main()
