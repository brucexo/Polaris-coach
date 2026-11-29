#!/usr/bin/env python3
"""Feishu Native Interactive Card Builder (OpenClaw MessagePresentation contract).

Why this module exists:
`@openclaw/feishu` does NOT support `ask_user` (`action.type: "question"`), which
degrades to plain text in Feishu. Instead, `@openclaw/feishu` natively renders
`MessagePresentation` cards whose buttons use `action: { type: "command", command: "..." }`
into genuine Feishu Interactive Cards (`tag: "button"` with signed `ocf1` callbacks).

Every card produced here strictly obeys `FEISHU_PRESENTATION_CAPABILITIES`:
- maxActions <= 20
- maxActionsPerRow <= 5
- maxLabelLength <= 40 characters
- maxValueBytes <= 1024 bytes
"""

from __future__ import annotations

from typing import Any
from .engine import METHODOLOGIES, NOISE_CATEGORIES


def _cmd_button(
    label: str,
    command: str,
    style: str = "secondary",
) -> dict[str, Any]:
    # Feishu button label limit is 40 chars
    safe_label = label[:38] + "…" if len(label) > 39 else label
    return {
        "label": safe_label,
        "style": style,
        "action": {
            "type": "command",
            "command": command,
        },
    }


def build_onboarding_card(
    onboarding: dict[str, Any],
    user_name: str = "博哥",
) -> dict[str, Any]:
    """Build 4-step interactive Feishu onboarding & goal-discovery card."""
    step = int(onboarding.get("step", 1))
    if onboarding.get("completed"):
        return {
            "text": f"🎉 {user_name}，晨间目标教练初始化已完成！你的核心目标已写入 `GOALS.md`。",
            "presentation": {
                "title": "🎉 晨间目标教练 · 初始化完成",
                "tone": "success",
                "blocks": [
                    {
                        "type": "text",
                        "text": (
                            f"**{user_name}，你的《核心目标与身份北极星 (GOALS.md)》已就绪！**\n\n"
                            f"- **规划流派**：{METHODOLOGIES.get(onboarding.get('methodology', 'dual_flywheel'), {}).get('name')}\n"
                            f"- **高杠杆动作**：{' / '.join(onboarding.get('highLeverageActions', []))}\n"
                            "- **防崩盘保护**：每天支持「🌤️ 晚起半日救场」与最多 2 次「🔄 盘中科学换挡」"
                        ),
                    },
                    {
                        "type": "buttons",
                        "buttons": [
                            _cmd_button("🚀 立即打开今日三件事卡片", "morning:card", "primary"),
                            _cmd_button("🔄 重新校准目标 (1/4)", "morning:init:start", "secondary"),
                        ],
                    },
                ],
            },
        }

    if step == 1:
        text_body = (
            f"👋 欢迎使用晨间目标教练，**{user_name}**！\n"
            "受《最重要的事只有一件》启发，我们每天**先把最重要的第 1 件事（青蛙）死死绑在你的核心目标上**。\n\n"
            "**第 1/4 步：请选择最适合你的「每日三件事配比流派」**（直接点击下方飞书按钮）：\n"
            "- **🚀 模式② 双飞轮复利（推荐）**：1件当下主业高杠杆青蛙 + 1件未来复利飞轮基建 + 1件弹性缓冲\n"
            "- **🐸 模式① 单点突破+缓冲**：1件唯一核心大青蛙 + 1件重要推进 + 1件默认留白防崩盘\n"
            "- **🪨 模式③ 大岩石+杂事盒**：1件核心大岩石 + 1件关键协同 + 1个下午30分钟杂事集中盒\n"
            "- **✅ 模式④ 极简三要事 MIT**：每天3件当日必闭环要事"
        )
        return {
            "text": text_body,
            "presentation": {
                "title": "🎯 教练初始化 (1/4)：选择每日规划方法论",
                "tone": "info",
                "blocks": [
                    {"type": "text", "text": text_body},
                    {
                        "type": "buttons",
                        "buttons": [
                            _cmd_button("🚀 模式② 双飞轮复利(推荐)", "morning:init:mode:dual_flywheel", "primary"),
                            _cmd_button("🐸 模式① 单点突破+缓冲", "morning:init:mode:one_thing_buffer", "secondary"),
                            _cmd_button("🪨 模式③ 大岩石+杂事盒", "morning:init:mode:big_rock_batch", "secondary"),
                            _cmd_button("✅ 模式④ 极简三要事MIT", "morning:init:mode:mit_three", "secondary"),
                        ],
                    },
                ],
            },
        }

    if step == 2:
        text_body = (
            "**第 2/4 步：设置你的「早/晚规划时间点」**\n\n"
            "- **🌙 晚间预演 + ☀️ 晨间唤醒（强烈推荐）**：晚上 21:30 顺手点选好明天的三件事，把脑子里的事卸下来装进系统、安心入睡不失眠；次日早 08:00 收到卡片点一下直接开干！\n"
            "- **☀️ 仅晨间定稿**：每天早上 08:00 推送卡片当场选。"
        )
        return {
            "text": text_body,
            "presentation": {
                "title": "⏰ 教练初始化 (2/4)：早/晚唤醒时间点",
                "tone": "info",
                "blocks": [
                    {"type": "text", "text": text_body},
                    {
                        "type": "buttons",
                        "buttons": [
                            _cmd_button("🌙 晚21:30预演 + ☀️ 早08:00唤醒", "morning:init:schedule:evening_and_morning", "primary"),
                            _cmd_button("☀️ 仅早08:00晨间定稿", "morning:init:schedule:morning_only", "secondary"),
                        ],
                    },
                ],
            },
        }

    if step == 3:
        if onboarding.get("needsInspiration"):
            return build_socratic_goal_card(user_name)
        text_body = (
            "**第 3/4 步：锁定本阶段「高杠杆动作分类」（用来过滤日常噪音的尺子）**\n\n"
            "为了达成你的目标，每天固定的时间和精力必须绑在**能直接产生结果的动作**上。\n"
            "你可以直接点选下方的典型高杠杆组合，或者点**「💡 我还没想透，请教练启发我」**："
        )
        return {
            "text": text_body,
            "presentation": {
                "title": "🧭 教练初始化 (3/4)：核心目标与高杠杆动作",
                "tone": "info",
                "blocks": [
                    {"type": "text", "text": text_body},
                    {
                        "type": "buttons",
                        "buttons": [
                            _cmd_button("🔥 双核：主业成交回款 + AI商业化产出", "morning:init:goal_preset:dual_core", "primary"),
                            _cmd_button("💰 业绩攻坚：客户成交 + 收款 + 拓客", "morning:init:goal_preset:deal_and_cash", "secondary"),
                            _cmd_button("🤖 产品飞轮：MVP交付 + 种子用户实测", "morning:init:goal_preset:ai_flywheel", "secondary"),
                            _cmd_button("💡 我还没想透，请教练用倒推法启发我", "morning:init:inspire", "success"),
                        ],
                    },
                ],
            },
        }

    # Step 4
    text_body = (
        f"**第 4/4 步：激活「正向身份锚点」与「渐进式噪音观察员」**\n\n"
        f"- **🌟 你的身份定位**：*“我是{user_name}，一个先做对的事、言出必行、能兑现给自己承诺的人。”*\n"
        "- **🔍 渐进式噪音观察**：无需你现在凭空猜自己会被什么杂事打断——以后每天卡片上会附带 1 个轻量按钮，在日常记录中自动帮你揪出「隐形时间小偷」！\n\n"
        "点击下方按钮即可生成 `GOALS.md` 并完成初始化："
    )
    return {
        "text": text_body,
        "presentation": {
            "title": "🌟 教练初始化 (4/4)：身份锚点与完成激活",
            "tone": "success",
            "blocks": [
                {"type": "text", "text": text_body},
                {
                    "type": "buttons",
                    "buttons": [
                        _cmd_button("✅ 完成初始化并生成 GOALS.md", "morning:init:finish", "success"),
                        _cmd_button("⬅️ 返回重选目标动作", "morning:init:inspire", "secondary"),
                    ],
                },
            ],
        },
    }


