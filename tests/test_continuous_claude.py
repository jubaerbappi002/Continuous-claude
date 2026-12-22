#!/usr/bin/env python3
"""End-to-end tests for Continuous Claude with simulated Claude Code inputs.

Runs every script as Claude Code would (JSON on stdin, a fresh process each
time) against a throwaway state directory. Python 3 stdlib only.

    python3 tests/test_continuous_claude.py -v
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "plugins", "continuous-claude", "scripts")
sys.path.insert(0, SCRIPTS)


class Env:
    def __init__(self):
        self.home = tempfile.mkdtemp(prefix="cc-test-")
        self.state = os.path.join(self.home, "state")
        self.project = os.path.join(self.home, "project")
        os.makedirs(self.project)
        self.env = dict(os.environ)
        for k in list(self.env):
            if k.startswith(("CLAUDE_PLUGIN_OPTION_", "CONTINUOUS_CLAUDE_", "CLAUDE_SESSION",
                             "CLAUDE_CODE_SESSION", "CLAUDE_PROJECT_DIR",
                             "CLAUDE_CODE_EXECPATH")):
                del self.env[k]
        self.env["CONTINUOUS_CLAUDE_HOME"] = self.state
        self.env["HOME"] = self.home
        self.env["CLAUDE_CONFIG_DIR"] = os.path.join(self.home, ".claude")

    def run(self, script, args=(), stdin=None, extra_env=None, cwd=None, timeout=20):
        env = dict(self.env)
        env.update(extra_env or {})
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, script)] + list(args),
                           input=json.dumps(stdin) if isinstance(stdin, dict) else (stdin or ""),
                           capture_output=True, text=True, env=env, cwd=cwd or self.project,
                           timeout=timeout)
        return p

    def hook(self, event, payload, **kw):
        base = {"session_id": "sess-A", "cwd": self.project,
                "transcript_path": "/tmp/t.jsonl", "hook_event_name": event}
        base.update(payload)
        return self.run("hook.py", [event.lower()], base, **kw)

    def statusline(self, five=None, seven=None, five_reset=None, seven_reset=None):
        now = time.time()
        rl = {}
        if five is not None:
            rl["five_hour"] = {"used_percentage": five, "resets_at": five_reset or int(now + 3600)}
        if seven is not None:
            rl["seven_day"] = {"used_percentage": seven, "resets_at": seven_reset or int(now + 86400 * 3)}
        payload = {"session_id": "sess-A", "model": {"display_name": "Opus"},
                   "context_window": {"used_percentage": 12}, "rate_limits": rl}
        return self.run("statusline.py", stdin=payload)

    def pause(self):
        try:
            with open(os.path.join(self.state, "pause.json")) as f:
                return json.load(f)
        except OSError:
            return None

    def set_resume_in_past(self):
        p = self.pause()
        p["resume_at"] = time.time() - 5
        with open(os.path.join(self.state, "pause.json"), "w") as f:
            json.dump(p, f)

    def cleanup(self):
        shutil.rmtree(self.home, ignore_errors=True)


class ContinuousClaudeTests(unittest.TestCase):
    def setUp(self):
        self.e = Env()

    def tearDown(self):
        self.e.cleanup()

    # -- detection -----------------------------------------------------------

    def test_below_threshold_allows_tools(self):
        out = self.e.statusline(five=80, seven=40)
        self.assertIn("5h 80%", out.stdout)
        r = self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "")
        self.assertIsNone(self.e.pause())

    def test_threshold_pauses_and_denies(self):
        reset = int(time.time() + 1800)
        self.e.statusline(five=96.2, seven=40, five_reset=reset)
        r = self.e.hook("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "ls"}})
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("5-hour usage is at 96%", out["permissionDecisionReason"])
        self.assertIn("CONTINUOUS-CLAUDE CHECKPOINT", out["permissionDecisionReason"])
        p = self.e.pause()
        self.assertEqual(p["reason"], "threshold")
        self.assertAlmostEqual(p["resume_at"], reset + 120, delta=1)
        self.assertEqual(p["sessions"]["sess-A"]["state"], "paused")
        # A second session on the same account is blocked too and registered.
        r2 = self.e.hook("PreToolUse", {"session_id": "sess-B", "tool_name": "Read", "tool_input": {}})
        self.assertIn("deny", r2.stdout)
        self.assertIn("sess-B", self.e.pause()["sessions"])

    def test_weekly_window_and_custom_threshold(self):
        self.e.statusline(five=10, seven=81)
        r = self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}},
                        extra_env={"CLAUDE_PLUGIN_OPTION_THRESHOLD": "80"})
        self.assertIn("weekly usage is at 81%", r.stdout)

    def test_window_past_its_reset_is_ignored(self):
        self.e.statusline(five=99, five_reset=int(time.time() - 60))
        r = self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        self.assertEqual(r.stdout.strip(), "")

    def test_control_script_runs_while_paused(self):
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        r = self.e.hook("PreToolUse", {"tool_name": "Bash", "tool_input": {
            "command": "python3 /x/scripts/ccctl.py status"}})
        self.assertEqual(r.stdout.strip(), "")

    # -- checkpoint ----------------------------------------------------------

    def test_stop_requires_then_saves_checkpoint(self):
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        r = self.e.hook("Stop", {"last_assistant_message": "OK, stopping.", "stop_hook_active": False})
        self.assertEqual(json.loads(r.stdout)["decision"], "block")
        msg = "Sure.\nCONTINUOUS-CLAUDE CHECKPOINT\n## Goal\nShip the parser\n## Next steps\n1. tests"
        r = self.e.hook("Stop", {"last_assistant_message": msg, "stop_hook_active": True})
        self.assertEqual(r.stdout.strip(), "")
        cp = open(os.path.join(self.e.state, "checkpoints", "sess-A.md")).read()
        self.assertTrue(cp.splitlines()[1].startswith("CONTINUOUS-CLAUDE CHECKPOINT"))
        self.assertIn("Ship the parser", cp)
        self.assertTrue(self.e.pause()["sessions"]["sess-A"]["checkpoint_saved"])

    def test_stop_ignores_sessions_that_were_not_paused(self):
        r = self.e.hook("Stop", {"last_assistant_message": "done"})
        self.assertEqual(r.stdout.strip(), "")

    # -- prompts while paused ------------------------------------------------

    def test_prompt_blocked_while_paused_but_plugin_commands_pass(self):
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        r = self.e.hook("UserPromptSubmit", {"prompt": "keep going"})
        self.assertEqual(r.returncode, 2)
        self.assertIn("resume-now", r.stderr)
        r = self.e.hook("UserPromptSubmit", {"prompt": "/continuous-claude:status"})
        self.assertEqual(r.returncode, 0)
        r = self.e.hook("UserPromptSubmit", {"prompt": "keep going"},
                        extra_env={"CLAUDE_PLUGIN_OPTION_BLOCK_PROMPTS_WHILE_PAUSED": "false"})
        self.assertEqual(r.returncode, 0)

    # -- hard limit ----------------------------------------------------------

    def test_stopfailure_rate_limit_parses_reset(self):
        r = self.e.hook("StopFailure", {"error": "rate_limit",
                                        "last_assistant_message": "Claude usage limit reached. Your limit will reset at 3pm"})
        self.assertEqual(r.returncode, 0)
        p = self.e.pause()
        self.assertEqual(p["reason"], "hard_limit")
        self.assertTrue(p["reset_known"])
        hour = time.localtime(p["resets_at"]).tm_hour
        self.assertEqual(hour, 15)
        self.assertTrue(os.path.exists(os.path.join(self.e.state, "checkpoints", "sess-A.md")))

    def test_stopfailure_unknown_reset_uses_retry(self):
        self.e.hook("StopFailure", {"error": "rate_limit", "last_assistant_message": "API Error: Rate limit reached"})
        p = self.e.pause()
        self.assertFalse(p["reset_known"])
        self.assertAlmostEqual(p["resume_at"], time.time() + 30 * 60, delta=5)

    def test_stopfailure_other_errors_ignored(self):
        self.e.hook("StopFailure", {"error": "server_error"})
        self.assertIsNone(self.e.pause())

    # -- resume paths --------------------------------------------------------

    def _pause_with_checkpoint(self):
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        self.e.hook("Stop", {"last_assistant_message": "CONTINUOUS-CLAUDE CHECKPOINT\nGoal: X",
                             "stop_hook_active": False})

    def test_monitor_wakes_session_after_reset(self):
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        proc = subprocess.Popen([sys.executable, os.path.join(SCRIPTS, "monitor.py")],
                                cwd=self.e.project, stdout=subprocess.PIPE, text=True,
                                env=dict(self.e.env, CONTINUOUS_CLAUDE_MONITOR_POLL="0.2",
                                         CONTINUOUS_CLAUDE_MONITOR_FALLBACK="0"))
        time.sleep(1.5)
        proc.kill()
        proc.wait()
        line = proc.stdout.read()
        self.assertIn("usage limit has reset", line)
        self.assertIn("sess-A", line)
        self.assertEqual(self.e.pause()["sessions"]["sess-A"]["state"], "resumed")

    def test_monitor_matches_its_own_session_id_anywhere(self):
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        other = os.path.join(self.e.home, "elsewhere2")
        os.makedirs(other)
        proc = subprocess.Popen([sys.executable, os.path.join(SCRIPTS, "monitor.py")],
                                cwd=other, stdout=subprocess.PIPE, text=True,
                                env=dict(self.e.env, CONTINUOUS_CLAUDE_MONITOR_POLL="0.2",
                                         CLAUDE_CODE_SESSION_ID="sess-A"))
        time.sleep(1.5)
        proc.kill()
        proc.wait()
        self.assertIn("sess-A", proc.stdout.read())

    def test_monitor_folder_fallback_waits(self):
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        proc = subprocess.Popen([sys.executable, os.path.join(SCRIPTS, "monitor.py")],
                                cwd=self.e.project, stdout=subprocess.PIPE, text=True,
                                env=dict(self.e.env, CONTINUOUS_CLAUDE_MONITOR_POLL="0.2"))
        time.sleep(1.0)
        proc.kill()
        proc.wait()
        self.assertEqual(proc.stdout.read(), "")
        self.assertEqual(self.e.pause()["sessions"]["sess-A"]["state"], "paused")

    def test_monitor_ignores_other_folders(self):
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        other = os.path.join(self.e.home, "elsewhere")
        os.makedirs(other)
        proc = subprocess.Popen([sys.executable, os.path.join(SCRIPTS, "monitor.py")],
                                cwd=other, stdout=subprocess.PIPE, text=True,
                                env=dict(self.e.env, CONTINUOUS_CLAUDE_MONITOR_POLL="0.2",
                                         CONTINUOUS_CLAUDE_MONITOR_FALLBACK="0"))
        time.sleep(1.0)
        proc.kill()
        proc.wait()
        out = proc.stdout.read()
        self.assertEqual(out, "")
        self.assertEqual(self.e.pause()["sessions"]["sess-A"]["state"], "paused")

    def test_sessionstart_injects_checkpoint_after_reset(self):
        self._pause_with_checkpoint()
        r = self.e.hook("SessionStart", {"source": "resume"})
        self.assertIn("paused because", r.stdout)  # still paused: just a notice
        self.e.set_resume_in_past()
        r = self.e.hook("SessionStart", {"source": "resume"})
        ctx = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Goal: X", ctx)
        self.assertEqual(self.e.pause()["sessions"]["sess-A"]["state"], "resumed")
        # Only once.
        r = self.e.hook("SessionStart", {"source": "resume"})
        self.assertEqual(r.stdout.strip(), "")

    def test_user_prompt_after_reset_gets_checkpoint(self):
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        r = self.e.hook("UserPromptSubmit", {"prompt": "continue"})
        self.assertEqual(r.returncode, 0)
        self.assertIn("Goal: X", r.stdout)

    def test_watcher_resumes_unclaimed_session_headless(self):
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        fake = os.path.join(self.e.home, "fake-claude")
        record = os.path.join(self.e.home, "calls.txt")
        with open(fake, "w") as f:
            f.write("#!/bin/sh\necho \"$PWD|$@\" >> %s\n" % record)
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
        r = self.e.run("ccctl.py", ["watch", "--once", "--mode", "headless", "--grace", "0",
                                    "--poll", "0.1", "--claude", fake, "--",
                                    "--permission-mode", "acceptEdits"])
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = open(record).read()
        self.assertIn(os.path.realpath(self.e.project), os.path.realpath(calls.split("|")[0]))
        self.assertIn("-p --resume sess-A --permission-mode acceptEdits", calls)
        self.assertEqual(self.e.pause()["sessions"]["sess-A"]["state"], "resuming")
        # The resumed session's SessionStart then gets the checkpoint.
        r = self.e.hook("SessionStart", {"source": "resume"})
        self.assertIn("Goal: X", r.stdout)

    def test_watcher_waits_for_grace_period(self):
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        # With a long grace the session must stay unclaimed; run briefly then stop.
        proc = subprocess.Popen([sys.executable, os.path.join(SCRIPTS, "ccctl.py"), "watch",
                                 "--mode", "print", "--grace", "3600", "--poll", "0.1"],
                                env=self.e.env, stdout=subprocess.PIPE, text=True)
        time.sleep(1.0)
        proc.kill()
        proc.wait()
        self.assertEqual(self.e.pause()["sessions"]["sess-A"]["state"], "paused")

    def test_resume_now_and_manual_pause(self):
        r = self.e.run("ccctl.py", ["pause", "--minutes", "10"])
        self.assertIn("Paused until", r.stdout)
        r = self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        self.assertIn("paused by hand", r.stdout)
        r = self.e.run("ccctl.py", ["resume-now"])
        self.assertIn("Pause ended", r.stdout)
        r = self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        self.assertEqual(r.stdout.strip(), "")

    def test_repause_after_resume(self):
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        self.e.hook("SessionStart", {"source": "resume"})
        # New window, usage high again.
        self.e.statusline(five=98, five_reset=int(time.time() + 7200))
        r = self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        self.assertIn("deny", r.stdout)
        rec = self.e.pause()["sessions"]["sess-A"]
        self.assertEqual(rec["state"], "paused")
        self.assertNotIn("checkpoint_saved", rec)
        self.assertFalse(os.path.exists(os.path.join(self.e.state, "checkpoints", "sess-A.md")))

    # -- status line setup ---------------------------------------------------

    def test_setup_wraps_existing_statusline_and_uninstall_restores(self):
        settings = os.path.join(self.e.home, ".claude", "settings.json")
        os.makedirs(os.path.dirname(settings))
        with open(settings, "w") as f:
            json.dump({"model": "opus", "statusLine": {"type": "command", "command": "echo MINE", "padding": 1}}, f)
        r = self.e.run("ccctl.py", ["setup"])
        self.assertEqual(r.returncode, 0, r.stderr)
        s = json.load(open(settings))
        self.assertIn("statusline.py", s["statusLine"]["command"])
        self.assertEqual(s["statusLine"]["padding"], 1)
        self.assertEqual(s["model"], "opus")
        bridge = os.path.join(self.e.state, "bin", "statusline.py")
        p = subprocess.run([sys.executable, bridge], input=json.dumps(
            {"rate_limits": {"five_hour": {"used_percentage": 50, "resets_at": int(time.time() + 99)}}}),
            capture_output=True, text=True, env=self.e.env)
        self.assertEqual(p.stdout.strip(), "MINE")
        self.assertTrue(os.path.exists(os.path.join(self.e.state, "usage.json")))
        r = self.e.run("ccctl.py", ["uninstall"])
        s = json.load(open(settings))
        self.assertEqual(s["statusLine"]["command"], "echo MINE")
        r = self.e.run("ccctl.py", ["status"])
        self.assertIn("NOT installed", r.stdout)

    def test_hooks_fail_open_on_garbage(self):
        r = self.e.run("hook.py", ["pretooluse"], stdin="not json")
        self.assertEqual(r.returncode, 0)
        with open(os.path.join(self.e.state, "pause.json"), "w") as f:
            f.write("{broken")
        r = self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        self.assertEqual(r.returncode, 0)


class CachedUsageTests(unittest.TestCase):
    """Usage read from Claude Code's own cache, for apps with no status line (VS Code)."""

    def setUp(self):
        self.e = Env()
        self.config = os.path.join(self.e.home, ".claude")
        os.makedirs(self.config)
        self.calls = os.path.join(self.e.home, "refresh-calls.txt")

    def tearDown(self):
        self.e.cleanup()

    def cache(self, five, age=0, reset_in=1800, account="acct-1"):
        iso = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + reset_in))
        return {"oauthAccount": {"accountUuid": "acct-1"},
                "cachedUsageUtilization": {
                    "fetchedAtMs": int((time.time() - age) * 1000), "accountUuid": account,
                    "utilization": {"five_hour": {"utilization": five, "resets_at": iso},
                                    "seven_day": None}}}

    def write_cache(self, *args, **kw):
        with open(os.path.join(self.config, ".claude.json"), "w") as f:
            json.dump(self.cache(*args, **kw), f)

    def fake_claude(self, body):
        """A stand-in for the claude command that logs each call, then runs body."""
        script = os.path.join(self.e.home, "fake_claude.py")
        with open(script, "w") as f:
            f.write("import os, sys, time\n"
                    "with open(%r, 'a') as f:\n    f.write(' '.join(sys.argv[1:]) + chr(10))\n%s\n"
                    % (self.calls, body))
        if os.name == "nt":
            exe = os.path.join(self.e.home, "fake-claude.cmd")
            with open(exe, "w") as f:
                f.write('@"%s" "%s" %%*\n' % (sys.executable, script))
        else:
            exe = os.path.join(self.e.home, "fake-claude")
            with open(exe, "w") as f:
                f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, script))
            os.chmod(exe, 0o755)
        self.e.env["CONTINUOUS_CLAUDE_BIN"] = exe

    def fake_refresh_to(self, five):
        fresh = os.path.join(self.e.home, "fresh.json")
        with open(fresh, "w") as f:
            json.dump(self.cache(five), f)
        self.fake_claude("import shutil\nshutil.copy(%r, %r)"
                         % (fresh, os.path.join(self.config, ".claude.json")))

    def call_count(self):
        try:
            with open(self.calls) as f:
                return len(f.readlines())
        except OSError:
            return 0

    def tool(self, **kw):
        return self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}}, **kw)

    def test_fresh_cache_pauses_without_a_status_line(self):
        self.write_cache(96)
        self.assertIn("5-hour usage is at 96%", self.tool().stdout)
        self.assertEqual(self.e.pause()["reason"], "threshold")

    def test_stale_cache_is_refreshed_then_pauses(self):
        self.write_cache(40, age=600)
        self.fake_refresh_to(97)
        self.assertIn("5-hour usage is at 97%", self.tool().stdout)
        with open(self.calls) as f:
            self.assertIn("-p /usage", f.read())

    def test_refresh_is_rate_limited_even_when_it_fails(self):
        self.write_cache(40, age=600)
        self.fake_claude("sys.exit(1)")
        for _ in range(3):
            self.assertEqual(self.tool().stdout.strip(), "")
        self.assertEqual(self.call_count(), 1)

    def test_hung_refresh_does_not_hang_the_tool_call(self):
        self.write_cache(40, age=600)
        self.fake_claude("time.sleep(12)")
        start = time.time()
        r = self.tool(extra_env={"CONTINUOUS_CLAUDE_REFRESH_TIMEOUT": "1"})
        self.assertEqual((r.returncode, r.stdout.strip()), (0, ""))
        self.assertEqual(self.call_count(), 1)
        self.assertLess(time.time() - start, 8)

    def test_no_refresh_without_a_subscription_login(self):
        self.fake_claude("")
        self.tool()
        self.assertEqual(self.call_count(), 0)

    def test_hooks_do_nothing_inside_the_refresh_itself(self):
        self.write_cache(99)
        r = self.tool(extra_env={"CONTINUOUS_CLAUDE_REFRESHING": "1"})
        self.assertEqual(r.stdout.strip(), "")
        self.assertIsNone(self.e.pause())

    def test_cache_from_another_account_is_ignored(self):
        self.write_cache(99, account="acct-2")
        self.fake_claude("sys.exit(1)")
        self.assertEqual(self.tool().stdout.strip(), "")

    def test_higher_reading_of_the_same_window_wins(self):
        self.write_cache(96)
        self.e.statusline(five=50, five_reset=int(time.time() + 1800))
        self.assertIn("at 96%", self.tool().stdout)

    def test_reading_from_a_newer_window_wins(self):
        self.write_cache(99, age=300, reset_in=30)
        self.e.statusline(five=2, five_reset=int(time.time() + 18000))
        self.assertEqual(self.tool().stdout.strip(), "")

    def test_status_shows_cached_usage(self):
        self.write_cache(42)
        out = self.e.run("ccctl.py", ["status"]).stdout
        self.assertIn("five_hour", out)
        self.assertIn("42", out)

    @unittest.skipUnless(os.name == "nt", "Windows shells only")
    def test_setup_command_survives_git_bash(self):
        r = self.e.run("ccctl.py", ["setup"])
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.config, "settings.json")) as f:
            command = json.load(f)["statusLine"]["command"]
        self.assertNotIn("\\", command)


