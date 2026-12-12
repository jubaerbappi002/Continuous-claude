---
name: watch
description: Explain how to run the Continuous Claude watcher that reopens closed sessions after the usage limit resets.
disable-model-invocation: true
---

Tell the user how to run the watcher. It runs outside Claude Code, in a spare terminal, so
give them the command to run rather than running it here:

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/ccctl.py" watch
```

Explain briefly:

- It waits for the pause to end, gives any open Claude Code window 90 seconds to pick its own
  session back up, then reopens each paused session that nobody resumed.
- With one paused session in a real terminal it reopens it right there (`claude --resume`).
  Otherwise it runs each one headless with `claude -p --resume` and writes the output to a log
  in the Continuous Claude state folder.
- Useful options: `--mode interactive|headless|print`, `--once` to exit after one round,
  `--dry-run` to only print what it would run, and extra `claude` flags after `--`, such as
  `-- --permission-mode acceptEdits`. Headless runs can't stop to ask for permission, so a
  tool that needs approval will be refused unless their permission settings already allow it.
- To keep it running in the background: `nohup python3 ".../ccctl.py" watch --mode headless &`
  on macOS or Linux, or a scheduled task on Windows.