def build_socratic_goal_card(user_name: str = "博哥") -> dict[str, Any]:
    """苏格拉底式教练启发卡：当用户没想清楚高杠杆动作时，用《最重要的事只有一件》焦点问题引发思考。"""
    text_body = (
        f"💡 **{user_name}，我们用《最重要的事只有一件》里的「焦点倒推问题」来帮你长出自己的答案**：\n\n"
        "> **“如果本月你只集中精力做好一类动作，就能让业绩翻倍或项目破局变得顺理成章，那个动作卡在下面哪个环节？”**\n\n"
        "1. **【临门一脚转化与回款】**：其实不缺线索，缺的是把已谈过的客户推进到**签单成交**、把已交付的**应收款收回账上**；\n"
        "2. **【新价值飞轮最小闭环】**：传统业务能自己转，最该花精力的是把 **AI 商业化工具做出1个能让真实客户买单的最小原型**；\n"
        "3. **【既要守住当下粮仓，又要种下未来果树】**：上午死守**主业成交与收款**，下午雷打不动推进1小时 **AI 商业化产出**。\n\n"
        "*(你也可以直接在聊天框打字或发语音告诉我你的具体目标，我会帮你提炼成标准高杠杆动作！)*"
    )
    return {
        "text": text_body,
        "presentation": {
            "title": "💡 教练启发式倒推：找到你的最高杠杆动作",
            "tone": "info",
            "blocks": [
                {"type": "text", "text": text_body},
                {
                    "type": "buttons",
                    "buttons": [
                        _cmd_button("选3：上午主业成交回款 + 下午AI飞轮", "morning:init:goal_preset:dual_core", "primary"),
                        _cmd_button("选1：全力攻克客户成交与应收款回笼", "morning:init:goal_preset:deal_and_cash", "secondary"),
                        _cmd_button("选2：全力攻克AI商业化最小买单闭环", "morning:init:goal_preset:ai_flywheel", "secondary"),
                    ],
                },
            ],
        },
    }


