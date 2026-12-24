---
name: resume-now
description: End a Continuous Claude pause early in every session and continue the paused task.
disable-model-invocation: true
allowed-tools: Bash(python3 *), PowerShell(python3 *)
---

The user wants to end the pause now in all of their sessions, for example because they have extra
usage available. (To go on in a single session, they can just type something in it.)

1. Run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/ccctl.py" resume-now` and show the output.
2. If the output or this conversation holds a `CONTINUOUS-CLAUDE CHECKPOINT`, continue the task
   from its **Next steps**, checking anything under **In progress** first. Act on any kept
   messages in the output as well. Otherwise just confirm the pause has ended.

Note: if the real usage limit hasn't reset, Claude Code's own limit still applies and the next
request may fail with a rate-limit error; Continuous Claude will then pause again.
