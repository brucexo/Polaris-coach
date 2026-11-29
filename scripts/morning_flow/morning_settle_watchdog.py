#!/usr/bin/env python3
"""晨报收拢看护（2026-09-12 新增）

背景：90秒收拢计时器由 hook-adapter.mjs 的 setTimeout 实现，存于网关进程内存。
网关重启/进程冻结/钩子异常都会让计时器静默丢失，状态卡在 draft_ready，晨报流程断链。

本脚本为 cron 看护：每分钟扫描当天状态文件（2026-10-12 桥修复七轮：当天无/不
激活时回看昨天，48h 窗口），发现 draft_ready 且 debounceUntil
已过期 30 秒以上，就以钩子同款调用约定（MORNING_V2_SETTLE 系统事件 → normalizer.py）
补跑收拢，并发送收拢通知。幂等：flock 防并发；状态不符则静默退出。
"""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _paths import openclaw_workspace, resolve_plugin_dir  # noqa: E402

WORKSPACE = openclaw_workspace()
STATE_DIR = WORKSPACE / "state" / "morning"
NORMALIZER = Path(resolve_plugin_dir()) / "normalizer.py"
LOCK = STATE_DIR / ".settle-watchdog.lock"
GRACE_SECONDS = 30          # 过期后再等30秒才补（防与钩子计时器赛跑）
TZ = dt.timezone(dt.timedelta(hours=8))


def now_shanghai() -> dt.datetime:
    return dt.datetime.now(TZ)


def parse_ts(value: str) -> dt.datetime | None:
    if not value:
        return None
    try:
        d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=TZ)
        return d.astimezone(TZ)
    except ValueError:
        return None


def today_state_path() -> Path:
    return STATE_DIR / f"{now_shanghai():%Y-%m-%d}-morning.json"


# [2026-10-12 桥修复七轮] 零点翻页盲区：与 hook-adapter.mjs statePathFor 的
# 回看兜底同口径。今天文件不存在或不激活时回看昨天（48 小时窗口=今天+昨天
# 两个日期位，避免翻到老账），跨零点后昨晚武装的 draft_ready 不再看护失明；
# 激活判定与钩子 loadActiveState 一致（kind=morning、live 形态、status
# 非终态）。全无激活时维持今天路径（旧行为，下游按无状态静默退出）。
ACTIVE_STATUSES = {"awaiting_user", "collecting", "draft_ready", "awaiting_final_confirmation"}
LOOKBACK_DAYS = 1  # 48 小时窗口 = 今天 + 昨天两个日期位


def is_active_morning_v2(state: dict | None) -> bool:
    if not isinstance(state, dict):
        return False
    if state.get("kind") != "morning":
        return False
    pilot = state.get("v2Pilot")
    pilot = pilot if isinstance(pilot, dict) else {}
    live = (
        state.get("mode") == "live"
        or state.get("replyOwner") == "main_agent_v2"
        or pilot.get("mode") == "live"
    )
    return bool(live) and state.get("status") in ACTIVE_STATUSES


def resolve_state_path() -> Path:
    today = today_state_path()
    if is_active_morning_v2(load_state(today)):
        return today
    yesterday = STATE_DIR / f"{now_shanghai() - dt.timedelta(days=LOOKBACK_DAYS):%Y-%m-%d}-morning.json"
    if is_active_morning_v2(load_state(yesterday)):
        return yesterday
    return today


