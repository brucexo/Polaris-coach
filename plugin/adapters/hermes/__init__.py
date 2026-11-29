"""Hermes Agent thin adapter for Polaris-coach.

All business rules, state lookup, prompt injection, and evidence validation live
exclusively in ``plugin/normalizer.py``. This adapter is a <90-line plug that
bridges Hermes Agent's ``pre_llm_call`` / ``post_llm_call`` hooks and
``polaris_morning_commit`` tool to ``normalizer.py`` in-process.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

CORE_PATH = Path(__file__).resolve().parents[2] / "normalizer.py"
_SPEC = importlib.util.spec_from_file_location("polaris_core_normalizer", CORE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
CORE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(CORE)

COMMIT_TOOL_SCHEMA: dict[str, Any] = {
    "name": "polaris_morning_commit",
    "description": "Submit or confirm morning 3-task draft operations to the Polaris-coach deterministic normalizer.",
    "parameters": {
        "type": "object",
        "properties": {
            "intent": {
                "type": "string",
                "enum": ["update", "clarify", "unrelated", "finalize"],
            },
            "replyKind": {
                "type": "string",
                "enum": [
                    "draft_update",
                    "needs_input",
                    "clarification",
                    "normal_chat",
                    "shadow_finalized",
                    "safe_write_requested",
                ],
            },
            "operations": {"type": "array", "items": {"type": "object"}},
            "draftHash": {"type": "string"},
            "clarificationQuestion": {"type": "string"},
            "userPrompt": {"type": "string"},
            "visibleText": {"type": "string"},
        },
        "required": ["intent", "replyKind", "userPrompt"],
    },
}


def register(ctx: Any, config: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = dict(config or getattr(ctx, "config", {}) or {})
    mode = str(cfg.get("mode") or "shadow")

    def on_pre_llm_call(event_data: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any] | None:
        payload = dict(event_data or kwargs)
        prepared = CORE.prepare_turn(
            {
                **cfg,
                "mode": mode,
                "sessionKey": payload.get("session_id") or payload.get("sessionKey") or "",
                "senderId": payload.get("user_id") or payload.get("senderId") or "",
                "turnId": payload.get("turn_id") or payload.get("runId") or "hermes-turn",
                "prompt": payload.get("prompt") or payload.get("userPrompt") or "",
                "trigger": payload.get("trigger") or "user",
            }
        )
        if not prepared.get("active") or not prepared.get("injectAllowed"):
            return None
        return {"prependContext": prepared["prependContext"], "prepared": prepared}

    def on_post_llm_call(event_data: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any] | None:
        payload = dict(event_data or kwargs)
        assistant_text = str(payload.get("assistant_response") or payload.get("assistantText") or "")
        if "MORNING_V2_CONTRACT" not in assistant_text:
            return None
        return CORE.dispatch_request(
            {
                **cfg,
                "action": "process",
                "statePath": payload.get("statePath")
                or CORE.resolve_active_state_path(cfg.get("stateRoot"), mode=mode)[0],
                "userPrompt": payload.get("userPrompt") or payload.get("prompt") or "",
                "assistantText": assistant_text,
                "senderId": payload.get("user_id") or payload.get("senderId") or cfg.get("expectedSenderId") or "",
                "senderIsOwner": True,
                "turnId": payload.get("turn_id") or payload.get("turnId") or "hermes-turn",
                "runId": payload.get("turn_id") or payload.get("runId") or "hermes-turn",
                "commit": True,
            }
        )

    def handle_commit_tool(args: dict[str, Any], context: Any = None) -> str:
        result = CORE.commit_tool_call(
            {
                **cfg,
                "mode": mode,
                "userPrompt": args.get("userPrompt") or "",
                "visibleText": args.get("visibleText") or "",
                "contract": {
                    "intent": args.get("intent"),
                    "replyKind": args.get("replyKind"),
                    "operations": args.get("operations") or [],
                    **(
                        {"draftHash": args["draftHash"]}
                        if args.get("draftHash")
                        else {}
                    ),
                    **(
                        {"clarificationQuestion": args["clarificationQuestion"]}
                        if args.get("clarificationQuestion")
                        else {}
                    ),
                },
            }
        )
        return json.dumps(result, ensure_ascii=False)

    if hasattr(ctx, "register_hook"):
        ctx.register_hook("pre_llm_call", on_pre_llm_call)
        ctx.register_hook("post_llm_call", on_post_llm_call)
    if hasattr(ctx, "register_tool"):
        try:
            ctx.register_tool(COMMIT_TOOL_SCHEMA, handle_commit_tool)
        except TypeError:
            ctx.register_tool(
                name=COMMIT_TOOL_SCHEMA["name"],
                schema=COMMIT_TOOL_SCHEMA["parameters"],
                handler=handle_commit_tool,
                description=COMMIT_TOOL_SCHEMA["description"],
            )

    return {
        "pre_llm_call": on_pre_llm_call,
        "post_llm_call": on_post_llm_call,
        "polaris_morning_commit": handle_commit_tool,
    }
