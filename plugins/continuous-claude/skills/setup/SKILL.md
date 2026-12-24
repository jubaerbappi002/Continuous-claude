---
name: setup
description: Show usage in the terminal status line by routing it through Continuous Claude's bridge script (optional).
disable-model-invocation: true
allowed-tools: Bash(python3 *), PowerShell(python3 *)
---

Set up Continuous Claude for this user.

1. Run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/ccctl.py" setup` and show the user its output.
   This edits the `statusLine` entry in the user's `~/.claude/settings.json` (a backup is
   saved beside it as `settings.json.continuous-claude.bak`). If they already had a status
   line, it keeps showing, because the bridge passes the same input on to their command.
2. Explain in two or three sentences: the pause already works without this, because the hooks
   read Claude Code's own usage cache. The bridge adds a usage display in terminal sessions and
   a second source for the numbers. The VS Code extension doesn't show status lines.
3. Run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/ccctl.py" status` and show the result.
4. Mention that sessions resume on their own while their Claude Code window stays open, and
   that a closed session carries on when it's opened again. To resume closed sessions without
   opening them, they can run the watcher in a spare terminal:
   `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/ccctl.py" watch` (see /continuous-claude:watch).

To undo the status line change, run the same script with `uninstall`.
