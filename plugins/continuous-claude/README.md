# Continuous Claude

[![Tests](https://github.com/jubaerbappi002/Continuous-claude/actions/workflows/tests.yml/badge.svg)](https://github.com/jubaerbappi002/Continuous-claude/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/jubaerbappi002/Continuous-claude/blob/main/LICENSE)
![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-blue)
![No dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)

**A Claude Code plugin that stops work cleanly just before you hit your usage limit, and
picks it back up on its own when the limit resets.**

Long Claude Code sessions tend to die mid-task at the usage limit: an edit half applied, a
test run never checked, and no note of what was next. Continuous Claude watches your 5-hour
and weekly usage. At 95% (you can change this) it does three things:

1. **Pauses.** Every tool call is blocked, in every session on the machine.
2. **Checkpoints.** Claude writes a short note covering the goal, what's done, what's half
   done, the next steps and the files touched. The plugin saves it outside your project.
3. **Resumes.** When the limit resets, an open session wakes up and carries on from the
   checkpoint. An optional watcher reopens sessions you closed.

```text
[Opus] | ctx 41% | 5h 96% | 7d 52% | PAUSED until today at 15:02
```

> **Status:** version 1.1.0. The scripts are covered by 36 automated tests that feed them
> simulated Claude Code inputs. The plugin installs cleanly and its hooks run inside a real
> Claude Code session. A full pause-and-resume cycle against a live model hasn't been run
> yet. If you try it, please [report how it went](https://github.com/jubaerbappi002/Continuous-claude/issues/new/choose).

---

## Contents

- [Requirements](#requirements)
- [Install](#install)
- [Usage](#usage)
- [Configuration](#configuration)
- [How it works](#how-it-works)
- [The watcher](#the-watcher)
- [Limitations](#limitations)
- [Troubleshooting](#troubleshooting)
- [Uninstall](#uninstall)
- [Development](#development)

## Requirements

- **Claude Code** 2.1 or later. It was built and validated against 2.1.345.
- **A Claude Pro, Max or Ultra login** for the 95% early pause. Claude Code only reports
  plan usage to those accounts. With an API key, only the hard-limit fallback works (see
  [Limitations](#limitations)).
- **Python 3.8 or later**, available as `python3`. Only the standard library is used.
- macOS or Linux. Windows should work if `python3` is on your `PATH`, but it isn't tested.

## Install

### From GitHub (recommended)

In your terminal:

```bash
claude plugin marketplace add jubaerbappi002/Continuous-claude
claude plugin install continuous-claude@continuous-claude
```

Or inside Claude Code:

```text
/plugin marketplace add jubaerbappi002/Continuous-claude
/plugin install continuous-claude@continuous-claude
```

### From a local copy

Clone the repo or download it as a ZIP, then point Claude Code at the folder:

```bash
git clone https://github.com/jubaerbappi002/Continuous-claude.git
claude plugin marketplace add ./Continuous-claude
claude plugin install continuous-claude@continuous-claude
```

To try it for a single session without installing anything:

```bash
claude --plugin-dir ./Continuous-claude/plugins/continuous-claude
```

### Check it, and add the status line (optional)

The pause works as soon as the plugin is enabled. To also show your usage in the terminal
status line, start Claude Code and run:

```text
/continuous-claude:setup
```

If you already have a status line, it keeps showing, because the bridge passes the same input
on to your command. Your settings file is backed up next to itself as
`settings.json.continuous-claude.bak` first. The VS Code extension doesn't show status lines.

Check that everything is in place:

```text
/continuous-claude:status
```

It should list your current 5-hour and weekly usage.

## Usage

Most of the time there's nothing to do. Work as normal, and the plugin steps in only when a
limit gets close.

| Command | What it does |
| - | - |
| `/continuous-claude:setup` | Shows usage in the terminal status line (optional, run once) |
| `/continuous-claude:status` | Shows recorded usage, any pause, and paused sessions |
| `/continuous-claude:resume-now` | Ends a pause early, for example when you've bought extra usage |
| `/continuous-claude:watch` | Shows how to run the watcher for closed sessions |

While a session is paused, new prompts are held with a message saying when the pause ends.
The plugin's own commands always get through.

Everything is also available from a terminal, run from the plugin folder:

```bash
python3 scripts/ccctl.py status
python3 scripts/ccctl.py pause --minutes 30   # pause by hand
python3 scripts/ccctl.py resume-now
python3 scripts/ccctl.py show <session-id>    # print a checkpoint
python3 scripts/ccctl.py forget               # clear all pause state
python3 scripts/ccctl.py watch
python3 scripts/ccctl.py uninstall            # restore your original status line
```

## Configuration

Claude Code asks for these when you enable the plugin, and you can change them later in
`/plugin`. Each one has a default, so you can leave them all unset.

| Option | Default | Meaning |
| - | - | - |
| `threshold` | `95` | Pause when a watched limit reaches this percentage (50 to 100) |
| `windows` | `five_hour,seven_day` | Limits to watch: `five_hour`, `seven_day`, `spend_limit` |
| `resume_buffer_seconds` | `120` | How long to wait after the reported reset before resuming |
| `block_prompts_while_paused` | `true` | Hold prompts typed into a paused session |
| `unknown_reset_retry_minutes` | `30` | When the hard limit is hit and no reset time can be read, try again after this long |

You can also set them in `~/.claude/continuous-claude/config.json` (same keys), or with
environment variables such as `CONTINUOUS_CLAUDE_THRESHOLD=90`. When a value is set in more
than one place, the order is: environment variable, then plugin option, then `config.json`,
then the default.

## How it works

```mermaid
flowchart LR
    SL["Status line<br/>(rate_limits JSON)"] -->|bridge saves| U[(usage.json)]
    CU["Claude Code's usage cache<br/>(refreshed with /usage)"] --> PT
    U --> PT{"PreToolUse:<br/>usage at threshold?"}
    PT -->|no| RUN[Tool runs]
    PT -->|yes| P[(pause.json)]
    P --> DENY["Tool denied,<br/>checkpoint requested"]
    DENY --> ST["Stop hook saves<br/>checkpoint"]
    SF["StopFailure<br/>rate_limit"] --> P
    P -->|reset passes| M["Session monitor<br/>wakes open session"]
    P -->|reset + 90 s| W["Watcher reopens<br/>closed session"]
    P -->|you type| UP["UserPromptSubmit<br/>adds checkpoint"]
```

### Where the usage number comes from

From two places, whichever is more current:

1. **Claude Code's own usage cache**, the `cachedUsageUtilization` entry in `~/.claude.json`.
   This works in every app, including the VS Code extension. When the entry is over a minute
   old, the `PreToolUse` hook refreshes it by running `claude -p /usage`. That is a local
   command: it makes no model call and uses none of your plan. It adds about 2 seconds to one
   tool call per minute. The plugin never reads your login credentials.
2. **The status line**, if you ran `/continuous-claude:setup`. Claude Code sends usage to the
   status line command after every reply, and the bridge script (`statusline.py`) saves it.
   It then shows your own status line, or a compact default line. Only terminal sessions run it.

### Pausing

A `PreToolUse` hook runs before every tool call, in every session and subagent. When a
watched limit is at or above the threshold and its reset is still in the future, the hook
starts a pause that lasts until the reset plus the buffer. Usage limits belong to your
account, so the pause covers every Claude Code session on the machine.

While paused, each tool call is denied with a message that says why, when the limit resets,
and asks Claude for a checkpoint that starts with `CONTINUOUS-CLAUDE CHECKPOINT`. The plugin's
own control script is the only command allowed through, so `status` and `resume-now` keep
working.

### Checkpoints

A `Stop` hook saves Claude's checkpoint reply to
`~/.claude/continuous-claude/checkpoints/<session>.md`. If Claude ends the turn without one,
the hook asks once more, then saves whatever the last reply was. Nothing is written into your
project.

### Hitting the hard limit

If the limit is reached before the threshold check catches it, for example because usage
couldn't be read or one huge reply jumped past 95%, a `StopFailure` hook on `rate_limit`
takes over. It reads the reset time from the limit message where it can (formats like
`resets 3pm` and `…|1738425600`), falls back to the last usage snapshot, and otherwise retries
after `unknown_reset_retry_minutes`. That turn has already failed, so Claude can't write a
checkpoint, but the conversation still holds the full context.

### Resuming

When the pause ends, each paused session is claimed by exactly one of these, so it is never
resumed twice:

1. **Its own monitor, if the window is still open.** The plugin runs a background monitor in
   every interactive session. It stays silent until the pause ends, then prints one line.
   Claude Code delivers that line as a notification, which wakes the idle session. The monitor
   matches its own session by id. If Claude Code doesn't expose the id, it matches by folder,
   after giving the session's own monitor a 45-second head start.
2. **Your next prompt.** If you come back and type anything, the `UserPromptSubmit` hook adds
   the checkpoint to that prompt.
3. **The watcher, if the window was closed.** See below. When it reopens a session, the
   `SessionStart` hook adds the checkpoint as context.

### State files

Everything lives in `~/.claude/continuous-claude/`. That is `$CLAUDE_CONFIG_DIR/continuous-claude/`
if you set `CLAUDE_CONFIG_DIR`, or `$CONTINUOUS_CLAUDE_HOME` if you set that.

| File | Contents |
| - | - |
| `usage.json` | Latest usage snapshot from the status line |
| `refresh.stamp` | When usage was last refreshed |
| `pause.json` | The current pause and the sessions it covers |
| `checkpoints/<session>.md` | Each paused session's checkpoint |
| `events.log` | One line per pause, checkpoint and resume |
| `resume-<session>.log` | Output of sessions the watcher resumed in headless mode |
| `bin/` | A copy of the status line bridge, so plugin updates don't break your status line |

## The watcher

Nothing inside Claude Code can start a process after the app has quit. To also resume
sessions whose window you closed, run the watcher in a terminal that stays open. Run
`/continuous-claude:watch` to get the exact command for your machine. It looks like this:

```bash
python3 "<plugin folder>/scripts/ccctl.py" watch
```

The watcher waits for the pause to end, gives open windows 90 seconds to resume their own
sessions, then reopens each session nobody claimed, in the folder it was started from:

- **One paused session, and the watcher is running in a real terminal:** it reopens the
  session right there with `claude --resume <id> "<resume prompt>"`, so you can follow along.
- **Otherwise:** it runs each session headless with `claude -p --resume <id> "<resume prompt>"`
  and writes the output to `resume-<id>.log`.

| Option | Meaning |
| - | - |
| `--mode auto\|interactive\|headless\|print` | Choose the behaviour above; `print` only shows the command |
| `--once` | Exit after one resume round |
| `--grace SECONDS` | Head start for open windows (default 90) |
| `--session ID` | Only resume this session (repeatable) |
| `--dry-run` | Print what it would run |
| `-- <claude flags>` | Extra flags for `claude`, such as `-- --permission-mode acceptEdits` |

To leave it running unattended, use `nohup python3 "<plugin folder>/scripts/ccctl.py" watch --mode headless &`
on macOS or Linux.

## Limitations

Read these before relying on the plugin:

- **The 95% pause needs a Claude subscription.** Plan usage exists only for Pro, Max and Ultra
  logins. For API-key users only the hard-limit fallback applies.
- **The usage cache is internal to Claude Code**, so an update could change it. If that
  happens, usage comes only from the status line, and `status` shows nothing without it.
- **It can overshoot.** Usage is checked about once a minute, before tool calls, so one very
  large reply, or many subagents at once, can go from below the threshold to past it. The 95% default leaves room for that and for the
  checkpoint reply. Lower the threshold if you run very long turns or many
  subagents.
- **Checkpoints depend on Claude following the request.** The hooks block tools, ask for a
  checkpoint and save the last reply either way. After a hard-limit stop there's no
  checkpoint, only the conversation itself.
- **Waking an open session relies on plugin monitors**, which Claude Code marks as
  experimental and runs only in interactive sessions. If your version doesn't start them, the
  session stays paused until you type a prompt or the watcher reopens it.
- **Closed sessions resume only while the watcher is running.**
- **Headless resumes can't ask for permission.** A tool that needs approval is refused unless
  your settings, or flags passed after `--`, allow it.
- **One machine only.** The pause covers every session on this computer. Sessions on other
  computers under the same account don't see it.
- **`resume-now` doesn't raise your real limit.** If the limit hasn't actually reset, the next
  request fails with Claude Code's own rate-limit error, and Continuous Claude pauses again.
- **Reading the reset time from a limit message is best effort.** If Claude Code changes the
  wording, the plugin falls back to the usage snapshot or the retry interval.
- **Not yet run end to end against a live model.** See the status note at the top.
- `claude plugin validate` warns that the name reads like one of Anthropic's own plugins.
  This is an independent project, not affiliated with or endorsed by Anthropic.

## Troubleshooting

| Symptom | What to check |
| - | - |
| `status` says nothing has been recorded yet | Make sure `claude` is on your `PATH`, then look for `ERROR usage refresh` in `events.log`. API-key logins never report usage. |
| `status` says the bridge isn't installed | Only the terminal status line needs it; the pause works without it. Run setup to add it. |
| A session stayed paused after the reset | Type any prompt, or run `/continuous-claude:resume-now`. Plugin monitors may be off in your Claude Code version. |
| A pause started that you didn't expect | Run `/continuous-claude:status` to see which limit triggered it, then raise `threshold` or narrow `windows`. |
| Hooks seem to do nothing | Make sure `python3 --version` works in the shell Claude Code uses. |

`~/.claude/continuous-claude/events.log` records every pause, checkpoint, resume and error.

## Uninstall

```bash
python3 "<plugin folder>/scripts/ccctl.py" uninstall   # restore your original status line
claude plugin uninstall continuous-claude@continuous-claude
claude plugin marketplace remove continuous-claude
rm -rf ~/.claude/continuous-claude                     # optional: state and checkpoints
```

## Development

```text
.
├── .claude-plugin/marketplace.json     marketplace listing (lets `marketplace add` work)
├── .github/                            CI workflow and issue templates
├── plugins/continuous-claude/
│   ├── .claude-plugin/plugin.json      manifest and user options
│   ├── hooks/hooks.json                PreToolUse, Stop, StopFailure, SessionStart, UserPromptSubmit
│   ├── monitors/monitors.json          per-session resume monitor
│   ├── skills/                         continuous-claude, setup, status, resume-now, watch
│   └── scripts/
│       ├── cc_common.py                shared state, config and parsing
│       ├── hook.py                     all hook handlers
│       ├── statusline.py               status line bridge
│       ├── monitor.py                  in-session wake-up
│       └── ccctl.py                    control script and watcher
└── tests/test_continuous_claude.py
```

Run the tests (standard library only, no setup):

```bash
python3 tests/test_continuous_claude.py -v
```

The tests run every script the way Claude Code would, with simulated status line and hook
inputs. They cover threshold detection for both windows, stale windows, prompt holding,
checkpoint capture, hard-limit parsing, monitor wake-up and folder matching, the watcher's
grace period and headless resume, re-pausing after a resume, status line setup and
uninstall, and fail-open behaviour on bad input. CI runs them on Linux and macOS across
Python 3.8 to 3.13, and also runs `claude plugin validate`.

Contributions are welcome. See [CONTRIBUTING.md](https://github.com/jubaerbappi002/Continuous-claude/blob/main/CONTRIBUTING.md) and the
[changelog](https://github.com/jubaerbappi002/Continuous-claude/blob/main/CHANGELOG.md).

## License

[MIT](https://github.com/jubaerbappi002/Continuous-claude/blob/main/LICENSE) © 2026 Jubayer