class ParseResetTests(unittest.TestCase):
    def test_parse_date_and_time(self):
        import cc_common as cc
        now = time.mktime((2026, 12, 16, 22, 42, 0, 0, 0, -1))
        t = time.localtime(cc.parse_reset_time("weekly limit \u00b7 resets Dec 18, 7pm (America/Vancouver)", now))
        self.assertEqual((t.tm_mon, t.tm_mday, t.tm_hour), (12, 18, 19))
        t = time.localtime(cc.parse_reset_time("resets Jan 2, 1:30am", now))
        self.assertEqual((t.tm_year, t.tm_mon, t.tm_mday, t.tm_min), (2027, 1, 2, 30))

    def test_parse(self):
        import cc_common as cc
        now = time.mktime((2026, 12, 11, 10, 0, 0, 0, 0, -1))
        self.assertEqual(time.localtime(cc.parse_reset_time("resets 3pm", now)).tm_hour, 15)
        t = cc.parse_reset_time("Your limit will reset at 9am", now)
        self.assertEqual(time.localtime(t).tm_mday, 12)  # 9am already passed -> tomorrow
        self.assertEqual(cc.parse_reset_time("limit reached|%d" % (now + 500), now), now + 500)
        t = cc.parse_reset_time("resets at 15:30", now)
        self.assertEqual((time.localtime(t).tm_hour, time.localtime(t).tm_min), (15, 30))
        self.assertIsNone(cc.parse_reset_time("API Error: Rate limit reached", now))


if __name__ == "__main__":
    unittest.main()
