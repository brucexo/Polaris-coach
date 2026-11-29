#!/usr/bin/env bash
# Polaris-coach v0.0.1 - Single-Host Thin-Adapter Installer
# Usage:
#   ./scripts/install.sh --target openclaw|hermes|pi|dsh|codex [--dry-run]
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET=""
DRY_RUN=0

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
    -h|--help)
      echo "Usage: $0 --target <openclaw|hermes|pi|dsh|codex> [--dry-run]"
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
