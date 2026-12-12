# Continuous Claude

A Claude Code plugin that pauses Claude's work cleanly when your usage reaches a threshold
(95% by default) and picks the work back up when the limit resets.

- **Pause:** at the threshold, every tool call is blocked, Claude writes a short checkpoint
  (goal, done, in progress, next steps, files), and the turn ends.
- **Wait:** new prompts in a paused session are held, and the status line shows
  `PAUSED until …`.
- **Resume:** when the reset time passes, an open session is woken in place. A watcher you
  can run reopens sessions that were closed. Either way Claude gets its checkpoint back and
  carries on.

Requires Claude Code 2.1 or later (it was built and validated against 2.1.345) and Python 3.8+
on your `PATH` as `python3`. It has no other dependencies.

---

## Install

1. Unzip `continuous-claude.zip` somewhere permanent, for example `~/plugins/continuous-claude`.
2. Add it as a local marketplace and install the plugin:

   ```bash
   claude plugin marketplace add ~/plugins/continuous-claude
   claude plugin install continuous-claude@continuous-claude
   ```

   Or, inside Claude Code: `/plugin marketplace add ~/plugins/continuous-claude`, then
   `/plugin install continuous-claude@continuous-claude`.

   To try it for one session without installing:
   `claude --plugin-dir ~/plugins/continuous-claude/plugins/continuous-claude`.
