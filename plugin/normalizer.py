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


# ============================================================
# 初始化引擎（教练体验 PRD 第一幕，2026-11-29）
# 架构原则：AI 只负责用教练话术对齐与确认（可见回复），
# 状态推进与 GOALS.md 写入全部由本引擎确定性完成。
# ============================================================

INIT_GOALS_FILENAME = "GOALS.md"
# 初始化状态文件（放 stateRoot 根下，与三件事状态文件同目录）
INIT_STATE_SUFFIX = "polaris-init.json"

METHOD_NAME_BY_MODE = {
    "dual_flywheel": "模式② 双飞轮复利",
    "single_focus": "模式① 单点突破+缓冲",
    "rock_box": "模式③ 大岩石+杂事盒",
    "mit": "模式④ 极简三要事",
}


def init_state_path(request: dict[str, Any]) -> Path:
    """初始化状态文件：stateRoot 根下（与三件事状态同目录）。"""
    explicit = normalize_text(request.get("initStatePath"))
    if explicit:
        return Path(explicit).expanduser().resolve()
    mode = normalize_text(request.get("mode")) or SHADOW_MODE
    state_root, _ = resolve_active_state_path(
        state_root=request.get("stateRoot"),
        mode=mode,
        now=request.get("now"),
        workspace_dir=request.get("workspaceDir"),
    )
    return state_root.parent / INIT_STATE_SUFFIX


