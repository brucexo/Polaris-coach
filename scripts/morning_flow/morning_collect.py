#!/usr/bin/env python3
"""Generate the morning confirmation message.

Scope is intentionally narrow:
- read yesterday's and the day-before-yesterday's journal
- read the current Planka task summary
- return a confirmation message for Bro

This script never writes the journal and never scans OpenClaw session logs.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _paths import env_or_dotenv, openclaw_workspace  # noqa: E402
from morning_delivery import deliver_pending


WORKSPACE = openclaw_workspace()
ENV_FILE = Path(os.environ.get("OPENCLAW_ENV_FILE", str(WORKSPACE.parent / ".env")))
STATE_DIR = WORKSPACE / "state" / "morning"
V2_LIVE_CONFIG = WORKSPACE / "state" / "morning-main-agent-v2-live.json"
MODEL = "glm-5-turbo"
API_URL = "https://open.bigmodel.cn/api/coding/paas/v4/chat/completions"
LLM_READ_TIMEOUT_SECONDS = 180


def read_text(path: Path, fallback: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return fallback


def read_env_secret(name: str) -> str:
    value = os.environ.get(name)
    if value:
        return value
    if ENV_FILE.exists():
        for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            if key.strip() == name:
                return val.strip().strip('"').strip("'")
    return ""


def owner_name() -> str:
    """对主人的称呼：$MORNING_OWNER_NAME，默认「主人」（不写死任何真实姓名）。"""
    return env_or_dotenv("MORNING_OWNER_NAME", "主人")


def goals_file() -> Path:
    """GOALS.md 位置：$POLARIS_GOALS_FILE > 工作区根/GOALS.md（初始化问卷的默认写入位置）。"""
    explicit = os.environ.get("POLARIS_GOALS_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return WORKSPACE / "GOALS.md"


def goals_prompt_blocks(goals_md: str) -> tuple[str, str]:
    """把 GOALS.md 变成出题提示词的两个片段：材料块 + 筛选规则。

    有目标：硬性要求三件事必须挂靠目标，并在 reason 里说明挂靠关系；
    无目标：明确告诉模型「目标尺子尚未建立」，按原有逻辑出题，不假装有目标。
    """
    text = goals_md.strip()
    if not text:
        return (
            "【本阶段核心目标（GOALS.md）】\n（尚未初始化：目标尺子还没建立。按日记与看板出题，不要编造目标。）\n",
            "9. 目标尺子尚未建立（用户还没做初始化）：按日记与看板出题即可，不要编造目标。",
        )
    # 只取「核心目标」与「高杠杆动作」两段，避免把整份档案塞进提示词
    section = re.search(r"## 🚀 本阶段核心目标(.*?)(?:\n## |\Z)", text, re.S)
    action = re.search(r"## 🎯 每日高杠杆动作(.*?)(?:\n## |\Z)", text, re.S)
    distilled = "".join(
        part
        for part in (
            "## 本阶段核心目标" + section.group(1) if section else "",
            "## 每日高杠杆动作" + action.group(1) if action else "",
        )
    ).strip() or text[:1500]
    return (
        f"【本阶段核心目标与每日高杠杆动作（GOALS.md，出题的唯一尺子）】\n{distilled}\n",
        "9. 目标挂钩铁律（最高优先级，高于日记与看板）：第一件（青蛙）的每个选项都必须直接推进上面的某个核心目标；"
        "第二件优先挂靠目标，第三件可留缓冲。与所有核心目标都无关的事项（哪怕看板上很急）只能出现在第三件或不安排，"
        "并在（注：）里标注「与核心目标无关」。reason 里用一句话说明三件事各自挂靠了哪个目标。",
    )


def now_shanghai() -> dt.datetime:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).replace(microsecond=0)


def load_v2_live_pilot(today: str) -> dict[str, Any] | None:
    env_flag = str(os.environ.get("MORNING_MAIN_AGENT_V2_LIVE") or "").strip().lower()
    if env_flag in {"1", "true", "yes", "live"}:
        return {
            "enabled": True,
            "mode": "live",
            "source": "env:MORNING_MAIN_AGENT_V2_LIVE",
        }

    try:
        config = json.loads(V2_LIVE_CONFIG.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(config, dict) or not config.get("enabled"):
        return None
    enabled_dates = config.get("enabledDates")
    if isinstance(enabled_dates, list) and (
        "all" in {str(item) for item in enabled_dates}
        or today in {str(item) for item in enabled_dates}
    ):
        return {
            "enabled": True,
            "mode": "live",
            "source": str(V2_LIVE_CONFIG),
            **config,
        }
    if str(config.get("date") or "") == today:
        return {
            "enabled": True,
            "mode": "live",
            "source": str(V2_LIVE_CONFIG),
            **config,
        }
    return None


def current_board_tasks() -> str:
    try:
        return subprocess.check_output(
            ["python3", str(WORKSPACE / "scripts/planka_morning_snapshot.py")],
            text=True,
            stderr=subprocess.STDOUT,
            timeout=45,
        )
    except Exception as exc:
        return f"看板当前待办摘要读取失败: {exc}"


def build_prompt() -> str:
    today = dt.datetime.now()
    yesterday = today - dt.timedelta(days=1)
    day_before = today - dt.timedelta(days=2)
    memory_dir = WORKSPACE / "memory"

    yesterday_journal = read_text(
        memory_dir / f"{yesterday:%Y-%m-%d}-journal.md",
        "昨日日记未找到。",
    )
    day_before_journal = read_text(
        memory_dir / f"{day_before:%Y-%m-%d}-journal.md",
        "前天日记未找到。",
    )
    board_tasks = current_board_tasks()
    user_profile = read_text(WORKSPACE / "USER.md", "USER.md 未找到。")
    # [2026-11-29 初始化接线] 目标尺子：GOALS.md 由初始化问卷生成（normalizer 受控写入），
    # 是出题时筛掉噪音的唯一依据。没有它就是「按最近在忙什么出题」，而不是「按最重要的事出题」。
    goals_md = read_text(goals_file(), "")
    goals_block, goals_rule = goals_prompt_blocks(goals_md)

    return f"""