def build_proposal_card(
    state: dict[str, Any],
    user_name: str = "博哥",
    identity_statement: str = "一个先做对的事、言出必行、能兑现给自己承诺的人",
    is_afternoon_late: bool = False,
) -> dict[str, Any]:
    """构建早/晚三件事选择与一键定稿飞书交互式卡片。"""
    date_str = state.get("date", "")
    cands = state.get("candidates", {})
    sel = state.get("selected", {})
    codes = state.get("selectedCodes", {})
    method = METHODOLOGIES.get(state.get("methodology", "dual_flywheel"), METHODOLOGIES["dual_flywheel"])

    late_banner = (
        f"\n> 🌤️ **教练贴心提示**：现在已是下午时段，身体休息好了再出发刚刚好！建议直接点击下方 **「🌤️ 晚起·半日救场(只保1件)」**，卸下包袱轻松赢下今天。\n"
        if is_afternoon_late and not state.get("halfDayMode")
        else ""
    )

    def render_slot_section(slot_key: str, icon: str, title: str) -> str:
        cur_code = codes.get(slot_key, "A")
        cur_item = sel.get(slot_key, {})
        lines = [
            f"**{icon} {title}** *(当前已选 {cur_code})*",
            f"- 👉 **当前锁定**：`[{cur_item.get('goalTag', '')}]` **{cur_item.get('task', '')}**",
            f"  - 🏁 **今日完成标准**：{cur_item.get('doneCriteria', '今日闭环')}",
        ]
        if cur_item.get("benefitNote"):
            lines.append(f"  - 💡 **正向收益**：{cur_item['benefitNote']}")
        opts = []
        for code in ("A", "B", "C", "D"):
            c_item = cands.get(slot_key, {}).get(code)
            if c_item and c_item.get("task"):
                mark = "✅" if cur_code == code else "⬜"
                opts.append(f"  {mark} `{code}`: [{c_item.get('goalTag', '')}] {c_item.get('task')}")
        if opts:
            lines.append("  *备选切换*：\n" + "\n".join(opts))
        return "\n".join(lines)

    text_body = "\n\n".join([
        f"🌅 **早安，{user_name}！每一个兑现承诺的今天，都在塑造那个【{identity_statement}】。**",
        f"📐 **当前规划流派**：{method['name']}" + late_banner,
        render_slot_section("frog", "🐸", "第一件｜唯一核心青蛙（先守住它，今天就赢了80%）"),
        render_slot_section("p2", "🥈", "第二件｜复利飞轮推进"),
        render_slot_section("p3", "🥉", "第三件｜缓冲护城河"),
        "*(直接点击下方按钮切换选项或一键写入日记；想自定义内容或修改完成标准，直接打字/发语音告诉我就行！)*",
    ])

    buttons = [
        _cmd_button("✅ 确认定稿·写入今日日记", "morning:confirm", "success"),
        _cmd_button("🌤️ 晚起·半日救场(只保1件)", "morning:rescue:halfday", "primary"),
        _cmd_button("🐸 第一件选A", "morning:pick:frog:A", "secondary"),
        _cmd_button("🐸 第一件选B", "morning:pick:frog:B", "secondary"),
        _cmd_button("🐸 第一件选C", "morning:pick:frog:C", "secondary"),
        _cmd_button("🥈 第二件选A", "morning:pick:p2:A", "secondary"),
        _cmd_button("🥈 第二件选B", "morning:pick:p2:B", "secondary"),
        _cmd_button("🥈 第二件选C", "morning:pick:p2:C", "secondary"),
        _cmd_button("🥉 第三件留缓冲(A)", "morning:pick:p3:A", "secondary"),
        _cmd_button("🥉 第三件杂事盒(B)", "morning:pick:p3:B", "secondary"),
        _cmd_button("🎯 重新校准目标(/morning-init)", "morning:init:start", "secondary"),
    ]

    return {
        "text": text_body,
        "presentation": {
            "title": f"☀️ 晨间目标教练｜{date_str} 今日聚焦拍板",
            "tone": "info",
            "blocks": [
                {"type": "text", "text": text_body},
                {"type": "divider"},
                {
                    "type": "context",
                    "text": "点选下方按钮 0.1 秒即时切换；写进日记后全天还支持 2 次「盘中科学换挡」。",
                },
                {"type": "buttons", "buttons": buttons},
            ],
        },
    }


