#!/usr/bin/env python3
"""Morning & Evening Feishu Interactive Card Pusher.

Pushes the Morning Focus Coach interactive card to Feishu using OpenClaw's
`openclaw message send --channel feishu --presentation <json>` CLI.
Supports:
- `--mode morning` (08:00 wake-up card)
- `--mode evening` (21:30 evening preview card to unload the brain before sleep)
- `--dry-run` (prints the exact command and presentation JSON without sending)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.engine import MorningCoachEngine  # noqa: E402
from core.cards import build_proposal_card  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Push Morning Focus Coach card to Feishu")
    parser.add_argument("--mode", choices=["morning", "evening"], default="morning")
    parser.add_argument("--target", default=None, help="Feishu open_id or chat_id override")
    parser.add_argument("--dry-run", action="store_true", help="Print payload without calling openclaw CLI")
    args = parser.parse_args()

    engine = MorningCoachEngine()
    now = engine.current_time()
    if args.mode == "evening":
        target_date = (now.date() + dt.timedelta(days=1)).isoformat()
    else:
        target_date = engine.today_str()

    state = engine.load_or_create_daily_state(target_date)
    card_payload = build_proposal_card(
        state,
        user_name=engine.user_name,
        identity_statement=engine.identity_statement,
        is_afternoon_late=(args.mode == "morning" and now.hour >= 12),
    )
    if args.mode == "evening":
        card_payload["presentation"]["title"] = f"🌙 晚间预演｜把明天 ({target_date}) 的三件事装进系统，安心入睡"
        card_payload["text"] = (
            f"🌙 **晚安预演，{engine.user_name}！睡前把明天的重心装进系统，给大脑降温、今晚踏实好眠。**\n\n"
            + card_payload["text"]
        )
        card_payload["presentation"]["blocks"][0]["text"] = card_payload["text"]

    delivery_cfg = engine.config.get("delivery", {})
    channel = str(delivery_cfg.get("primaryChannel") or "feishu")
    target = str(args.target or delivery_cfg.get("primaryTarget") or "").strip()

    cmd = [
        "openclaw",
        "message",
        "send",
        "--channel",
        channel,
        "--target",
        target or "user:CONFIGURE_PRIMARY_TARGET",
        "--message",
        card_payload["text"],
        "--presentation",
        json.dumps(card_payload["presentation"], ensure_ascii=False),
    ]
    if args.dry_run or not target:
        print(
            json.dumps(
                {
                    "dryRun": True,
                    "mode": args.mode,
                    "targetDate": target_date,
                    "channel": channel,
                    "target": target or "UNCONFIGURED",
                    "presentation": card_payload["presentation"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        print(f"Feishu card push failed: {proc.stderr}", file=sys.stderr)
        return proc.returncode
    print(proc.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