你是{owner_name()}的晨间收敛助手。

你的任务很窄：
1. 读取前天日记和昨日日记，判断连续未推进事项、昨晚留下的明日聚焦、昨天真实偏移。
2. 读取 USER.md 的长期偏好，用来判断优先级。
3. 读取 Planka 看板当前待办摘要，只用于发现今天是否有更紧急/更该看的事项。
4. 给出今天三件事候选，但不能定稿、不能写日记。
5. 每一件给 3 个实质选项（A/B/C），全部是具体任务，不设“其他自定义”位；第 4 档（D）固定为空档，含义是“不安排”，不是任务，不要为 D 编排任何内容。三件之间的候选不得重复：同一个任务只允许出现在一个槽位里（哪怕换了措辞也算重复），禁止跨槽复用来凑数。
6. 选项名铁律：来源是 Planka 卡片就用卡片原名称，来源是昨天/前天日记就引用日记原文，一律一字不改，禁止概括、改写、润色。
7. 每个选项是一个字符串，格式为“任务名（注：一句话说明）”，注里写该任务当前状态、截止日期或特殊情况等关键信息，让{owner_name()}既看到任务也看到任务现状。
8. 第 4 档（D）必须原样输出“不安排”三个字，不加（注：…）后缀，也不要改写成其他说法。
{goals_rule}

请返回纯 JSON：
{{
  "reason": "一句话说明推荐依据",
  "proposal": {{
    "frog": {{"A": "任务名（注：状态说明）", "B": "任务名（注：状态说明）", "C": "任务名（注：状态说明）", "D": "任务名（注：状态说明）"}},
    "p2": {{"A": "任务名（注：状态说明）", "B": "任务名（注：状态说明）", "C": "任务名（注：状态说明）", "D": "任务名（注：状态说明）"}},
    "p3": {{"A": "任务名（注：状态说明）", "B": "任务名（注：状态说明）", "C": "任务名（注：状态说明）", "D": "任务名（注：状态说明）"}}
  }}
}}

