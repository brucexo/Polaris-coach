#!/usr/bin/env python3
"""Process and safely apply a confirmed morning focus proposal."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import difflib
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator


SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _paths import openclaw_workspace  # noqa: E402
from morning_delivery import send_media_or_queue, send_or_queue


WORKSPACE = openclaw_workspace()
FINAL_CONFIRM_WINDOW_MINUTES = 30
FOCUS_HEADING = "## 二、☀️ 今日聚焦"
MAIN_HEADINGS = (
    "## 一、💤 睡眠",
    FOCUS_HEADING,
    "## 三、📝 今日时间线",
    "## 四、📌 明日聚焦",
)
PLACEHOLDERS = {"", "___", "待确认", "待补充"}


class JournalFormatError(RuntimeError):
    pass


class ProposalContractError(RuntimeError):
    pass


@dataclass(frozen=True)
class FocusParts:
    before: str
    focus: str
    after: str


def now_shanghai() -> dt.datetime:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))


def now_iso() -> str:
    return now_shanghai().replace(microsecond=0).isoformat()


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


@contextlib.contextmanager
def pending_state_lock(path: Path, timeout_seconds: float = 5.0) -> Iterator[None]:
    lock_dir = Path(f"{path}.state-lock")
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            lock_dir.mkdir()
            break
        except FileExistsError:
            try:
                if time.time() - lock_dir.stat().st_mtime > 120:
                    lock_dir.rmdir()
                    continue
            except (FileNotFoundError, OSError):
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"timed out waiting for state lock: {lock_dir}")
            time.sleep(0.02)
    try:
        yield
    finally:
        try:
            lock_dir.rmdir()
        except FileNotFoundError:
            pass


def send_text(text: str, path: Path, purpose: str) -> dict[str, Any]:
    return send_or_queue(path, text, purpose)


def send_file(
    media: Path,
    caption: str,
    path: Path,
    purpose: str,
) -> dict[str, Any]:
    return send_media_or_queue(path, media, caption, purpose)


def store_delivery(path: Path, field: str, delivery: dict[str, Any]) -> None:
    with pending_state_lock(path):
        state = read_json(path)
        state[field] = delivery
        write_json_atomic(path, state)


def send_failure_and_record(path: Path, state: dict[str, Any], reason: str, next_step: str) -> None:
    delivery = send_text(
        failure_message(state, reason, next_step),
        path,
        "晨间异常停止回执",
    )
    store_delivery(path, "failureDelivery", delivery)


def normalize_text(value: Any) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


def normalize_draft_final(value: Any) -> dict[str, dict[str, Any]]:
    raw = value if isinstance(value, dict) else {}

    def raw_slot(name: str) -> tuple[str, str | None, str | None]:
        slot = raw.get(name)
        if isinstance(slot, dict):
            task = normalize_text(slot.get("task"))
            expected = normalize_text(slot.get("expected")) or None
            mode = normalize_text(slot.get("mode")) or None
            return task, expected, mode
        return normalize_text(slot), None, None

    frog_task, frog_expected, _frog_mode = raw_slot("frog")
    p2_task, _p2_expected, _p2_mode = raw_slot("p2")
    p3_task, _p3_expected, p3_mode = raw_slot("p3")
    if p3_mode == "buffer" or p3_task in {"不排第三件，留缓冲", "不排第三件,留缓冲"}:
        p3_mode = "buffer"
        p3_task = ""
    else:
        p3_mode = "normal"

    return {
        "frog": {"task": frog_task, "expected": frog_expected},
        "p2": {"task": p2_task},
        "p3": {"task": p3_task or None, "mode": p3_mode},
    }


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def compute_draft_hash(draft: Any) -> str:
    normalized = normalize_draft_final(draft)
    return hashlib.sha256(canonical_json(normalized).encode("utf-8")).hexdigest()


def hash_text(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def hash_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def split_focus_section(text: str) -> FocusParts:
    lines = text.splitlines(keepends=True)
    offsets: list[int] = []
    offset = 0
    for line in lines:
        offsets.append(offset)
        offset += len(line)

    starts = [index for index, line in enumerate(lines) if line.strip() == FOCUS_HEADING]
    if len(starts) != 1:
        raise JournalFormatError(f"expected exactly one {FOCUS_HEADING!r} heading")

    start_line = starts[0]
    end_line = None
    for index in range(start_line + 1, len(lines)):
        if lines[index].startswith("## "):
            end_line = index
            break
    if end_line is None:
        raise JournalFormatError("focus section has no following level-2 heading")

    start = offsets[start_line]
    end = offsets[end_line]
    return FocusParts(before=text[:start], focus=text[start:end], after=text[end:])


def strip_update_timestamp(text: str) -> str:
    return re.sub(r"\*🔄 最后更新：.*?\*", "*🔄 最后更新：[timestamp]*", text)


def split_markdown_cells(line: str) -> list[str]:
    cells: list[str] = []
    current: list[str] = []
    escaped = False
    for char in line.strip():
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            current.append(char)
            escaped = True
        elif char == "|":
            cells.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    cells.append("".join(current).strip())
    if cells and not cells[0]:
        cells.pop(0)
    if cells and not cells[-1]:
        cells.pop()
    return cells


def focus_has_real_content(focus: str) -> bool:
    subsection: str | None = None
    for line in focus.splitlines():
        stripped = line.strip()
        if stripped == "### 🐸 今天必须吃掉的青蛙":
            subsection = "frog"
            continue
        if stripped == "### 🥈 优先事项 2":
            subsection = "p2"
            continue
        if stripped == "### 🥉 优先事项 3":
            subsection = "p3"
            continue

        cells = split_markdown_cells(line)
        if not cells:
            continue

        if subsection == "frog" and len(cells) == 2:
            if cells[0] in {"📌 任务", "🎯 期望结果"}:
                if normalize_text(cells[1]) not in PLACEHOLDERS:
                    return True
            continue

        if subsection in {"p2", "p3"} and len(cells) == 3:
            if cells[0] == "📌 任务" or all(
                set(normalize_text(cell)) <= {":", "-"} for cell in cells
            ):
                continue
            if any(normalize_text(cell) not in PLACEHOLDERS for cell in cells):
                return True
    return False


def escape_table_cell(value: Any) -> str:
    text = normalize_text(value)
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "<br>")


def validate_draft(draft: dict[str, dict[str, Any]]) -> None:
    if not normalize_text(draft["frog"].get("task")):
        raise ProposalContractError("frog task is missing")
    if not normalize_text(draft["p2"].get("task")):
        raise ProposalContractError("p2 task is missing")
    p3 = draft["p3"]
    if p3.get("mode") not in {"normal", "buffer"}:
        raise ProposalContractError("p3 mode must be normal or buffer")
    if p3.get("mode") == "normal" and not normalize_text(p3.get("task")):
        raise ProposalContractError("p3 task is missing")


def render_focus_section(draft: dict[str, dict[str, Any]]) -> str:
    validate_draft(draft)
    frog_task = escape_table_cell(draft["frog"]["task"])
    frog_expected = escape_table_cell(draft["frog"].get("expected") or "___")
    p2_task = escape_table_cell(draft["p2"]["task"])
    p3_task = (
        "不排第三件，留缓冲"
        if draft["p3"].get("mode") == "buffer"
        else escape_table_cell(draft["p3"].get("task"))
    )
    return f"""## 二、☀️ 今日聚焦

