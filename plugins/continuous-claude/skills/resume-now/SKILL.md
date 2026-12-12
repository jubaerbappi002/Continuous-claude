---
name: resume-now
description: End a Continuous Claude pause early and continue the paused task.
disable-model-invocation: true
allowed-tools: Bash(python3 *)
---

The user wants to end the pause now, for example because they have extra usage available.

1. Run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/ccctl.py" resume-now` and show the output.
2. If this conversation holds a `CONTINUOUS-CLAUDE CHECKPOINT`, continue the task from its
   **Next steps**, checking anything under **In progress** first. Otherwise just confirm the
   pause has ended.

Note: if the real usage limit hasn't reset, Claude Code's own limit still applies and the next
request may fail with a rate-limit error; Continuous Claude will then pause again.
