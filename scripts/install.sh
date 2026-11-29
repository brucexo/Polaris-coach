#!/usr/bin/env bash
# Polaris-coach v0.0.1 - Single-Host Thin-Adapter Installer
# Usage:
#   ./scripts/install.sh --target openclaw|hermes|pi|dsh|codex [--dry-run] [--with-flow-scripts]
#
# --with-flow-scripts（仅 openclaw）：把 scripts/morning_flow/ 里的晨间流程脚本
#   （出题/投递/收拢计时/安全写入器）放进 OpenClaw 工作区。插件钩子运行时会调用它们，
#   缺了就是"只有检查员、没人出题"的半套系统。只补缺失文件，绝不覆盖已有脚本。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET=""
DRY_RUN=0
WITH_FLOW_SCRIPTS=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target)
      TARGET="${2:-}"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --with-flow-scripts)
      WITH_FLOW_SCRIPTS=1
      shift
      ;;
    -h|--help)
      echo "Usage: $0 --target <openclaw|hermes|pi|dsh|codex> [--dry-run] [--with-flow-scripts]"
      echo "Note: Polaris-coach uses a single-active-host design. Install on ONE chosen host platform."
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

if [[ -z "$TARGET" ]]; then
  echo "Error: Please specify --target <openclaw|hermes|pi|dsh|codex>" >&2
  exit 1
fi

run_cmd() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] $*"
  else
    echo "[install] $*"
    "$@"
  fi
}

case "$TARGET" in
  openclaw)
    DEST="${HOME}/.openclaw/plugins/morning-main-agent-v2"
    run_cmd mkdir -p "$(dirname "$DEST")"
    run_cmd ln -sfn "$REPO_ROOT/plugin" "$DEST"
    echo "✅ Polaris-coach v0.0.1 linked for OpenClaw at: $DEST"
    if [[ "$WITH_FLOW_SCRIPTS" -eq 1 ]]; then
      WORKSPACE="${OPENCLAW_WORKSPACE:-$HOME/.openclaw/workspace}"
      FLOW_DEST="$WORKSPACE/custom/scripts/morning_flow"
      run_cmd mkdir -p "$FLOW_DEST"
      for f in "$REPO_ROOT"/scripts/morning_flow/*.py "$REPO_ROOT"/scripts/morning_flow/*.mjs; do
        name="$(basename "$f")"
        if [[ -e "$FLOW_DEST/$name" ]]; then
          echo "[skip] 已存在，不覆盖：$FLOW_DEST/$name"
        else
          run_cmd cp "$f" "$FLOW_DEST/$name"
        fi
      done
      cat <<'EOF'
ℹ️ 晨间流程脚本已就位。它们需要的环境变量（不写进仓库，放到 ~/.openclaw/.env 或 cron 环境里）：
   MORNING_OWNER_SENDER_ID   你的飞书 open_id（出题脚本兜底校验主人身份）
   MORNING_PRIMARY_TARGET    主渠道收件人（飞书 open_id）
   MORNING_FALLBACK_TARGET   兜底渠道收件人（Telegram chat id）
   MORNING_PLUGIN_DIR        可选：验收员 normalizer.py 所在目录（默认自动查找）
EOF
    fi
    ;;
  hermes)
    DEST="${HOME}/.hermes/plugins/polaris-coach"
    run_cmd mkdir -p "$(dirname "$DEST")"
    run_cmd ln -sfn "$REPO_ROOT" "$DEST"
    echo "✅ Polaris-coach v0.0.1 linked for Hermes Agent at: $DEST"
    ;;
  pi)
    DEST="${HOME}/.pi/agent/extensions/polaris-coach"
    run_cmd mkdir -p "$(dirname "$DEST")"
    run_cmd ln -sfn "$REPO_ROOT" "$DEST"
    echo "✅ Polaris-coach v0.0.1 linked for Pi at: $DEST"
    ;;
  dsh)
    DEST="${HOME}/.dsh/plugins/polaris-coach"
    run_cmd mkdir -p "$(dirname "$DEST")"
    run_cmd ln -sfn "$REPO_ROOT/plugin/adapters/dsh" "$DEST"
    echo "✅ Polaris-coach v0.0.1 linked for DSH at: $DEST"
    ;;
  codex)
    DEST="${HOME}/.codex/skills/polaris-coach"
    run_cmd mkdir -p "$(dirname "$DEST")"
    run_cmd ln -sfn "$REPO_ROOT/plugin/adapters/codex/skills/polaris-coach" "$DEST"
    echo "✅ Polaris-coach v0.0.1 skill linked for Codex CLI at: $DEST"
    ;;
  *)
    echo "Unsupported target: $TARGET (choose one of: openclaw, hermes, pi, dsh, codex)" >&2
    exit 1
    ;;
esac
