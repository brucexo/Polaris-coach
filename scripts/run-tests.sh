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
run_suite "② 真实语料、唯一主机、清单一致性与初始化引擎 (python unittest)" env PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests/test_real_corpus.py tests/test_teaching_consistency.py tests/test_init_engine.py
run_suite "③ 钩子单元、SDK 合规、薄插头桥、集成与初始化钩子测试 (node --test)" node --test tests/hook-adapter.test.mjs tests/inject-scope.test.mjs tests/integration.test.mjs tests/bridge-fix.test.mjs tests/init-hook.test.mjs tests/init-interview.test.mjs tests/init-arc.test.mjs tests/card-spec.test.mjs
run_suite "④ 晨间流程脚本单元测试 (scripts/morning_flow)" env PYTHONDONTWRITEBYTECODE=1 python3 -W ignore -m unittest discover -s scripts/morning_flow/tests -p "test_morning_*.py"
run_suite "⑤ 隐私守卫：仓库内不得出现真实路径/账号 ID" env PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests/test_privacy_guard.py

echo
echo "════════ 汇总：$green 套绿 / $red 套红 ════════"
for name in "${red_names[@]:-}"; do
  [ -n "$name" ] && echo "  红：$name"
done
[ "$red" -eq 0 ]
