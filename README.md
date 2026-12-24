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

1. **Pauses.** Every tool call is blocked, in every session on the machine. Subagents stand
   still instead of ending with half their work.
2. **Checkpoints.** Claude writes a short note covering the goal, what's done, what's half
   done, the next steps and the files touched. The plugin saves it outside your project.
3. **Resumes.** When the limit resets, an open session wakes up by itself and carries on from
   the checkpoint. A session you closed carries on when you open it again, or an optional
   watcher reopens it. If you don't want to wait, type anything in a paused session and it goes
   on at once.

```text
[Opus] | ctx 41% | 5h 96% | 7d 52% | PAUSED until today at 15:02
```

> **Status:** version 1.2.0. 193 automated tests feed the scripts simulated input, and 23 more
> run the plugin inside the real Claude Code with a local stand-in for the API. Real models were
> also seen to pick up their work by themselves after a pause. The longest pause tested lasted
> 50 minutes, so please
> [report how it went](https://github.com/jubaerbappi002/Continuous-claude/issues/new/choose)
> when you reach a real limit.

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

- **Claude Code** 2.1.139 or later. Pausing and resuming were tested with 2.1.139 and with
  2.1.351 to 2.1.357.
- **A Claude Pro, Max or Ultra login** for the 95% early pause. Claude Code only reports
  plan usage to those accounts. With an API key, only the hard-limit fallback works (see
  [Limitations](#limitations)).
- **Python 3.8 or later**, available as `python3`. Only the standard library is used.
- **Windows, macOS or Linux.** The tests with the real Claude Code were run on Windows.

## Install

The VS Code extension and the terminal share their plugins, so installing it once is enough.

### In VS Code

1. Type `/plugins` in the prompt box, which opens **Manage plugins**.
2. On the **Marketplaces** tab, add `jubaerbappi002/Continuous-claude`.
3. On the **Plugins** tab, find **Continuous Claude**, click **Install** and choose
   **Install for you**.
4. Restart Claude when the extension asks you to.

### In a terminal

```bash
claude plugin marketplace add jubaerbappi002/Continuous-claude
claude plugin install continuous-claude@continuous-claude
```

Or in a Claude Code session in the terminal:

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

### Update

In VS Code, type `/plugins`. On the **Marketplaces** tab, click the refresh icon of
`continuous-claude`. Then, on the **Plugins** tab, click the update icon next to the plugin, or
choose **More actions** > **Update**.

In a terminal:

```bash
claude plugin marketplace update continuous-claude
claude plugin update continuous-claude@continuous-claude
```

Then run `Developer: Reload Window` in **every** VS Code window, and restart every terminal
session. Open sessions keep the old version. One that still runs version 1.1.0 can pause all the
others again, even after `resume-now`, and can keep them from waking up by themselves.

Claude Code doesn't update this plugin by itself unless you allow it: type `/plugin` in a terminal
session, open the **Marketplaces** tab, select `continuous-claude` and turn on auto-update.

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
| `/continuous-claude:resume-now` | Ends a pause early in every session, for example when you've bought extra usage. The threshold is then off for that limit until it resets |
| `/continuous-claude:watch` | Shows how to run the watcher for closed sessions |

**A pause never locks you out.** Type anything in a paused session, such as `continue`, and that
session goes on at once with what is left of your limit. It won't pause for that limit again
before the reset. Your other sessions stay paused.

If a limit is reset early, because you used a reset or changed your plan, the plugin notices
within about 5 minutes and wakes every paused session.

Everything is also available from a terminal, run from the plugin folder
(`/continuous-claude:watch` shows where that is):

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

Each option has a default, so you can leave them all unset. To change them in VS Code, type
`/plugins` and click the gear next to the plugin, or choose **More actions** > **Configure
options**. In a terminal session, run `/plugin configure continuous-claude@continuous-claude`.

| Option | Default | Meaning |
| - | - | - |
| `threshold` | `95` | Pause when a watched limit reaches this percentage (50 to 100) |
| `windows` | `five_hour,seven_day` | Limits to watch: `five_hour`, `seven_day`, `spend_limit` |
| `resume_buffer_seconds` | `120` | How long to wait after the reported reset before resuming |
| `unknown_reset_retry_minutes` | `30` | When a session hits a limit and no reset time can be read, it tries again after this long |

You can also set them in `~/.claude/continuous-claude/config.json` (same keys), or with
environment variables such as `CONTINUOUS_CLAUDE_THRESHOLD=90`. When a value is set in more
than one place, the order is: environment variable, then plugin option, then `config.json`,
then the default. The commands and the watcher use the plugin options that a hook last saw,
because Claude Code passes them to hooks only.

## How it works

```mermaid
flowchart LR
    SL["Status line<br/>(rate_limits JSON)"] -->|bridge saves| U[(usage.json)]
    CU["Claude Code's usage cache<br/>(refreshed with /usage)"] --> PT
    U --> PT{"PreToolUse:<br/>usage at threshold?"}
    PT -->|no| RUN[Tool runs]
    PT -->|yes| P[(pause.json)]
    P --> DENY["Tool denied,<br/>checkpoint requested"]
    P --> HOLD["Subagent's tool call<br/>waits for the reset"]
    DENY --> ST["Stop hook saves<br/>checkpoint"]
    SF["StopFailure<br/>rate_limit"] --> P
    P -->|limit resets| M["Waiting hook<br/>wakes open session"]
    P -->|"90 s later"| W["Watcher reopens<br/>closed session"]
    P -->|you type| UP["UserPromptSubmit:<br/>this session goes on"]
```

### Where the usage number comes from

From two places, whichever is more current:

1. **Claude Code's own usage cache**, the `cachedUsageUtilization` entry in `~/.claude.json`.
   This works in every app, including the VS Code extension. When the entry is over a minute
   old, the `PreToolUse` hook refreshes it by running `claude -p /usage`. That is a local
   command: it makes no model call and uses none of your plan. It adds about 2 seconds to one
   tool call per minute. If the computer is busy, that call waits 8 seconds at most, and the
   refresh finishes in the background, in time for the next one. The plugin never reads your
   login credentials.
2. **The status line**, if you ran `/continuous-claude:setup`. Claude Code sends usage to the
   status line command after every reply, and the bridge script (`statusline.py`) saves it.
   It then shows your own status line, or a compact default line. Only terminal sessions run it.

### Pausing

A `PreToolUse` hook runs before every tool call, in every session. When a
watched limit is at or above the threshold and its reset is still in the future, the hook
starts a pause that lasts until the reset plus the buffer. Usage limits belong to your
account, so the pause covers every Claude Code session on the machine.

While paused, each tool call is denied with a message that says why, when the limit resets,
and asks Claude for a checkpoint that starts with `CONTINUOUS-CLAUDE CHECKPOINT`. The plugin's
own control script is the only command allowed through, so `status` and `resume-now` keep
working.

Subagents and workflow agents are treated differently. One that is refused its tools ends, and
hands in unfinished work as if it were the result. So their tool calls aren't refused: they
wait until the pause is over and then run. Waiting uses none of your plan.

A limit can also be reset before its time. Usage only rises until then, so when it has clearly
dropped (below 76% with the default threshold), the plugin takes the limit for reset and ends
the pause. Paused sessions look at the usage every 5 minutes for this.

### Checkpoints

A `Stop` hook saves Claude's checkpoint reply to
`~/.claude/continuous-claude/checkpoints/<session>.md`. If Claude ends the turn without one,
the hook asks once more, then saves whatever the last reply was. Nothing is written into your
project.

### Hitting the hard limit

If the limit is reached before the threshold check catches it, for example because usage
couldn't be read or one huge reply jumped past 95%, a `StopFailure` hook on `rate_limit`
takes over. It reads the reset time from the limit message where it can (formats like
`resets 3pm` and `…|1738425600`), falls back to the last usage snapshot, and pauses every
session until then.

Sometimes it isn't certain that your other sessions are affected: the message can be about the
limit of a single model or a busy server, or give no reset time. Then only the session that got
the message pauses. Without a reset time, it tries again after `unknown_reset_retry_minutes`. If
only a subagent got the message, nothing pauses, and Claude hears that the subagent failed.

That turn has already failed, so Claude can't write a checkpoint, but the conversation still
holds the full context.

In a terminal, newer versions of Claude Code also wait for the reset at the hard limit and go on
by themselves, 60 to 90 seconds after it. That is usually a little earlier than this plugin, which
lets them, unless another limit, such as the weekly one, still holds the session.

### Resuming

When the pause ends, each paused session is claimed by exactly one of these, so it is never
resumed twice:

1. **Its own waiting hook, if the window is still open.** When a session pauses, a background
   hook (`asyncRewake` in `hooks.json`) stays behind and waits for the pause to end. Then it
   wakes the session with the checkpoint and with everything that arrived in between: scheduled
   prompts, reports of background tasks and messages from other agents. If that is too much to
   pass on at once, it comes in parts, and no tool runs before Claude has all of it. The plugin
   keeps the last 40 messages and the last 40 reports, 40,000 characters in all. It leaves out
   the middle of long ones if need be, and tells Claude how many it couldn't keep. This works in
   the VS Code extension and in the terminal.
2. **Anything you type**, even before the limit has reset. It resumes only the session you type
   in, and Claude gets the checkpoint along with your message. If Claude is waiting for a subagent
   just then, the subagent carries on within a few seconds, and Claude reads your message when it's
   done. A message you had already typed when the pause began doesn't end it: Claude puts it into
   the checkpoint.
3. **The reopened session.** If you closed or reloaded the window, the session carries on when
   you open it again. During the pause it waits for the reset. After the reset it starts about
   5 seconds after you open it, so you can type something else first. Sessions paused more than
   8 days ago are left alone.
4. **The watcher, if the window stays closed.** See below.

If the turn that wakes a session ends with an API error, for example because the service is
overloaded, the session is woken again after 5, 10, 20, 40, 60 and 60 minutes. If none of that
helps, Claude gets the checkpoint along with your next prompt.

### State files

Everything lives in `~/.claude/continuous-claude/`. That is `$CLAUDE_CONFIG_DIR/continuous-claude/`
if you set `CLAUDE_CONFIG_DIR`, or `$CONTINUOUS_CLAUDE_HOME` if you set that.

| File | Contents |
| - | - |
| `usage.json` | Latest usage snapshot from the status line |
| `refresh.stamp` | When usage was last refreshed |
| `pause.json` | The current pause, the sessions it covers and what arrived for them in the meantime |
| `waiters/` | A lock file for each hook that is waiting to wake a session, and the prompts Claude has scheduled |
| `checkpoints/<session>.md` | Each paused session's checkpoint |
| `config.json`, `options.json` | Your own settings, and the plugin options as a hook last saw them |
| `events.log` | One line per pause, checkpoint and resume |
| `resume-<session>.log` | Output of sessions the watcher resumed in headless mode |
| `bin/` | A copy of the status line bridge, so plugin updates don't break your status line. After an update, the copy is renewed when a session ends its next turn |

## The watcher

Nothing inside Claude Code can start a process after the app has quit. To resume closed
sessions without opening them yourself, run the watcher in a terminal that stays open. It needs
the `claude` command, which the VS Code extension alone doesn't install. Run
`/continuous-claude:watch` to get the exact command for your machine. It looks like this:

```bash
python3 "<plugin folder>/scripts/ccctl.py" watch
```

The watcher waits for the pause to end, gives open windows 90 seconds to resume their own
sessions, then reopens each session nobody claimed, in the folder it was started from. It leaves
alone what you stopped with `Esc`.

- **One paused session, and the watcher is running in a real terminal:** it reopens the
  session right there with `claude --resume <id> "<resume prompt>"`, so you can follow along.
- **Otherwise:** it runs each session headless with `claude -p --resume <id> "<resume prompt>"`
  and writes the output to `resume-<id>.log`.

| Option | Meaning |
| - | - |
| `--mode auto\|interactive\|headless\|print` | Choose the behaviour above; `print` only shows the folder and the command |
| `--once` | Exit after one resume round |
| `--grace SECONDS` | Head start for open windows (default 90) |
| `--session ID` | Only resume this session (repeatable) |
| `--claude PATH` | The `claude` command to use, if it isn't on your `PATH` |
| `--dry-run` | Print what it would run, once per session |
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
  large reply, or many subagents at once, can go from below the threshold to past it. The 95%
  default leaves room for that and for the checkpoint reply. Lower the threshold if you run very
  long turns or many subagents.
- **Checkpoints depend on Claude following the request.** The hooks block tools, ask for a
  checkpoint and save the last reply either way. After a hard-limit stop there's no
  checkpoint, only the conversation itself.
- **A session wakes up only while its window is open and the computer is awake.** If the
  computer sleeps through the reset, the session resumes shortly after it wakes. After VS Code
  restarts, a session counts as open once you've looked at its tab.
- **What you stop stays stopped.** If you press `Esc`, even while Claude writes the checkpoint,
  that task goes on only after you type something. The session still wakes up after the reset if
  messages or reports of background tasks arrived in between, but Claude gets only those.
- **In a terminal, close the usage limit menu.** Claude Code shows it at the hard limit, and the
  session can't wake up until you close it with `Esc`.
- **Forks don't resume by themselves.** If you fork a paused session, only the original does.
- **Closing a window ends the subagents in it**, as it does without this plugin. When the
  session resumes, Claude is told how many were unfinished.
- **`claude -p` returns only after the pause.** It waits for the reset too, even if you start it
  during a pause, and then finishes its work, so a script that calls it can take hours longer.
  Claude Code gives subagents that are still running after its last reply 10 minutes. Set
  `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0` if they should be able to wait for a reset.
- **Typing the text of a scheduled prompt doesn't end a pause.** Claude Code doesn't say who
  wrote a prompt, so the plugin compares it with those that Claude has scheduled. If you type
  the same `/loop` command again, for example, it is held back. Type `continue` instead. After a
  reload, Claude Code itself sends "Continue from where you left off.", so that sentence is held
  back too if it is the first one within a minute of opening a session.
- **Headless resumes can't ask for permission.** A tool that needs approval is refused unless
  your settings, or flags passed after `--`, allow it.
- **One machine only.** The pause covers every session on this computer. Sessions on other
  computers under the same account don't see it.
- **Going on early doesn't raise your real limit.** Whether you type in a paused session or run
  `resume-now`, you only use the rest of it. Once that's gone, requests fail with Claude Code's
  own rate-limit error, and the session waits for the reset after all.
- **Reading the reset time from a limit message is best effort.** If Claude Code changes the
  wording, the plugin falls back to the usage snapshot or the retry interval.
- **The longest wait tested so far is 50 minutes.** See the status note at the top.
- `claude plugin validate` warns that the name reads like one of Anthropic's own plugins.
  This is an independent project, not affiliated with or endorsed by Anthropic.

## Troubleshooting

| Symptom | What to check |
| - | - |
| `status` says nothing has been recorded yet | Make sure `claude` is on your `PATH`, then look for `ERROR usage refresh` in `events.log`. API-key logins never report usage. |
| `status` says the bridge isn't installed | Only the terminal status line needs it; the pause works without it. Run setup to add it. |
| A session stayed paused after the reset | Open it again or type any prompt, and Claude gets the checkpoint. In a terminal, first close the usage limit menu with `Esc`. If the window was open and the computer awake, please [report it](https://github.com/jubaerbappi002/Continuous-claude/issues/new/choose) with the last lines of `events.log`. A session that resumed by itself has a `RESUME … by=auto` line. |
| A message was held back during a pause | It came from a schedule, a background task or another agent. Claude gets it when the session resumes. To go on at once, type anything. |
| An old session started to work when you opened it | It was still paused. Press `Esc` to stop it for good. To keep other paused sessions from doing the same, run `ccctl.py forget` from [Usage](#usage). |
| A subagent seems stuck | During a pause it stands still until the reset, or until you type something. `/continuous-claude:status` shows how many are waiting. |
| An update of the plugin changed nothing, or every session is paused again after `resume-now` | A session that was open during the update still runs the old version. See [Update](#update). |
| A pause started that you didn't expect | Run `/continuous-claude:status` to see which limit triggered it, then raise `threshold` or narrow `windows`. |
| Hooks seem to do nothing | Make sure `python3 --version` works in the shell Claude Code uses. |

`~/.claude/continuous-claude/events.log` records every pause, checkpoint, resume and error.

## Uninstall

If you ran `/continuous-claude:setup`, restore your original status line first. The command in
`/continuous-claude:watch` shows the plugin folder:

```bash
python3 "<plugin folder>/scripts/ccctl.py" uninstall
```

Then remove the plugin. In VS Code, type `/plugins`, and next to the plugin click the trash icon or
choose **More actions** > **Uninstall**. In a terminal:

```bash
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
│   ├── hooks/hooks.json                which hook runs when, and which ones wait in the background
│   ├── skills/                         continuous-claude, setup, status, resume-now, watch
│   └── scripts/
│       ├── cc_common.py                shared state, config and parsing
│       ├── hook.py                     all hook handlers, including the one that wakes a session
│       ├── statusline.py               status line bridge
│       └── ccctl.py                    control script and watcher
└── tests/
    ├── test_continuous_claude.py       every script, with simulated input
    └── test_real_claude_code.py        the plugin inside the real Claude Code
```

Run the tests (standard library only, no setup):

```bash
python3 tests/test_continuous_claude.py -v
python3 tests/test_real_claude_code.py -v     # needs Claude Code, but no login
```

The first file runs every script the way Claude Code would, with simulated status line and hook
inputs. It covers detecting the threshold, checkpoints, hard-limit messages, waking up exactly
once, typing during a pause, limits that are reset early, API errors, kept messages, subagents,
closed and reopened windows, the watcher, the status line setup, and carrying on after bad input.
CI runs it on Linux with Python 3.8 to 3.13, and on macOS and Windows with Python 3.12.

The second file starts the real Claude Code the way the VS Code extension does, with a small
local server in place of the API, so it costs nothing and leaves your settings alone. It checks
that paused sessions really wake up. Run it when you change `hooks.json` or after a big Claude
Code update. CI runs it on Linux with the newest Claude Code, and also runs
`claude plugin validate`.

Contributions are welcome. See [CONTRIBUTING.md](https://github.com/jubaerbappi002/Continuous-claude/blob/main/CONTRIBUTING.md) and the
[changelog](https://github.com/jubaerbappi002/Continuous-claude/blob/main/CHANGELOG.md).

## License

[MIT](https://github.com/jubaerbappi002/Continuous-claude/blob/main/LICENSE) © 2026 Jubayer
