---
name: status
description: Show Continuous Claude's recorded usage, pause state and paused sessions.
disable-model-invocation: true
allowed-tools: Bash(python3 *), PowerShell(python3 *)
---

Run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/ccctl.py" status` and show the output to the user
as is, then add one sentence on what it means (for example, how long until the pause ends).
