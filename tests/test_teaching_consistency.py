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

    def test_python_core_and_node_adapter_prompt_injection_are_identical(self) -> None:
        """唯一主机 normalizer.py 与 hook-adapter.mjs 的 buildPromptInjection 输出必须逐字一致。"""
        norm_spec = importlib.util.spec_from_file_location("polaris_core_norm", ROOT / "plugin" / "normalizer.py")
        assert norm_spec is not None and norm_spec.loader is not None
        norm_mod = importlib.util.module_from_spec(norm_spec)
        norm_spec.loader.exec_module(norm_mod)

        shadow_state = json.loads((ROOT / "fixtures" / "base-state.json").read_text(encoding="utf-8"))
        self.assertEqual(norm_mod.build_prompt_injection(shadow_state, "turn-x"), self.injection)

        live_state = dict(shadow_state)
        live_state["kind"] = "morning"
        live_state["mode"] = "live"
        live_state["replyOwner"] = "main_agent_v2"
        live_state["v2Pilot"] = {"enabled": True, "mode": "live"}
        self.assertEqual(norm_mod.build_prompt_injection(live_state, "turn-x"), self.live_injection)

    def test_hermes_thin_adapter_delegates_to_core(self) -> None:
        """Hermes 薄插头直接复用 normalizer.py 完成入站注入与契约提交。"""
        import shutil
        import tempfile

        hermes_spec = importlib.util.spec_from_file_location(
            "polaris_hermes_adapter", ROOT / "plugin" / "adapters" / "hermes" / "__init__.py"
        )
        assert hermes_spec is not None and hermes_spec.loader is not None
        hermes_mod = importlib.util.module_from_spec(hermes_spec)
        hermes_spec.loader.exec_module(hermes_mod)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "2026-08-04-morning-v2-shadow.json"
            shutil.copyfile(ROOT / "fixtures" / "base-state.json", state_path)

            hooks: dict[str, object] = {}
            tools: dict[str, object] = {}

            class DummyHermesCtx:
                def register_hook(self, name: str, fn: object) -> None:
                    hooks[name] = fn

                def register_tool(self, schema: dict, handler: object) -> None:
                    tools[schema["name"]] = handler

            registered = hermes_mod.register(
                DummyHermesCtx(),
                {"mode": "shadow", "statePath": str(state_path), "expectedSenderId": "owner-001"},
            )
            self.assertIn("pre_llm_call", hooks)
            self.assertIn("post_llm_call", hooks)
            self.assertIn("polaris_morning_commit", tools)

            pre = registered["pre_llm_call"]({"session_id": "hermes-1", "user_id": "owner-001", "turn_id": "h-1", "prompt": "1A 2B 3B"})
            self.assertIsNotNone(pre)
            self.assertIn("MORNING_V2_CONTRACT", pre["prependContext"])

            tool_res = json.loads(
                registered["polaris_morning_commit"](
                    {
                        "intent": "update",
                        "replyKind": "draft_update",
                        "userPrompt": "1A 2B 3B",
                        "visibleText": "当前版本：完成著作权案证据目录；推进 AI 商业化最小产出；不排第三件，留缓冲。",
                        "operations": [
                            {"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"},
                            {"slot": "p2", "action": "select", "choice": "B", "evidence": "2B"},
                            {"slot": "p3", "action": "select", "choice": "B", "evidence": "3B"},
                        ],
                    }
                )
            )
            self.assertEqual(tool_res["decision"]["action"], "continue")
            updated_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(updated_state["status"], "draft_ready")
            self.assertEqual(updated_state["stateRevision"], 2)

    def test_v0_0_1_manifests_and_root_entrypoints_aligned(self) -> None:
        """所有平台清单与根目录 GitHub 直装入口版本必须统一为 0.0.1。"""
        json_manifests = [
            ROOT / "package.json",
            ROOT / "openclaw.plugin.json",
            ROOT / "plugin" / "package.json",
            ROOT / "plugin" / "openclaw.plugin.json",
            ROOT / ".codex-plugin" / "plugin.json",
            ROOT / "plugin" / "adapters" / "codex" / "plugin.json",
        ]
        for path in json_manifests:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data.get("version"), "0.0.1", f"{path} version must be 0.0.1")

        for yaml_path in (ROOT / "plugin.yaml", ROOT / "plugin" / "adapters" / "hermes" / "plugin.yaml"):
            text = yaml_path.read_text(encoding="utf-8")
            self.assertIn('version: "0.0.1"', text, f"{yaml_path} version must be 0.0.1")

        root_hermes_spec = importlib.util.spec_from_file_location("polaris_root_hermes", ROOT / "__init__.py")
        assert root_hermes_spec is not None and root_hermes_spec.loader is not None
        root_hermes = importlib.util.module_from_spec(root_hermes_spec)
        root_hermes_spec.loader.exec_module(root_hermes)
        self.assertTrue(callable(root_hermes.register))

    def test_feishu_presentation_card_spec_compliance(self) -> None:
        """飞书 MessagePresentation 交互卡片必须全部采用 command 按钮且数量<=20、文字<=40。"""
        norm_spec = importlib.util.spec_from_file_location("polaris_core_feishu", ROOT / "plugin" / "normalizer.py")
        assert norm_spec is not None and norm_spec.loader is not None
        norm_mod = importlib.util.module_from_spec(norm_spec)
        norm_spec.loader.exec_module(norm_mod)

        state = json.loads((ROOT / "fixtures" / "base-state.json").read_text(encoding="utf-8"))
        card = norm_mod.build_feishu_presentation(state)
        self.assertIn("blocks", card)
        buttons = [
            btn
            for block in card["blocks"]
            if block.get("type") == "actions"
            for btn in block.get("buttons", [])
        ]
        self.assertGreater(len(buttons), 0)
        self.assertLessEqual(len(buttons), 20)
        for btn in buttons:
            self.assertLessEqual(len(btn["label"]), 40)
            self.assertEqual(btn["action"]["type"], "command")
            self.assertTrue(btn["action"]["command"])


if __name__ == "__main__":
    unittest.main()
