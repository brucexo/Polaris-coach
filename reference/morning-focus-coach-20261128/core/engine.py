#!/usr/bin/env python3
"""Deterministic core engine for Morning Focus Coach.

Handles:
1. Configuration & privacy-clean path resolution (zero hardcoded personal IDs)
2. 4-step Onboarding & Socratic goal decomposition (GOALS.md management)
3. 4 classic daily planning methodologies (inspired by The ONE Thing)
4. Proposal selection, instant journal safe-writing (with backup & diff)
5. Anti-collapse mechanisms: Half-Day Rescue & Mid-Day Pivot (max 2 amends/day)
6. Upstream 3-element task capture valve & progressive noise profiling
"""

from __future__ import annotations

import copy
import datetime as dt
import difflib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Iterator
import contextlib


SHANGHAI_TZ = dt.timezone(dt.timedelta(hours=8))
REPO_ROOT = Path(__file__).resolve().parent.parent

METHODOLOGIES: dict[str, dict[str, str]] = {
    "dual_flywheel": {
        "id": "dual_flywheel",
        "name": "模式②：双飞轮复利模式",
        "source": "Naval 复利飞轮 + 柯维《要事第一》",
        "frog_role": "唯一核心大青蛙（当下主业高杠杆动作，如成交/收款）",
        "p2_role": "未来复利飞轮基建（如 AI 商业化最小产出，每天雷打不动推一步）",
        "p3_role": "弹性缓冲护城河（默认留白应对突发，守护前两件100%兑现）",
    },
    "one_thing_buffer": {
        "id": "one_thing_buffer",
        "name": "模式①：单点突破 + 缓冲护城河",
        "source": "Gary Keller《最重要的事只有一件》+ 敏捷容量法则",
        "frog_role": "唯一核心大事（守住4小时深度时间块，做完其他事变容易）",
        "p2_role": "重要推进事项（中等精力消耗）",
        "p3_role": "默认留白做缓冲（防计划排太满崩盘）",
    },
    "big_rock_batch": {
        "id": "big_rock_batch",
        "name": "模式③：大岩石 + 杂事打包盒",
        "source": "史蒂芬·柯维「大岩石理论」+ 1-3-5 法则精简版",
        "frog_role": "核心目标大岩石（上午高精力时段攻坚）",
        "p2_role": "关键客户/团队协同推进",
        "p3_role": "杂事打包盒（所有零碎回复与行政锁在下午30分钟集中清掉）",
    },
    "mit_three": {
        "id": "mit_three",
        "name": "模式④：极简三要事 (MIT)",
        "source": "Leo Babauta《Zen to Done (ZTD)》",
        "frog_role": "今日第一必闭环要事",
        "p2_role": "今日第二必闭环要事",
        "p3_role": "今日第三必闭环要事",
    },
}

NOISE_CATEGORIES: dict[str, str] = {
    "friend_request": "无关朋友/熟人的临时请托与无效社交",
    "perfectionism": "低效完美主义（在次要细节上打磨过久）",
    "admin_trivia": "突发琐碎行政/杂事插队",
    "energy_low": "晚睡或精力不足导致开机推迟",
}

DEFAULT_JOURNAL_TEMPLATE = """# {date} 日记

## 一、🌙 开场

## 二、☀️ 今日聚焦
- 今日青蛙：
- 优先事项 2：
- 优先事项 3：

## 三、📝 记录
"""


def now_shanghai(override_iso: str | None = None) -> dt.datetime:
    if override_iso:
        raw = str(override_iso).strip().replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=SHANGHAI_TZ)
        return parsed.astimezone(SHANGHAI_TZ).replace(microsecond=0)
    return dt.datetime.now(SHANGHAI_TZ).replace(microsecond=0)


def effective_date_str(now: dt.datetime, rollover_hour: int = 4) -> str:
    """Before 04:00 AM counts as the previous calendar day so late-night reviews/pivots don't break."""
    if now.hour < rollover_hour:
        return (now.date() - dt.timedelta(days=1)).isoformat()
    return now.date().isoformat()


@contextlib.contextmanager
def file_lock(path: Path) -> Iterator[None]:
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