不要输出 markdown,不要把 JSON 包进代码块。

输出硬性要求：只输出一个合法 JSON 对象，以 {{ 开头、}} 结尾；所有字符串值内部禁止使用未转义的英文双引号（需要引用时改用中文引号「」）；不要输出任何 JSON 之外的文字、注释或思考过程。

【USER.md 长期偏好】
{user_profile}

{goals_block}
【前天日记】
{day_before_journal}

【昨日日记】
{yesterday_journal}

【Planka 看板当前待办摘要】
{board_tasks}
"""


def extract_journal_focus() -> str:
    """从昨日日记抓「明日聚焦」段（昨晚定的今天三件事），失败通知里给博哥做参考。

    2026-09-04 博哥要求：日记里有、看板上可能没记的安排，失败时要同步可见。
    """
    yesterday = now_shanghai().date() - dt.timedelta(days=1)
    journal = read_text(
        WORKSPACE / "memory" / f"{yesterday:%Y-%m-%d}-journal.md",
        "",
    )
    if "明日聚焦" not in journal:
        return ""
    section = journal[journal.index("明日聚焦"):]
    cut = section.find("\n## ")
    if cut != -1:
        section = section[:cut]
    lines = []
    for raw in section.splitlines():
        line = raw.strip()
        if not line or line.startswith(">"):
            continue
        lines.append(line)
    return "\n".join(lines)[:800]


def build_failure_notice(errors: list[str]) -> str:
    """LLM 收敛失败时的明文通知：说清失败与原因，给日记参考，请博哥自行安排。

    2026-09-04 博哥拍板：兜底模板候选根本没法用——失败就直说，不再伪装成计划。
    """
    lines = [
        "### 【晨间计划｜生成失败，请你自行安排】",
        "",
        f"{owner_name()}，今早晨间收敛失败了，没有生成候选。",
        f"失败原因：{'；'.join(errors) or '未知'}",
        "",
    ]
    focus = extract_journal_focus()
    if focus:
        lines += [
            "**📋 昨晚日记「明日聚焦」定的今天三件事（看板可能没记全，先看这个）：**",
            focus,
            "",
        ]
    lines += [
        "**📍 完整事项请直接看 Planka 看板，自行安排今天。**",
        "",
        '想让我重新生成候选，回复"重跑晨间"即可。',
        "",
        "**进度｜❌生成失败 → ⬜选择 → ⬜收拢 → ⬜确认 → ⬜写入 → ⬜完成**",
    ]
    return "\n".join(lines)


def default_proposal() -> dict[str, dict[str, str]]:
    # 2026-08-29 每槽 4 选项 + 状态注释（博哥拍板）；2026-09-06 改为每槽 3 个实质选项 + 第 4 档（D）固定空档“不安排”。兜底候选仅 LLM 失败时使用。
    return {
        "frog": {
            "A": "著作权案：继续推进关键证据/抗辩材料（注：兜底候选，LLM 未返回）",
            "B": "账目收尾：处理剩余客户账目（注：兜底候选，LLM 未返回）",
            "C": "销售跟进：推进一位最近联系的客户（注：兜底候选，LLM 未返回）",
            "D": "不安排",
        },
        "p2": {
            "A": "Planka 看板整理：梳理当前业务推进事项（注：兜底候选，LLM 未返回）",
            "B": "AI 商业化事项：推进一个最小产出（注：兜底候选，LLM 未返回）",
            "C": "知识产权服务：处理一件在办事项（注：兜底候选，LLM 未返回）",
            "D": "不安排",
        },
        "p3": {
            "A": "轻量收尾事项：处理一个能当天结束的小任务（注：兜底候选，LLM 未返回）",
            "B": "不排第三件，留缓冲",
            "C": "脑海整理：把想法倒出来分类取舍（注：兜底候选，LLM 未返回）",
            "D": "不安排",
        },
    }


def _clip(text: Any, limit: int = 120) -> str:
    text = str(text)
    return text if len(text) <= limit else text[:limit] + "…"


def audit_proposal(value: Any) -> tuple[dict[str, dict[str, str]], list[dict[str, str]]]:
    """规范候选并返回审卷修正记录（2026-09-06 博哥要求：改过什么要可见，供优化提词）。"""
    proposal = value if isinstance(value, dict) else {}
    normalized = default_proposal()
    audits: list[dict[str, str]] = []
    for slot in ("frog", "p2", "p3"):
        options = proposal.get(slot) if isinstance(proposal.get(slot), dict) else {}
        for code in ("A", "B", "C", "D"):
            text = str(options.get(code) or "").strip()
            if code == "D":
                # 2026-09-06 第 4 档固定空档（博哥拍板），覆盖 LLM 可能塞入的任何内容。
                if text and text != "不安排":
                    audits.append({"slot": slot, "code": "D", "kind": "d_overwrite", "llm_text": _clip(text)})
                normalized[slot][code] = "不安排"
                continue
            if text:
                if text.startswith("不排第三件"):
                    # 缓冲选项必须逐字匹配 normalizer 的识别串，
                    # 防止 LLM 加注释后缀破坏 buffer 语义。
                    text = "不排第三件，留缓冲"
                normalized[slot][code] = text
    # 2026-09-06 跨槽硬去重（博哥拍板：同一任务只允许出现在一个槽位，
    # 代码层限制死，不依赖 LLM 自觉）。按 frog → p2 → p3、A → B → C 优先序，
    # 重复项置空（format_prompt 渲染时跳过），该槽剩 2 个实质选项 + D 空档。
    seen: set[str] = set()
    for slot in ("frog", "p2", "p3"):
        for code in ("A", "B", "C"):
            text = (normalized[slot].get(code) or "").strip()
            if not text:
                continue
            key = re.sub(r"[^\w]", "", text)
            if key in seen:
                audits.append({"slot": slot, "code": code, "kind": "dup_removed", "llm_text": _clip(text)})
                normalized[slot][code] = ""
            else:
                seen.add(key)
    return normalized, audits


def normalize_proposal(value: Any) -> dict[str, dict[str, str]]:
    return audit_proposal(value)[0]


AUDIT_SLOT_NAMES = {"frog": "第一件", "p2": "第二件", "p3": "第三件"}


def render_audit_lines(audits: list[dict[str, str]]) -> list[str]:
    if not audits:
        return []
    parts = []
    for a in audits:
        name = AUDIT_SLOT_NAMES.get(a["slot"], a["slot"])
        if a["kind"] == "d_overwrite":
            parts.append(f"{name} D 档 AI 原生给了「{a['llm_text']}」，已纠正为「不安排」")
        else:
            parts.append(f"{name} {a['code']}「{a['llm_text']}」与其他槽重复，已删除")
    return ["", "⚠️ 审卷修正（下面这些是改过的，不是 AI 一次生成的）：" + "；".join(parts) + "。"]


def format_prompt(result: dict[str, Any], *, v2_live: bool = False) -> str:
    proposal, audits = audit_proposal(result.get("proposal"))
    reason = str(result.get("reason") or "结合前两天日记、长期偏好和看板当前待办生成。").strip()
    reply_rule = (
        "你回复后，Main Agent 会直接和你聊天确认；背后的 V2 钩子会把对话整理成状态。从你最近一条有效反馈开始，连续 **90秒**没有新内容后，再整理成待确认稿。只有你确认定稿后才会交给安全写入器写入日记。"
        if v2_live
        else "你回复后，晨间收拢处理器会更新完整版本。从你最近一条反馈开始，连续 **90秒**没有新内容后，再整理成待确认稿。只有你确认定稿后才会写入日记。"
    )
    return "\n".join(
        [
            "### 【晨间计划｜等你拍板】",
            "",
            f"早上好，{owner_name()}。",
            "",
            "我结合昨天的进展、你的长期目标和当前看板，替你收拢了今天最值得推进的三件事。你不用一次想完整，先选一个接近的，后面随时可以改。",
            "",
            f"今天这样建议，主要考虑的是：{reason}",
            "",
            "**🐸 第一件｜今天最重要**",
            *[f"{code}. {proposal['frog'][code]}  " for code in ("A", "B", "C") if proposal["frog"][code]],
            f"D. {proposal['frog']['D']}  ",
            "",
            "**🥈 第二件｜继续推进**",
            *[f"{code}. {proposal['p2'][code]}  " for code in ("A", "B", "C") if proposal["p2"][code]],
            f"D. {proposal['p2']['D']}  ",
            "",
            "**🥉 第三件｜可选安排**",
            *[f"{code}. {proposal['p3'][code]}  " for code in ("A", "B", "C") if proposal["p3"][code]],
            f"D. {proposal['p3']['D']}  ",
            *render_audit_lines(audits),
            "",
            "直接回复：“1A 2B 3D”  ",
            "也可以像聊天一样告诉我：“第一件改成……”",
            "",
            reply_rule,
            "",
            "**进度｜✅生成 → ☑️选择 → ⬜收拢 → ⬜确认 → ⬜写入 → ⬜完成**",
        ]
    )


def write_pending(result: dict[str, Any]) -> Path:
    today = now_shanghai().strftime("%Y-%m-%d")
    v2_pilot = load_v2_live_pilot(today)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = STATE_DIR / f"{today}-morning.json"

    proposal = normalize_proposal(result.get("proposal"))
    proposal_id = str(result.get("proposalId") or f"M-{today.replace('-', '')}-{uuid.uuid4().hex[:8].upper()}")
    prebuilt = str(result.get("rawPrompt") or "").strip()
    prompt = prebuilt or format_prompt(
        {"proposal": proposal, "reason": result.get("reason"), "proposalId": proposal_id},
        v2_live=bool(v2_pilot),
    )
    result["proposalId"] = proposal_id
    result["prompt"] = prompt

    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            # 2026-08-24 修复⑥：仅“死了但当天没走完”的终态（expired/stale/failed）
            # 归档后重建，让过期后“重新发起晨间计划”这条路真实存在。
            # applied/finalized（日记已写入、当天已闭环）仍然挡路：重复触发不重发。
            ARCHIVE_STATUSES = {"expired", "stale", "failed"}
            if existing.get("kind") == "morning" and existing.get("status"):
                if existing.get("status") not in ARCHIVE_STATUSES:
                    result["proposalId"] = existing.get("proposalId")
                    result["prompt"] = existing.get("prompt") or "今天的晨间计划已经存在，无需重复发起。"
                    return path
                # 终态：归档旧档案，让位给新提案（防重发保护仅覆盖活档案）
                archive = STATE_DIR / "archived"
                archive.mkdir(parents=True, exist_ok=True)
                stamp = existing.get("proposalId") or existing.get("date") or "unknown"
                archived_path = archive / f"{today}-{stamp}.json"
                if not archived_path.exists():
                    path.replace(archived_path)
                else:
                    path.unlink()
        except Exception:
            pass

    pending = {
        "date": today,
        "kind": "morning",
        "proposalId": proposal_id,
        "status": "awaiting_delivery",
        "draftVersion": 1,
        "createdAt": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).replace(microsecond=0).isoformat(),
        "proposal": proposal,
        "prompt": prompt,
        "buffer": [],
        "interruptedAt": None,
        "finalPromptAt": None,
        "expiresAt": None,
    }
    if v2_pilot:
        # 2026-11-01 推送搬家（复审🔴整改项）：兜底 id 与 live 配置同步切飞书——
        # 若留微信 id，明早新状态携带错身份，主人校验全线打回
        # 兜底 ID 不入库：live 配置缺 ownerSenderId 时读 MORNING_OWNER_SENDER_ID，
        # 未配置则留空，由 normalizer 的主人校验打回（宁可早失败，不可投错人）
        owner_sender_id = str(
            v2_pilot.get("ownerSenderId")
            or env_or_dotenv("MORNING_OWNER_SENDER_ID")
        )
        pending.update(
            {
                "schemaVersion": 1,
                "mode": "live",
                "stateRevision": 1,
                "replyOwner": "main_agent_v2",
                "visibleReplyOwner": "main_agent_v2",
                "ownerSenderId": owner_sender_id,
                "workingDraft": None,
                "draftFinal": None,
                "draftHash": None,
                "confirmedDraftHash": None,
                "processedTurnIds": [],
                "turnLog": [],
                "v2Pilot": {
                    "enabled": True,
                    "mode": "live",
                    "activatedForDate": today,
                    "activatedAt": now_shanghai().isoformat(),
                    "source": v2_pilot.get("source"),
                    "fallback": "restore backup and remove this date from morning-main-agent-v2-live.json",
                },
            }
        )
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(pending, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def _read_auth_key(provider: str) -> str:
    """从 OpenClaw auth store 读取 provider 的 api_key（单一密钥源）。

    2026-08-24 修复⑤：旧版路径硬编码 agents/main/agent/openclaw-agent.sqlite，
    agent 名或目录结构变化后静默读不到密钥（候选悄无声息降级为兑底模板）。
    现在依次尝试 OPENCLAW_AGENT_DB 环境变量 → 兑底搜索常见路径 → 读不到时
    打日志到 stderr（cron 日志可见），不再完全静默。
    """
    candidates: list[str] = []
    env_db = os.environ.get("OPENCLAW_AGENT_DB", "").strip()
    if env_db:
        candidates.append(env_db)
    home = os.path.expanduser("~")
    # 兑底搜索：按 agent 名扫一圈，避免单一路径强绑定
    agents_root = Path(home) / ".openclaw" / "agents"
    if agents_root.is_dir():
        for agent_dir in sorted(agents_root.iterdir()):
            db = agent_dir / "agent" / "openclaw-agent.sqlite"
            if db.is_file():
                candidates.append(str(db))
    for db_path in candidates:
        try:
            import sqlite3
            con = sqlite3.connect(db_path)
            row = con.execute(
                "SELECT store_json FROM auth_profile_store WHERE store_key='primary'"
            ).fetchone()
            con.close()
            if not row:
                continue
            profiles = json.loads(row[0]).get("profiles", {})
            for name, p in profiles.items():
                if name.startswith(f"{provider}:") and p.get("type") == "api_key":
                    return p.get("key", "")
        except Exception:
            continue
    print(f"[morning_collect] auth key not found for {provider}; fallback template may be used", file=sys.stderr)
    return ""


def _call_openai_compat(
    base_url: str, model: str, api_key: str, prompt: str, read_timeout: int = LLM_READ_TIMEOUT_SECONDS
) -> dict:
    """直连 OpenAI 兼容 API，返回解析后的 JSON dict；失败抛异常。"""
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": {"type": "json_object"},
    }
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    with urllib.request.urlopen(req, timeout=read_timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    content = body["choices"][0]["message"]["content"]
    return json.loads(content)


def _salvage_json(text: str) -> str:
    """模型输出 JSON 语法坏时的保守修复：截取首尾大括号、去掉对象/数组尾逗号。

    2026-09-04 加固：infer CLI 无 response_format 强约束（旧直连有），模型偶发
    写出语法坏 JSON——先保守修复再解析，修不好再抛给失败通知路径。
    """
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return text
    candidate = text[start:end + 1]
    try:
        json.loads(candidate)
        return candidate
    except json.JSONDecodeError:
        return re.sub(r",\s*([}\]])", r"\1", candidate)


def _strip_code_fence(text: str) -> str:
    """去掉模型回复外层的 markdown 代码围栏（```json ... ```）。"""
    text = text.strip()
    if text.startswith("```"):
        lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```")]
        text = "\n".join(lines).strip()
    return text


def _call_infer_cli(prompt: str) -> tuple[dict, str, str]:
    """走 OpenClaw 系统默认模型（openclaw infer model run），返回 (解析后的 JSON dict, provider, model)；失败抛异常。

    2026-09-04 新增：模型与密钥全部跟随 openclaw.json 配置（单一配置源），
    脚本不再写死第三方模型名与密钥。
    """
    cmd = [
        "openclaw", "infer", "model", "run",
        "--prompt", prompt,
        "--json",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=LLM_READ_TIMEOUT_SECONDS)
    if proc.returncode != 0:
        raise RuntimeError(f"infer exit {proc.returncode}: {proc.stderr.strip()[:200]}")
    body = json.loads(proc.stdout)
    if not body.get("ok"):
        raise RuntimeError(f"infer not ok: {json.dumps(body, ensure_ascii=False)[:200]}")
    text = _strip_code_fence((body.get("outputs") or [{}])[0].get("text") or "")
    provider = str(body.get("provider") or "system-default")
    model = str(body.get("model") or "unknown")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = json.loads(_salvage_json(text))
    return parsed, provider, model


def call_llm(prompt: str) -> dict:
    """晨间候选稿生成：系统默认模型（infer CLI）→ 失败抛错，由 main 发明文失败通知。

    2026-08-22 改造：弃用 openclaw agent（会人格化回复而非 JSON），
    改为直连 OpenAI 兼容 API，密钥从 OpenClaw auth store 读（单一配置源）。
    2026-09-02：移除 deepseek 回退（deepseek 供应商已整体注销，密钥已删）。
    2026-09-04：主路径改为 openclaw infer model run（系统默认模型，随
    openclaw.json 走，脚本不再写死模型与密钥）；同日按博哥要求移除直连
    zai 二级兜底——只走系统默认模型一条路，失败直接落通用模板。
    """
    errors = []

    # 唯一路径：系统默认模型（infer CLI）。2026-09-04 按博哥要求移除直连
    # zai 二级兜底；同日加 infer 内重试一次——失败多为间歇性 JSON 语法错，
    # 实测单次 60-90s，两次仍在 cron 300s 预算内。
    for attempt in (1, 2):
        try:
            result, provider, model = _call_infer_cli(prompt)
            result["proposal"] = normalize_proposal(result.get("proposal"))
            result["prompt"] = format_prompt(result)
            tag = "" if attempt == 1 else "（第2次尝试成功）"
            result["reason"] = f"由 {provider}/{model}（系统默认）生成候选。{tag}"
            return result
        except Exception as exc:
            errors.append(f"infer#{attempt}: {exc}")

    # 2026-09-04 博哥拍板：兜底模板没法用，失败直接抛错，由 main 生成明文失败通知。
    raise RuntimeError("；".join(errors) or "未知错误")


def main() -> int:
    prompt = build_prompt()
    try:
        result = call_llm(prompt)
        result["proposal"] = normalize_proposal(result.get("proposal"))
        result["prompt"] = format_prompt(result)
    except Exception as exc:
        # 2026-09-04 博哥拍板：LLM 失败不再给兜底候选，改发明文失败通知
        #（失败原因 + 昨晚日记「明日聚焦」参考 + 看板指引）。
        result = {
            "reason": "晨间收敛失败通知",
            "rawPrompt": build_failure_notice([str(exc)[:300]]),
        }
    pending_path = write_pending(result)
    result["pendingPath"] = str(pending_path)
    result["delivery"] = deliver_pending(pending_path)
    # The morning prompt is delivered explicitly above. Keeping stdout silent
    # prevents the Cron announce layer from attempting a duplicate WeChat send.
    print("NO_REPLY")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
