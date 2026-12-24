# Contributing to Continuous Claude

Thanks for taking the time to help. Bug reports, real-world results and small, focused pull
requests are all welcome.

## The most useful thing you can do

The plugin's pause and resume have been tested with the real Claude Code, but only with pauses
of up to 50 minutes. If you run it and hit your real limit, please
[open an issue](https://github.com/jubaerbappi002/Continuous-claude/issues/new/choose) saying what happened, even if everything worked.
Include your Claude Code version (`claude --version`), your plan, your OS, and the relevant
lines from `~/.claude/continuous-claude/events.log`.

## Ground rules

- **Standard library only.** The scripts must run on a stock `python3` (3.8 or later) with
  no installs.
- **Fail open.** A hook that crashes or gets unexpected input must let Claude carry on, never
  block it. Wrap new hook logic the same way the existing handlers are wrapped.
- **Nothing in the user's project.** State, logs and checkpoints belong in the state folder
  (`~/.claude/continuous-claude/` by default), never in the working directory.
- **Keep the two READMEs in step.** `README.md` at the root is the main one. Copy it to
  `plugins/continuous-claude/README.md` when you change it, because that copy ships with the
  plugin.

## Development setup

```bash
git clone https://github.com/jubaerbappi002/Continuous-claude.git
cd Continuous-claude
python3 tests/test_continuous_claude.py -v
python3 tests/test_real_claude_code.py -v     # needs Claude Code, but no login
```

To try your copy inside Claude Code without installing it:

```bash
claude --plugin-dir ./plugins/continuous-claude
```

Set `CONTINUOUS_CLAUDE_HOME=/tmp/cc-dev` to keep your experiments away from your real state
folder. `python3 plugins/continuous-claude/scripts/ccctl.py pause --minutes 2` starts a short
pause by hand, which is the easiest way to see the hooks in action.

If you have Claude Code installed, also run:

```bash
claude plugin validate .
claude plugin validate plugins/continuous-claude
```

The warning that the name reads like one of Anthropic's own plugins is expected.

## Pull requests

1. Open an issue first for anything larger than a small fix, so we can agree on the approach.
2. Add or update a test in `tests/test_continuous_claude.py` for any behaviour change.
3. Make sure the tests pass locally. CI runs them on Linux, macOS and Windows.
4. Add a line under **Unreleased** in `CHANGELOG.md`.
5. If you change a version, bump it in `plugins/continuous-claude/.claude-plugin/plugin.json`.

## License

By contributing, you agree that your contributions are licensed under the [MIT License](https://github.com/jubaerbappi002/Continuous-claude/blob/main/LICENSE).
