#!/usr/bin/env python3
"""晨间 V2 · 90 秒收拢到点触发器（脱离网关进程）。

背景（2026-11-02 实锤）：钩子在网关插件宿主里 setTimeout(90s) 武装的收拢
计时器到点不触发（13:03:11 武装、13:04:41 到点无声无息，靠 13:05:31 用户
下一条消息触发的恢复路径才补齐收拢），用户从没准点收到过 ⏰ 收拢通知。

修法：钩子每次把状态推进到 draft_ready 时，除内存计时器外再 spawn 本脚本
（detached）。本脚本睡到 state.debounceUntil，重新读状态确认仍是同一个
收拢窗口后，按 performSystemSettle 同构的请求直接调 normalizer.process_request
提交 settle；成功后经 send_or_queue 发 ⏰ 收拢通知（与 JS 版同文案同管线）。

双触发竞态安全：JS 内存计时器与本脚本若同时到点，normalizer 的状态锁保证
只有一方提交成功；失败方 decision != continue，不发通知、不重复轰炸。
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

FLOW_DIR = str(Path(__file__).resolve().parent)
sys.path.insert(0, FLOW_DIR)

from _paths import resolve_plugin_dir  # noqa: E402

# 验收员目录自动查找（旧的 experiments/ 路径在现场已不存在）：见 _paths.py
PLUGIN_DIR = resolve_plugin_dir()
sys.path.insert(0, PLUGIN_DIR)

from normalizer import process_request  # noqa: E402
from morning_delivery import send_or_queue  # noqa: E402

PROCESS_BAR = (
    "📊 流程｜✅生成〔⚙️morning_delivery.py〕→ ✅选择〔🤖Main Agent→⚙️hook-adapter.mjs→⚙️normalizer.py〕"
    "→ ✅收拢〔⚙️hook-adapter.mjs计时→⚙️normalizer.py冻结〕→ ⬜确认（等你）→ ⬜写入〔⚙️morning_pending_processor.py〕→ ⬜完成"
)


def read_json(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def epoch_ms(iso: str) -> float:
    text = str(iso).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text).timestamp() * 1000.0


def slot_task(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return str(value.get("task") or "")
    return ""


def settle_visible(draft: dict) -> str:
    lines = ["⏰ 90秒到了，系统已收拢。"]
    frog = slot_task(draft.get("frog"))
    if frog:
        lines.append(f"🐸 {frog}")
    p2 = slot_task(draft.get("p2"))
    if p2:
        lines.append(f"🥈 {p2}")
    p3 = draft.get("p3")
    if isinstance(p3, dict) and p3.get("mode") == "buffer":
        lines.append("🥉 不安排（留缓冲）")
    else:
        p3_task = slot_task(p3)
        if p3_task:
            lines.append(f"🥉 {p3_task}")
    lines.append('请确认今天就按这版执行，没有问题请回复"确认定稿"。')
    lines.append(PROCESS_BAR)
    return "\n".join(lines)


def notice_message(draft_final: dict) -> str:
    lines = ["⏰ 90秒到了，系统已收拢。", "", "请确认今天就按这版执行："]
    frog = slot_task(draft_final.get("frog"))
    if frog:
        lines.append(f"🐸 {frog}")
    p2 = slot_task(draft_final.get("p2"))
    if p2:
        lines.append(f"🥈 {p2}")
    p3 = draft_final.get("p3")
    if isinstance(p3, dict):
        text = "不排第三件，留缓冲" if p3.get("mode") == "buffer" else slot_task(p3)
    else:
        text = slot_task(p3)
    if text:
        lines.append(f"🥉 {text}")
    lines.extend(["", '没有问题请回复"确认定稿"', "", PROCESS_BAR])
    return "\n".join(lines)


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    no_send = "--no-send" in sys.argv[1:]
    if not args:
        print("usage: morning_settle_timer.py <statePath> [--no-send]", file=sys.stderr)
        return 2
    state_path = Path(args[0]).expanduser().resolve()

    state = read_json(state_path)
    if state.get("status") != "draft_ready":
        return 0  # 已收拢/已变更，无事可做
    debounce_until = state.get("debounceUntil")
    if not debounce_until:
        return 0
    deadline_ms = epoch_ms(debounce_until)

    remain_s = (deadline_ms - time.time() * 1000.0) / 1000.0
    if remain_s > 0:
        time.sleep(min(remain_s, 3600.0))

    state = read_json(state_path)  # 睡醒后重读：窗口可能已被重置/收拢
    if state.get("status") != "draft_ready":
        return 0
    debounce_now = state.get("debounceUntil")
    if not debounce_now or epoch_ms(debounce_now) != deadline_ms:
        return 0  # 新的收拢窗口：会有新的计时器进程负责
    proposal_id = str(state.get("proposalId") or "")
    revision = int(state.get("stateRevision") or 0)
    if not proposal_id or not revision:
        return 0

    turn_id = f"debounce-settle-{int(time.time() * 1000)}"
    visible = settle_visible(state.get("workingDraft") or {})
    contract = {
        "schemaVersion": 1,
        "proposalId": proposal_id,
        "baseRevision": revision,
        "turnId": turn_id,
        "intent": "settle",
        "replyKind": "final_confirmation",
        "operations": [],
    }
    assistant_text = visible + "\n<!-- MORNING_V2_CONTRACT\n" + json.dumps(contract, ensure_ascii=False) + "\n-->"
    request = {
        "statePath": str(state_path),
        "userPrompt": f"MORNING_V2_SETTLE proposalId={proposal_id} revision={revision}",
        "assistantText": assistant_text,
        "senderId": "system-debounce",
        "senderIsOwner": False,
        "trigger": "system",
        "runId": turn_id,
        "turnId": turn_id,
        "now": datetime.now(timezone.utc).isoformat(),
        "workspaceDir": FLOW_DIR,
        "commit": True,
    }
    result = process_request(request)
    if not isinstance(result, dict) or not isinstance(result.get("decision"), dict):
        return 1
    if result["decision"].get("action") != "continue":
        return 0  # 竞态落败或状态已变：不发通知，保持真实
    if no_send:
        return 0
    state_after = result.get("stateAfter") or {}
    draft_final = state_after.get("draftFinal") or state_after.get("workingDraft") or {}
    send_or_queue(state_path, notice_message(draft_final), "晨间收拢通知")
    return 0


if __name__ == "__main__":
    sys.exit(main())
