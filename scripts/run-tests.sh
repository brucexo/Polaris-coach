#!/usr/bin/env bash
# Polaris-coach (v2 baseline) - Unified Automated Test Suite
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
run_suite "② 真实语料与教学一致性回归 (python unittest)" env PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests/test_real_corpus.py tests/test_teaching_consistency.py
run_suite "③ 钩子单元与桥修复测试 (node --test)" node --test tests/hook-adapter.test.mjs tests/inject-scope.test.mjs tests/bridge-fix.test.mjs

echo
echo "════════ 汇总：$green 套绿 / $red 套红 ════════"
for name in "${red_names[@]:-}"; do
  [ -n "$name" ] && echo "  红：$name"
done
[ "$red" -eq 0 ]