class MorningCoachEngine:
    """Pure, deterministic engine backing OpenClaw, Hermes, and Codex plugins."""

    def __init__(
        self,
        workspace_dir: str | Path | None = None,
        config_path: str | Path | None = None,
        now_iso: str | None = None,
    ) -> None:
        self.now_iso = now_iso
        self.config = self._load_config(config_path)
        ws_raw = (
            workspace_dir
            or os.environ.get("MORNING_COACH_WORKSPACE")
            or self.config.get("paths", {}).get("workspaceDir")
            or "~/.openclaw/workspace"
        )
        self.workspace = Path(str(ws_raw)).expanduser().resolve()
        paths_cfg = self.config.get("paths", {})
        self.goals_path = self.workspace / paths_cfg.get("goalsFile", "GOALS.md")
        self.journal_dir = self.workspace / paths_cfg.get("journalDir", "memory")
        self.journal_pattern = paths_cfg.get("journalFilePattern", "{date}-journal.md")
        self.focus_heading = paths_cfg.get("focusHeading", "## 二、☀️ 今日聚焦")
        self.state_dir = self.workspace / paths_cfg.get("stateDir", "state/morning")
        self.noise_profile_path = self.state_dir / "noise-profile.json"
        self.onboarding_state_path = self.state_dir / "onboarding-state.json"

    def _load_config(self, config_path: str | Path | None) -> dict[str, Any]:
        default_cfg_path = REPO_ROOT / "config.example.json"
        base: dict[str, Any] = {}
        if default_cfg_path.exists():
            try:
                base = json.loads(default_cfg_path.read_text(encoding="utf-8"))
            except Exception:
                base = {}
        candidates = []
        if config_path:
            candidates.append(Path(config_path).expanduser())
        if os.environ.get("MORNING_COACH_CONFIG"):
            candidates.append(Path(os.environ["MORNING_COACH_CONFIG"]).expanduser())
        candidates.extend([
            REPO_ROOT / "config.local.json",
            Path.home() / ".config" / "morning-coach" / "config.json",
        ])
        for cand in candidates:
            if cand.exists():
                try:
                    override = json.loads(cand.read_text(encoding="utf-8"))
                    self._deep_merge(base, override)
                    break
                except Exception:
                    continue
        return base

    def _deep_merge(self, target: dict[str, Any], src: dict[str, Any]) -> None:
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(target.get(k), dict):
                self._deep_merge(target[k], v)
            else:
                target[k] = v

    @property
    def user_name(self) -> str:
        return str(self.config.get("userName") or "你")

    @property
    def identity_statement(self) -> str:
        return str(
            self.config.get("identityStatement")
            or "一个先做对的事、言出必行、能兑现给自己承诺的人"
        )

    @property
    def max_daily_amends(self) -> int:
        return int(self.config.get("limits", {}).get("maxDailyAmends", 2))

    def current_time(self) -> dt.datetime:
        return now_shanghai(self.now_iso)

    def today_str(self, target_date: str | None = None) -> str:
        if target_date:
            return str(target_date).strip()
        rollover = int(self.config.get("schedule", {}).get("dayRolloverHour", 4))
        return effective_date_str(self.current_time(), rollover)

    def state_path(self, date_str: str | None = None) -> Path:
        d = self.today_str(date_str)
        return self.state_dir / f"{d}-morning.json"

    def journal_path(self, date_str: str | None = None) -> Path:
        d = self.today_str(date_str)
        return self.journal_dir / self.journal_pattern.format(date=d)

    # -------------------------------------------------------------------------
    # Onboarding & Socratic Goal Decomposition
    # -------------------------------------------------------------------------

    def load_onboarding_state(self) -> dict[str, Any]:
        if self.onboarding_state_path.exists():
            try:
                return json.loads(self.onboarding_state_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {
            "step": 1,
            "methodology": self.config.get("defaultMethodology", "dual_flywheel"),
            "scheduleMode": "evening_and_morning",
            "eveningTime": "21:30",
            "morningTime": "08:00",
            "goalFocusArea": "revenue_and_ai",
            "highLeverageActions": ["客户成交推进", "应收款回笼", "AI商业化最小产出"],
            "completed": False,
        }

    def handle_onboarding_action(self, sub_action: str, value: str = "") -> dict[str, Any]:
        state = self.load_onboarding_state()
        if sub_action == "start":
            state["step"] = 1
            state["completed"] = False
        elif sub_action == "mode" and value in METHODOLOGIES:
            state["methodology"] = value
            state["step"] = 2
        elif sub_action == "schedule":
            state["scheduleMode"] = value or "evening_and_morning"
            state["step"] = 3
        elif sub_action == "inspire":
            state["step"] = 3
            state["needsInspiration"] = True
        elif sub_action == "goal_preset":
            presets = {
                "deal_and_cash": ["推进高意向客户成交签约", "跟进已交付项目应收款回笼", "扩充核心客群有效触达"],
                "ai_flywheel": ["交付AI商业化最小可用原型(MVP)", "获取真实种子客户实测反馈", "沉淀可复用自动化Skill资产"],
                "dual_core": ["主业：客户成交签约与应收款回笼", "飞轮：推进AI商业化最小可交付产出", "护城河：砍掉低效完美主义与无关请托"],
            }
            state["highLeverageActions"] = presets.get(value, presets["dual_core"])
            state["needsInspiration"] = False
            state["step"] = 4
        elif sub_action == "finish":
            state["completed"] = True
            state["completedAt"] = self.current_time().isoformat()
            self._write_goals_from_onboarding(state)
        write_json_atomic(self.onboarding_state_path, state)
        return state

    def _write_goals_from_onboarding(self, onboarding: dict[str, Any]) -> Path:
        method_info = METHODOLOGIES.get(
            onboarding.get("methodology", "dual_flywheel"),
            METHODOLOGIES["dual_flywheel"],
        )
        actions = onboarding.get("highLeverageActions") or [
            "推进核心客户成交与收款",
            "推进AI商业化最小闭环产出",
        ]
        action_lines = "\n".join(f"  {i + 1}. {act}" for i, act in enumerate(actions))
        content = f"""# 🎯 核心目标与身份北极星 (GOALS.md)

## 🌟 我是谁（身份认同锚点）
- **定位**：我是{self.identity_statement}。
- **核心信念**：做对的事情比把事情做对更重要。每天固定的时间和精力，只与能产生真实结果的高杠杆行动强绑定。

## 🚀 本阶段核心目标与每日高杠杆动作
- **每日必须挂钩的高杠杆动作类别（出题与选任务的唯一尺子）**：
{action_lines}

## 📐 每日三件事规划流派：{method_info["name"]}
- **理论依据**：{method_info["source"]}
- **🐸 第一件（核心青蛙）**：{method_info["frog_role"]}
- **🥈 第二件（优先推进）**：{method_info["p2_role"]}
- **🥉 第三件（缓冲/守护）**：{method_info["p3_role"]}

## ⏰ 唤醒与防崩盘约定
- **规划节奏**：{"晚 21:30 预演卸下大脑负担 + 早 08:00 飞书卡片一键启动" if onboarding.get("scheduleMode") != "morning_only" else "早 08:00 晨间飞书卡片唤醒"}
- **防崩盘铁律**：如果下午才开机，自动开启「🌤️ 半日救场模式（只保1件最小必胜青蛙）」；盘中发现计划不合适，每天最多可科学换挡 {self.max_daily_amends} 次。
"""
        write_text_atomic(self.goals_path, content)
        return self.goals_path

    def save_custom_goals(
        self,
        goals_markdown: str,
        methodology: str = "dual_flywheel",
    ) -> dict[str, Any]:
        if methodology in METHODOLOGIES:
            state = self.load_onboarding_state()
            state["methodology"] = methodology
            state["completed"] = True
            write_json_atomic(self.onboarding_state_path, state)
        write_text_atomic(self.goals_path, goals_markdown.strip() + "\n")
        return {"ok": True, "goalsPath": str(self.goals_path)}

    # -------------------------------------------------------------------------
    # Context Aggregation & Progressive Noise Profile
    # -------------------------------------------------------------------------

    def load_noise_profile(self) -> dict[str, Any]:
        if self.noise_profile_path.exists():
            try:
                return json.loads(self.noise_profile_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {"counts": {}, "history": []}

    def record_noise(self, category: str, note: str = "") -> dict[str, Any]:
        profile = self.load_noise_profile()
        label = NOISE_CATEGORIES.get(category, category)
        counts = profile.setdefault("counts", {})
        counts[label] = int(counts.get(label, 0)) + 1
        history = profile.setdefault("history", [])
        history.append({
            "at": self.current_time().isoformat(),
            "date": self.today_str(),
            "category": category,
            "label": label,
            "note": note,
        })
        profile["history"] = history[-60:]
        write_json_atomic(self.noise_profile_path, profile)
        top_noise = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
        return {
            "ok": True,
            "recorded": label,
            "topNoise": top_noise[:3],
            "coachTip": f"已记入你的防偏航档案！目前最常偷走你精力的干扰是：【{top_noise[0][0]}】（累计 {top_noise[0][1]} 次），今天做第一件事时我们提前把这道门关紧！",
        }

    def get_context(self, date_str: str | None = None) -> dict[str, Any]:
        d = self.today_str(date_str)
        base_date = dt.date.fromisoformat(d)
        goals_text = (
            self.goals_path.read_text(encoding="utf-8")
            if self.goals_path.exists()
            else "（尚未初始化 GOALS.md，建议先运行 /morning-init 或点击初始化问卷）"
        )
        recent_journals: dict[str, str] = {}
        for offset in (1, 2, 3):
            prev_d = (base_date - dt.timedelta(days=offset)).isoformat()
            jp = self.journal_path(prev_d)
            if jp.exists():
                recent_journals[prev_d] = jp.read_text(encoding="utf-8")[:2500]
        noise = self.load_noise_profile()
        top_noise = sorted(
            noise.get("counts", {}).items(), key=lambda kv: kv[1], reverse=True
        )[:2]
        return {
            "today": d,
            "userName": self.user_name,
            "identityStatement": self.identity_statement,
            "goalsExists": self.goals_path.exists(),
            "goalsMarkdown": goals_text,
            "recentJournals": recent_journals,
            "topNoise": top_noise,
            "currentState": self.load_or_create_daily_state(d),
        }

    # -------------------------------------------------------------------------
    # Daily State, Proposal Selection, Safe Writing & Anti-Collapse Pivots
    # -------------------------------------------------------------------------

    def default_candidates(self) -> dict[str, dict[str, dict[str, str]]]:
        return {
            "frog": {
                "A": {
                    "goalTag": "🎯目标A·业绩成交/回款",
                    "task": "推进高意向客户成交或应收款回笼",
                    "doneCriteria": "发出终版报价/合同并敲定明确打款节点",
                    "benefitNote": "直接拉动本月20万业绩主目标，上午拿下它全天踏实！",
                },
                "B": {
                    "goalTag": "🎯目标A·核心客群扩充",
                    "task": "深度跟进2位老客户复购或转介绍",
                    "doneCriteria": "完成2通有效沟通并记录明确下一步动作",
                    "benefitNote": "为业绩增长蓄水，夯实基本盘",
                },
                "C": {
                    "goalTag": "🎯目标B·AI商业化攻坚",
                    "task": "完成核心AI商业化产品的关键交付里程碑",
                    "doneCriteria": "跑通一个可向真实用户演示的完整闭环",
                    "benefitNote": "构建长期复利资产",
                },
                "D": {
                    "goalTag": "⚪留白",
                    "task": "不安排",
                    "doneCriteria": "留空",
                    "benefitNote": "",
                },
            },
            "p2": {
                "A": {
                    "goalTag": "🎯目标B·AI商业化飞轮",
                    "task": "推进AI商业化最小可用产出(MVP/插件打磨)",
                    "doneCriteria": "完成今日既定模块并通过自测验证",
                    "benefitNote": "每天为未来复利飞轮添一块砖，时间会给你丰厚回报",
                },
                "B": {
                    "goalTag": "🎯目标A·业务协同推进",
                    "task": "处理核心业务在办案件/账目关键节点",
                    "doneCriteria": "清空阻塞项并同步给相关合作方",
                    "benefitNote": "消除业务卡点，保持交付口碑",
                },
                "C": {
                    "goalTag": "🎯外包与杠杆建设",
                    "task": "梳理1项可标准化外包的操作SOP",
                    "doneCriteria": "写出1页清晰SOP并交接测试",
                    "benefitNote": "把低价值事务交出去，买回你未来的可能性",
                },
                "D": {
                    "goalTag": "⚪留白",
                    "task": "不安排",
                    "doneCriteria": "留空",
                    "benefitNote": "",
                },
            },
            "p3": {
                "A": {
                    "goalTag": "🛡️缓冲护城河",
                    "task": "不排第三件，留作弹性缓冲",
                    "doneCriteria": "守护前两件100%兑现，22:30前断网降温",
                    "benefitNote": "留出30%余量应对突发，绝不因排太满而崩盘",
                },
                "B": {
                    "goalTag": "📦杂事打包盒",
                    "task": "下午30分钟集中清理零碎回复与报销单据",
                    "doneCriteria": "严格限时30分钟内一次性清完，不占上午黄金精力",
                    "benefitNote": "把杂事关进笼子，保护深度注意力",
                },
                "C": {
                    "goalTag": "🌱个人状态与内观",
                    "task": "晚间15分钟今日复盘与明日预演",
                    "doneCriteria": "把明日三件事装进系统，清空大脑安心入睡",
                    "benefitNote": "脑子降温不失眠，形成正向飞轮",
                },
                "D": {
                    "goalTag": "⚪留白",
                    "task": "不安排",
                    "doneCriteria": "留空",
                    "benefitNote": "",
                },
            },
        }

    def load_or_create_daily_state(self, date_str: str | None = None) -> dict[str, Any]:
        d = self.today_str(date_str)
        sp = self.state_path(d)
        if sp.exists():
            try:
                state = json.loads(sp.read_text(encoding="utf-8"))
                if isinstance(state, dict) and state.get("coachEngineVersion") == 3:
                    return state
            except Exception:
                pass
        candidates = self.default_candidates()
        onboarding = self.load_onboarding_state()
        method_id = onboarding.get("methodology", "dual_flywheel")
        state = {
            "coachEngineVersion": 3,
            "schemaVersion": 1,
            "kind": "morning",
            "mode": "live",
            "replyOwner": "main_agent_v2",
            "date": d,
            "proposalId": f"MC-{d.replace('-', '')}",
            "methodology": method_id,
            "status": "awaiting_user",
            "stateRevision": 1,
            "writeCount": 0,
            "amendCount": 0,
            "maxDailyAmends": self.max_daily_amends,
            "halfDayMode": False,
            "lastPivotReason": None,
            "candidates": candidates,
            "selected": {
                "frog": copy.deepcopy(candidates["frog"]["A"]),
                "p2": copy.deepcopy(candidates["p2"]["A"]),
                "p3": copy.deepcopy(candidates["p3"]["A"]),
            },
            "selectedCodes": {"frog": "A", "p2": "A", "p3": "A"},
            "history": [],
            "updatedAt": self.current_time().isoformat(),
        }
        write_json_atomic(sp, state)
        return state

    def seed_proposal(
        self,
        candidates: dict[str, dict[str, Any]],
        date_str: str | None = None,
    ) -> dict[str, Any]:
        d = self.today_str(date_str)
        sp = self.state_path(d)
        with file_lock(sp):
            state = self.load_or_create_daily_state(d)
            for slot in ("frog", "p2", "p3"):
                slot_cand = candidates.get(slot)
                if isinstance(slot_cand, dict):
                    for code in ("A", "B", "C", "D"):
                        item = slot_cand.get(code)
                        if isinstance(item, dict) and item.get("task"):
                            state["candidates"][slot][code] = {
                                "goalTag": str(item.get("goalTag") or "🎯核心目标"),
                                "task": str(item["task"]).strip(),
                                "doneCriteria": str(item.get("doneCriteria") or "今日闭环交付").strip(),
                                "benefitNote": str(item.get("benefitNote") or "兑现承诺，向前一步").strip(),
                            }
                        elif isinstance(item, str) and item.strip():
                            state["candidates"][slot][code] = {
                                "goalTag": "🎯核心目标" if code != "D" else "⚪留白",
                                "task": item.strip(),
                                "doneCriteria": "今日完成闭环" if code != "D" else "留空",
                                "benefitNote": "聚焦高杠杆动作",
                            }
            for slot in ("frog", "p2", "p3"):
                code = state["selectedCodes"].get(slot, "A")
                state["selected"][slot] = copy.deepcopy(state["candidates"][slot][code])
            state["stateRevision"] = int(state.get("stateRevision", 1)) + 1
            state["updatedAt"] = self.current_time().isoformat()
            write_json_atomic(sp, state)
            return state

    def pick_option(
        self,
        slot: str,
        code: str,
        date_str: str | None = None,
    ) -> dict[str, Any]:
        if slot not in ("frog", "p2", "p3"):
            raise ValueError(f"不支持的槽位: {slot}")
        code = code.upper().strip()
        if code not in ("A", "B", "C", "D"):
            raise ValueError(f"不支持的选项: {code}")
        d = self.today_str(date_str)
        sp = self.state_path(d)
        with file_lock(sp):
            state = self.load_or_create_daily_state(d)
            cand = state["candidates"].get(slot, {}).get(code)
            if not cand:
                raise ValueError(f"未找到候选 {slot}.{code}")
            state["selectedCodes"][slot] = code
            state["selected"][slot] = copy.deepcopy(cand)
            if state["status"] == "awaiting_user":
                state["status"] = "draft_ready"
            state["stateRevision"] = int(state.get("stateRevision", 1)) + 1
            state["updatedAt"] = self.current_time().isoformat()
            write_json_atomic(sp, state)
            return state

    def update_slot_custom(
        self,
        slot: str,
        task: str,
        goal_tag: str = "🎯核心目标对齐",
        done_criteria: str = "",
        benefit_note: str = "",
        date_str: str | None = None,
    ) -> dict[str, Any]:
        if slot not in ("frog", "p2", "p3"):
            raise ValueError(f"不支持的槽位: {slot}")
        task_clean = str(task or "").strip()
        if not task_clean:
            raise ValueError("任务内容不能为空")
        d = self.today_str(date_str)
        sp = self.state_path(d)
        with file_lock(sp):
            state = self.load_or_create_daily_state(d)
            existing = state["selected"].get(slot, {})
            state["selectedCodes"][slot] = "CUSTOM"
            state["selected"][slot] = {
                "goalTag": str(goal_tag or existing.get("goalTag") or "🎯核心目标对齐").strip(),
                "task": task_clean,
                "doneCriteria": str(done_criteria or existing.get("doneCriteria") or "今日完成闭环交付").strip(),
                "benefitNote": str(benefit_note or existing.get("benefitNote") or "言出必行，兑现对自己的承诺").strip(),
            }
            if state["status"] == "awaiting_user":
                state["status"] = "draft_ready"
            state["stateRevision"] = int(state.get("stateRevision", 1)) + 1
            state["updatedAt"] = self.current_time().isoformat()
            write_json_atomic(sp, state)
            return state

    def activate_half_day_rescue(
        self,
        mini_done_criteria: str | None = None,
        auto_write: bool = True,
        date_str: str | None = None,
    ) -> dict[str, Any]:
        """🌤️ 晚起半日救场模式：睡到下午两点也不崩盘，只保 1 件 2~3 小时必胜小青蛙，#2/#3 自动转缓冲。"""
        d = self.today_str(date_str)
        sp = self.state_path(d)
        with file_lock(sp):
            state = self.load_or_create_daily_state(d)
            frog = state["selected"]["frog"]
            orig_criteria = frog.get("doneCriteria", "完成核心交付")
            frog["doneCriteria"] = (
                mini_done_criteria.strip()
                if mini_done_criteria and mini_done_criteria.strip()
                else f"【半日微缩必胜版（2小时内闭环）】{orig_criteria}"
            )
            frog["benefitNote"] = "休息饱了再出发，半天拿下一件核心要事，今天照样是兑现承诺的胜利日！"
            state["selected"]["p2"] = {
                "goalTag": "🌤️半日救场顺延",
                "task": "不安排（半日救场：精力全保第一件青蛙）",
                "doneCriteria": "顺延至明日或缓冲",
                "benefitNote": "主动做减法是掌控全局的智慧",
            }
            state["selected"]["p3"] = {
                "goalTag": "🛡️弹性缓冲",
                "task": "不排第三件，留作弹性缓冲",
                "doneCriteria": "轻装上阵，不给自己制造挫败感",
                "benefitNote": "",
            }
            state["halfDayMode"] = True
            state["lastPivotReason"] = "🌤️ 开启半日救场模式：浓缩为1件半日必胜青蛙，卸下全天包袱"
            state["stateRevision"] = int(state.get("stateRevision", 1)) + 1
            state["updatedAt"] = self.current_time().isoformat()
            write_json_atomic(sp, state)

        if auto_write:
            return self.write_journal(
                date_str=d,
                pivot_reason=state["lastPivotReason"],
            )
        return {"ok": True, "state": state, "written": False}

    def mid_day_pivot(
        self,
        pivot_kind: str,
        slot: str = "frog",
        new_task: str | None = None,
        new_done_criteria: str | None = None,
        reason: str = "",
        date_str: str | None = None,
    ) -> dict[str, Any]:
        """🔄 盘中科学换挡：做了一半发现计划不合适时，支持 downgrade(降级保底) / swap(换道止损) / minimal(能量回血日)。"""
        d = self.today_str(date_str)
        sp = self.state_path(d)
        with file_lock(sp):
            state = self.load_or_create_daily_state(d)
            if int(state.get("writeCount", 0)) > 0 and int(state.get("amendCount", 0)) >= self.max_daily_amends:
                return {
                    "ok": False,
                    "errorCode": "MAX_AMENDS_REACHED",
                    "message": (
                        f"🌿 {self.user_name}，今天我们已经科学换挡过 {state['amendCount']} 次啦（每日上限 {self.max_daily_amends} 次）。"
                        "为了防止陷入反复改计划的内耗，今天的聚焦段就锁定当前这版；如果有临时新进展，直接用「补一条：xxx」记在日记末尾就好！"
                    ),
                    "state": state,
                }
            target_slot = slot if slot in ("frog", "p2", "p3") else "frog"
            item = state["selected"][target_slot]
            now_hm = self.current_time().strftime("%H:%M")

            if pivot_kind == "downgrade":
                old_c = item.get("doneCriteria", "")
                item["doneCriteria"] = (
                    new_done_criteria.strip()
                    if new_done_criteria and new_done_criteria.strip()
                    else f"【📉盘中降级保底】先完成最核心的 50% 关键产出（原标准：{old_c}）"
                )
                pivot_note = f"🔄 {now_hm} 盘中降级保底（{reason or '调小完成边界，守住连胜心流'}）"
            elif pivot_kind == "swap":
                old_t = item.get("task", "")
                if new_task and new_task.strip():
                    item["task"] = new_task.strip()
                else:
                    # Cycle to next candidate A->B->C
                    curr_code = state["selectedCodes"].get(target_slot, "A")
                    next_code = "B" if curr_code == "A" else "C" if curr_code == "B" else "A"
                    cand = state["candidates"].get(target_slot, {}).get(next_code)
                    if cand:
                        state["selectedCodes"][target_slot] = next_code
                        state["selected"][target_slot] = copy.deepcopy(cand)
                        item = state["selected"][target_slot]
                if new_done_criteria and new_done_criteria.strip():
                    item["doneCriteria"] = new_done_criteria.strip()
                pivot_note = f"🔄 {now_hm} 盘中换道止损：原任务「{old_t}」合理挂起（{reason or '前置条件变化'}），换为当前可执行项"
            elif pivot_kind == "minimal":
                item["doneCriteria"] = new_done_criteria or "【⏸️能量回血日】专注推进 30 分钟最小闭环即算今日达标"
                state["selected"]["p2"] = {
                    "goalTag": "⏸️能量回血留白",
                    "task": "不安排（主动留白蓄能）",
                    "doneCriteria": "允许自己休息，不断更即是胜利",
                    "benefitNote": "",
                }
                state["selected"]["p3"] = {
                    "goalTag": "⏸️能量回血留白",
                    "task": "不安排（22:30前早睡降温）",
                    "doneCriteria": "安心入睡",
                    "benefitNote": "",
                }
                pivot_note = f"🔄 {now_hm} 切换为能量回血保底日（{reason or '状态调整，守住最小必胜底线'}）"
            else:
                raise ValueError(f"未知的换挡类型: {pivot_kind}")

            state["lastPivotReason"] = pivot_note
            state["stateRevision"] = int(state.get("stateRevision", 1)) + 1
            state["updatedAt"] = self.current_time().isoformat()
            write_json_atomic(sp, state)

        return self.write_journal(date_str=d, pivot_reason=pivot_note)

    def write_journal(
        self,
        date_str: str | None = None,
        pivot_reason: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """铁面安全写入员：写前必备份、检查每天限改 2 次、只动『## 二、☀️ 今日聚焦』段。"""
        d = self.today_str(date_str)
        sp = self.state_path(d)
        jp = self.journal_path(d)

        with file_lock(sp):
            state = self.load_or_create_daily_state(d)
            write_count = int(state.get("writeCount", 0))
            amend_count = int(state.get("amendCount", 0))
            is_amend = write_count > 0

            if is_amend and amend_count >= self.max_daily_amends:
                return {
                    "ok": False,
                    "errorCode": "MAX_AMENDS_REACHED",
                    "message": (
                        f"🌿 {self.user_name}，今天已经修改过 {amend_count} 次计划啦（每日上限 {self.max_daily_amends} 次）。"
                        "先专注把当前聚焦拿下吧！如果有额外事项，随时发「补一条：xxx」追加到日记末尾。"
                    ),
                    "state": state,
                }

            selected = state["selected"]
            focus_block = self._render_focus_section(
                selected=selected,
                methodology_id=state.get("methodology", "dual_flywheel"),
                pivot_reason=pivot_reason or state.get("lastPivotReason"),
                amend_number=amend_count + 1 if is_amend else 0,
            )

            if not jp.exists():
                original_text = DEFAULT_JOURNAL_TEMPLATE.format(date=d)
            else:
                original_text = jp.read_text(encoding="utf-8")

            updated_text = self._replace_focus_section(original_text, focus_block)
            diff_lines = list(
                difflib.unified_diff(
                    original_text.splitlines(),
                    updated_text.splitlines(),
                    fromfile=f"{jp.name} (修改前)",
                    tofile=f"{jp.name} (修改后)",
                    lineterm="",
                )
            )

            backup_path: Path | None = None
            if not dry_run:
                jp.parent.mkdir(parents=True, exist_ok=True)
                if jp.exists():
                    ts = self.current_time().strftime("%Y%m%d-%H%M%S")
                    backup_dir = self.state_dir / "backups"
                    backup_dir.mkdir(parents=True, exist_ok=True)
                    backup_path = backup_dir / f"{jp.name}.bak-{ts}"
                    shutil.copy2(jp, backup_path)
                write_text_atomic(jp, updated_text)

                state["writeCount"] = write_count + 1
                if is_amend:
                    state["amendCount"] = amend_count + 1
                state["status"] = "applied"
                state["appliedAt"] = self.current_time().isoformat()
                state["journalPath"] = str(jp)
                state["lastBackupPath"] = str(backup_path) if backup_path else None
                state["stateRevision"] = int(state.get("stateRevision", 1)) + 1
                state.setdefault("history", []).append({
                    "at": self.current_time().isoformat(),
                    "action": "amend" if is_amend else "initial_write",
                    "amendCount": state["amendCount"],
                    "pivotReason": pivot_reason or state.get("lastPivotReason"),
                    "selected": copy.deepcopy(selected),
                })
                write_json_atomic(sp, state)

            remaining_amends = max(0, self.max_daily_amends - int(state.get("amendCount", 0)))
            return {
                "ok": True,
                "dryRun": dry_run,
                "isAmend": is_amend,
                "writeCount": state.get("writeCount", 1),
                "amendCount": state.get("amendCount", 0),
                "remainingAmends": remaining_amends,
                "journalPath": str(jp),
                "backupPath": str(backup_path) if backup_path else None,
                "focusMarkdown": focus_block,
                "diff": "\n".join(diff_lines),
                "state": state,
            }

    def _render_focus_section(
        self,
        selected: dict[str, dict[str, str]],
        methodology_id: str,
        pivot_reason: str | None = None,
        amend_number: int = 0,
    ) -> str:
        method = METHODOLOGIES.get(methodology_id, METHODOLOGIES["dual_flywheel"])
        frog = selected.get("frog", {})
        p2 = selected.get("p2", {})
        p3 = selected.get("p3", {})

        def fmt_item(icon: str, label: str, item: dict[str, str]) -> list[str]:
            task = item.get("task") or "不安排"
            goal = item.get("goalTag") or ""
            criteria = item.get("doneCriteria") or ""
            benefit = item.get("benefitNote") or ""
            prefix = f"[{goal}] " if goal and "留白" not in goal else ""
            lines = [f"- **{icon} {label}**：{prefix}{task}"]
            if task not in ("不安排", "不排第三件，留作弹性缓冲") and criteria and criteria != "留空":
                lines.append(f"  - 🏁 **今日完成标准**：{criteria}")
            if task not in ("不安排", "不排第三件，留作弹性缓冲") and benefit:
                lines.append(f"  - 💡 **正向收益**：{benefit}")
            return lines

        out = [
            self.focus_heading,
            f"> 🌟 **今日身份承诺**：我是{self.identity_statement}。（规划流派：{method['name']}）",
        ]
        if pivot_reason:
            out.append(f"> {pivot_reason}（第 {amend_number}/{self.max_daily_amends} 次盘中科学校准——对真实结果负责，不算违约）")
        out.append("")
        out.extend(fmt_item("🐸", "今日青蛙（唯一核心要事）", frog))
        out.extend(fmt_item("🥈", "优先事项 2（复利推进）", p2))
        out.extend(fmt_item("🥉", "优先事项 3（缓冲护城河）", p3))
        return "\n".join(out) + "\n"

    def _replace_focus_section(self, full_text: str, new_focus_block: str) -> str:
        lines = full_text.splitlines(keepends=True)
        start_idx = None
        for idx, line in enumerate(lines):
            if line.strip() == self.focus_heading:
                start_idx = idx
                break
        if start_idx is None:
            return full_text.rstrip() + "\n\n" + new_focus_block + "\n"
        end_idx = len(lines)
        for idx in range(start_idx + 1, len(lines)):
            if lines[idx].startswith("## "):
                end_idx = idx
                break
        before = "".join(lines[:start_idx])
        after = "".join(lines[end_idx:])
        sep = "\n" if after and not new_focus_block.endswith("\n\n") else ""
        return before + new_focus_block + sep + after

    def append_note(self, note_text: str, date_str: str | None = None) -> dict[str, Any]:
        """📝 补一条：在当天日记末尾安全追加『### 今日补充』，写前同样自动备份。"""
        clean = str(note_text or "").strip()
        clean = re.sub(r"^(?:补一条|今日补充)[:：]?\s*", "", clean).strip()
        if not clean:
            raise ValueError("补充内容不能为空")
        d = self.today_str(date_str)
        jp = self.journal_path(d)
        if not jp.exists():
            original = DEFAULT_JOURNAL_TEMPLATE.format(date=d)
        else:
            original = jp.read_text(encoding="utf-8")

        ts_hm = self.current_time().strftime("%H:%M")
        backup_dir = self.state_dir / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path: Path | None = None
        if jp.exists():
            backup_path = backup_dir / f"{jp.name}.bak-note-{self.current_time().strftime('%Y%m%d-%H%M%S')}"
            shutil.copy2(jp, backup_path)

        bullet = f"- `{ts_hm}` {clean}\n"
        if "### 今日补充" in original:
            updated = original.rstrip() + "\n" + bullet
        else:
            updated = original.rstrip() + "\n\n### 今日补充\n" + bullet
        write_text_atomic(jp, updated)
        return {
            "ok": True,
            "date": d,
            "note": clean,
            "journalPath": str(jp),
            "backupPath": str(backup_path) if backup_path else None,
        }

    # -------------------------------------------------------------------------
    # Upstream 3-Element Task Capture Valve (阀门 B：平时记任务防模糊源头治理)
    # -------------------------------------------------------------------------

    def capture_task(
        self,
        task: str,
        goal_tag: str = "",
        done_criteria: str = "",
        target_file: str = "BACKLOG.md",
    ) -> dict[str, Any]:
        """平时聊天往看板/待办写任务时的源头三要素把关阀门。"""
        task_clean = str(task or "").strip()
        goal_clean = str(goal_tag or "").strip()
        criteria_clean = str(done_criteria or "").strip()

        missing = []
        if not task_clean or len(task_clean) < 4:
            missing.append("📌 具体动作名（动词+具体对象，不能只写模糊名词）")
        if not goal_clean:
            missing.append("🎯 挂钩哪个核心目标（如：目标A-业绩20万成交/收款，或目标B-AI商业化）")
        if not criteria_clean:
            missing.append("🏁 完成标准/边界（做到哪一步、交付什么结果算交差？）")

        if missing:
            return {
                "ok": False,
                "needsClarification": True,
                "missingFields": missing,
                "coachPrompt": (
                    f"💡 {self.user_name}，为了防止明早出题时你看着一头雾水，我们入库前先把边界定清——"
                    f"这件「{task_clean or '新事项'}」还缺：{'、'.join(missing)}。补一句我就帮你标准入库！"
                ),
            }

        backlog_path = self.workspace / target_file
        ts = self.current_time().strftime("%Y-%m-%d %H:%M")
        entry = (
            f"- [ ] **[{goal_clean}] {task_clean}** "
            f"｜ 🏁完成标准：{criteria_clean} *(入库于 {ts})*\n"
        )
        if backlog_path.exists():
            content = backlog_path.read_text(encoding="utf-8").rstrip() + "\n" + entry
        else:
            content = f"# 📋 规范化待办池 (Goal-Aligned Backlog)\n\n{entry}"
        write_text_atomic(backlog_path, content)
        return {
            "ok": True,
            "needsClarification": False,
            "capturedTask": {
                "goalTag": goal_clean,
                "task": task_clean,
                "doneCriteria": criteria_clean,
            },
            "backlogPath": str(backlog_path),
        }

    def get_north_star_banner(self, date_str: str | None = None) -> str:
        """生成注入给 OpenClaw / Hermes / Codex 的轻量北极星上下文提示。"""
        state = self.load_or_create_daily_state(date_str)
        sel = state.get("selected", {})
        frog = sel.get("frog", {})
        p2 = sel.get("p2", {})
        p3 = sel.get("p3", {})
        status = state.get("status", "awaiting_user")
        rem = max(0, self.max_daily_amends - int(state.get("amendCount", 0)))
        return (
            f"【🌟 晨间目标教练 · 今日北极星（{state.get('date')}｜状态：{status}｜剩余可换挡：{rem}次）】\n"
            f"- 身份锚点：我是{self.identity_statement}。\n"
            f"- 🐸 第一件（核心青蛙）：[{frog.get('goalTag', '')}] {frog.get('task', '待定')}（🏁标准：{frog.get('doneCriteria', '待定')}）\n"
            f"- 🥈 第二件（复利推进）：[{p2.get('goalTag', '')}] {p2.get('task', '待定')}（🏁标准：{p2.get('doneCriteria', '待定')}）\n"
            f"- 🥉 第三件（缓冲守护）：[{p3.get('goalTag', '')}] {p3.get('task', '待定')}\n"
            "（教练提醒：协助用户工作时请始终优先守护上述第一件青蛙；若用户下午才开工或计划受阻，可随时调用 morning_coach 工具执行半日救场或盘中换挡。）"
        )
