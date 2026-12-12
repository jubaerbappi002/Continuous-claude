---
name: setup
description: Set up Continuous Claude's usage tracking by routing the Claude Code status line through its bridge script.
disable-model-invocation: true
allowed-tools: Bash(python3 *)
---

Set up Continuous Claude for this user.

1. Run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/ccctl.py" setup` and show the user its output.
   This edits the `statusLine` entry in the user's `~/.claude/settings.json` (a backup is
   saved beside it as `settings.json.continuous-claude.bak`). If they already had a status
   line, it keeps showing, because the bridge passes the same input on to their command.
2. Explain in two or three sentences why: Claude Code only reports the 5-hour and weekly usage
   percentages to the status line, so the bridge records them for the pause hooks. Usage
   appears after the first reply of a session, and only with a Claude Pro, Max or Ultra login.
3. Run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/ccctl.py" status` and show the result.
4. Mention that sessions resume on their own while their Claude Code window stays open. To
   also resume sessions that were closed, they can run the watcher in a spare terminal:
   `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/ccctl.py" watch` (see /continuous-claude:watch).

To undo the status line change, run the same script with `uninstall`.
