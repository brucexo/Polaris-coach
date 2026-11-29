#!/usr/bin/env bash
# Polaris-coach v0.0.1 - Unified Automated Test Suite
set -u
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

green=0
red=0
red_names=()

run_suite() {
  local label="$1"; shift
  echo
  echo "════════ $label ════════"
  if "$@"; then
    green=$((green+1))
  else
    red=$((red+1))
    red_names+=("$label")
  fi
}

run_suite "① 场景套件 (test_scenarios.py)" env PYTHONDONTWRITEBYTECODE=1 python3 tests/test_scenarios.py
run_suite "② 真实语料、唯一主机与薄插头/v0.0.1 清单一致性回归 (python unittest)" env PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests/test_real_corpus.py tests/test_teaching_consistency.py
run_suite "③ 钩子单元、SDK 合规、薄插头桥与集成测试 (node --test)" node --test tests/hook-adapter.test.mjs tests/inject-scope.test.mjs tests/integration.test.mjs tests/bridge-fix.test.mjs

echo
echo "════════ 汇总：$green 套绿 / $red 套红 ════════"
for name in "${red_names[@]:-}"; do
  [ -n "$name" ] && echo "  红：$name"
done
[ "$red" -eq 0 ]