def build_written_card(
    write_result: dict[str, Any],
    user_name: str = "博哥",
    identity_statement: str = "一个先做对的事、言出必行、能兑现给自己承诺的人",
) -> dict[str, Any]:
    """构建日记写入成功（或盘中换挡重签成功）后的飞书回执卡片。"""
    state = write_result.get("state", {})
    date_str = state.get("date", "")
    is_amend = bool(write_result.get("isAmend"))
    rem = int(write_result.get("remainingAmends", 2))
    focus_md = str(write_result.get("focusMarkdown") or "").strip()
    journal_path = str(write_result.get("journalPath") or "")

    header_line = (
        f"🔄 **{user_name}，盘中科学换挡已安全更新至日记！（今日剩余可换挡：{rem} 次）**\n"
        "> 发现计划与现实不符时果断校准边界，而不是硬扛或摆烂——这正是你【对真实结果负责】的掌控力！"
        if is_amend
        else f"✅ **{user_name}，今日三件事已安全备份并写入日记！**\n"
        f"> 你又一次用行动投票，证明自己是【{identity_statement}】。现在心无旁骛，先拿下第一只青蛙！"
    )

    text_body = f"{header_line}\n\n---\n{focus_md}\n---\n📁 **日记文件**：`{journal_path}`"

    buttons = [
        _cmd_button(f"🔧 计划不顺·盘中换挡(剩{rem}次)", "morning:pivot:menu", "primary"),
        _cmd_button("🌤️ 切换为半日救场(只保1件)", "morning:rescue:halfday", "secondary"),
        _cmd_button("📋 查看当前卡片", "morning:card", "secondary"),
    ]

    return {
        "text": text_body,
        "presentation": {
            "title": f"{'🔄 盘中换挡已更新日记' if is_amend else '✅ 今日承诺已写入日记'}｜{date_str}",
            "tone": "success",
            "blocks": [
                {"type": "text", "text": text_body},
                {
                    "type": "context",
                    "text": "想追加临时事项可直接发「补一条：xxx」；若做了一半发现计划不合适，可点击下方盘中换挡。",
                },
                {"type": "buttons", "buttons": buttons},
            ],
        },
    }


