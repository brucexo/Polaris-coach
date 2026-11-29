---
name: polaris-coach
description: 北极星晨间定稿教练通用薄插头技能（兼容 Codex CLI、Claude Code、Pi、DSH、Hermes）。所有状态读写与合规校验统一调用 plugin/normalizer.py 主机内核。
---

# Polaris-coach 通用薄插头技能

当用户在终端或对话中查看、选择或确认今日晨间三件事时，**不要自己编造状态或直接改写日记**，一律通过以下命令调用唯一的确定性主机 `plugin/normalizer.py`：

## 1. 读取今日激活状态与协议提示词 (`--action prepare`)

```bash
python3 plugin/normalizer.py --action prepare --input - <<'EOF'
{
  "mode": "live",
  "stateRoot": "~/.openclaw/workspace/state/morning",
  "turnId": "cli-turn-1",
  "prompt": "查看今日晨间三件事"
}
EOF
```

## 2. 提交三件事选择或确认定稿 (`--action commit-tool`)

```bash
python3 plugin/normalizer.py --action commit-tool --input - <<'EOF'
{
  "mode": "live",
  "stateRoot": "~/.openclaw/workspace/state/morning",
  "userPrompt": "1A 2B 3B",
  "visibleText": "当前版本：完成著作权案证据目录；推进 AI 商业化最小产出；不排第三件，留缓冲。\n📊 流程｜✅生成 → ✅选择〔🤖Main Agent→⚙️normalizer.py〕→ ⬜收拢 → ⬜确认 → ⬜写入 → ⬜完成",
  "contract": {
    "intent": "update",
    "replyKind": "draft_update",
    "operations": [
      {"slot": "frog", "action": "select", "choice": "A", "evidence": "1A"},
      {"slot": "p2", "action": "select", "choice": "B", "evidence": "2B"},
      {"slot": "p3", "action": "select", "choice": "B", "evidence": "3B"}
    ]
  }
}
EOF
```
