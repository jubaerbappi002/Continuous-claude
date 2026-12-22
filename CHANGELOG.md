# Changelog

All notable changes to this project are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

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

[Unreleased]: https://github.com/jubaerbappi002/Continuous-claude/compare/v1.1.0...HEAD
[1.1.0]: https://github.com/jubaerbappi002/Continuous-claude/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/jubaerbappi002/Continuous-claude/releases/tag/v1.0.0