def read_init_state(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def write_init_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def goals_path_for(request: dict[str, Any], init_path: Path) -> Path:
    """GOALS.md 位置：默认工作区根（与 README 约定一致），可显式指定。"""
    explicit = normalize_text(request.get("goalsPath"))
    if explicit:
        return Path(explicit).expanduser().resolve()
    workspace = normalize_text(request.get("workspaceDir"))
    if workspace:
        return Path(workspace).expanduser() / INIT_GOALS_FILENAME
    # init_path = <workspace>/state/polaris-init.json → 上三级即工作区根
    return init_path.parent.parent.parent / INIT_GOALS_FILENAME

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


ACTIVE_STATUSES = {
    "awaiting_user",
    "collecting",
    "draft_ready",
    "awaiting_final_confirmation",
}

BRIDGE_SYSTEM_PROMPT_PREFIXES = ("[mirror:morning-bridge]", "（选择题已超时")


def is_active_morning_v2_state(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    try:
        mode = state_mode(value)
    except ContractError:
        return False
    return bool(mode and normalize_text(value.get("status")) in ACTIVE_STATUSES)


def load_active_state(path: Path | str | None) -> dict[str, Any] | None:
    if not path:
        return None
    p = Path(path).expanduser()
    if not p.is_file():
        return None
    try:
        value = json.loads(p.read_text(encoding="utf-8"))
        return value if is_active_morning_v2_state(value) else None
    except Exception:
        return None


def resolve_active_state_path(
    state_root: Path | str | None = None,
    mode: str = "shadow",
    now: dt.datetime | str | None = None,
    explicit_state_path: Path | str | None = None,
    workspace_dir: Path | str | None = None,
) -> tuple[Path, dict[str, Any] | None]:
    if explicit_state_path:
        resolved = Path(explicit_state_path).expanduser().resolve()
        return resolved, load_active_state(resolved)
    current = parse_time(now) if now else now_shanghai()
    today = current.strftime("%Y-%m-%d")
    yesterday = (current - dt.timedelta(days=1)).strftime("%Y-%m-%d")
    suffix = "morning" if mode == LIVE_MODE else "morning-v2-shadow"
    if state_root:
        root = Path(state_root).expanduser().resolve()
    else:
        ws = Path(workspace_dir).expanduser().resolve() if workspace_dir else Path.cwd()
        root = (ws / "state" / suffix).resolve()
    today_path = root / f"{today}-{suffix}.json"
    active = load_active_state(today_path)
    if active:
        return today_path, active
    date_re = re.compile(rf"^(\d{{4}}-\d{{2}}-\d{{2}})-{re.escape(suffix)}\.json$")
    candidates: list[str] = []
    if root.is_dir():
        for entry in root.iterdir():
            match = date_re.match(entry.name)
            if match:
                date_str = match.group(1)
                if yesterday <= date_str <= today:
                    candidates.append(date_str)
    for date_str in sorted(set(candidates), reverse=True):
        candidate_path = root / f"{date_str}-{suffix}.json"
        candidate_state = load_active_state(candidate_path)
        if candidate_state:
            return candidate_path, candidate_state
    return today_path, None


def build_prompt_injection(
    state: dict[str, Any],
    turn_id: str | None = None,
    state_path: str | Path | None = None,
) -> str:
    try:
        mode = state_mode(state)
    except ContractError:
        mode = SHADOW_MODE
    resolved_path = str(state_path) if state_path else (state.get("statePath") or None)
    compact: dict[str, Any] = {
        "statePath": resolved_path,
    }
    for key in (
        "proposalId",
        "status",
        "stateRevision",
        "draftVersion",
        "proposal",
        "workingDraft",
        "draftHash",
        "debounceUntil",
        "expiresAt",
    ):
        if key in state:
            compact[key] = state[key]
    tid = turn_id or "unknown"
    proposal_id = state.get("proposalId") or "..."
    state_revision = state.get("stateRevision") or 1
    mode_line = (
        "当前是晨间 V2 实战模式：你负责和用户自然对话；不得输出 NO_REPLY；确认后只说交给安全写入器，不能提前声称已写入日记。"
        if mode == LIVE_MODE
        else "当前只运行影子状态，禁止声称已写入真实日记，禁止调用真实晨间写入器或投递器。"
    )
    title = "【晨间 Main Agent V2｜实战协议】" if mode == LIVE_MODE else "【晨间 Main Agent V2｜影子测试协议】"
    lines = [
        title,
        mode_line,
        (
            "每条可见回复末尾必须带一条『📊 流程｜』状态条：融合进度与执行者，格式为 📊 流程｜✅生成〔⚙️morning_delivery.py〕→ ✅选择〔🤖Main Agent→⚙️hook-adapter.mjs→⚙️normalizer.py〕→ ✅收拢→ ⬜确认（等你）→ ⬜写入 → ⬜完成。每步在〔〕里标注背后实际发挥作用的脚本/钩子/AI，当前停靠步骤要能一眼看出走到哪了、谁在干活。"
            if mode == LIVE_MODE
            else "影子测试回复也可以说明进度，但不得声称真实写入。"
        ),
        (
            "📊 流程示例（三件齐）：📊 流程｜✅生成〔⚙️morning_delivery.py〕→ ✅选择〔🤖Main Agent→⚙️hook-adapter.mjs→⚙️normalizer.py〕→ ✅收拢〔⚙️hook-adapter.mjs计时→⚙️normalizer.py冻结〕→ ⬜确认（等你）→ ⬜写入 → ⬜完成"
            if mode == LIVE_MODE
            else "影子流程示例：📊 流程｜✅生成 → ☑️影子选择 → ⬜影子收拢 → ⬜影子确认"
        ),
        *(
            [
                "📊 流程示例（确认后写入前）：📊 流程｜✅生成 → ✅选择 → ✅收拢 → ✅确认〔🤖Main Agent→⚙️hook-adapter.mjs→⚙️normalizer.py〕→ ⏳写入〔⚙️morning_pending_processor.py〕→ ⬜完成",
                "📊 流程示例（收拢通知，由钩子自动生成）：📊 流程｜✅生成 → ✅选择 → ✅收拢〔⚙️hook-adapter.mjs计时→⚙️normalizer.py冻结〕→ ⬜确认（等你）→ ⬜写入 → ⬜完成",
                "finalize 轮 AI 只回复一句话 + 📊 流程条，不重复三件事：✅ 已确认定稿，正在写入日记，完成后发你文件。",
            ]
            if mode == LIVE_MODE
            else ["影子流程示例：📊 流程｜✅生成 → ☑️影子选择 → ⬜影子收拢 → ⬜影子确认"]
        ),
        "最终回复末尾必须附加且只能附加一个机器契约；发送前系统会剥离，用户看不到：",
        "<!-- MORNING_V2_CONTRACT",
        f'{{"schemaVersion":1,"proposalId":"{proposal_id}","baseRevision":{state_revision},"turnId":"{tid}","intent":"update","replyKind":"draft_update","operations":[{{"slot":"frog","action":"select","choice":"A","evidence":"用户原话"}}]}}',
        "-->",
        "若本轮你调用了 ask_user 并拿到了面板答案：在契约注释之前另起一行附机器答案块（同样会被系统剥离，用户看不到）：",
        "<!-- MORNING_V2_ANSWERS",
        '{"answers":{"<问题id>":["<用户答案原文>"]}}',
        "-->",
        "答案块 JSON 必须是 ask_user 返回的 answers 对象原文（逐字照抄，不改写不翻译）；没调用 ask_user 或没拿到答案时不要加这一行。",
        f'你的契约中 turnId 必须恰好等于 "{tid}"，proposalId 必须恰好等于 "{proposal_id}"，baseRevision 必须恰好等于 {state_revision}。',
        "intent 和 replyKind 的允许组合（只能从以下选择，不可编造其他值）：",
        '- 用户选择了选项或修改了计划 → intent="update", replyKind="draft_update"（操作里带 slot 和 evidence）；草案还不完整时 replyKind 必须改为 "needs_input"',
        '- 用户问了问题、需要补充信息 → intent="clarify", replyKind="clarification"（契约必须带 clarificationQuestion 字段=你要问的问题原文，可见回复必须逐字包含这句话）',
        '- 用户说了与晨间计划无关的话 → intent="unrelated", replyKind="normal_chat"',
        '- 系统发出 MORNING_V2_SETTLE 事件后确认收拢 → intent="settle", replyKind="final_confirmation"',
        '- 用户明确说定稿口令（只认：确认定稿/定稿/按这个定稿/就这样定/可以定稿）→ intent="finalize", replyKind="safe_write_requested"（契约必须带 draftHash 字段，值=状态快照里的 draftHash；可见回复必须包含"安全写入器"或"morning_pending_processor.py"字样）',
        "每个 update 操作必须同时带：slot、action、evidence（用户原话）。action 只能取以下值：select（选选项，附 choice 字母）；replace（自定义内容，附 value 原文——字段名必须是 value，不是 task）；buffer（第三件留缓冲）；set（设置青蛙完成标准，附 expected）。缺 action 字段会被拒。确认必须绑定当前 draftHash；settle 只能回应系统 MORNING_V2_SETTLE 事件。",
        'evidence 铁律：必须是用户本轮原话的逐字片段（严格照抄，不加括号注释、不改写、不翻译、不总结）。写“1A”就填 "1A"；用户说“把P2跟P1交换一下”就原样照抄这九个字。加了任何注释（如“（原P2内容上移为青蛙）”）都会被拒。',
        '选项 A-D 全部是真实任务（名称为看板卡片名或日记原文）。用户想要选项之外的内容时，直接用 replace（value=用户原话内容，evidence=触发这次补充的原话）落槽；用户只说“我要自定义”但内容没给时，该槽位仍算缺失，replyKind 必须是 "needs_input"，先追问再落槽。',
        "多轮调整的表达方式：用户说“把P2跟P1交换一下”这类对调/改写指令，用多个 replace 操作分别写出对调后的两件事，每个 replace 的 evidence 都从用户原话中照抄（整句对调指令可作两个操作的共同 evidence）。",
        '第三件“不排”的表达：用户说“第三件不排/今天只排两件/不安排第三件”这类话 → 用 {"slot":"p3","action":"buffer","evidence":用户原话} 落定，之后草案即完整、回复说明第三件留缓冲，正常进入90秒收拢。',
        "重试修正轮：如果收到的指令以 “Before accepting the previous final answer” 开头，那是系统打回重写的包装说明；你的 operations 的 evidence 仍必须取自用户在本轮的原始消息（会话里最后一条真实用户消息），不能拿包装说明里的文字当 evidence。",
        "实战硬性要求（不符必被打回）：①每条可见回复末尾必须带『📊 流程｜』状态条，且运行机制相关步骤要在〔〕里标注脚本/钩子/AI 名；②📊 流程条中必须同时出现 Main Agent 和 normalizer.py 相关标注；③update 回复不要求复述三件事原文——原文由收拢通知（钩子自动生成）逐字呈现，回复说明90秒收拢即可；若自愿复述，发送前必须先与契约 value 逐字比对一致（自查 diff），不一致就不复述；④草案不完整的 update 回复必须指出至少一个缺失项（如『第三件』）；⑤finalize 轮可见回复只写一句话确认 + 📊 流程条，不重复三件事。",
        f"当前晨间 V2 状态：{json.dumps(compact, ensure_ascii=False, separators=(',', ':'))}",
    ]
    return "\n".join(lines)


def build_feishu_presentation(state: dict[str, Any]) -> dict[str, Any]:
    """生成符合 @openclaw/feishu 官方规范的 MessagePresentation 交互卡片（command 按钮）。

    为什么用 action.type='command'：
    @openclaw/feishu 源码明确不支持 ask_user 选项按钮，仅支持 command 与 url 按钮。
    点击 command 按钮后，飞书 WebSocket (card.action.trigger) 会将 command 文本作为用户
    消息直接回传给宿主，天然兼容 normalizer 的证据校验与确认定稿口令。
    """
    status = normalize_text(state.get("status")) or "awaiting_user"
    date_str = normalize_text(state.get("date")) or "今日"
    proposal = state.get("proposal") if isinstance(state.get("proposal"), dict) else {}
    working = state.get("workingDraft") if isinstance(state.get("workingDraft"), dict) else {}
    draft_final = state.get("draftFinal") if isinstance(state.get("draftFinal"), dict) else {}

    def _slot_task(source: dict[str, Any], slot: str) -> str:
        val = source.get(slot)
        if isinstance(val, dict):
            if slot == "p3" and val.get("mode") == "buffer":
                return val.get("task") or "不排第三件，留缓冲"
            return normalize_text(val.get("task"))
        return normalize_text(val)

    slot_meta = [
        ("frog", "1", "🐸 第一件（唯一核心青蛙）", "primary"),
        ("p2", "2", "🥈 第二件（重要推进项）", "default"),
        ("p3", "3", "🥉 第三件（弹性缓冲项）", "default"),
    ]
    blocks: list[dict[str, Any]] = []

    if status == "awaiting_final_confirmation":
        source = draft_final or working
        lines = [
            f"**🌟 Polaris-coach · {date_str} 定稿确认卡**",
            "三件事已收拢完毕，核对无误后点击下方按钮即可由安全写入器落盘日记：",
            f"- **🐸 第一件**：{_slot_task(source, 'frog') or '未设置'}",
            f"- **🥈 第二件**：{_slot_task(source, 'p2') or '未设置'}",
            f"- **🥉 第三件**：{_slot_task(source, 'p3') or '不排第三件，留缓冲'}",
        ]
        blocks.append({"type": "text", "text": "\n".join(lines)})
        blocks.append(
            {
                "type": "buttons",
                "buttons": [
                    {
                        "label": "✅ 确认定稿·写入今日日记",
                        "style": "primary",
                        "action": {"type": "command", "command": "确认定稿"},
                    },
                    {
                        "label": "🛡️ 第三件改为留缓冲",
                        "style": "default",
                        "action": {"type": "command", "command": "第三件不排"},
                    },
                ],
            }
        )
        return {"blocks": blocks}

    header_lines = [
        f"**🧭 Polaris-coach · {date_str} 目标对齐三件事**",
        "点击下方按钮即可选定对应事项（也可直接打字或发语音组合选择，如 `1A 2B 3B`）：",
    ]
    blocks.append({"type": "text", "text": "\n".join(header_lines)})

    total_buttons = 0
    for slot_key, num_prefix, title, default_style in slot_meta:
        current_task = _slot_task(working, slot_key)
        choices = proposal.get(slot_key) if isinstance(proposal.get(slot_key), dict) else {}
        choice_lines = [f"**{title}**（当前：`{current_task or '待选择'}`）"]
        slot_buttons: list[dict[str, Any]] = []
        for letter in ("A", "B", "C", "D"):
            raw_opt = normalize_text(choices.get(letter))
            if not raw_opt:
                continue
            choice_lines.append(f"- **{letter}**：{raw_opt}")
            if "自定义" in raw_opt:
                continue
            if total_buttons < 18:
                short_opt = raw_opt[:14] + ("…" if len(raw_opt) > 14 else "")
                label = f"{num_prefix}{letter} {short_opt}"[:40]
                is_selected = bool(current_task and current_task == raw_opt)
                slot_buttons.append(
                    {
                        "label": f"✅ {label}"[:40] if is_selected else label,
                        "style": "primary" if is_selected else default_style,
                        "action": {"type": "command", "command": f"{num_prefix}{letter}"},
                    }
                )
                total_buttons += 1
        blocks.append({"type": "text", "text": "\n".join(choice_lines)})
        if slot_buttons:
            blocks.append({"type": "buttons", "buttons": slot_buttons})

    footer_buttons: list[dict[str, Any]] = [
        {
            "label": "⚡ 推荐组合 (1A 2A 3B)",
            "style": "primary",
            "action": {"type": "command", "command": "1A 2A 3B"},
        },
        {
            "label": "🛡️ 第三件不排·留缓冲",
            "style": "default",
            "action": {"type": "command", "command": "第三件不排"},
        },
    ]
    if status == "draft_ready":
        footer_buttons.insert(
            0,
            {
                "label": "✅ 确认定稿·写入日记",
                "style": "primary",
                "action": {"type": "command", "command": "确认定稿"},
            },
        )
    blocks.append({"type": "buttons", "buttons": footer_buttons[:3]})
    return {"blocks": blocks}


# 采访轮：模型在回复末尾嵌的候选块（钩子剥离、存状态、挂卡；用户看不到）
INIT_CANDIDATES_MARKER = "POLARIS_INIT_CANDIDATES"
INIT_CANDIDATES_RE = re.compile(
    r"<!--\s*POLARIS_INIT_CANDIDATES\s*(\{.*?\})\s*-->", re.DOTALL
)
MAX_INTERVIEW_TURNS = 6  # 最多追问 6 轮，防止无限聊下去


def parse_init_candidates(assistant_text: str) -> dict[str, Any] | None:
    """从模型回复里提取候选目标块；没有/不合法返回 None。"""
    m = INIT_CANDIDATES_RE.search(assistant_text or "")
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError:
        return None
    goals = [normalize_text(g) for g in (data.get("goals") or []) if normalize_text(g)]
    if not goals or len(goals) > 3:
        return None
    actions = [normalize_text(a) for a in (data.get("actions") or []) if normalize_text(a)]
    return {
        "goals": goals[:2],
        "actions": actions[:3],
        "identity": normalize_text(data.get("identity")) or "",
    }


def strip_init_candidates(assistant_text: str) -> str:
    return INIT_CANDIDATES_RE.sub("", assistant_text or "").strip()


INIT_INTERVIEW_SYSTEM_PROMPT = """你是 Polaris-coach 的目标教练，正在为**这一个具体的人**做首次初始化采访。
你对他没有任何预设——他是谁、做什么、在乎什么，只能从他的回答里得知。不要套用任何别人的目标、职业或人设。

【三步采访弧线（每一轮的任务是确定的，但台词必须根据他的回答现场组织）】
- 第 1 轮 · 具象破冰：自然接住他，问具象画面——「如果 4 周后回头看，哪 1~2 件事彻底打通了，会让你觉得这一阶段过得特别踏实？（也可以直接说最近最卡你、最想拿下的那件事）」
- 第 2 轮 · 焦点收敛 + 每日动作：先用他的原词接一句共情。若他说的事太多太散，用焦点问题做减法——「如果只抓其中一环就能盘活全局，是哪一环？」；若目标已经清晰，追问落地动作——「每天第一段黄金时间，雷打不动做哪一个具体动作？」
- 第 3 轮 · 原词镜像确认：用他的原话复述 1~2 个目标 + 每日动作（严禁拔高成公文腔，例如他说的「催尾款」不得写成「优化回款闭环」），再用一句话折射他这一阶段想成为什么样的人，最后只问：「你看这把尺子准吗？」

【铁律】
1. 单问号铁律：每次回复最多 1 个问号（一次只问一个问题，问两个他必漏答一个）。
2. 每次回复 ≤130 字。不用标题、列表符号、感叹号。
3. 去客服腔：禁用「太棒了」「非常理解」「很有意义」「感谢分享」「加油」等套话，不夸奖、不奉承。语气像好酒店前台或靠谱的朋友：平实、好奇、有分寸。
4. 原词神圣：复述只用他的措辞，不美化、不升级、不概括成大词。
5. 打岔处理：他中途问别的事或聊偏了，先用一两句认真答清楚，再一句话拉回刚才聊到一半的目标；绝不提「初始化流程」「状态机」「步骤」这些词。
6. 实验心态：明确让他知道这把尺子是「未来两周的实验尺子」，随时可调，不是军令状。
7. 绝对禁止：调用任何工具、读写文件、提供预设选项、替他编造目标、声称已保存任何东西。

【进度】目标是在 3 轮内完成弧线。第 3 轮结束后如果他确认「准」，就不要再输出问题。
从第 2 轮起，一旦你能归纳出目标与每日动作，在回复最末尾附单行机器块（用户不可见，程序用），格式严格如下（JSON 单行，字符串内部引用用中文引号）：
<!-- POLARIS_INIT_CANDIDATES {"goals": ["他原话的目标1"], "actions": ["每天雷打不动的具体动作"], "identity": "用他的话概括这一阶段想成为什么样的人"} -->
goals 最多 2 个、每个 ≤30 字；actions 至少 1 条、必须是「每天可执行的具体动作」；归纳不出来就不要附这个块。"""


INIT_STEP_TITLE = {
    1: "锁定你的核心目标",
    2: "每天 3 件事怎么配比",
    3: "设置你的规划时间点",
    4: "确认你的目标档案",
}


def init_user_text(state: dict[str, Any], goals_path: Path | None = None) -> str:
    """初始化每一步直接发给用户的确定文案（不经模型改写，语气固定为教练口吻）。

    为什么不经模型：2026-11-30 真机实测，主 agent 自带大量工作记忆与技能，一段
    prependContext 压不住——它会去读项目清单、自己编选项、调 ask_user（飞书不支持），
    整轮超时零回复。初始化是确定性流程，文案与按钮都由受控程序生成即可。
    """
    step = min(int(state.get("step") or 1), 4)
    title = INIT_STEP_TITLE.get(step, INIT_STEP_TITLE[4])
    # 采访态（第 1 步）：直答文案 = 教练开口问第 1 轮问题。
    # 此处台词写死是安全的：模型还没有任何素材，第一句不存在「因人而异」。
    if step == 1 and state.get("awaitingInterview"):
        turns = int(state.get("interviewTurns") or 0)
        opener = (
            "好，我们开始。"
            "如果 **4 周后回头看**，哪 1~2 件事彻底打通了，会让你觉得这一阶段过得特别踏实？"
            "（也可以直接说最近最卡你、最想拿下的那件事——大白话就行。）"
            f"📊 流程｜👉 ⬜ ⬜ ⬜〔🤖Main Agent→⚙️normalizer.py〕采访第 {min(turns + 1, 3)} 轮"
        )
        return f"🧭 **教练初始化（1/4）· 聊聊你的目标**\n\n{opener}"
    header = f"🧭 **教练初始化（{step}/4）· {title}**"
    bar = "📊 流程｜" + " ".join("✅" if i < step else ("👉" if i == step else "⬜") for i in range(1, 5)) + "〔🤖Main Agent→⚙️normalizer.py〕"
    if step == 1:
        if state.get("goals") and not state.get("goalConfirmed"):
            goals_lines = "\n".join(f"{i + 1}. {g}" for i, g in enumerate(state.get("goals") or []))
            body = (
                f"我听下来，你这一阶段最想立起来的目标是：\n{goals_lines}\n\n"
                "这是我对你刚才说的话的理解，不一定准。合适就点「✅ 就是这个目标」；"
                "不对就点「✏️ 继续聊」，或者直接打字告诉我哪里不对。"
            )
        else:
            body = (
                "每天精力有限，我们先把你这一阶段真正想抵达的地方说清楚。\n\n"
                "不用想得很完美——点「💬 开始聊我的目标」，我会像教练一样问你几个问题，"
                "最后帮你把它归纳成 1~2 个核心目标。"
            )
    elif step == 2:
        goals_lines = "；".join(state.get("goals") or ["（目标待定）"])
        body = (
            f"收到，目标尺子：**{goals_lines}**\n\n"
            "第一件事永远是强绑目标的那只大青蛙。第二、第三件按哪种流派排？点下方按钮。"
        )
    elif step == 3:
        name = METHOD_NAME_BY_MODE.get(normalize_text(state.get("methodology")) or "dual_flywheel", "双飞轮复利")
        body = f"好，按 **{name}** 来排。最后一个设置：规划时间点。"
    else:
        raw_identity = normalize_text(state.get("identity")) or "把精力花在最重要的事上"
        identity_now = raw_identity[:-2] if raw_identity.endswith("的人") else raw_identity  # 模板统一补「的人」，避免「…的人的人」
        goals_lines = "\n".join(f"{i + 1}. {g}" for i, g in enumerate(state.get("goals") or []) or ["（待定）"])
        actions_lines = "\n".join(f"- {a}" for a in (state.get("actions") or [])) or "- （未拆解，出题时按目标归纳）"
        schedule = "晚 21:30 预演 + 早 08:00 唤醒" if normalize_text(state.get("scheduleMode")) != "morning_only" else "仅早 08:00"
        name = METHOD_NAME_BY_MODE.get(normalize_text(state.get("methodology")) or "dual_flywheel", "双飞轮复利")
        body = (
            f"**🌟 我是谁**：一个{identity_now}的人。\n\n"
            f"**核心目标尺子**\n{goals_lines}\n\n"
            f"**每日高杠杆动作**\n{actions_lines}\n\n"
            f"**规划流派**：{name}　**时间点**：{schedule}\n\n"
            "确认无误就点「✅ 完成初始化」，我会把它写进 GOALS.md；以后每天出题都按这把尺子筛。"
        )
    return f"{header}\n\n{body}\n\n{bar}"


def build_init_card(state: dict[str, Any], visible_text: str) -> dict[str, Any]:
    """初始化会话的飞书 MessagePresentation 卡片（command 按钮回传指令，与三件事卡片同规范）。"""
    step = int(state.get("step") or 1)
    blocks: list[dict[str, Any]] = []
    if visible_text:
        blocks.append({"type": "text", "text": visible_text})

    def btn(label: str, command: str, style: str = "default") -> dict[str, Any]:
        return {
            "label": label[:40],
            "style": style,
            "action": {"type": "command", "command": command[:120]},
        }

    if step == 1:
        # 采访态：模型负责追问与提炼；卡片只给「确认 / 改 / 再聊」三个动作
        if state.get("goals") and not state.get("goalConfirmed"):
            buttons = [
                btn("✅ 就是这个目标，下一步", "初始化·确认目标", "primary"),
                btn("✏️ 不太对，继续聊", "初始化·再聊聊"),
                btn("⏭️ 先不初始化", "初始化·暂不"),
            ]
        else:
            buttons = [
                btn("💬 开始聊我的目标", "初始化·开始采访", "primary"),
                btn("⏭️ 先不初始化", "初始化·暂不"),
            ]
    elif step == 2:
        buttons = [
            btn("🚀 双飞轮复利（推荐）", "初始化·选模式②", "primary"),
            btn("🐸 单点突破+缓冲", "初始化·选模式①"),
            btn("🪨 大岩石+杂事盒", "初始化·选模式③"),
            btn("✅ 极简三要事", "初始化·选模式④"),
        ]
    elif step == 3:
        buttons = [
            btn("🌙 晚 21:30 预演 + ☀️ 早 08:00 唤醒（推荐）", "初始化·早晚双时段", "primary"),
            btn("☀️ 仅早 08:00", "初始化·仅早间"),
            btn("⬅️ 返回上一步", "初始化·返回"),
        ]
    else:
        buttons = [
            btn("✅ 完成初始化，生成 GOALS.md", "确认生成", "primary"),
            btn("⬅️ 返回改目标", "初始化·返回"),
        ]
    blocks.append({"type": "buttons", "buttons": buttons[:4]})
    return {"blocks": blocks}


def render_goals_md(
    goals: list[str],
    actions: list[str],
    method: str,
    schedule_mode: str,
    identity: str,
) -> str:
    method_name = METHOD_NAME_BY_MODE.get(method, "模式② 双飞轮复利")
    action_lines = "\n".join(f"  {i + 1}. {act}" for i, act in enumerate(actions)) or "  1. （待补充）"
    goal_lines = "\n".join(f"{i + 1}. {g}" for i, g in enumerate(goals)) or "1. （待补充）"
    schedule_desc = (
        "晚 21:30 预演卸下大脑负担 + 早 08:00 飞书卡片一键启动"
        if schedule_mode == "evening_and_morning"
        else "早 08:00 晨间飞书卡片唤醒"
    )
    return f"""# 🎯 核心目标与身份北极星 (GOALS.md)

> 由 Polaris-coach 初始化对话生成。出题与选任务的唯一尺子。
> 重新校准：对机器人说「初始化」或「重新校准目标」。

## 🌟 我是谁（身份认同锚点）
- **定位**：我是一个{identity}的人。
- **核心信念**：每天固定的时间和精力，只与能产生真实结果的高杠杆行动强绑定。

## 🚀 本阶段核心目标
{goal_lines}

## 🎯 每日高杠杆动作（出题时按这些类别挂钩）
{action_lines}

## 📐 每日三件事规划流派：{method_name}
- **🐸 第一件（核心青蛙）**：强绑核心目标的大青蛙
- **🥈 第二件（优先推进）**：目标相关的次优先推进项
- **🥉 第三件（缓冲/守护）**：弹性缓冲，防全面崩盘

## ⏰ 唤醒与防崩盘约定
- **规划节奏**：{schedule_desc}
- **防崩盘铁律**：下午才开机 → 自动半日救场（只保 1 件最小必胜青蛙）；盘中换挡每天最多 2 次。
"""


def process_init_turn(request: dict[str, Any]) -> dict[str, Any]:
    """初始化轮：确定性推进 4 步问卷状态机，返回给 AI 的教练提示词与按钮卡片。

    架构：状态推进与 GOALS.md 写入全部由本函数确定性完成；
    AI 只把 visibleText 里的教练要求讲得自然、温暖（对齐与确认）。
    """
    init_path = init_state_path(request)
    state = read_init_state(init_path)
    if not state.get("startedAt"):
        state = {
            "kind": "polaris-init",
            "schemaVersion": 1,
            "startedAt": now_shanghai().isoformat(),
            "updatedAt": now_shanghai().isoformat(),
            "step": 1,
            "completed": False,
        }
    step = int(state.get("step") or 1)
    mode = normalize_text(request.get("mode")) or SHADOW_MODE
    is_shadow = mode == SHADOW_MODE
    prompt_text = normalize_text(request.get("prompt") or request.get("userPrompt"))
    decision_note = "（影子模式：只演练问卷，不写 GOALS.md）" if is_shadow else ""

    # 口令 → 确定性状态推进（按钮点击回传的就是这些口令）
    if prompt_text == "初始化·暂不":
        state["declined"] = True
        state["declinedAt"] = now_shanghai().isoformat()
        state["updatedAt"] = state["declinedAt"]
        write_init_state(init_path, state)
        return {
            "ok": True,
            "action": "continue",
            "visibleText": (
                "好的，这次先不初始化。想校准目标时随时对我说「初始化」或「重新校准目标」。"
                "📊 流程｜⏸️初始化〔🤖Main Agent→⚙️normalizer.py〕"
            ),
            "presentation": None,
            "userText": (
                "好的，这次先不初始化。想校准目标时随时对我说「初始化」或「重新校准目标」。"
                "📊 流程｜⏸️初始化〔🤖Main Agent→⚙️normalizer.py〕"
            ),
            "directReply": True,
            "statePath": str(init_path),
            "shadowOnly": is_shadow,
            "step": step,
            "completed": False,
        }

    if prompt_text in {"初始化·开始采访", "初始化·再聊聊"}:
        # 采访态：交给模型追问；清掉未确认的候选，避免拿旧候选误导
        state["goals"] = []
        state["goalConfirmed"] = False
        state["interviewTurns"] = int(state.get("interviewTurns") or 0) + (1 if prompt_text == "初始化·再聊聊" else 0)
        state["awaitingInterview"] = True
    elif prompt_text == "初始化·确认目标":
        if state.get("goals"):
            state["goalConfirmed"] = True
            state["awaitingInterview"] = False
            state["step"] = 2
    elif prompt_text in {"初始化·选模式①", "初始化·选模式②", "初始化·选模式③", "初始化·选模式④"}:
        state["methodology"] = {
            "初始化·选模式①": "single_focus",
            "初始化·选模式②": "dual_flywheel",
            "初始化·选模式③": "rock_box",
            "初始化·选模式④": "mit",
        }[prompt_text]
        state["step"] = 3
    elif prompt_text in {"初始化·早晚双时段", "初始化·仅早间"}:
        state["scheduleMode"] = "morning_only" if prompt_text == "初始化·仅早间" else "evening_and_morning"
        state["step"] = 4
    elif prompt_text == "初始化·返回":
        state["step"] = max(1, step - 1)
    elif prompt_text == "初始化·重新开始":
        state = {
            "kind": "polaris-init",
            "schemaVersion": 1,
            "startedAt": now_shanghai().isoformat(),
            "updatedAt": now_shanghai().isoformat(),
            "step": 1,
            "completed": False,
        }
    state["updatedAt"] = now_shanghai().isoformat()

    completed_now = False
    goals_path = goals_path_for(request, init_path)
    if prompt_text == "确认生成" and not is_shadow and state.get("step") == 4:
        # 唯一的写入点：GOALS.md 由受控程序写入，写入前备份旧文件；AI 不碰文件
        goals = state.get("goals") or []
        actions = state.get("actions") or []
        method = normalize_text(state.get("methodology")) or "dual_flywheel"
        schedule = normalize_text(state.get("scheduleMode")) or "evening_and_morning"
        identity = normalize_text(state.get("identity")) or "把精力花在最重要的事上"
        content = render_goals_md(goals, actions, method, schedule, identity)
        goals_path.parent.mkdir(parents=True, exist_ok=True)
        if goals_path.exists():
            backup = goals_path.with_name(goals_path.name + f".bak-{now_shanghai():%Y%m%d-%H%M%S}")
            backup.write_text(goals_path.read_text(encoding="utf-8"), encoding="utf-8")
        goals_path.write_text(content, encoding="utf-8")
        state["completed"] = True
        state["completedAt"] = state["updatedAt"]
        state["goalsPath"] = str(goals_path)
        completed_now = True
    elif prompt_text == "确认生成" and is_shadow:
        state["shadowDryRun"] = True

    write_init_state(init_path, state)

    # 组装给 AI 的教练提示词（AI 只负责把这一步讲得自然）
    step_label = {
        1: "第 1/4 步：确认本阶段 1~2 个核心目标与每日高杠杆动作",
        2: "第 2/4 步：选择每日三件事的配比流派",
        3: "第 3/4 步：设置规划时间点（晚预演 + 早唤醒）",
        4: "第 4/4 步：确认《目标与教练约定》并生成 GOALS.md",
    }
    if completed_now:
        visible_hint = f"初始化完成，GOALS.md 已写入：{goals_path}。"
        user_text = (
            "🌟 **初始化完成。**\n\n"
            "从这一刻起，每天早上的三件事都会对准你自己立下的目标。"
            f"目标尺子已写进 `GOALS.md`（{goals_path.name}），以后每天早上的三件事都会按它来筛——"
            "与目标无关的事，只会出现在第三件，或者不出现。\n\n"
            "想换目标时，随时对我说「初始化」或「重新校准目标」。\n\n"
            "📊 流程｜✅✅✅✅ 初始化完成〔🤖Main Agent→⚙️normalizer.py〕→ 📄 GOALS.md 已写入 → 明早 08:00 按目标出题"
        )
    else:
        user_text = init_user_text(state, goals_path)
        visible_hint = INIT_INTERVIEW_SYSTEM_PROMPT if state.get("awaitingInterview") else init_user_text(state, goals_path)

    return {
        "ok": True,
        "action": "continue",
        # visibleText：给 AI 的指令（只在自然语言轮用）；userText：直接发给用户的确定文案
        "visibleText": visible_hint,
        "userText": user_text,
        "directReply": True,
        "presentation": build_init_card(state, ""),
        "statePath": str(init_path),
        "goalsPath": str(goals_path),
        "shadowOnly": is_shadow,
        "step": min(int(state.get("step") or 1), 4),
        "completed": bool(state.get("completed")),
    }


def goals_ruler(init_path: Path | str | None) -> dict[str, Any] | None:
    """读初始化状态，返回给晨间出题的「目标尺子」摘要（无/未完成则 None）。"""
    state = read_init_state(Path(init_path).expanduser()) if init_path else {}
    if not state.get("completed") or not state.get("goals"):
        return None
    return {
        "goals": state.get("goals"),
        "actions": state.get("actions") or [],
        "methodology": state.get("methodology"),
        "scheduleMode": state.get("scheduleMode"),
        "goalsPath": state.get("goalsPath"),
    }


def prepare_turn(request: dict[str, Any]) -> dict[str, Any]:
    """统一薄插头入站准备入口：查找当天激活账本、判断白名单与机主身份、返回注入文本。"""
    mode = normalize_text(request.get("mode")) or SHADOW_MODE
    if mode not in {SHADOW_MODE, LIVE_MODE}:
        return {"active": False, "injectAllowed": False}
    session_key = normalize_text(request.get("sessionKey"))
    trigger = normalize_text(request.get("trigger")) or "user"
    prompt = normalize_text(request.get("prompt") or request.get("userPrompt"))
    if (
        "commitments" in session_key
        or ":cron:" in session_key
        or trigger == "heartbeat"
        or "[OpenClaw heartbeat poll]" in prompt
        or any(prompt.startswith(prefix) for prefix in BRIDGE_SYSTEM_PROMPT_PREFIXES)
    ):
        return {"active": False, "injectAllowed": False}

    state_path, state = resolve_active_state_path(
        state_root=request.get("stateRoot"),
        mode=mode,
        now=request.get("now"),
        explicit_state_path=request.get("statePath"),
        workspace_dir=request.get("workspaceDir"),
    )
    if not state:
        return {"active": False, "injectAllowed": False, "statePath": str(state_path)}

    expires_raw = normalize_text(state.get("expiresAt"))
    if expires_raw:
        try:
            expires_at = parse_time(expires_raw)
            current = parse_time(request.get("now"))
            if current > expires_at:
                return {"active": False, "injectAllowed": False, "expired": True, "statePath": str(state_path)}
        except Exception:
            pass

    origin_keys = state.get("originSessionKeys")
    inject_allowed = True
    if isinstance(origin_keys, list) and len(origin_keys) > 0:
        lower_origins = {str(k).lower() for k in origin_keys}
        inject_allowed = session_key.lower() in lower_origins if session_key else True

    sender_id = normalize_text(request.get("senderId"))
    expected_sender_id = normalize_text(request.get("expectedSenderId"))
    owner_sender_id = normalize_text(state.get("ownerSenderId"))
    sender_is_owner = bool(
        request.get("senderIsOwner")
        or (
            expected_sender_id
            and (
                sender_id.lower() == expected_sender_id.lower()
                or expected_sender_id.lower() in session_key.lower()
            )
        )
        or (
            owner_sender_id
            and (
                sender_id.lower() == owner_sender_id.lower()
                or owner_sender_id.lower() in session_key.lower()
            )
        )
    )
    turn_id = normalize_text(request.get("turnId") or request.get("runId")) or "unknown"
    prepend_context = build_prompt_injection(state, turn_id, state_path) if inject_allowed else ""
    return {
        "active": True,
        "statePath": str(state_path),
        "injectAllowed": inject_allowed,
        "senderIsOwner": sender_is_owner,
        "proposalId": state.get("proposalId"),
        "stateRevision": state.get("stateRevision"),
        "status": state.get("status"),
        "draftHash": state.get("draftHash"),
        "prependContext": prepend_context,
        "feishuPresentation": build_feishu_presentation(state),
    }


def commit_tool_call(request: dict[str, Any]) -> dict[str, Any]:
    """供支持显式 Tool 调用的薄插头（Hermes / Pi / DSH / Codex）直接提交结构化契约。"""
    mode = normalize_text(request.get("mode")) or SHADOW_MODE
    state_path, state = resolve_active_state_path(
        state_root=request.get("stateRoot"),
        mode=mode,
        now=request.get("now"),
        explicit_state_path=request.get("statePath"),
        workspace_dir=request.get("workspaceDir"),
    )
    if not state and not request.get("statePath"):
        return {
            "decision": {"action": "revise", "reason": "当前无激活的晨间计划状态文件"},
            "shadowOnly": mode == SHADOW_MODE,
        }
    contract = request.get("contract")
    assistant_text = normalize_text(request.get("assistantText") or request.get("visibleText"))
    if isinstance(contract, dict) and "MORNING_V2_CONTRACT" not in assistant_text:
        turn_id = normalize_text(contract.get("turnId") or request.get("turnId") or request.get("runId")) or "tool-turn"
        full_contract = {
            "schemaVersion": 1,
            "proposalId": contract.get("proposalId") or (state.get("proposalId") if state else ""),
            "baseRevision": contract.get("baseRevision") or (state.get("stateRevision") if state else 1),
            "turnId": turn_id,
            "intent": contract.get("intent") or "update",
            "replyKind": contract.get("replyKind") or "draft_update",
            "operations": contract.get("operations") if isinstance(contract.get("operations"), list) else [],
            **{k: v for k, v in contract.items() if k not in {"schemaVersion", "proposalId", "baseRevision", "turnId", "intent", "replyKind", "operations"}},
        }
        if not assistant_text:
            assistant_text = "✅ 已按你的选择更新晨间草案。\n📊 流程｜✅生成 → ✅选择〔🤖Main Agent→⚙️normalizer.py〕→ ⬜收拢 → ⬜确认 → ⬜写入 → ⬜完成"
        assistant_text = f"{assistant_text}\n<!-- MORNING_V2_CONTRACT\n{json.dumps(full_contract, ensure_ascii=False)}\n-->"
        request = {**request, "turnId": turn_id, "runId": turn_id}
    merged_request = {
        **request,
        "statePath": str(state_path),
        "assistantText": assistant_text,
        "senderIsOwner": True if request.get("senderIsOwner") is None else bool(request.get("senderIsOwner")),
        "commit": True if request.get("commit") is None else bool(request.get("commit")),
    }
    return process_request(merged_request)


def dispatch_request(request: dict[str, Any], action: str | None = None) -> dict[str, Any]:
    act = normalize_text(action or request.get("action") or "process").lower()
    if act == "prepare":
        return prepare_turn(request)
    if act in {"init", "polaris-init", "polaris_init"}:
        return process_init_turn(request)
    if act in {"commit-tool", "commit_tool"}:
        return commit_tool_call(request)
    if act in {"feishu-card", "feishu_card"}:
        _, state = resolve_active_state_path(
            state_root=request.get("stateRoot"),
            mode=normalize_text(request.get("mode")) or SHADOW_MODE,
            now=request.get("now"),
            explicit_state_path=request.get("statePath"),
            workspace_dir=request.get("workspaceDir"),
        )
        if not state:
            return {"active": False, "presentation": None}
        return {"active": True, "presentation": build_feishu_presentation(state)}
    if act == "strip":
        raw = str(request.get("content") or request.get("assistantText") or "")
        stripped = strip_contract(raw)
        unsafe = not stripped or "MORNING_V2_CONTRACT" in stripped or "MORNING_V2_ANSWERS" in stripped
        return {
            "content": stripped,
            "cancel": unsafe and raw.strip() != stripped,
            "changed": stripped != raw.strip(),
        }
    return process_request(request)


def main() -> int:
    parser = argparse.ArgumentParser(description="Morning Main Agent V2 unified core normalizer")
    parser.add_argument("--input", default="-", help="JSON request file, or - for stdin")
    parser.add_argument(
        "--action",
        default=None,
        choices=["process", "prepare", "commit-tool", "strip", "feishu-card", "init"],
        help="Core action to execute (defaults to request.action or 'process')",
    )
    args = parser.parse_args()
    if args.input == "-":
        request = json.load(sys.stdin)
    else:
        request = json.loads(Path(args.input).read_text(encoding="utf-8"))
    if not isinstance(request, dict):
        raise SystemExit("request must be a JSON object")
    json.dump(dispatch_request(request, args.action), sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
