#!/usr/bin/env python3
"""晨间流程脚本共用的路径与环境变量解析（2026-11-29 入库时补充）。

背景：这些脚本原先住在 ~/.openclaw/workspace/custom/scripts/morning_flow/，
路径与收件人全部写死为开发者本机的家目录。入库到公开仓库后：
- 路径一律「默认 ~/.openclaw/...，环境变量可覆盖」，不再出现任何真实家目录；
- 收件人 ID 不写默认值，只从环境变量读取（见 morning_delivery.py / morning_collect.py），
  cron 子进程不一定继承网关环境，所以会退回去读 ~/.openclaw/.env。
"""

from __future__ import annotations

import os
from pathlib import Path


def openclaw_home() -> Path:
    """OpenClaw 根目录：$OPENCLAW_HOME，默认 ~/.openclaw。"""
    return Path(os.environ.get("OPENCLAW_HOME", str(Path.home() / ".openclaw")))


def openclaw_workspace() -> Path:
    """OpenClaw 工作区：$OPENCLAW_WORKSPACE，默认 ~/.openclaw/workspace。"""
    return Path(os.environ.get("OPENCLAW_WORKSPACE", str(openclaw_home() / "workspace")))


def env_or_dotenv(name: str, default: str = "") -> str:
    """读环境变量；为空时退回 ~/.openclaw/.env（KEY=VALUE 一行一个，# 开头为注释）。"""
    value = os.environ.get(name)
    if value:
        return value
    env_file = os.environ.get("OPENCLAW_ENV_FILE", str(openclaw_home() / ".env"))
    try:
        for raw in Path(env_file).read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            if key.strip() == name:
                return val.strip().strip('"').strip("'")
    except (OSError, UnicodeDecodeError):
        pass
    return default


def resolve_plugin_dir() -> str:
    """验收员 normalizer.py 所在目录（以「网关实际在跑的那一份」为准）。

    优先级：
      1. $MORNING_PLUGIN_DIR
      2. `openclaw plugins install git:…` 的安装位置 ~/.openclaw/git/*/repo/plugin（取最新修改的一份）
      3. install.sh --target openclaw 的链接位置 ~/.openclaw/plugins/morning-main-agent-v2
      4. 旧的 experiments/ 约定（现场机器上该目录已不存在，仅作兜底）
    """
    env = os.environ.get("MORNING_PLUGIN_DIR", "")
    if env:
        return env
    home = openclaw_home()
    git_installed = sorted(
        home.glob("git/*/repo/plugin"),
        key=lambda p: _mtime(p / "normalizer.py"),
        reverse=True,
    )
    candidates = (
        *git_installed,
        home / "plugins" / "morning-main-agent-v2",
        home / "workspace" / "experiments" / "morning-main-agent-v2" / "plugin",
    )
    for cand in candidates:
        if (cand / "normalizer.py").exists():
            return str(cand)
    return str(home / "plugins" / "morning-main-agent-v2")


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0
