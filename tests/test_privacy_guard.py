#!/usr/bin/env python3
"""仓库级隐私守卫：任何真实个人路径 / 账号 ID 都不得进入 Polaris-coach 仓库。

背景（2026-11-29）：晨间流程脚本入库时发现现场版本写死了开发者家目录、
飞书 open_id、Telegram chat id 与微信号。本测试用**规则**而非真实值来拦截，
真实值本身绝不写进本文件（微信号只保留 SHA-256，用于精确识别）。

规则：
1. 飞书 open_id：形如 ou_<20+ 位十六进制> 一律禁止；
2. 个人家目录：/home 下非占位符的用户路径一律禁止（README 示例用的 /home/your-user 属占位符）；
3. 渠道收件人被写成纯数字字面量（Telegram chat id 的典型形态）一律禁止；
4. 已知的那个微信号（仅以 SHA-256 记录）一律禁止。
"""

from __future__ import annotations

import hashlib
import os
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SKIP_DIRS = {
    ".git", "_legacy_vault", ".zcode", ".idea", ".vscode", "node_modules",
    "__pycache__", "state", "logs", "backups", "history", "assets",
}
TEXT_SUFFIXES = {
    ".py", ".mjs", ".ts", ".js", ".json", ".yaml", ".yml", ".md", ".sh",
    ".lobster", ".txt", ".reference", ".toml", ".gitignore", "",
}
# README 等文档里允许出现的占位符家目录
PLACEHOLDER_HOME_SEGMENTS = {"your-user", "user", "you", "username", "example", "xxx", "<user>"}

FEISHU_OPEN_ID = re.compile(r"\bou_[0-9a-f]{20,}\b")
HOME_PATH = re.compile(r"/home/([^/\s\"'`)\]]+)")
NUMERIC_TARGET = re.compile(r"""["']target["']\s*:\s*["'][0-9]{7,}["']""")
TOKEN = re.compile(r"[A-Za-z0-9_-]{6,}")
# 已泄露过一次的那个微信号，只保留摘要
KNOWN_WECHAT_ID_SHA256 = {
    "3abdbae542ecbd605811b3002fc2bfdbf571aab910a08044f4365dd8ebf915cd",
}


def iter_repo_files():
    me = Path(__file__).resolve()
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            if path == me:
                continue  # 规则文本本身必然含 /home/ 与 open_id 形态，不扫自己
            if path.suffix.lower() in TEXT_SUFFIXES or name in {".gitignore", ".mcp.json"}:
                yield path


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return ""


class PrivacyGuardTests(unittest.TestCase):
    def test_no_feishu_open_id_anywhere(self) -> None:
        hits = []
        for path in iter_repo_files():
            if FEISHU_OPEN_ID.search(read_text(path)):
                hits.append(str(path.relative_to(ROOT)))
        self.assertEqual(hits, [], f"发现飞书 open_id：{hits}（应改为环境变量 MORNING_PRIMARY_TARGET / MORNING_OWNER_SENDER_ID）")

    def test_no_personal_home_path(self) -> None:
        hits = []
        for path in iter_repo_files():
            for m in HOME_PATH.finditer(read_text(path)):
                if m.group(1) not in PLACEHOLDER_HOME_SEGMENTS:
                    hits.append(f"{path.relative_to(ROOT)}: /home/{m.group(1)}")
                    break
        self.assertEqual(hits, [], f"发现写死的个人家目录：{hits}（应改为 Path.home() / $OPENCLAW_WORKSPACE）")

    def test_no_numeric_recipient_literal(self) -> None:
        hits = []
        for path in iter_repo_files():
            if NUMERIC_TARGET.search(read_text(path)):
                hits.append(str(path.relative_to(ROOT)))
        self.assertEqual(hits, [], f"发现纯数字收件人字面量：{hits}（应改为环境变量 MORNING_FALLBACK_TARGET）")

    def test_no_known_wechat_id(self) -> None:
        hits = []
        for path in iter_repo_files():
            for token in TOKEN.findall(read_text(path)):
                if hashlib.sha256(token.encode("utf-8")).hexdigest() in KNOWN_WECHAT_ID_SHA256:
                    hits.append(str(path.relative_to(ROOT)))
                    break
        self.assertEqual(hits, [], f"发现已知微信号：{hits}")


if __name__ == "__main__":
    unittest.main()
