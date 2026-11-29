"""教学文本 vs 校验器口径一致性。

buildPromptInjection 教的每条硬规则，必须与 normalizer.py 实际校验的规则字面
同源。历史上发生过两次教学与校验器脱节的事故（task vs value 字段名、C 选项
被教学遗漏），此测试在每次改动后自动拦住这类脱节。
"""
from __future__ import annotations

import importlib.util
import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "morning_v2_hook_adapter", ROOT / "plugin" / "hook-adapter.mjs"
)


class TeachingConsistencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import subprocess

        script = (
            "import { readFileSync } from 'node:fs';"
            "import { buildPromptInjection } from " + json.dumps(str(ROOT / "plugin" / "hook-adapter.mjs")) + ";"
            "const state = JSON.parse(readFileSync(" + json.dumps(str(ROOT / "fixtures" / "base-state.json")) + ", 'utf8'));"
            "console.log(JSON.stringify({ injection: buildPromptInjection(state, 'turn-x') }));"
        )
        out = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            check=True,
        )
        cls.injection = json.loads(out.stdout)["injection"]

        # live 模式的注入单独生成：把 fixture 改成 live 状态（kind=morning + v2Pilot.live）
        state = json.loads((ROOT / "fixtures" / "base-state.json").read_text(encoding="utf-8"))
        state["kind"] = "morning"
        state["mode"] = "live"
        state["replyOwner"] = "main_agent_v2"
        state["v2Pilot"] = {"enabled": True, "mode": "live"}
        live_state_path = ROOT / "fixtures" / "live-state.tmp.json"
        live_state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        try:
            script_live = script.replace(
                json.dumps(str(ROOT / "fixtures" / "base-state.json")),
                json.dumps(str(live_state_path)),
            )
            out_live = subprocess.run(
                ["node", "-e", script_live],
                capture_output=True,
                text=True,
                check=True,
            )
            cls.live_injection = json.loads(out_live.stdout)["injection"]
        finally:
            live_state_path.unlink(missing_ok=True)

    def test_field_names_taught_match_validator(self) -> None:
        """教 replace/set 的字段名必须是 value，且不再教 task 写法。"""
        self.assertIn("字段名必须是 value", self.injection)
        self.assertNotIn("附 task 原文", self.injection)

    def test_finalize_contract_requirements_taught(self) -> None:
        """finalize 的 draftHash 字段与可见回复关键词都要教。"""
        self.assertIn("draftHash 字段", self.injection)
        self.assertIn("安全写入器", self.injection)
        self.assertIn("定稿口令", self.injection)
        for token in ("确认定稿", "就这样定", "可以定稿"):
            self.assertIn(token, self.injection)

    def test_clarify_contract_requirements_taught(self) -> None:
        self.assertIn("clarificationQuestion", self.injection)

    def test_visible_reply_hard_rules_taught(self) -> None:
        """📊流程状态条、收拢通知呈现原文、自查diff、缺失项提示都要教。"""
        for token in ("📊 流程｜", "Main Agent", "normalizer.py", "收拢通知", "自查 diff", "缺失项"):
            self.assertIn(token, self.injection)

    def test_runtime_mechanism_examples_cover_both_paths(self) -> None:
        """📊流程示例必须覆盖两条路径：三件齐（90秒收拢）与确认后写入。"""
        self.assertIn("确认后写入前", self.live_injection)
        self.assertIn("收拢通知", self.live_injection)
        self.assertIn("90秒", self.live_injection)


    def test_allowed_actions_and_choices_taught(self) -> None:
        for action in ("select", "replace", "buffer", "set"):
            self.assertIn(action, self.injection)
        # 2026-08-29 每槽 4 选项（A-D）：C 不再是自定义位，自定义改走 replace
        self.assertIn("选项 A-D", self.injection)
        self.assertIn("第三件不排", self.injection)


if __name__ == "__main__":
    unittest.main()
