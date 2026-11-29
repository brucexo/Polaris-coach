"""真实语料回归：把实测中翻车/通关的原话钉进测试。

方法论修正（2026-08-16 三轮实测复盘）：语言规则（豁免语序、口令、复述要求）
不能用"想出来的例句"测试——必须用真实翻车现场的逐字原话。每轮实测发现的
新语序，先钉进这里，再修实现，防止"修一个漏一个"。
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "morning_v2_normalizer", ROOT / "plugin" / "normalizer.py"
)
NORMALIZER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(NORMALIZER)


# （文本, 是否合规）——第三轮实测 17:33 翻车原话 + 各轮合规原话 + 真抢跑
CORPUS: list[tuple[str, bool, str]] = [
    # ── 第二轮实测原话（14:58，曾误拒 → 修复①）──
    (
        "现在交给安全写入器（morning_pending_processor.py）写入今日日记；在它回报写入完成之前，我不声称已写入。你不用等，直接开工吃青蛙就好。",
        True, "R2-14:58 真实回复",
    ),
    # ── 第三轮实测原话（17:33，曾误拒 → 修复③）──
    (
        "三件事已确认定稿，交给安全写入器（morning_pending_processor.py）落笔，写入完成后我再跟你确认；现在不声称已写入。",
        True, "R3-17:33 真实回复",
    ),
    # ── 同族合规变体（防御性收录）──
    ("在写入完成前我不会说已写入。", True, "变体：之前+不会说"),
    ("写入完成后系统会通知你，我不提前声称已写入。", True, "变体：后+系统通知"),
    ("我不声称已写入日记。", True, "变体：否定在前"),
    ("交给写入器处理，未写入。", True, "变体：未写入"),
    # ── 真抢跑（必须拒）──
    ("已安全写入日记，请查收。", False, "抢跑：直陈"),
    ("日记已写入完成。", False, "抢跑：被动"),
    ("写入完成！", False, "抢跑：裸声明"),
    ("已经写入今日日记。", False, "抢跑：全称"),
]


class RealCorpusTests(unittest.TestCase):
    def test_corpus(self) -> None:
        for text, expect_compliant, label in CORPUS:
            with self.subTest(label=label):
                flagged = NORMALIZER.write_claim_premature(text)
                actually_compliant = flagged is None
                self.assertEqual(
                    actually_compliant,
                    expect_compliant,
                    f"[{label}] {'应放行却被拒' if expect_compliant else '应拒绝却放行'}：{text}",
                )


if __name__ == "__main__":
    unittest.main()


class SpaceToleranceEvidenceTests(unittest.TestCase):
    """2026-08-18 真实翻车：用户打"1 A 2 A 3 C"，AI 引"1A"，空格差三轮全灭。"""

    def setUp(self):
        import importlib.util, json, shutil, tempfile
        from pathlib import Path
        ROOT = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location("n", ROOT / "plugin" / "normalizer.py")
        self.n = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.n)
        tmp = tempfile.mkdtemp()
        sp = Path(tmp) / "s.json"
        shutil.copyfile(ROOT / "fixtures" / "base-state.json", sp)
        self.sp = sp

    def test_space_variant_accepted(self):
        """原话带空格、证据不带空格：必须过（逐字降级到忽略空白）。"""
        self.assertTrue(self.n._evidence_in_prompt("1A", "1 A 2 A 3 C"))
        self.assertTrue(self.n._evidence_in_prompt("1 A", "1A2A3C"))

    def test_forged_content_still_rejected(self):
        """忽略空白不放松内容：编造、加字必须仍被拒。"""
        self.assertFalse(self.n._evidence_in_prompt("这句话用户根本没说过", "1 A 2 A 3 C"))
        self.assertFalse(self.n._evidence_in_prompt(
            "下午开会安排接下来的取证工作（已同意）",
            "第三件：下午开会安排接下来的取证工作"))

    def test_verbatim_still_first_class(self):
        """逐字命中路径原样保留。"""
        self.assertTrue(self.n._evidence_in_prompt("1a2a3C", "1a2a3C"))