3. Start Claude Code and run **`/continuous-claude:setup`**. This points your status line at
   Continuous Claude's bridge script, which is how it learns your usage (see
   [How it works](#how-it-works)). If you already have a status line, it keeps showing: the
   bridge passes the same input on to your command. A backup of your settings is saved as
   `~/.claude/settings.json.continuous-claude.bak`.
4. Optional: to also resume sessions whose window you closed, run the watcher in a spare
   terminal (see [The watcher](#the-watcher)).

Check it any time with **`/continuous-claude:status`**.

### Commands

| Command | What it does |
| - | - |
| `/continuous-claude:setup` | Installs the status line bridge |
| `/continuous-claude:status` | Shows recorded usage, the pause, and paused sessions |
| `/continuous-claude:resume-now` | Ends a pause early, for example when you have extra usage |
| `/continuous-claude:watch` | Explains how to run the watcher |

The same actions are available from a terminal through the control script:

```bash
python3 <plugin>/scripts/ccctl.py status | setup | uninstall | pause [--minutes N] | resume-now | show SESSION_ID | watch | forget
```

`<plugin>` is the `plugins/continuous-claude` folder.

---

## Configuration

Claude Code asks for these when you enable the plugin, and you can change them later with
`/plugin configure continuous-claude@continuous-claude` (or in `/config`). Every option has a
default, so you can leave them all unset.

| Option | Default | Meaning |
| - | - | - |
| `threshold` | `95` | Pause when a watched limit reaches this percentage |
| `windows` | `five_hour,seven_day` | Limits to watch: `five_hour`, `seven_day`, and `spend_limit` (spend limits set by a Claude apps gateway) |
| `resume_buffer_seconds` | `120` | Wait this long after the reported reset before resuming |
| `block_prompts_while_paused` | `true` | Hold prompts typed into a paused session. `/continuous-claude:*` commands always get through |
| `unknown_reset_retry_minutes` | `30` | When the hard limit is hit and no reset time can be read, try again after this long |

Values can also be set in `~/.claude/continuous-claude/config.json` (same keys) or with
environment variables such as `CONTINUOUS_CLAUDE_THRESHOLD=90`. The order is: environment
variable, then plugin option, then `config.json`, then the default.

State lives in `~/.claude/continuous-claude/` (or `$CLAUDE_CONFIG_DIR/continuous-claude/`, or
`$CONTINUOUS_CLAUDE_HOME`):

| File | Contents |
| - | - |
| `usage.json` | The latest usage snapshot from the status line |
| `pause.json` | The current pause and the sessions it paused |
| `checkpoints/<session>.md` | Each paused session's checkpoint |
| `events.log` | One line per pause, checkpoint and resume |
| `resume-<session>.log` | Output of sessions the watcher resumed headless |
| `bin/` | The status line bridge (copied here so plugin updates don't break it) |

---

## How it works

### Where the usage number comes from

Claude Code reports your plan usage in one place only: the JSON it sends to the
**status line** command. That JSON has `rate_limits.five_hour` and `rate_limits.seven_day`,
each with `used_percentage` (0 to 100) and `resets_at` (Unix time). No hook receives it, and a
plugin can't set your status line, which is why `/continuous-claude:setup` is a separate step.

The bridge (`statusline.py`) saves that block to `usage.json` each time the status line
refreshes, which happens after every reply, then shows your own status line or a compact
default such as `[Opus] | ctx 12% | 5h 81% | 7d 40% | cc>95%`.

### Pausing at the threshold

A `PreToolUse` hook runs before every tool call, in every session and subagent. It reads
`usage.json`. When a watched limit is at or over the threshold and its reset is still ahead,
it starts a pause that lasts until that reset plus the buffer. Because the limit belongs to
your account, the pause covers every Claude Code session on the machine.

While paused, the hook denies each tool call. The denial tells Claude why, when the limit
resets, and asks for a checkpoint reply that starts with `CONTINUOUS-CLAUDE CHECKPOINT`. The
only commands allowed through are the plugin's own control script, so `status` and
`resume-now` still work.

A `Stop` hook saves Claude's checkpoint reply to `checkpoints/<session>.md`. If Claude ends the
turn without one, the hook asks once more, then saves whatever the last reply was. Nothing is
written into your project.

### If the hard limit is hit first

A `StopFailure` hook with the `rate_limit` matcher covers the case where the limit is reached
before the threshold check catches it, for example when the bridge isn't installed. It reads
the reset time from the limit message where it can (formats like `resets 3pm` or
`…|1738425600`), falls back to the last usage snapshot, and otherwise retries after
`unknown_reset_retry_minutes`. That turn has already failed, so Claude can't write a
checkpoint. The plugin saves a short note instead, and the conversation itself has the
context.

### Resuming

When the pause ends, a paused session is claimed by exactly one of these, so it is never
resumed twice:

1. **The session's own monitor (window still open).** The plugin starts a background monitor
   in each interactive session. It stays silent until the pause ends, then prints one line,
   which Claude Code delivers as a notification that wakes the idle session. Claude still has
   its checkpoint in the conversation and continues. The monitor matches its own session by
   id. If Claude Code doesn't expose the id, it matches by folder after a 45-second delay.
2. **Your next prompt.** If you come back and type anything, the `UserPromptSubmit` hook adds
   the checkpoint to that prompt's context.
3. **The watcher (window closed).** See below. When it reopens a session, the `SessionStart`
   hook adds the checkpoint as context.

### The watcher

Run it in a terminal that stays open:

```bash
python3 ~/plugins/continuous-claude/plugins/continuous-claude/scripts/ccctl.py watch
```

It waits for the pause to end, gives any open window 90 seconds to resume itself, then
reopens each session nobody claimed, in the folder the session was started from:

- **One paused session, in a real terminal:** reopens it right there with
  `claude --resume <id> "<resume prompt>"`, so you can watch and answer prompts.
- **Otherwise:** runs each one headless with `claude -p --resume <id> "<resume prompt>"` and
  writes the output to `resume-<id>.log`.

| Option | Meaning |
| - | - |
| `--mode auto\|interactive\|headless\|print` | Pick the behaviour above; `print` only shows the command to run |
| `--once` | Exit after one resume round |
| `--grace SECONDS` | Head start for open windows (default 90) |
| `--session ID` | Only resume this session (repeatable) |
| `--dry-run` | Print what it would run |
| `-- <claude flags>` | Extra flags for `claude`, e.g. `-- --permission-mode acceptEdits` |

To keep it running unattended: `nohup python3 …/ccctl.py watch --mode headless &` on macOS or
Linux, or a Task Scheduler entry on Windows.

---

## Limits

These are worth knowing before you rely on it:

- **The 95% signal needs a Claude subscription and an interactive session.** Claude Code only
  sends `rate_limits` to the status line for Pro, Max and Ultra logins (or behind a Claude apps
  gateway with a spend limit), and only after the first reply in a session. API-key users and
  headless `claude -p` runs don't get it, so for them only the hard-limit path works.
- **It can overshoot a little.** Usage updates after each reply, so one very large reply can
  carry usage from below the threshold to past it. The default of 95% leaves room for that and
  for the checkpoint reply. Lower the threshold if you run very long single turns.
- **The checkpoint depends on Claude following the request.** The hooks block tools and ask for
  it, and save the last reply either way. After a hard-limit stop there is no checkpoint, only
  the conversation.
- **Waking an open session uses plugin monitors, which Claude Code marks as experimental** and
  runs only in interactive sessions. If your version doesn't start them, the session stays
  paused until you type a prompt or the watcher reopens it.
- **Closed sessions only resume if the watcher is running.** Nothing inside Claude Code can
  start a new process after the app exits.
- **Headless resumes can't stop to ask for permission.** Tools that need approval are refused
  unless your settings or the `-- --permission-mode …` flags allow them.
- **One machine only.** The pause covers every session on this computer. Sessions on another
  computer under the same account don't see it.
- **`resume-now` doesn't raise your real limit.** If the limit hasn't reset, the next request
  fails with Claude Code's own rate-limit error and Continuous Claude pauses again.
- **Reading the reset time from a limit message is best effort.** If the format changes, it
  falls back to the usage snapshot or the retry interval.
- **Tested on Linux.** It uses only the Python standard library and avoids shell features, so
  it should work on macOS and Windows, but those weren't tested. On Windows, a `python3` command
  must be on `PATH`, because the hooks call `python3` directly.
- `claude plugin validate` warns that the name "continuous-claude" reads like one of
  Anthropic's own plugins. It still installs and runs. Rename it if you plan to publish it.

---

## Uninstall

```bash
python3 <plugin>/scripts/ccctl.py uninstall    # puts your original status line back
claude plugin uninstall continuous-claude@continuous-claude
rm -rf ~/.claude/continuous-claude             # optional: state and checkpoints
```

## Tests

```bash
python3 tests/test_continuous_claude.py -v
```

24 tests run every script as Claude Code would, with simulated status line and hook inputs:
threshold detection for both windows, stale windows, prompt holding, checkpoint capture,
hard-limit parsing, monitor wake-up and folder matching, the watcher's grace period and
headless resume, re-pausing after a resume, status line setup and uninstall, and fail-open
behaviour on bad input.

## Files

```
continuous-claude/
├── .claude-plugin/marketplace.json      local marketplace listing the plugin
├── README.md
├── tests/test_continuous_claude.py
└── plugins/continuous-claude/
    ├── .claude-plugin/plugin.json       manifest and options
    ├── hooks/hooks.json                 PreToolUse, Stop, StopFailure, SessionStart, UserPromptSubmit
    ├── monitors/monitors.json           per-session resume monitor
    ├── skills/                          continuous-claude (how to checkpoint and resume),
    │                                    setup, status, resume-now, watch
    └── scripts/
        ├── cc_common.py                 shared state, config and parsing
        ├── hook.py                      all hook handlers
        ├── statusline.py                status line bridge
        ├── monitor.py                   in-session wake-up
        └── ccctl.py                     control script and watcher
```
