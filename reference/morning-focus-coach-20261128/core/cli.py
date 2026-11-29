#!/usr/bin/env python3
"""Command-line and JSON RPC entrypoint for Morning Focus Coach.

Used by:
- OpenClaw plugin hooks & tools (`plugin/hook-adapter.mjs`)
- Hermes native plugin (`__init__.py`)
- Codex native plugin / MCP server (`mcp_server.py`)
- Cron morning/eveningFeishu card push (`scripts/feishu_push.py`)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.engine import MorningCoachEngine  # noqa: E402
from core.cards import (  # noqa: E402
    build_onboarding_card,
    build_pivot_menu_card,
    build_proposal_card,
    build_written_card,
)


def handle_quick_command(
    engine: MorningCoachEngine,
    command_str: str,
    date_str: str | None = None,
) -> dict[str, Any]:
    """Handle Feishu interactive card button commands (`morning:...`) in <10ms without an LLM turn."""
    raw = str(command_str or "").strip()
    if raw in ("/morning-init", "morning:init", "morning:init:start"):
        st = engine.handle_onboarding_action("start")
        card = build_onboarding_card(st, engine.user_name)
        return {"ok": True, "handled": True, "kind": "onboarding", "state": st, **card}

    if raw.startswith("morning:init:"):
        parts = raw.split(":")
        sub = parts[2] if len(parts) > 2 else "start"
        val = parts[3] if len(parts) > 3 else ""
        st = engine.handle_onboarding_action(sub, val)
        card = build_onboarding_card(st, engine.user_name)
        return {"ok": True, "handled": True, "kind": "onboarding", "state": st, **card}

    if raw in ("/morning", "morning:card"):
        state = engine.load_or_create_daily_state(date_str)
        is_late = engine.current_time().hour >= int(
            engine.config.get("schedule", {}).get("halfDayCutoffHour", 12)
        )
        card = build_proposal_card(state, engine.user_name, engine.identity_statement, is_late)
        return {"ok": True, "handled": True, "kind": "proposal_card", "state": state, **card}

    if raw.startswith("morning:pick:"):
        parts = raw.split(":")
        if len(parts) >= 4:
            slot, code = parts[2], parts[3]
            state = engine.pick_option(slot, code, date_str)
            is_late = engine.current_time().hour >= int(
                engine.config.get("schedule", {}).get("halfDayCutoffHour", 12)
            )
            card = build_proposal_card(state, engine.user_name, engine.identity_statement, is_late)
            return {"ok": True, "handled": True, "kind": "picked", "state": state, **card}

    if raw in ("morning:confirm", "/morning-confirm"):
        res = engine.write_journal(date_str=date_str)
        if not res.get("ok"):
            return {
                "ok": False,
                "handled": True,
                "kind": "max_amends",
                "text": res.get("message", ""),
                "presentation": {
                    "title": "🌿 今日修改次数已达上限",
                    "tone": "warning",
                    "blocks": [{"type": "text", "text": res.get("message", "")}],
                },
            }
        card = build_written_card(res, engine.user_name, engine.identity_statement)
        return {"ok": True, "handled": True, "kind": "confirmed_write", "writeResult": res, **card}

    if raw in ("morning:rescue:halfday", "/morning-halfday"):
        res = engine.activate_half_day_rescue(auto_write=True, date_str=date_str)
        if not res.get("ok"):
            return {"ok": False, "handled": True, "text": res.get("message", "")}
        card = build_written_card(res, engine.user_name, engine.identity_statement)
        return {"ok": True, "handled": True, "kind": "half_day_rescue", "writeResult": res, **card}

    if raw in ("morning:pivot:menu", "/morning-pivot"):
        state = engine.load_or_create_daily_state(date_str)
        card = build_pivot_menu_card(state, engine.user_name)
        return {"ok": True, "handled": True, "kind": "pivot_menu", "state": state, **card}

    if raw.startswith("morning:pivot:"):
        kind = raw.split(":")[2]
        res = engine.mid_day_pivot(pivot_kind=kind, date_str=date_str)
        if not res.get("ok"):
            return {
                "ok": False,
                "handled": True,
                "kind": "max_amends",
                "text": res.get("message", ""),
                "presentation": {
                    "title": "🌿 今日换挡次数已达上限",
                    "tone": "warning",
                    "blocks": [{"type": "text", "text": res.get("message", "")}],
                },
            }
        card = build_written_card(res, engine.user_name, engine.identity_statement)
        return {"ok": True, "handled": True, "kind": f"pivot_{kind}", "writeResult": res, **card}

    if raw.startswith("morning:noise:"):
        category = raw.split(":")[2]
        res = engine.record_noise(category)
        state = engine.load_or_create_daily_state(date_str)
        card = build_pivot_menu_card(state, engine.user_name)
        card["text"] = f"✅ **{res['coachTip']}**\n\n---\n" + card["text"]
        card["presentation"]["blocks"].insert(0, {"type": "text", "text": f"✅ **{res['coachTip']}**"})
        return {"ok": True, "handled": True, "kind": "noise_recorded", "noiseResult": res, **card}

    return {"ok": True, "handled": False}


def execute_rpc(payload: dict[str, Any]) -> dict[str, Any]:
    engine = MorningCoachEngine(
        workspace_dir=payload.get("workspaceDir"),
        config_path=payload.get("configPath"),
        now_iso=payload.get("nowIso"),
    )
    action = str(payload.get("action") or "").strip()
    date_str = payload.get("date")

    if action == "quick_command":
        return handle_quick_command(engine, str(payload.get("command") or ""), date_str)
    if action == "context":
        return {"ok": True, **engine.get_context(date_str)}
    if action == "north_star":
        return {"ok": True, "banner": engine.get_north_star_banner(date_str)}
    if action == "card":
        return handle_quick_command(engine, "morning:card", date_str)
    if action == "pick":
        state = engine.pick_option(
            slot=str(payload.get("slot") or "frog"),
            code=str(payload.get("choice") or "A"),
            date_str=date_str,
        )
        card = build_proposal_card(state, engine.user_name, engine.identity_statement)
        return {"ok": True, "state": state, **card}
    if action == "update_slot":
        state = engine.update_slot_custom(
            slot=str(payload.get("slot") or "frog"),
            task=str(payload.get("task") or ""),
            goal_tag=str(payload.get("goalTag") or ""),
            done_criteria=str(payload.get("doneCriteria") or ""),
            benefit_note=str(payload.get("benefitNote") or ""),
            date_str=date_str,
        )
        card = build_proposal_card(state, engine.user_name, engine.identity_statement)
        return {"ok": True, "state": state, **card}
    if action == "confirm" or action == "write":
        res = engine.write_journal(
            date_str=date_str,
            pivot_reason=payload.get("pivotReason"),
            dry_run=bool(payload.get("dryRun")),
        )
        if res.get("ok"):
            card = build_written_card(res, engine.user_name, engine.identity_statement)
            return {**res, **card}
        return res
    if action == "half_day_rescue":
        res = engine.activate_half_day_rescue(
            mini_done_criteria=payload.get("doneCriteria"),
            auto_write=payload.get("autoWrite", True),
            date_str=date_str,
        )
        if res.get("ok") and res.get("focusMarkdown"):
            card = build_written_card(res, engine.user_name, engine.identity_statement)
            return {**res, **card}
        return res
    if action == "pivot":
        res = engine.mid_day_pivot(
            pivot_kind=str(payload.get("pivotKind") or "downgrade"),
            slot=str(payload.get("slot") or "frog"),
            new_task=payload.get("task"),
            new_done_criteria=payload.get("doneCriteria"),
            reason=str(payload.get("reason") or ""),
            date_str=date_str,
        )
        if res.get("ok"):
            card = build_written_card(res, engine.user_name, engine.identity_statement)
            return {**res, **card}
        return res
    if action == "append_note" or action == "note":
        return engine.append_note(str(payload.get("text") or ""), date_str=date_str)
    if action == "capture_task":
        return engine.capture_task(
            task=str(payload.get("task") or ""),
            goal_tag=str(payload.get("goalTag") or ""),
            done_criteria=str(payload.get("doneCriteria") or ""),
            target_file=str(payload.get("targetFile") or "BACKLOG.md"),
        )
    if action == "record_noise":
        return engine.record_noise(
            category=str(payload.get("category") or "perfectionism"),
            note=str(payload.get("note") or ""),
        )
    if action == "save_goals":
        return engine.save_custom_goals(
            goals_markdown=str(payload.get("goalsMarkdown") or ""),
            methodology=str(payload.get("methodology") or "dual_flywheel"),
        )
    return {"ok": False, "error": f"Unknown action: {action}"}


def main() -> int:
    parser = argparse.ArgumentParser(description="Morning Focus Coach CLI & JSON RPC")
    parser.add_argument("--rpc", action="store_true", help="Read JSON request from stdin and print JSON response")
    parser.add_argument("--workspace", default=None, help="Workspace directory")
    sub = parser.add_subparsers(dest="subcommand")

    sub.add_parser("context", help="Get goals, recent 3-day journals, and noise profile")
    sub.add_parser("card", help="Render today's Feishu interactive proposal card")
    sub.add_parser("north-star", help="Print today's North Star prompt banner")
    sub.add_parser("confirm", help="Confirm and safely write today's focus to journal")
    sub.add_parser("half-day", help="Activate half-day rescue mode (1 mini-frog)")

    p_cmd = sub.add_parser("command", help="Execute a quick button command (morning:...)")
    p_cmd.add_argument("cmd", help="Command string such as morning:pick:frog:A")

    p_note = sub.add_parser("note", help="Append a supplementary note to today's journal")
    p_note.add_argument("text", help="Note content")

    p_cap = sub.add_parser("capture", help="Capture a task with 3-element validation")
    p_cap.add_argument("--task", required=True)
    p_cap.add_argument("--goal", default="")
    p_cap.add_argument("--criteria", default="")

    args = parser.parse_args()
    if args.rpc:
        req = json.load(sys.stdin)
        res = execute_rpc(req)
        json.dump(res, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0

    base_payload: dict[str, Any] = {}
    if args.workspace:
        base_payload["workspaceDir"] = args.workspace

    if args.subcommand == "context":
        res = execute_rpc({**base_payload, "action": "context"})
    elif args.subcommand == "card":
        res = execute_rpc({**base_payload, "action": "card"})
    elif args.subcommand == "north-star":
        res = execute_rpc({**base_payload, "action": "north_star"})
    elif args.subcommand == "confirm":
        res = execute_rpc({**base_payload, "action": "confirm"})
    elif args.subcommand == "half-day":
        res = execute_rpc({**base_payload, "action": "half_day_rescue"})
    elif args.subcommand == "command":
        res = execute_rpc({**base_payload, "action": "quick_command", "command": args.cmd})
    elif args.subcommand == "note":
        res = execute_rpc({**base_payload, "action": "append_note", "text": args.text})
    elif args.subcommand == "capture":
        res = execute_rpc({
            **base_payload,
            "action": "capture_task",
            "task": args.task,
            "goalTag": args.goal,
            "doneCriteria": args.criteria,
        })
    else:
        res = execute_rpc({**base_payload, "action": "card"})

    json.dump(res, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
