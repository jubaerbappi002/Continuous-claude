---
name: continuous-claude
description: How to work under Continuous Claude, which pauses Claude Code near the usage limit and resumes after the reset. Use when a tool call is denied with a "Continuous Claude paused this session" message, when a message says the usage limit has reset and a paused task should continue, or before starting long multi-step work that may run into the usage limit.
---

# Working with Continuous Claude

Continuous Claude watches the account's 5-hour and weekly usage. When usage reaches the
pause threshold (95% by default), it blocks further tool calls in every session until the
limit resets, then wakes the session (or a watcher reopens it) so the work continues.

## When a tool call is denied with "Continuous Claude paused this session"

1. Don't retry the tool or try another tool. Every tool call stays blocked until the reset.
2. Reply once with a checkpoint, then end the turn. Start it with the exact line
   `CONTINUOUS-CLAUDE CHECKPOINT` so the Stop hook can save it. Use these sections:
   - **Goal**: what the user asked for, in one or two sentences.
   - **Done so far**: finished steps, with file paths.
   - **In progress**: the exact state of anything half-done, such as an edit applied to one
     file but not its test, or a command whose result you hadn't checked.
   - **Next steps**: numbered, in the order you'd do them.
   - **Files touched**: paths changed or created.
   - **Open questions**: anything waiting on the user.
3. Keep it under 300 words. The checkpoint is saved outside the project, so nothing is
   written to the user's repository.

## When the limit has reset

A message will say the usage limit has reset, either as a notification in this session or as
context when the session is reopened. Then:

1. Read the checkpoint (it is in the conversation, or in the context the message added).
2. Check the state of anything listed under **In progress** before continuing, because a
   half-finished step may need redoing.
3. Continue with **Next steps**. Don't start the task over.

If the checkpoint isn't in the conversation, run
`python3 "${CLAUDE_PLUGIN_ROOT}/scripts/ccctl.py" show <session id>` to print it.

## Before long work

For a task with many steps, keep a todo list current as you go. If the pause arrives
mid-task, the checkpoint is then quick and accurate.