def load_state(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def build_settle_request(state: dict, state_path: Path) -> dict:
    proposal_id = str(state.get("proposalId") or "")
    revision = int(state.get("stateRevision") or 0)
    turn_id = f"debounce-settle-watchdog-{dt.datetime.now(TZ).timestamp():.0f}"
    draft = state.get("workingDraft") or {}

    def line(slot: str, label: str) -> str:
        v = draft.get(slot)
        if slot == "p3" and isinstance(v, dict) and v.get("mode") == "buffer":
            return f"{label} 不安排（留缓冲）"
        task = v if isinstance(v, str) else (v or {}).get("task", "") if isinstance(v, dict) else ""
        return f"{label} {task}" if task else ""

    visible_lines = [
        "⏰ 90秒到了，系统已收拢。",
        "",
        line("frog", "🐸"),
        line("p2", "🥈"),
        line("p3", "🥉"),
        "",
        '请确认今天就按这版执行，没有问题请回复"确认定稿"。',
        "",
        "📊 流程｜✅生成〔⚙️morning_delivery.py〕→ ✅选择〔🤖Main Agent→⚙️hook-adapter.mjs→⚙️normalizer.py〕→ ✅收拢〔⚙️看护补跑→⚙️normalizer.py冻结〕→ ⬜确认（等你）→ ⬜写入 → ⬜完成",
    ]
    visible = "\n".join(visible_lines)
    contract = {
        "schemaVersion": 1,
        "proposalId": proposal_id,
        "baseRevision": revision,
        "turnId": turn_id,
        "intent": "settle",
        "replyKind": "final_confirmation",
        "operations": [],
    }
    return {
        "statePath": str(state_path),
        "userPrompt": f"MORNING_V2_SETTLE proposalId={proposal_id} revision={revision}",
        "assistantText": visible + f"\n<!-- MORNING_V2_CONTRACT\n{json.dumps(contract, ensure_ascii=False)}\n-->",
        "senderId": "system-debounce",
        "senderIsOwner": False,
        "trigger": "system",
        "runId": turn_id,
        "turnId": turn_id,
        "now": dt.datetime.now(dt.timezone.utc).isoformat(),
        "workspaceDir": str(WORKSPACE),
        "commit": True,
    }


def send_notice(state_path: Path, state_after: dict) -> None:
    draft = state_after.get("draftFinal") or state_after.get("workingDraft") or {}
    lines = []
    for slot, label in (("frog", "🐸"), ("p2", "🥈"), ("p3", "🥉")):
        v = draft.get(slot)
        if not v:
            continue
        if slot == "p3":
            text = "不安排（留缓冲）" if isinstance(v, dict) and v.get("mode") == "buffer" else (v.get("task") if isinstance(v, dict) else v)
        else:
            text = v.get("task") if isinstance(v, dict) else v
        if text:
            lines.append(f"{label} {text}")
    msg = "\n".join([
        "⏰ 90秒到了，系统已收拢。（看护补跑）",
        "",
        "请确认今天就按这版执行：",
        *lines,
        "",
        '没有问题请回复"确认定稿"',
    ])
    try:
        sys.path.insert(0, str(SCRIPT_DIR))
        from morning_delivery import send_or_queue
        result = send_or_queue(state_path, msg, "晨间收拢通知-看护补跑")
        ok = bool(result.get("ok"))
        print(f"watchdog: 通知投递 {'成功' if ok else '失败: ' + json.dumps(result, ensure_ascii=False)[:200]}")
    except Exception as exc:
        print(f"watchdog: 通知投递异常: {exc}", file=sys.stderr)


def main() -> int:
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "w") as lock_fp:
        try:
            fcntl.flock(lock_fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0  # 上一轮还在跑，让位
        state_path = resolve_state_path()
        state = load_state(state_path)
        if not state:
            return 0
        if state.get("status") != "draft_ready":
            return 0
        deadline = parse_ts(state.get("debounceUntil") or "")
        if deadline is None:
            return 0
        if (now_shanghai() - deadline).total_seconds() < GRACE_SECONDS:
            return 0  # 还没到点或刚到点，给钩子计时器留时间

        request = build_settle_request(state, state_path)
        try:
            proc = subprocess.run(
                ["python3", str(NORMALIZER), "--input", "-"],
                input=json.dumps(request, ensure_ascii=False).encode("utf-8"),
                capture_output=True,
                timeout=15,
            )
        except subprocess.TimeoutExpired:
            print("watchdog: normalizer timeout", file=sys.stderr)
            return 1
        if proc.returncode != 0:
            print(f"watchdog: normalizer exited {proc.returncode}: {proc.stderr.decode()[:300]}", file=sys.stderr)
            return 1
        try:
            result = json.loads(proc.stdout.decode("utf-8"))
        except json.JSONDecodeError:
            print("watchdog: normalizer returned invalid JSON", file=sys.stderr)
            return 1
        if (result.get("decision") or {}).get("action") != "continue":
            return 0  # 状态已变（比如用户已确认/钩子先补了），静默退出
        state_after = result.get("stateAfter") or {}
        print(f"watchdog: settled {state.get('proposalId')} at {now_shanghai():%H:%M:%S}, status={state_after.get('status')}")
        send_notice(state_path, state_after)
        return 0


if __name__ == "__main__":
    sys.exit(main())