### 🐸 今天必须吃掉的青蛙

| 项目 | 内容 |
|:-----|:-----|
| 📌 任务 | {frog_task} |
| 🎯 期望结果 | {frog_expected} |
| ✅ 实际结果 | ___ |
| 📝 复盘 | ___ |

### 🥈 优先事项 2

| 📌 任务 | ✅ 实际结果 | 备注（为什么是这个结果？） |
|:-----|:-----|:-----|
| {p2_task} | ___ | ___ |

### 🥉 优先事项 3

| 📌 任务 | ✅ 实际结果 | 备注（为什么是这个结果？） |
|:-----|:-----|:-----|
| {p3_task} | ___ | ___ |

---

"""


def update_timestamp(text: str) -> str:
    replacement = f"*🔄 最后更新：{now_shanghai():%Y-%m-%d %H:%M}*"
    updated, count = re.subn(r"\*🔄 最后更新：.*?\*", replacement, text, count=1)
    if count != 1:
        raise JournalFormatError("journal must contain exactly one update timestamp")
    return updated


def validate_document(text: str, expected_focus: str) -> None:
    for heading in MAIN_HEADINGS:
        if sum(1 for line in text.splitlines() if line.strip() == heading) != 1:
            raise JournalFormatError(f"journal must contain exactly one {heading!r}")
    parts = split_focus_section(text)
    if parts.focus != expected_focus:
        raise JournalFormatError("rendered focus section does not match the confirmed draft")


def build_candidate_document(
    current_text: str | None,
    draft: dict[str, dict[str, Any]],
    date_str: str,
) -> str:
    if current_text is None:
        template_path = WORKSPACE / "memory" / "daily-journal-template.md"
        current_text = template_path.read_text(encoding="utf-8").replace("YYYY-MM-DD", date_str)
    parts = split_focus_section(current_text)
    if focus_has_real_content(parts.focus):
        raise ProposalContractError("existing focus section contains real content")
    rendered = render_focus_section(draft)
    candidate = update_timestamp(parts.before + rendered + parts.after)
    validate_document(candidate, rendered)
    return candidate


def capture_journal_snapshot(date_str: str) -> dict[str, Any]:
    journal = WORKSPACE / "memory" / f"{date_str}-journal.md"
    if not journal.exists():
        return {
            "exists": False,
            "journalPath": str(journal),
            "journalHash": None,
            "focusHash": None,
            "focusHasRealContent": False,
        }
    raw = journal.read_bytes()
    text = raw.decode("utf-8")
    parts = split_focus_section(text)
    return {
        "exists": True,
        "journalPath": str(journal),
        "journalHash": hash_bytes(raw),
        "focusHash": hash_text(parts.focus),
        "focusHasRealContent": focus_has_real_content(parts.focus),
    }


def new_proposal_id(date_str: str) -> str:
    return f"M-{date_str.replace('-', '')}-{uuid.uuid4().hex[:8].upper()}"


def sanitize_id(value: str) -> str:
    sanitized = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-")
    return sanitized or "unknown-proposal"


@contextlib.contextmanager
def proposal_lock(proposal_id: str) -> Iterator[None]:
    lock_dir = WORKSPACE / "state" / "morning" / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f"{sanitize_id(proposal_id)}.lock"
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def append_audit(event: dict[str, Any]) -> Path:
    path = WORKSPACE / "state" / "morning" / "audit.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    line = canonical_json(event) + "\n"
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            handle.seek(0)
            event_id = event.get("eventId")
            for existing_line in handle:
                try:
                    existing = json.loads(existing_line)
                except json.JSONDecodeError:
                    continue
                if event_id and existing.get("eventId") == event_id:
                    return path
            handle.seek(0, os.SEEK_END)
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return path


def audit_event(
    state: dict[str, Any],
    result: str,
    *,
    reason: str | None = None,
    pre_hash: str | None = None,
    post_hash: str | None = None,
) -> dict[str, Any]:
    return {
        "eventId": f"{state.get('proposalId')}:write_morning_focus:{result}",
        "proposalId": state.get("proposalId"),
        "action": "write_morning_focus",
        "result": result,
        "reason": reason,
        "confirmedAt": state.get("confirmedAt"),
        "recordedAt": now_iso(),
        "target": state.get("journalPath")
        or str(WORKSPACE / "memory" / f"{state.get('date')}-journal.md"),
        "preHash": pre_hash,
        "postHash": post_hash,
        "draftHash": state.get("draftHash"),
        "confirmedDraftHash": state.get("confirmedDraftHash"),
        "focusPreHash": state.get("focusPreHash"),
        "focusPostHash": state.get("candidateFocusHash"),
        "diffPath": state.get("diffPath"),
        "backupPath": state.get("backupPath"),
    }


def write_backup(journal: Path, proposal_id: str) -> Path | None:
    if not journal.exists():
        return None
    backup_dir = WORKSPACE / "state" / "morning" / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"{sanitize_id(proposal_id)}.before.md"
    if not backup.exists():
        data = journal.read_bytes()
        with backup.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    return backup


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, existing_mode)
        os.replace(tmp, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        tmp.unlink(missing_ok=True)


def write_focus_diff(before: str, after: str, proposal_id: str) -> Path:
    diff_dir = WORKSPACE / "state" / "morning" / "diffs"
    diff_dir.mkdir(parents=True, exist_ok=True)
    path = diff_dir / f"{sanitize_id(proposal_id)}.focus.diff"
    content = "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile="before:today-focus",
            tofile="after:today-focus",
        )
    )
    atomic_write_text(path, content)
    return path


def slot_label(slot: str) -> str:
    return {"frog": "🐸", "p2": "🥈", "p3": "🥉"}.get(slot, "-")


def buffer_item_id(item: dict[str, Any], index: int) -> str:
    existing = normalize_text(item.get("messageId"))
    if existing:
        return existing
    seed = "|".join(
        [
            normalize_text(item.get("receivedAt")),
            normalize_text(item.get("raw")),
            str(index),
        ]
    )
    return f"legacy-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:20]}"



def mark_terminal(
    path: Path,
    state: dict[str, Any],
    status: str,
    reason: str,
    *,
    pre_hash: str | None = None,
) -> None:
    state["status"] = status
    state["failureReason"] = reason
    state["processorAt"] = now_iso()
    close_terminal_outbound(state, status, reason)
    write_json_atomic(path, state)
    audit_path = append_audit(
        audit_event(state, status, reason=reason, pre_hash=pre_hash)
    )
    state["auditPath"] = str(audit_path)
    write_json_atomic(path, state)


def close_terminal_outbound(state: dict[str, Any], status: str, reason: str) -> None:
    queue = state.get("outboundQueue") if isinstance(state.get("outboundQueue"), list) else []
    closed_at = now_iso()
    for item in queue:
        if not isinstance(item, dict) or item.get("status") != "awaiting_wechat_recovery":
            continue
        item["status"] = "superseded_terminal"
        item["closedAt"] = closed_at
        item["closedByStatus"] = status
        item["closedReason"] = reason
    state["outboundQueue"] = queue


def completion_message(proposal_id: str, draft: dict[str, dict[str, Any]]) -> str:
    date_str = proposal_id[2:10] if re.match(r"^M-\d{8}", proposal_id) else str(now_shanghai().date()).replace("-", "")
    date_display = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"
    return "\n".join(
        [
            "📄 晨间日记已写入",
            "",
            "已安全写入日记并通过内容核对。今天只看这三件事：",
            "",
            f"**🐸 先完成：**{display_task(draft, 'frog')}  ",
            f"**🥈 再推进：**{display_task(draft, 'p2')}  ",
            f"**🥉 有余力再做：**{display_task(draft, 'p3')}",
            "",
            f"写入位置：memory/{date_display}-journal.md  ",
            f"写入范围：二、☀️ 今日聚焦｜完成时间：{now_shanghai().strftime('%H:%M')}  ",
            "本次晨间流程结束。",
            "",
            "📊 流程｜✅生成〔⚙️morning_delivery.py〕→ ✅选择〔🤖Main Agent→⚙️hook-adapter.mjs→⚙️normalizer.py〕→ ✅收拢〔⚙️hook-adapter.mjs→⚙️normalizer.py〕→ ✅确认〔🤖Main Agent→⚙️hook-adapter.mjs→⚙️normalizer.py〕→ ✅写入〔⚙️morning_pending_processor.py→⚙️morning_delivery.py〕→ ✅完成",
        ]
    )


def file_delivery_message(date_str: str) -> str:
    return "\n".join(
        [
            "### 【晨间日记｜文件送达】",
            "",
            "博哥，这是今天已经写入完成的日记文件，请查收。",
            "",
            f"📎 {date_str}-journal.md",
        ]
    )


def execution_summary_message(draft: dict[str, dict[str, Any]]) -> str:
    return "\n".join(
        [
            "### 【今日行动｜现在只看这三件事】",
            "",
            f"**🐸 先完成：**{display_task(draft, 'frog')}  ",
            f"**🥈 再推进：**{display_task(draft, 'p2')}  ",
            f"**🥉 有余力再做：**{display_task(draft, 'p3')}",
            "",
            "今天就按这个顺序推进。本次晨间流程到这里正式结束。",
        ]
    )


def _validity_window_text(state: dict[str, Any]) -> str:
    """从状态文件推算真实有效期文案。

    2026-10-10 修复：expired 提示硬编码"30分钟"，而实际有效期按提案配置
    约 10 小时（为防忘记定稿特意设长），文案与实现脱节——改为动态读
    createdAt→expiresAt 计算，算不出就不带数字。
    """
    try:
        created = dt.datetime.fromisoformat(str(state.get("createdAt") or ""))
        expires = dt.datetime.fromisoformat(str(state.get("expiresAt") or ""))
        hours = (expires - created).total_seconds() / 3600
        if hours >= 1:
            return f"约 {round(hours)} 小时的有效期"
        return f"约 {round(hours * 60)} 分钟的有效期"
    except (ValueError, TypeError):
        return "有效期"


def failure_message(state: dict[str, Any], reason: str, next_step: str) -> str:
    status = normalize_text(state.get("status"))
    if status == "expired":
        return "\n".join(
            [
                "### 【晨间计划｜上一版确认已过期】",
                "",
                f"博哥，这份待确认稿的 **{_validity_window_text(state)}**已经结束。",
                "",
                "为了避免把过时计划写入日记，晨间收拢处理器已经拒绝本次写入，现有日记没有发生变化。",
                "",
                "如果今天仍按这些事项执行，需要重新发起晨间计划，由系统再次展示完整版本供你确认。",
                "",
                "**进度｜✅生成 → ✅选择 → ✅收拢 → ⚠️已过期 → ⬜写入 → ⬜完成**",
            ]
        )
    if status == "stale":
        return "\n".join(
            [
                "### 【晨间计划｜为避免覆盖，已经停止写入】",
                "",
                "博哥，在准备写入时，安全检查发现今日日记已经发生变化。",
                "",
                "这可能表示你或其他流程刚刚更新过日记。为了避免覆盖新内容，本次写入已经停止，现有文件保持不变。",
                "",
                f"下一步：{next_step}",
                "",
                "**进度｜✅生成 → ✅选择 → ✅收拢 → ✅确认 → ⚠️写入停止 → ⬜完成**",
            ]
        )
    return "\n".join(
        [
            "### 【晨间计划｜本次没有写入】",
            "",
            "博哥，晨间处理遇到问题：",
            "",
            f"> {reason}",
            "",
            "安全保护已经生效：现有日记没有被覆盖，也没有写入不完整内容。",
            "",
            f"建议下一步：{next_step}",
            "",
            "**进度｜✅生成 → ✅选择 → ✅收拢 → ❌处理失败**",
        ]
    )


def ensure_applied_records(
    path: Path,
    state: dict[str, Any],
    draft: dict[str, dict[str, Any]],
) -> None:
    audit_path = append_audit(
        audit_event(
            state,
            "applied",
            pre_hash=state.get("journalPreApplyHash"),
            post_hash=state.get("journalPostHash") or state.get("candidatePostHash"),
        )
    )
    state = read_json(path)
    if state.get("status") != "applied":
        return
    state["auditPath"] = str(audit_path)
    state["auditPending"] = False
    write_json_atomic(path, state)
    date_str = str(state.get("date") or now_shanghai().date())
    journal = Path(str(state.get("journalPath") or WORKSPACE / "memory" / f"{date_str}-journal.md"))
    if not state.get("completionDelivery"):
        # 2026-08-20：完成回执与日记文件合并为一条带附件消息，减少信息轰炸。
        delivery = send_file(
            journal,
            completion_message(str(state.get("proposalId")), draft),
            path,
            "晨间完成回执",
        )
        state = read_json(path)
        if state.get("status") == "applied" and not state.get("completionDelivery"):
            state["completionDelivery"] = delivery
            write_json_atomic(path, state)

    state = read_json(path)
    if state.get("status") != "applied":
        return
    if not state.get("journalFileDelivery"):
        # 文件已随完成回执一并发出，不再单独发送文件送达说明。
        state["journalFileDelivery"] = {
            "skipped": True,
            "reason": "merged_into_completion_delivery",
        }
        write_json_atomic(path, state)

    state = read_json(path)
    if state.get("status") == "applied" and not state.get("executionSummaryDelivery"):
        state["completionIncludesExecutionSummary"] = True
        state["executionSummaryDelivery"] = {
            "skipped": True,
            "reason": "merged_into_completion_delivery",
        }
        write_json_atomic(path, state)


def finalize_applied(
    path: Path,
    state: dict[str, Any],
    journal: Path,
    draft: dict[str, dict[str, Any]],
) -> None:
    written = journal.read_text(encoding="utf-8")
    expected_focus = render_focus_section(draft)
    validate_document(written, expected_focus)
    post_hash = hash_bytes(journal.read_bytes())
    if state.get("candidatePostHash") != post_hash:
        raise JournalFormatError("written journal does not match the planned candidate hash")

    state.update(
        {
            "status": "applied",
            "appliedAt": state.get("appliedAt") or now_iso(),
            "journalPath": str(journal),
            "journalPostHash": post_hash,
            "auditPending": True,
        }
    )
    close_terminal_outbound(state, "applied", "proposal_applied")
    write_json_atomic(path, state)
    ensure_applied_records(path, state, draft)




def display_task(draft: dict[str, dict[str, Any]], slot: str) -> str:
    if slot == "p3" and draft[slot].get("mode") == "buffer":
        return "不排第三件，留缓冲"
    return normalize_text(draft[slot].get("task")) or "待确认"




def process_confirmed(path: Path, _state: dict[str, Any]) -> int:
    initial = read_json(path)
    proposal_id = str(initial.get("proposalId") or path.stem)
    with proposal_lock(proposal_id):
        state = read_json(path)
        if state.get("status") == "finalized":
            return 0
        if state.get("status") not in {"confirmed", "applying", "applied"}:
            return 0

        current_pre_hash: str | None = None
        try:
            if not state.get("proposalId"):
                raise ProposalContractError("proposalId is missing")
            draft_final = state.get("draftFinal")
            used_fallback = False
            if not draft_final and state.get("workingDraft"):
                draft_final = state.get("workingDraft")
                used_fallback = True
            draft = normalize_draft_final(draft_final)
            validate_draft(draft)
            computed_hash = compute_draft_hash(draft)
            if used_fallback:
                state["draftHash"] = computed_hash
                state["confirmedDraftHash"] = computed_hash
                state["draftFinalFallback"] = True
                write_json_atomic(path, state)
                delivery = send_text(
                    "⚠️ 晨间系统告警：draftFinal 缺失，已用 workingDraft 兜底写入。"
                    "这说明 settle（收拢）步骤有 bug，请检查 normalizer.py 的 settle 逻辑。",
                    path,
                    "draftFinal缺失告警",
                )
                state = read_json(path)
                if not state.get("draftFinalFallbackDelivery"):
                    state["draftFinalFallbackDelivery"] = delivery
                    write_json_atomic(path, state)
            elif state.get("draftHash") != computed_hash:
                raise ProposalContractError("draftHash does not match draftFinal")
            elif state.get("confirmedDraftHash") != computed_hash:
                raise ProposalContractError("confirmedDraftHash does not match draftFinal")

            if state.get("status") == "applied":
                ensure_applied_records(path, state, draft)
                return 0

            date_str = str(state.get("date") or now_shanghai().date())
            journal = WORKSPACE / "memory" / f"{date_str}-journal.md"

            if state.get("status") == "applying":
                planned_hash = state.get("candidatePostHash")
                if not planned_hash:
                    raise ProposalContractError("applying state is missing candidatePostHash")
                snapshot = capture_journal_snapshot(date_str)
                current_pre_hash = snapshot["journalHash"]
                if snapshot["exists"] and snapshot["journalHash"] == planned_hash:
                    finalize_applied(path, state, journal, draft)
                    return 0

                expected_exists = bool(state.get("journalExistedAtApply"))
                unchanged = (
                    expected_exists == bool(snapshot["exists"])
                    and state.get("journalPreApplyHash") == snapshot["journalHash"]
                    and state.get("focusPreHash") == snapshot["focusHash"]
                )
                if not unchanged:
                    mark_terminal(
                        path,
                        state,
                        "stale",
                        "journal_changed_while_recovering_apply",
                        pre_hash=current_pre_hash,
                    )
                    send_failure_and_record(path, state, "写入恢复时发现日记已经变化", "重新发起晨间计划")
                    return 0

                current_text = journal.read_text(encoding="utf-8") if journal.exists() else None
                candidate = build_candidate_document(current_text, draft, date_str)
                if hash_bytes(candidate.encode("utf-8")) != planned_hash:
                    raise ProposalContractError("recovered candidate differs from the planned candidate")
                atomic_write_text(journal, candidate)
                finalize_applied(path, state, journal, draft)
                return 0

            expires_at = state.get("expiresAt")
            if expires_at:
                expires = dt.datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
                if now_shanghai() > expires.astimezone(now_shanghai().tzinfo):
                    mark_terminal(path, state, "expired", "confirmation_window_expired")
                    send_failure_and_record(path, state, "确认有效期已过", "重新发起晨间计划")
                    return 0

            snapshot = capture_journal_snapshot(date_str)
            current_pre_hash = snapshot["journalHash"]
            expected_exists = bool(state.get("journalExistedAtProposal"))
            if expected_exists != bool(snapshot["exists"]):
                mark_terminal(path, state, "stale", "journal_existence_changed_after_proposal", pre_hash=current_pre_hash)
                send_failure_and_record(path, state, "日记在确认期间被创建或删除", "重新发起晨间计划")
                return 0
            if state.get("focusPreHash") != snapshot["focusHash"]:
                mark_terminal(path, state, "stale", "focus_changed_after_proposal", pre_hash=current_pre_hash)
                send_failure_and_record(path, state, "今日聚焦在确认期间发生变化", "先核对现有日记，再重新发起")
                return 0
            if snapshot["focusHasRealContent"]:
                mark_terminal(path, state, "stale", "existing_focus_contains_real_content", pre_hash=current_pre_hash)
                send_failure_and_record(path, state, "今日聚焦已经有真实内容", "先核对现有日记内容")
                return 0

            current_text = journal.read_text(encoding="utf-8") if journal.exists() else None
            candidate = build_candidate_document(current_text, draft, date_str)
            if current_text is None:
                template = WORKSPACE / "memory" / "daily-journal-template.md"
                base_text = template.read_text(encoding="utf-8").replace("YYYY-MM-DD", date_str)
            else:
                base_text = current_text
            before_focus = split_focus_section(base_text).focus
            expected_focus = render_focus_section(draft)
            diff_path = write_focus_diff(before_focus, expected_focus, proposal_id)
            backup = write_backup(journal, proposal_id)
            candidate_post_hash = hash_bytes(candidate.encode("utf-8"))
            state["status"] = "applying"
            state["processorAt"] = now_iso()
            state["journalPreApplyHash"] = current_pre_hash
            state["journalExistedAtApply"] = snapshot["exists"]
            state["candidatePostHash"] = candidate_post_hash
            state["candidateFocusHash"] = hash_text(expected_focus)
            state["diffPath"] = str(diff_path)
            state["backupPath"] = str(backup) if backup else None
            write_json_atomic(path, state)

            latest = capture_journal_snapshot(date_str)
            if (
                latest["exists"] != snapshot["exists"]
                or latest["journalHash"] != snapshot["journalHash"]
                or latest["focusHash"] != snapshot["focusHash"]
            ):
                mark_terminal(
                    path,
                    state,
                    "stale",
                    "journal_changed_immediately_before_apply",
                    pre_hash=latest["journalHash"],
                )
                send_failure_and_record(path, state, "日记在写入前再次发生变化", "先核对现有日记，再重新发起")
                return 0

            atomic_write_text(journal, candidate)
            state = read_json(path)
            finalize_applied(path, state, journal, draft)
            return 0
        except (JournalFormatError, ProposalContractError, OSError, UnicodeError, ValueError) as exc:
            state = read_json(path)
            if state.get("status") != "applied":
                mark_terminal(path, state, "failed", str(exc), pre_hash=current_pre_hash)
                send_failure_and_record(path, state, f"文件校验或写入失败：{exc}", "检查模板或运行日志后重试")
            return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("pending_path", type=Path)
    args = parser.parse_args()

    path = args.pending_path
    if not path.exists():
        return 0

    state = read_json(path)
    status = state.get("status")
    if status in {"confirmed", "applying", "applied"}:
        return process_confirmed(path, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
