name: morning-flow
steps:
  - id: collect
    # The persisted Cron command reads `.output[-1].prompt`. Keep the silent
    # token in a JSON object so Lobster does not expose it as a raw string.
    command: >-
      python3 "$HOME"/.openclaw/workspace/custom/scripts/morning_flow/morning_collect.py
      >/dev/null && printf '%s\n' '{"prompt":"NO_REPLY"}'