def build_pivot_menu_card(
    state: dict[str, Any],
    user_name: str = "博哥",
) -> dict[str, Any]:
    """构建盘中科学换挡 + 渐进式噪音记录卡片。"""
    rem = max(0, int(state.get("maxDailyAmends", 2)) - int(state.get("amendCount", 0)))
    frog = state.get("selected", {}).get("frog", {})
    text_body = (
        f"🔧 **{user_name}，计划推进不顺或今天开机晚了？别担心，我们做一次零挫败的「盘中科学换挡」**（今日剩余 **{rem}** 次）：\n\n"
        f"当前第一件青蛙：**{frog.get('task', '')}**\n"
        f"原定完成标准：{frog.get('doneCriteria', '')}\n\n"
        "**请选择最符合当下实际情况的换挡方式**：\n"
        "1. **📉 降级保底（推荐）**：方向是对的，只是今天吃不下这么大块——把完成标准砍半到今天100%能交差的边界；\n"
        "2. **🌤️ 晚起·半日救场**：今天睡晚了或上午被占了——直接把 #2、#3 转入缓冲，只保 #1 的2小时最小必胜版；\n"
        "3. **🔀 换道止损**：这件事卡在外部条件做不了——把原任务合理挂起，换备选任务顶上；\n"
        "4. **⏸️ 能量回血日**：今天身心俱疲——主动降为只做 30 分钟最小动作，守住不断更底线。\n\n"
        "*(顺手点一下最下方按钮，帮教练记录一下今天是被什么干扰了，帮你积累真实的防噪音画像)*"
    )
    buttons = [
        _cmd_button("📉 降级保底(调小完成标准)", "morning:pivot:downgrade", "primary"),
        _cmd_button("🌤️ 半日救场(只保1件小青蛙)", "morning:rescue:halfday", "success"),
        _cmd_button("🔀 换道止损(切换第一件任务)", "morning:pivot:swap", "secondary"),
        _cmd_button("⏸️ 能量回血日(30分钟保底)", "morning:pivot:minimal", "secondary"),
        _cmd_button("🔍 干扰源：熟人请托/社交", "morning:noise:friend_request", "secondary"),
        _cmd_button("🔍 干扰源：抠细节完美主义", "morning:noise:perfectionism", "secondary"),
        _cmd_button("🔍 干扰源：突发行政杂事", "morning:noise:admin_trivia", "secondary"),
        _cmd_button("🔍 干扰源：晚睡/精力不足", "morning:noise:energy_low", "secondary"),
    ]
    return {
        "text": text_body,
        "presentation": {
            "title": f"🔧 盘中科学换挡 & 噪音记录（今日剩余 {rem} 次）",
            "tone": "warning",
            "blocks": [
                {"type": "text", "text": text_body},
                {"type": "buttons", "buttons": buttons},
            ],
        },
    }
