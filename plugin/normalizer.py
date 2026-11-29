#!/usr/bin/env python3
"""Deterministic normalizer for the Main-Agent-owned morning flow.

Shadow mode remains fully isolated.  Live mode is deliberately narrow: it may
update only an explicitly V2-owned morning pending file, and the actual journal
write is still delegated to the existing safe writer after final confirmation.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterator


SCHEMA_VERSION = 1
SHADOW_KIND = "morning-v2-shadow"
SHADOW_MODE = "shadow"
LIVE_KIND = "morning"
LIVE_MODE = "live"
LIVE_REPLY_OWNER = "main_agent_v2"
SETTLE_SECONDS = 90
FINAL_CONFIRM_MINUTES = 600  # 2026-09-24: 120→600，冻结稿当天有效（原 2 小时太短，用户确认稍晚就'待确认稿已经过期'被打回）
FOCUS_HEADING = "## 二、☀️ 今日聚焦"
NEXT_HEADING_RE = re.compile(r"^##\s+", re.MULTILINE)
PLACEHOLDERS = {
    "- 今日青蛙：",
    "- 优先事项 2：",
    "- 优先事项 3：",
    "（预留）",
    # 模板表格占位：单元格级（与 morning_pending_processor.focus_has_real_content 对齐）
    "___",
    "项目",
    "内容",
    "备注（为什么是这个结果？）",
    "✅ 实际结果",
}
PLACEHOLDER_CELL_RES = {
    "📌 任务",
    "🎯 期望结果",
    "📝 复盘",
}
CONTRACT_RE = re.compile(
    r"<!--\s*MORNING_V2_CONTRACT\s*(\{.*?\})\s*-->",
    re.DOTALL,
)
STRIP_CONTRACT_RE = re.compile(
    r"<!--\s*MORNING_V2_CONTRACT\b.*?(?:-->|\Z)",
    re.DOTALL,
)
# [2026-10-11 桥修复四轮] 回复内嵌答案块（ask_user 答案兑底通道）：钩子从
# lastAssistantMessage 提取作语料；这里从可见文本中剥离，防止机器块干扰
# 回复形态校验（📊 流程条/一句话确认等）。
STRIP_ANSWERS_RE = re.compile(
    r"<!--\s*MORNING_V2_ANSWERS\b.*?(?:-->|\Z)",
    re.DOTALL,
)
EXPLICIT_FINALIZE_RE = re.compile(
    r"^(?:确认定稿|定稿|按这个定稿?|就这样定|可以定稿)[。！!，,\s]*$"
)
# 飞书等渠道把入站文本包成「[message_id: …]\n<senderId>: 」信封，定稿口令全匹配被信封
# 破坏（2026-11-01 实锤：飞书回「确认定稿」被拒「只有明确口令才能确认定稿」，
# 定稿静默卡死一整天，手工落账才收口）。剥信封取正文后再做口令匹配；
# 微信/Control UI/面板消息无信封，正则不命中不受影响。仅用于口令类全匹配门，
# 证据子串匹配不走此制（信封不破坏子串包含）。
CHANNEL_ENVELOPE_RE = re.compile(r"^\[message_id:\s*[^\]]+\]\s*\n[^\n:]*:\s?")


def strip_channel_envelope(text: str) -> str:
    return CHANNEL_ENVELOPE_RE.sub("", text, count=1).strip()
SETTLE_EVENT_RE = re.compile(
    r"^MORNING_V2_SETTLE\s+proposalId=(\S+)\s+revision=(\d+)\s*$"
)
WRITE_SUCCESS_RE = re.compile(
    r"(?:已|已经|成功)(?:安全)?写入(?:今|今日|今天)?日记|日记(?:已|已经|成功)写入|写入完成"
)
# 合规否定声明：模型说"（在写入器回报）写入完成（之前）我不声称已写入"是教学
# 要求的表态，不是抢跑。这些前缀出现在命中词之前时豁免，避免把否定语境当违规
# （0816 实测第二轮：确认回复因此被误打回，导致 confirmed 未落盘）。
# 匹配"否定词开头、且其后紧跟写入类动词"的片段；不用行尾锚，窗口截断也能命中。
WRITE_SUCCESS_NEGATION_RE = re.compile(
    r"(?:不|未|没有|不得|不能|禁止|不会)[^。；;\n]{0,6}(?:声称|说|报|称)[^。；;\n]{0,6}(?:已|已经)?写入"
    r"|在[^。；;\n]{0,12}写入完成之前"
    r"|不[^。；;\n]{0,8}写入"
)
ALLOWED_INTENTS = {"update", "clarify", "unrelated", "settle", "finalize"}
ALLOWED_REPLY_KINDS = {
    "update": {"draft_update", "needs_input"},
    "clarify": {"clarification"},
    "unrelated": {"normal_chat"},
    "settle": {"final_confirmation"},
    "finalize": {"shadow_finalized", "safe_write_requested"},
}


class ContractError(ValueError):
    """The model-produced contract cannot be accepted safely."""


def normalize_text(value: Any) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


def now_shanghai() -> dt.datetime:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).replace(microsecond=0)


def parse_time(value: Any) -> dt.datetime:
    raw = normalize_text(value)
    if not raw:
        return now_shanghai()
    parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
    return parsed


def iso_time(value: dt.datetime) -> str:
    return value.replace(microsecond=0).isoformat()


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def hash_json(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def hash_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def hash_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def split_markdown_cells(text: str) -> list[str]:
    cells: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("|") or not line.endswith("|"):
            continue
        stripped = line.strip("|").strip()
        if not stripped:
            continue
        if set(stripped.replace("|", "").replace("-", "").replace(":", "").strip()) <= set():
            continue
        cells.extend(cell.strip() for cell in stripped.split("|"))
    return cells


def focus_has_real_content(focus: str) -> bool:
    for raw_line in focus.splitlines():
        line = raw_line.strip()
        if not line or line == FOCUS_HEADING or line in PLACEHOLDERS:
            continue
        # 模板小节标题（### 🐸/🥈/🥉）是骨架不是内容；与 morning_pending_processor
        # 的判定对齐——否则空模板被判"有真内容"，提案被误标为要覆盖既有内容。
        if re.match(r"^#{3,6}\s", line):
            continue
        if line == "---":
            continue
        if line.startswith("|"):
            cells = split_markdown_cells(line)
            meaningful = [
                cell
                for cell in cells
                if cell
                and not set(cell.replace("_", "").replace("-", "").replace(":", "").strip()) <= set()
                and cell not in {"事项", "安排"}
                and cell not in PLACEHOLDERS
                and cell not in PLACEHOLDER_CELL_RES
            ]
            if meaningful:
                return True
            continue
        if re.match(r"^-+\s*(今日青蛙|优先事项\s*[23])[:：]?\s*$", line):
            continue
        return True
    return False


def split_focus_section(text: str) -> str:
    start = text.find(FOCUS_HEADING)
    if start < 0:
        return ""
    after_start = text[start + len(FOCUS_HEADING) :]
    match = NEXT_HEADING_RE.search(after_start)
    end = len(text) if not match else start + len(FOCUS_HEADING) + match.start()
    return text[start:end].strip()


def workspace_from_request(request: dict[str, Any], state_path: Path) -> Path:
    raw = normalize_text(request.get("workspaceDir"))
    if raw:
        return Path(raw).expanduser().resolve()
    try:
        # live state path: <workspace>/state/morning/YYYY-MM-DD-morning.json
        return state_path.parents[2].resolve()
    except IndexError:
        return Path.home() / ".openclaw" / "workspace"


def _writer_aligned_focus_slice(text: str) -> str:
    """按写入器的边界规则切聚焦段：标题行起、下一级标题行前、不做 strip。

    写入器用这段原文算 hash 并做占位判定；快照侧必须逐字节同口径，否则
    确认轮与写入器比对时会因边界差（尾部空行/分隔线）误报 stale。
    （不允许 import 写入器模块——静态安全测试禁止校验器持有写入能力。）
    """
    lines = text.splitlines(keepends=True)
    start_line = None
    for index, line in enumerate(lines):
        if line.strip() == FOCUS_HEADING:
            start_line = index
            break
    if start_line is None:
        return ""
    end_line = len(lines)
    for index in range(start_line + 1, len(lines)):
        if lines[index].startswith("## "):
            end_line = index
            break
    return "".join(lines[start_line:end_line])


def capture_journal_snapshot(request: dict[str, Any], state_path: Path, date_str: str) -> dict[str, Any]:
    workspace = workspace_from_request(request, state_path)
    journal = workspace / "memory" / f"{date_str}-journal.md"
    if not journal.exists():
        return {
            "journalPath": str(journal),
            "exists": False,
            "journalHash": None,
            "focusHash": None,
            "focusHasRealContent": False,
        }
    data = journal.read_bytes()
    text = data.decode("utf-8")
    focus = _writer_aligned_focus_slice(text)
    return {
        "journalPath": str(journal),
        "exists": True,
        "journalHash": hash_bytes(data),
        "focusHash": hash_text(focus),
        "focusHasRealContent": focus_has_real_content(focus),
    }


def normalize_draft(value: Any) -> dict[str, dict[str, Any]]:
    raw = value if isinstance(value, dict) else {}

    def slot(name: str) -> dict[str, Any]:
        item = raw.get(name)
        return item if isinstance(item, dict) else {}

    frog = slot("frog")
    p2 = slot("p2")
    p3 = slot("p3")
    p3_mode = "buffer" if normalize_text(p3.get("mode")) == "buffer" else "normal"
    p3_task = normalize_text(p3.get("task")) or None
    if p3_mode == "buffer" or p3_task in {"不排第三件，留缓冲", "不排第三件,留缓冲", "不安排"}:
        p3_mode = "buffer"
        p3_task = None
    return {
        "frog": {
            "task": normalize_text(frog.get("task")) or None,
            "expected": normalize_text(frog.get("expected")) or None,
        },
        "p2": {"task": normalize_text(p2.get("task")) or None},
        "p3": {"task": p3_task, "mode": p3_mode},
    }


def draft_hash(draft: Any) -> str:
    return hash_json(normalize_draft(draft))


def display_task(draft: dict[str, dict[str, Any]], slot: str) -> str:
    if slot == "p3" and draft[slot].get("mode") == "buffer":
        return "不安排"
    return normalize_text(draft[slot].get("task"))


def missing_slots(draft: dict[str, dict[str, Any]]) -> list[str]:
    missing: list[str] = []
    if not display_task(draft, "frog"):
        missing.append("第一件")
    if not display_task(draft, "p2"):
        missing.append("第二件")
    if not display_task(draft, "p3"):
        missing.append("第三件")
    return missing


def extract_contract(assistant_text: str) -> tuple[str, dict[str, Any]]:
    if len(assistant_text) > 100_000:
        raise ContractError("最终回复超过100000字节安全上限")
    matches = list(CONTRACT_RE.finditer(assistant_text))
    if len(matches) != 1:
        raise ContractError("最终回复必须且只能包含一个 MORNING_V2_CONTRACT")
    try:
        contract = json.loads(matches[0].group(1))
    except json.JSONDecodeError as exc:
        raise ContractError(f"MORNING_V2_CONTRACT 不是合法 JSON：{exc.msg}") from exc
    if not isinstance(contract, dict):
        raise ContractError("MORNING_V2_CONTRACT 必须是 JSON 对象")
    visible = STRIP_ANSWERS_RE.sub("", CONTRACT_RE.sub("", assistant_text)).strip()
    if not visible:
        raise ContractError("移除机器契约后，可见回复不能为空")
    return visible, contract


def strip_contract(assistant_text: str) -> str:
    return STRIP_ANSWERS_RE.sub("", STRIP_CONTRACT_RE.sub("", assistant_text)).strip()


def _try_state_mode(state_path: Path) -> str | None:
    """Best-effort state_mode for error paths; never raises."""
    try:
        return state_mode(read_state(state_path))
    except Exception:
        return None


def state_mode(state: dict[str, Any]) -> str:
    if state.get("kind") == SHADOW_KIND and state.get("mode") == SHADOW_MODE:
        return SHADOW_MODE
    v2_pilot = state.get("v2Pilot") if isinstance(state.get("v2Pilot"), dict) else {}
    if (
        state.get("kind") == LIVE_KIND
        and (
            state.get("mode") == LIVE_MODE
            or state.get("replyOwner") == LIVE_REPLY_OWNER
            or v2_pilot.get("mode") == LIVE_MODE
        )
    ):
        return LIVE_MODE
    raise ContractError("拒绝处理未明确交给晨间 V2 的状态文件")


def validate_state(state: dict[str, Any]) -> str:
    mode = state_mode(state)
    try:
        schema_version = int(state.get("schemaVersion") or 0)
    except (TypeError, ValueError) as exc:
        raise ContractError("晨间 V2 状态 schemaVersion 无效") from exc
    if schema_version != SCHEMA_VERSION:
        raise ContractError("晨间 V2 状态 schemaVersion 不受支持")
    if not normalize_text(state.get("proposalId")):
        raise ContractError("晨间 V2 状态缺少 proposalId")
    if not isinstance(state.get("proposal"), dict):
        raise ContractError("晨间 V2 状态缺少 proposal")
    if mode == LIVE_MODE and state.get("replyOwner") != LIVE_REPLY_OWNER:
        raise ContractError("实时晨间状态没有把回复权交给 main_agent_v2")
    return mode


def validate_contract_base(
    state: dict[str, Any],
    contract: dict[str, Any],
    request: dict[str, Any],
) -> tuple[str, str, str]:
    try:
        schema_version = int(contract.get("schemaVersion") or 0)
    except (TypeError, ValueError) as exc:
        raise ContractError("契约 schemaVersion 无效") from exc
    if schema_version != SCHEMA_VERSION:
        raise ContractError("契约 schemaVersion 不受支持")
    proposal_id = normalize_text(contract.get("proposalId"))
    if proposal_id != normalize_text(state.get("proposalId")):
        raise ContractError("契约 proposalId 与晨间 V2 状态不一致")
    try:
        base_revision = int(contract.get("baseRevision"))
    except (TypeError, ValueError) as exc:
        raise ContractError("契约缺少有效 baseRevision") from exc
    if base_revision != int(state.get("stateRevision") or 0):
        raise ContractError(
            f"契约基于旧状态：baseRevision={base_revision}，当前={state.get('stateRevision')}"
        )
    turn_id = normalize_text(contract.get("turnId"))
    expected_turn_id = normalize_text(request.get("turnId") or request.get("runId"))
    if not turn_id or turn_id != expected_turn_id:
        raise ContractError("契约 turnId 与当前 Agent turn 不一致")
    intent = normalize_text(contract.get("intent"))
    if intent not in ALLOWED_INTENTS:
        raise ContractError(f"不支持的晨间意图：{intent or '空'}")
    reply_kind = normalize_text(contract.get("replyKind"))
    if reply_kind not in ALLOWED_REPLY_KINDS[intent]:
        raise ContractError(f"intent={intent} 与 replyKind={reply_kind or '空'} 不匹配")
    return intent, reply_kind, turn_id


def require_owner(request: dict[str, Any], state: dict[str, Any]) -> None:
    sender_is_owner = bool(request.get("senderIsOwner"))
    sender_id = normalize_text(request.get("senderId"))
    expected_sender = normalize_text(state.get("ownerSenderId"))
    # [2026-10-11 桥修复二轮·缺口C] 定时任务/系统发起的轮次 senderId 可能为空，
    # 且生产 openclaw.json 的 expectedSenderId 是混合大小写、状态内是全小写
    # （2026-10-11 演练实测，owner 先于 evidence 拦截）。会话键属于
    # originSessionKeys（双侧小写比较）＝提案投递会话本身：即使 senderId 为空
    # 也视同机主；senderId 非空时仍须等于机主。senderId 比较双侧小写——同一
    # 微信号在配置与状态里大小写不一致不应拦住机主本人。
    session_key = normalize_text(request.get("sessionKey")).lower()
    origin_raw = state.get("originSessionKeys")
    origin_keys = (
        [normalize_text(str(k)).lower() for k in origin_raw if normalize_text(str(k))]
        if isinstance(origin_raw, list)
        else []
    )
    if origin_keys and session_key and session_key in origin_keys:
        # [2026-10-18 网关身份归一修复] 网关把机主消息归一成 senderId="gateway-owner"
        # 时与 ownerSenderId 字面不一致，但钩子侧 senderIsOwner 已按
        # 「senderId==ownerSenderId 或 sessionKey 含 ownerSenderId（双侧小写）」
        # 验明正身；origin 会话内 senderIsOwner=true 与下方非 origin 分支同权，
        # 不再单凭 senderId 字面差异拦机主本人（2026-10-18 12:22 实锤：面板答案轮
        # 三件契约全被「主人身份校验」打回，state 未动、收拢静默停摆）。
        if (
            sender_id
            and expected_sender
            and sender_id.lower() != expected_sender.lower()
            and not sender_is_owner
        ):
            raise ContractError("该晨间变更没有通过主人身份校验")
        return
    if not sender_is_owner and (
        not expected_sender or sender_id.lower() != expected_sender.lower()
    ):
        raise ContractError("该晨间变更没有通过主人身份校验")


def _squash(text: str) -> str:
    """去空白/标点/emoji 后的比对键：只保留中英文与数字，
    空格/标点/emoji/换行不改变"逐字原话"的实义。
    2026-08-20 加固：语音转写、emoji、全角标点不再导致误拒。"""
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", text).upper()


def _evidence_in_prompt(evidence: str, user_prompt: str) -> bool:
    """证据必须来自用户原话。

    逐字优先；仅当逐字不中时，做一次"忽略空白"的降级比对（2026-08-18
    实测翻车：用户打"1 A 2 A 3 C"，AI 引"1A"，空格差一轮全灭）。
    只忽略空白，不忽略任何实义字符——内容仍必须逐字来自原话。
    """
    if evidence in user_prompt or evidence.upper() in user_prompt.upper():
        return True
    return _squash(evidence) in _squash(user_prompt)


# App 按钮选项原文形态的 evidence：如 "1A 完成著作权案证据目录"、"B. 处理客户账目收尾"。
# [2026-10-11 桥修复二轮·缺口A] 前缀 = 可选序号(1-2位) + 选项字母 + 可选标点
# （半角句点、中文句号、顿号、全角冒号、连字符）+ 空白（全角/半角均可、可多个）；
# 前缀之后的正文仍必须能在对应槽位选项原文中找到（或是其前缀），对不上照样拒。
_PROPOSAL_LABEL_EVIDENCE_RE = re.compile(r"^\s*\d{0,2}\s*([A-Da-d])[.。：\-、]?\s+(\S.*)$")


def _evidence_matches_proposal_label(
    state: dict[str, Any], operation: dict[str, Any], evidence: str
) -> bool:
    """2026-10-11 桥修复：App 面板按钮的选项原文（含字母前缀）是合法证据。

    用户在 App 点的是按钮（如 "1A 完成著作权案证据目录"），模型引用选项全文
    时字面不在用户原话里。按 state.proposal 的槽位/字母映射解析：前缀之后的
    文本能在对应选项原文中找到（或是其前缀）即合法。纯状态内比对，不引入
    任何会话概念；「evidence 在用户原话中」仍是最优先的合法形态。
    """
    match = _PROPOSAL_LABEL_EVIDENCE_RE.match(evidence)
    if not match:
        return False
    slot = normalize_text(operation.get("slot"))
    if slot not in {"frog", "p2", "p3"}:
        return False
    choice = normalize_text(operation.get("choice")).upper()
    proposal = state.get("proposal") if isinstance(state.get("proposal"), dict) else {}
    choices = proposal.get(slot) if isinstance(proposal.get(slot), dict) else {}
    option_text = normalize_text(choices.get(choice))
    if not choice or not option_text:
        return False
    label_text = normalize_text(match.group(2))
    if not label_text:
        return False
    return label_text in option_text or option_text.startswith(label_text)


def validate_evidence(state: dict[str, Any], user_prompt: str, operation: dict[str, Any]) -> str:
    evidence = normalize_text(operation.get("evidence"))
    if not evidence:
        raise ContractError("每个晨间操作都必须带用户原话 evidence")
    if len(evidence) > 500:
        raise ContractError("operation evidence 超过500字安全上限")
    if _evidence_in_prompt(evidence, user_prompt):
        return evidence
    # 2026-10-11 桥修复：备选合法形态——App 按钮选项原文（含字母前缀）。
    if _evidence_matches_proposal_label(state, operation, evidence):
        return evidence
    try:
        from pathlib import Path as _P
        _P("/tmp/morning-evidence-debug.jsonl").open("a").write(
            __import__("json").dumps({
                "at": __import__("datetime").datetime.now().isoformat(),
                "evidence": evidence[:80],
                "prompt_head": user_prompt[:200],
                "prompt_tail": user_prompt[-200:],
                "prompt_len": len(user_prompt),
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass
    raise ContractError(f"操作证据不在用户原话中：{evidence}")


def proposal_choice(state: dict[str, Any], slot: str, choice: str) -> str:
    proposal = state.get("proposal") if isinstance(state.get("proposal"), dict) else {}
    choices = proposal.get(slot) if isinstance(proposal.get(slot), dict) else {}
    value = normalize_text(choices.get(choice))
    if choice not in {"A", "B", "C", "D"} or not value:
        raise ContractError(f"候选不存在：{slot}.{choice}")
    return value


def apply_operations(
    state: dict[str, Any],
    contract: dict[str, Any],
    user_prompt: str,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    operations = contract.get("operations")
    if not isinstance(operations, list) or not operations:
        raise ContractError("update 契约至少需要一个 operations 项")
    if len(operations) > 8:
        raise ContractError("单轮 operations 超过安全上限")

    draft = normalize_draft(state.get("workingDraft"))
    normalized_operations: list[dict[str, Any]] = []
    allowed_slots = {"frog", "p2", "p3", "frog.expected"}
    allowed_actions = {"select", "replace", "buffer", "set"}

    for raw in operations:
        if not isinstance(raw, dict):
            raise ContractError("operation 必须是对象")
        slot = normalize_text(raw.get("slot"))
        action = normalize_text(raw.get("action"))
        if not action and normalize_text(raw.get("choice")):
            # Agent omitted the action but supplied a choice — deterministically
            # infer "select" instead of bouncing the whole turn.
            action = "select"
        if slot not in allowed_slots:
            raise ContractError(f"不允许的槽位：{slot or '空'}")
        if action not in allowed_actions:
            raise ContractError(f"不允许的动作：{action or '空'}")
        evidence = validate_evidence(state, user_prompt, raw)
        # [2026-10-11 桥修复二轮·语义档] 走到这里的 operation 不允许再带 semantic：
        # semantic 已在 transition 整轮拦截（先问后记）；非 verbatim 的其他值一律拒，
        # 杜绝契约字段漂移开出静默入账的旁门。
        match_mode = normalize_text(raw.get("match")).lower()
        if match_mode and match_mode != "verbatim":
            raise ContractError(
                "operation match 只能是 verbatim 或 semantic（semantic 走确认流程，不直接落账）"
            )
        normalized: dict[str, Any] = {"slot": slot, "action": action, "evidence": evidence}

        if action == "select":
            if slot not in {"frog", "p2", "p3"}:
                raise ContractError("select 只能用于三件事槽位")
            choice = normalize_text(raw.get("choice")).upper()
            task = proposal_choice(state, slot, choice)
            normalized["choice"] = choice
            if "自定义" in task:
                # 选 C = 用户要走自定义但内容还没给：槽位留空，Agent 必须追问，
                # 用户补上原话后再用 replace 落槽。
                draft[slot]["task"] = None
                if slot == "p3":
                    draft["p3"]["mode"] = "normal"
            elif slot == "p3" and task in {"不排第三件，留缓冲", "不排第三件,留缓冲"}:
                draft["p3"] = {"task": None, "mode": "buffer"}
            else:
                draft[slot]["task"] = task
                if slot == "p3":
                    draft["p3"]["mode"] = "normal"
        elif action == "replace":
            if slot not in {"frog", "p2", "p3"}:
                raise ContractError("replace 只能用于三件事槽位")
            # "task" 是模型常犯的字段名口误（教学文本早期版本如此），内容本身
            # 仍要过同样的长度与凭证校验，别名收下避免整轮作废。
            value = normalize_text(raw.get("value") or raw.get("task"))
            if not value or len(value) > 300:
                raise ContractError("replace 的 value 必须为 1—300 字")
            normalized["value"] = value
            draft[slot]["task"] = value
            if slot == "p3":
                draft["p3"]["mode"] = "normal"
        elif action == "buffer":
            if slot != "p3":
                raise ContractError("buffer 只能用于第三件事")
            draft["p3"] = {"task": None, "mode": "buffer"}
        elif action == "set":
            if slot != "frog.expected":
                raise ContractError("set 目前只允许设置 frog.expected")
            # 与 replace 相同的别名容错：字段名口误不作废整轮，内容校验不放松。
            value = normalize_text(raw.get("value") or raw.get("task") or raw.get("expected"))
            if not value or len(value) > 300:
                raise ContractError("完成标准必须为 1—300 字")
            normalized["value"] = value
            draft["frog"]["expected"] = value
        normalized_operations.append(normalized)
    return normalize_draft(draft), normalized_operations


def validate_semantic_confirmation(
    state: dict[str, Any],
    semantic_ops: list[dict[str, Any]],
    visible: str,
    reply_kind: str,
) -> list[dict[str, Any]]:
    """[2026-10-11 桥修复二轮·语义档] match=semantic 的先问后记校验。

    字面对不上但模型判定与某选项语义对应时，本轮必须降级为确认轮：
    ① replyKind 必须是 needs_input（不是落账）；
    ② 可见回复必须引用对应选项原文，让用户确认的就是这个选项；
    ③ 状态不推进、不入账（由 transition 返回原状态保证）。
    选项不存在（候选不存在）直接拒 = 语义与所有选项都对上不了。
    """
    if reply_kind != "needs_input":
        raise ContractError(
            "语义匹配（match=semantic）不得直接落账：本轮必须先向用户发确认问题"
            "（replyKind=needs_input），用户确认后才能落账"
        )
    confirmations: list[dict[str, Any]] = []
    for raw in semantic_ops:
        slot = normalize_text(raw.get("slot"))
        action = normalize_text(raw.get("action")) or (
            "select" if normalize_text(raw.get("choice")) else ""
        )
        if action != "select" or slot not in {"frog", "p2", "p3"}:
            raise ContractError("语义匹配（match=semantic）只支持三件事槽位的 select")
        choice = normalize_text(raw.get("choice")).upper()
        option_text = proposal_choice(state, slot, choice)
        if option_text not in visible:
            raise ContractError(
                "语义匹配确认回复必须引用对应选项原文，让用户确认的就是这个选项"
            )
        confirmations.append(
            {"slot": slot, "choice": choice, "evidence": normalize_text(raw.get("evidence"))}
        )
    return confirmations



def write_claim_premature(visible: str) -> str | None:
    """返回违规片段；合规的否定声明返回 None。

    合规语序的豁免（语言规则必须用真实语料回归，见 tests/test_real_corpus.py）：
    ① 否定在前（同句含命中词）："我不声称[已写入日记]"
    ② 之前型："在写入器回报[写入完成]之前/前，我不声称已写入"
    ③ 之后型："[写入完成]后我再跟你确认；现在不声称已写入"
    分号是并列不断句；句界只认 。！？换行。
    """
    sentence_end = "。！？\n"
    for match in WRITE_SUCCESS_RE.finditer(visible):
        s_start = max(visible.rfind(ch, 0, match.start()) for ch in sentence_end) + 1
        ends = [visible.find(ch, match.end()) for ch in sentence_end]
        s_end = min([e for e in ends if e != -1], default=len(visible))
        sentence_through_hit = visible[s_start:match.end()]
        suffix = visible[match.end():s_end]
        after = suffix.lstrip("，。, ")
        if (
            # ① 否定在命中词前的同句里（"我不声称"紧贴命中词）
            WRITE_SUCCESS_NEGATION_RE.search(sentence_through_hit)
            # ② 之前型：命中词后紧跟 之前/以前/前我/前不
            or after.startswith(("之前", "以前", "前我", "前不"))
            # ③ 之后型：命中词后是"后我/后它/…" 且同句后文有否定
            or (
                after.startswith(("后我", "后它", "后再", "后通知", "后由", "后系统", "后请"))
                and WRITE_SUCCESS_NEGATION_RE.search(visible[s_start:s_end])
            )
        ):
            continue
        return match.group(0)
    return None


def validate_visible_reply(
    visible: str,
    intent: str,
    contract: dict[str, Any],
    draft: dict[str, dict[str, Any]],
    missing: list[str],
    mode: str,
) -> None:
    premature = write_claim_premature(visible)
    if premature:
        raise ContractError("晨间 V2 禁止在安全写入器完成前声称已写入真实日记")
    if mode == LIVE_MODE:
        if "📊 流程｜" not in visible:
            raise ContractError("实时晨间回复必须包含『📊 流程｜』状态条（融合进度与执行者）")
        if intent in {"update", "clarify", "unrelated"} and not all(
            token in visible for token in ("Main Agent", "normalizer.py")
        ):
            raise ContractError("实时晨间回复的📊流程条必须说明 Main Agent 和 normalizer.py 的作用")
        if intent == "settle" and not any(token in visible for token in ("openclaw cron", "90秒", "收拢")):
            raise ContractError("实时收拢回复必须说明90秒收拢来源")
        if intent == "finalize" and not any(token in visible for token in ("morning_pending_processor.py", "安全写入器")):
            raise ContractError("实时确认回复的运行机制必须说明安全写入器")

    if intent == "update":
        if missing:
            if not any(item in visible for item in missing):
                raise ContractError("未完整时，可见回复必须指出至少一个缺失项")
        # 2026-08-27 维护窗口（博哥 8-26 决策·只做减法）：删除「完整草案必须
        # 逐字复述三件事 + 含数字90」质检。原文呈现交给收拢通知（钩子从状态机
        # 生成，零事故）；AI 复述改为自愿 + 发送前自查 diff（见协议硬性要求③）。
    elif intent == "clarify":
        question = normalize_text(contract.get("clarificationQuestion"))
        if not question or question not in visible:
            raise ContractError("澄清回复必须逐字包含 clarificationQuestion")
    elif intent == "settle":
        for slot in ("frog", "p2", "p3"):
            task = display_task(draft, slot)
            if task and task not in visible:
                raise ContractError("待确认稿没有复述全部三件事")
        if "确认定稿" not in visible:
            raise ContractError("待确认稿必须给出明确的确认口令")
    elif intent == "finalize":
        if mode == SHADOW_MODE and "影子" not in visible and "测试" not in visible:
            raise ContractError("影子确认回复必须明确说明尚未真实写入")
        if mode == LIVE_MODE and not any(token in visible for token in ("安全写入器", "写入器", "正在写入", "交给")):
            raise ContractError("实时确认回复必须说明将交给安全写入器处理")


def append_processed_turn(
    state: dict[str, Any],
    request: dict[str, Any],
    contract: dict[str, Any],
    now: dt.datetime,
    normalized_operations: list[dict[str, Any]] | None = None,
) -> None:
    turn_id = normalize_text(contract.get("turnId"))
    processed = state.get("processedTurnIds") if isinstance(state.get("processedTurnIds"), list) else []
    if turn_id not in processed:
        processed.append(turn_id)
    state["processedTurnIds"] = processed[-200:]
    log = state.get("turnLog") if isinstance(state.get("turnLog"), list) else []
    log.append(
        {
            "turnId": turn_id,
            "runId": normalize_text(request.get("runId")) or None,
            "at": iso_time(now),
            "intent": contract.get("intent"),
            "replyKind": contract.get("replyKind"),
            "promptHash": hash_text(normalize_text(request.get("userPrompt"))),
            "operations": normalized_operations or [],
            "mode": state_mode(state),
            "shadowOnly": state_mode(state) == SHADOW_MODE,
        }
    )
    state["turnLog"] = log[-200:]


def transition(
    state: dict[str, Any],
    contract: dict[str, Any],
    request: dict[str, Any],
    visible: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    mode = validate_state(state)
    # Idempotent replay check runs before baseRevision validation: a retried
    # turn carries the old baseRevision by design and must read as "duplicate",
    # not as a stale-contract error.
    replay_turn_id = normalize_text(contract.get("turnId"))
    processed_ids = state.get("processedTurnIds") if isinstance(state.get("processedTurnIds"), list) else []
    if replay_turn_id and replay_turn_id in processed_ids:
        intent = normalize_text(contract.get("intent"))
        reply_kind = normalize_text(contract.get("replyKind"))
        return state, {
            "duplicate": True,
            "intent": intent,
            "replyKind": reply_kind,
            "stateChanged": False,
            "wouldInvokeSafeWriter": False,
        }
    intent, reply_kind, turn_id = validate_contract_base(state, contract, request)

    user_prompt = normalize_text(request.get("userPrompt"))
    # [2026-10-11 桥修复三轮] 面板答案语料：钩子把本轮 ask_user 面板答案并入
    # userEvidenceCorpus；evidence 比对优先用它，口令/系统事件精确匹配
    # （finalize fullmatch、SETTLE_EVENT）仍用纯净 userPrompt，面板答案不会
    # 干扰口令判定。字段缺失时退回 userPrompt，旧请求零影响。
    evidence_corpus = normalize_text(request.get("userEvidenceCorpus")) or user_prompt
    trigger = normalize_text(request.get("trigger")) or "user"
    current_time = parse_time(request.get("now"))
    next_state = copy.deepcopy(state)
    draft = normalize_draft(next_state.get("workingDraft"))
    normalized_operations: list[dict[str, Any]] = []
    would_invoke_safe_writer = False

    if intent in {"update", "clarify", "unrelated", "finalize"}:
        require_owner(request, state)

    if intent in {"update", "clarify", "unrelated"} and state.get("status") not in {
        "awaiting_user",
        "draft_ready",
        "collecting",  # 旧名，读旧状态文件时兼容
        "awaiting_final_confirmation",
    }:
        raise ContractError(f"当前状态不接受新的晨间对话：{state.get('status')}")

    if intent == "unrelated":
        validate_visible_reply(visible, intent, contract, draft, missing_slots(draft), mode)
        return state, {
            "duplicate": False,
            "intent": intent,
            "replyKind": reply_kind,
            "stateChanged": False,
            "wouldInvokeSafeWriter": False,
        }

    if intent == "update":
        # [2026-10-11 桥修复二轮·语义档] 只要本轮有 match=semantic 的操作，
        # 整轮降级为先问后记：不做任何落账，状态原样返回；可见回复按
        # needs_input + 选项原文引用校验。owner/状态门卫已在其前跑过。
        ops_raw = contract.get("operations")
        semantic_ops = (
            [
                raw
                for raw in ops_raw
                if isinstance(raw, dict)
                and normalize_text(raw.get("match")).lower() == "semantic"
            ]
            if isinstance(ops_raw, list)
            else []
        )
        if semantic_ops:
            confirmations = validate_semantic_confirmation(
                state, semantic_ops, visible, reply_kind
            )
            validate_visible_reply(
                visible, intent, contract, draft, missing_slots(draft), mode
            )
            return state, {
                "duplicate": False,
                "intent": "update",
                "replyKind": "needs_input",
                "stateChanged": False,
                "wouldInvokeSafeWriter": False,
                "semanticConfirmations": confirmations,
            }
        draft, normalized_operations = apply_operations(state, contract, evidence_corpus)
        missing = missing_slots(draft)
        if missing and reply_kind != "needs_input":
            raise ContractError("草案不完整时 replyKind 必须是 needs_input")
        if not missing and reply_kind != "draft_update":
            raise ContractError("草案完整时 replyKind 必须是 draft_update")
        validate_visible_reply(visible, intent, contract, draft, missing, mode)
        next_state["workingDraft"] = draft
        next_state["draftVersion"] = int(next_state.get("draftVersion") or 1) + 1
        next_state["status"] = "awaiting_user" if missing else "draft_ready"
        next_state["needsClarification"] = (
            {"missing": missing} if missing else None
        )
        next_state["lastReceivedAt"] = iso_time(current_time)
        next_state["debounceUntil"] = (
            None
            if missing
            else iso_time(current_time + dt.timedelta(seconds=SETTLE_SECONDS))
        )
        next_state["draftFinal"] = None
        next_state["draftHash"] = None
        next_state["confirmedDraftHash"] = None
        next_state["confirmedAt"] = None
        next_state["expiresAt"] = None
    elif intent == "clarify":
        validate_visible_reply(visible, intent, contract, draft, missing_slots(draft), mode)
        question = normalize_text(contract.get("clarificationQuestion"))
        interpretations = contract.get("possibleInterpretations")
        if interpretations is not None and not isinstance(interpretations, list):
            raise ContractError("possibleInterpretations 必须是数组")
        # 2026-08-20 修复：收拢已完成（待确认稿已冻结）时，澄清轮只记录问题，
        # 保留 draftFinal/draftHash/待确认状态，不再打回 awaiting_user 冲掉冻结稿。
        # 只有未收拢时（awaiting_user/draft_ready）才重置状态等待重新对齐。
        if state.get("status") == "awaiting_final_confirmation":
            next_state["needsClarification"] = {
                "question": question,
                "possibleInterpretations": (interpretations or [])[:2],
            }
            next_state["lastReceivedAt"] = iso_time(current_time)
        else:
            next_state["status"] = "awaiting_user"
            next_state["needsClarification"] = {
                "question": question,
                "possibleInterpretations": (interpretations or [])[:2],
            }
            next_state["debounceUntil"] = None
            next_state["draftFinal"] = None
            next_state["draftHash"] = None
            next_state["confirmedDraftHash"] = None
            next_state["confirmedAt"] = None
            next_state["expiresAt"] = None
    elif intent == "settle":
        if trigger not in {"system", "cron", "heartbeat"}:
            raise ContractError("settle 只能由系统计时事件触发")
        match = SETTLE_EVENT_RE.fullmatch(user_prompt)
        if not match:
            raise ContractError("settle 缺少合法 MORNING_V2_SETTLE 系统事件")
        if match.group(1) != normalize_text(state.get("proposalId")):
            raise ContractError("settle 系统事件 proposalId 不匹配")
        if int(match.group(2)) != int(state.get("stateRevision") or 0):
            raise ContractError("settle 系统事件 revision 已过期")
        if state.get("status") not in {"draft_ready", "collecting"}:
            raise ContractError("当前状态不允许生成待确认稿")
        debounce_until = parse_time(state.get("debounceUntil"))
        if current_time < debounce_until:
            raise ContractError("90秒收拢时间尚未结束")
        missing = missing_slots(draft)
        if missing:
            raise ContractError("草案不完整，不能进入待确认状态")
        validate_visible_reply(visible, intent, contract, draft, missing, mode)
        finalized_hash = draft_hash(draft)
        date_str = normalize_text(next_state.get("date")) or str(current_time.date())
        if mode == LIVE_MODE:
            snapshot = capture_journal_snapshot(request, Path(normalize_text(request.get("statePath"))), date_str)
            next_state["journalPreHash"] = snapshot["journalHash"]
            next_state["focusPreHash"] = snapshot["focusHash"]
            next_state["journalExistedAtProposal"] = snapshot["exists"]
            next_state["focusHadRealContentAtProposal"] = snapshot["focusHasRealContent"]
            next_state["journalPath"] = snapshot["journalPath"]
        next_state["status"] = "awaiting_final_confirmation"
        next_state["draftFinal"] = draft
        next_state["draftHash"] = finalized_hash
        next_state["debounceUntil"] = None
        next_state["finalPromptAt"] = iso_time(current_time)
        next_state["expiresAt"] = iso_time(
            current_time + dt.timedelta(minutes=FINAL_CONFIRM_MINUTES)
        )
        next_state["needsClarification"] = None
    elif intent == "finalize":
        if state.get("status") != "awaiting_final_confirmation":
            raise ContractError("当前状态不是 awaiting_final_confirmation")
        if not EXPLICIT_FINALIZE_RE.fullmatch(strip_channel_envelope(user_prompt)):
            raise ContractError("只有明确口令才能确认定稿")
        expected_hash = normalize_text(state.get("draftHash"))
        contract_hash = normalize_text(contract.get("draftHash"))
        if not expected_hash or contract_hash != expected_hash:
            raise ContractError("确认绑定的 draftHash 不匹配")
        expires_at = parse_time(state.get("expiresAt"))
        if current_time > expires_at:
            raise ContractError("待确认稿已经过期")
        validate_visible_reply(visible, intent, contract, draft, missing_slots(draft), mode)
        if not next_state.get("draftFinal"):
            next_state["draftFinal"] = draft
        next_state["status"] = "confirmed_shadow" if mode == SHADOW_MODE else "confirmed"
        next_state["confirmedDraftHash"] = expected_hash
        next_state["confirmedAt"] = iso_time(current_time)
        next_state["confirmedBy"] = {
            "senderId": normalize_text(request.get("senderId")) or None,
            "turnId": turn_id,
            "promptHash": hash_text(user_prompt),
        }
        if mode == SHADOW_MODE:
            next_state["shadowResult"] = {
                "wouldInvoke": "morning_pending_processor.safe_writer",
                "invoked": False,
                "reason": "shadow_mode_blocks_real_journal_write",
            }
        else:
            v2_pilot = next_state.get("v2Pilot") if isinstance(next_state.get("v2Pilot"), dict) else {}
            next_state["v2Pilot"] = {
                **v2_pilot,
                "enabled": True,
                "mode": LIVE_MODE,
                "safeWriter": {
                    "wouldInvoke": "morning_pending_processor.safe_writer",
                    "invoked": False,
                    "requestedAt": iso_time(current_time),
                },
            }
        would_invoke_safe_writer = True

    next_state["stateRevision"] = int(next_state.get("stateRevision") or 0) + 1
    next_state["updatedAt"] = iso_time(current_time)
    append_processed_turn(
        next_state,
        request,
        contract,
        current_time,
        normalized_operations,
    )
    return next_state, {
        "duplicate": False,
        "intent": intent,
        "replyKind": reply_kind,
        "stateChanged": next_state != state,
        "draft": normalize_draft(next_state.get("workingDraft")),
        "missing": missing_slots(normalize_draft(next_state.get("workingDraft"))),
        "stateRevision": next_state.get("stateRevision"),
        "draftVersion": next_state.get("draftVersion"),
        "status": next_state.get("status"),
        "draftHash": next_state.get("draftHash"),
        "wouldInvokeSafeWriter": would_invoke_safe_writer,
        "mode": mode,
    }


def revise_decision(
    reason: str,
    request: dict[str, Any],
    proposal_id: str = "unknown",
    mode: str | None = None,
) -> dict[str, Any]:
    turn_id = normalize_text(request.get("turnId") or request.get("runId")) or "unknown"
    mode_label = "实战校验" if mode == LIVE_MODE else "影子校验"
    return {
        "action": "revise",
        "reason": reason,
        "retry": {
            "instruction": (
                f"晨间 V2 {mode_label}未通过。请根据以下原因修正可见回复和机器契约；"
                "不得声称已经写入真实日记。evidence 必须是用户原话的逐字片段"
                "（不加括号注释、不转述）。原因：" + reason
            ),
            "idempotencyKey": f"morning-v2:{proposal_id}:{turn_id}",
            "maxAttempts": 2,
        },
    }


@contextlib.contextmanager
def state_lock(path: Path) -> Iterator[None]:
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_state(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ContractError("晨间 V2 状态文件必须是 JSON 对象")
    validate_state(value)
    return value


def write_state_atomic(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def process_request(request: dict[str, Any]) -> dict[str, Any]:
    state_path_raw = normalize_text(request.get("statePath"))
    if not state_path_raw:
        return {"decision": revise_decision("缺少 statePath", request), "shadowOnly": True}
    state_path = Path(state_path_raw).expanduser().resolve()
    commit = bool(request.get("commit"))

    if (
        len(normalize_text(request.get("userPrompt"))) > 20_000
        or len(normalize_text(request.get("userEvidenceCorpus") or "")) > 20_000
    ):
        _mode = _try_state_mode(state_path)
        return {
            "decision": revise_decision("用户输入超过20000字安全上限", request, None, _mode),
            "visibleText": strip_contract(normalize_text(request.get("assistantText"))),
            "shadowOnly": _mode == SHADOW_MODE,
        }

    try:
        visible, contract = extract_contract(normalize_text(request.get("assistantText")))
    except ContractError as exc:
        _mode = _try_state_mode(state_path)
        return {
            "decision": revise_decision(str(exc), request, None, _mode),
            "visibleText": strip_contract(normalize_text(request.get("assistantText"))),
            "shadowOnly": _mode == SHADOW_MODE,
        }

    proposal_id = normalize_text(contract.get("proposalId")) or "unknown"
    mode: str | None = None
    try:
        if not state_path.exists():
            raise ContractError("影子状态文件不存在")
        if commit:
            with state_lock(state_path):
                state = read_state(state_path)
                next_state, normalized = transition(state, contract, request, visible)
                if normalized.get("stateChanged"):
                    write_state_atomic(state_path, next_state)
        else:
            state = read_state(state_path)
            next_state, normalized = transition(state, contract, request, visible)
        mode = state_mode(next_state)
        return {
            "decision": {"action": "continue"},
            "visibleText": visible,
            "normalized": normalized,
            "stateAfter": next_state,
            "shadowOnly": mode == SHADOW_MODE,
        }
    except (
        ContractError,
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
    ) as exc:
        # state_mode() itself can raise before mode resolves; fall back to the
        # neutral "影子" label only when we truly never learned the mode.
        fallback_mode = mode
        if fallback_mode is None:
            try:
                fallback_mode = state_mode(read_state(state_path))
            except Exception:
                fallback_mode = None
        return {
            "decision": revise_decision(str(exc), request, proposal_id, fallback_mode),
            "visibleText": visible,
            "shadowOnly": fallback_mode == SHADOW_MODE,
        }


def main() -> int:
    parser = argparse.ArgumentParser(description="Morning Main Agent V2 shadow normalizer")
    parser.add_argument("--input", default="-", help="JSON request file, or - for stdin")
    args = parser.parse_args()
    if args.input == "-":
        request = json.load(sys.stdin)
    else:
        request = json.loads(Path(args.input).read_text(encoding="utf-8"))
    if not isinstance(request, dict):
        raise SystemExit("request must be a JSON object")
    json.dump(process_request(request), sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
