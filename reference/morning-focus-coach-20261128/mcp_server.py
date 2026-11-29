#!/usr/bin/env python3
"""Zero-dependency Stdio MCP Server for Morning Focus Coach.

Allows Codex, Claude Code, Cursor, Hermes, and OpenClaw bundle loaders to call
`morning_coach` as a standard Model Context Protocol (MCP) tool.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.cli import execute_rpc  # noqa: E402
from __init__ import MORNING_COACH_TOOL_SCHEMA  # noqa: E402


def handle_mcp_request(req: dict[str, Any]) -> dict[str, Any] | None:
    method = req.get("method")
    req_id = req.get("id")

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "morning-focus-coach", "version": "1.0.0"},
            },
        }
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": MORNING_COACH_TOOL_SCHEMA["name"],
                        "description": MORNING_COACH_TOOL_SCHEMA["description"],
                        "inputSchema": MORNING_COACH_TOOL_SCHEMA["parameters"],
                    }
                ]
            },
        }
    if method == "tools/call":
        params = req.get("params") or {}
        args = params.get("arguments") or {}
        res = execute_rpc(args)
        text_out = res.get("text") or json.dumps(res, ensure_ascii=False, indent=2)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": text_out}],
                "isError": not bool(res.get("ok", True)),
            },
        }
    if req_id is not None:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    return None


def main() -> int:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle_mcp_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
