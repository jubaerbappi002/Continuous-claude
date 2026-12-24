# Changelog

All notable changes to this project are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [1.2.0] - 2026-12-23

### Fixed

- Whatever you typed in a paused session was blocked, even `Resume` after you had reset your
  usage. Typing now resumes that session at once. Other sessions stay paused.
- A limit that was reset early, for example because you used a reset or changed your plan, kept
  everything paused until the old reset time. The plugin now notices within about 5 minutes and
  wakes every paused session.
- Paused sessions didn't resume by themselves in the VS Code extension, because it never starts
  plugin monitors. A background hook now waits for the reset and wakes the session, in VS Code
  and in the terminal alike.
- While the computer was busy, for example with a render, reading the usage took too long and was
  given up each time, so a pause could come late or not at all. It now finishes in the background.
- A paused session that was closed did nothing when it was opened again until you typed
  something. It now carries on by itself.
- If the turn that resumed a session ended with an API error, the session stayed asleep. It is
  now woken again a few minutes later.
- Scheduled prompts, reports of background tasks and messages from other agents were lost if they
  arrived during a pause. They are now kept, and Claude gets them when the session resumes.
- Subagents and workflow agents ended with unfinished work when a pause began. Their tool calls
  now wait for the reset, and then they carry on.
- The limit of a single model, a busy server, or a limit without a reset time paused every
  session. Now only the session that got the message waits.
- A limit message that arrived just after its reset time started a pause of a whole day.
- `resume-now` was undone by the next tool call, because usage was still over the threshold.
- In a terminal, Claude Code can wait for the reset itself at the hard limit, but the plugin blocked
  the prompt with which it then goes on.
- `status` and the watcher ignored the threshold and the other options set in `/plugin`.
- In VS Code, `/continuous-claude:resume-now` was blocked during a pause if a file was open.
- `claude -p` ended without doing anything if it was started during a pause. It now waits for the
  reset.
- Stop hooks that keep Claude working, such as loops and `/goal`, went on during a pause and used
  up plan usage.
- The watcher counted a session as resumed even if it couldn't start Claude Code, and also with
  `--dry-run`. It now tries again, and says at once if the `claude` command is missing.
- The watcher went on with work that you had stopped with `Esc`.
- Flags such as `--allowedTools`, passed to the watcher after `--`, took the resume prompt for one
  of their values, so the session wasn't resumed.
- On Windows, the watcher couldn't start a `claude` that was installed with npm, and the command
  that `watch --mode print` showed didn't work in PowerShell.
- Setup dropped your own status line if its script was called `statusline.py`.
- On Windows, a checkpoint with characters such as curly quotes was lost, and other non-English
  text was garbled, also in the status line.
- After an update, the status line went on using the old version of the plugin until you ran
  `/continuous-claude:setup` again.
- On Windows, hooks hung if the state folder couldn't be written.

### Added

- Tests that run the plugin inside the real Claude Code, with a local stand-in for the API.
- The simulated tests also run on Windows in CI.

### Changed

- Claude Code 2.1.139 or later is needed.
- `resume-now` turns the threshold off for the limit that caused the pause, until it resets.

### Removed

- The plugin monitor, which the waiting hook replaces.
- The `block_prompts_while_paused` option, because nothing you type is blocked any more.

## [1.1.0] - 2026-12-22

### Fixed

- The threshold pause never triggered in the VS Code extension, which doesn't run status lines.
  The `PreToolUse` hook now also reads Claude Code's own usage cache, and refreshes it with
  `claude -p /usage` (no model call) when it's over a minute old.
- On Windows, `setup` wrote a status line command whose backslashes Git Bash removed, so usage
  was never recorded. Run setup again to replace it.
- Weekly limit messages with a date ("resets Dec 18, 7pm") are now understood.

### Added

- GitHub Actions workflow that runs the tests on Linux and macOS (Python 3.8 to 3.13) and
  validates the plugin with Claude Code.
- Contributing guide, changelog, and issue and pull request templates.
- `homepage` and `repository` links in the plugin manifest.

### Changed

- README rewritten for GitHub, with install-from-GitHub first, a diagram of how it works,
  troubleshooting and a clearer list of limitations.

## [1.0.0] - 2026-12-12

### Added

- Pause at a usage threshold (95% by default) of the 5-hour and weekly limits, read from the
  status line's `rate_limits` data through a bridge script.
- `PreToolUse` hook that blocks tool calls in every session while paused and asks Claude for a
  checkpoint.
- `Stop` hook that saves the checkpoint outside the project.
- `StopFailure` fallback for the hard rate limit, with reset-time parsing.
- Automatic resume after the reset: an in-session monitor wakes open sessions, the next prompt
  carries the checkpoint, and a terminal watcher reopens closed sessions.
- Skills: `setup`, `status`, `resume-now`, `watch`, and a model-invoked checkpoint guide.
- `ccctl.py` control script with `status`, `setup`, `uninstall`, `pause`, `resume-now`, `show`,
  `forget` and `watch`.
- Plugin options for threshold, watched windows, resume buffer, prompt holding and retry time.
- 24 automated tests using simulated Claude Code inputs.

[Unreleased]: https://github.com/jubaerbappi002/Continuous-claude/compare/v1.2.0...HEAD
[1.2.0]: https://github.com/jubaerbappi002/Continuous-claude/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/jubaerbappi002/Continuous-claude/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/jubaerbappi002/Continuous-claude/releases/tag/v1.0.0
