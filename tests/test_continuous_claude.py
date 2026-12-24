#!/usr/bin/env python3
"""End-to-end tests for Continuous Claude with simulated Claude Code inputs.

Runs every script as Claude Code would (JSON on stdin, a fresh process each
time) against a throwaway state directory. Python 3 stdlib only.

    python3 tests/test_continuous_claude.py -v
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "plugins", "continuous-claude", "scripts")
sys.path.insert(0, SCRIPTS)
import cc_common as cc  # noqa: E402


def limit_message(name, seconds):
    """What Claude Code says at a limit that resets in so many seconds."""
    when = time.localtime(time.time() + seconds)
    return "You've hit your %s limit \u00b7 resets %s (America/Vancouver)" % (
        name, time.strftime("%b %d, %I:%M%p" if seconds > 80000 else "%I:%M%p", when))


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
                             "CLAUDE_CODE_EXECPATH", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_HOST")):
                del self.env[k]
        self.env["CONTINUOUS_CLAUDE_HOME"] = os.environ["CONTINUOUS_CLAUDE_HOME"] = self.state
        self.env["CONTINUOUS_CLAUDE_POLL"] = "0.1"
        self.env["CONTINUOUS_CLAUDE_OPEN_DELAY"] = "0.3"
        self.env["CLAUDE_PID"] = str(os.getpid())
        self.running = []
        self.env["HOME"] = self.home
        self.env["CLAUDE_CONFIG_DIR"] = os.path.join(self.home, ".claude")
        self.transcript = os.path.join(self.home, "transcript.jsonl")

    def start(self, script, args=(), stdin=None, extra_env=None, cwd=None):
        """Start a script the way Claude Code does: UTF-8 JSON on stdin."""
        env = dict(self.env)
        env.update(extra_env or {})
        p = subprocess.Popen([sys.executable, os.path.join(SCRIPTS, script)] + list(args),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=env, cwd=cwd or self.project)
        self.running.append(p)
        data = json.dumps(stdin, ensure_ascii=False) if isinstance(stdin, dict) else (stdin or "")
        p.stdin.write(data.encode("utf-8"))
        p.stdin.close()
        p.stdin = None  # so communicate() doesn't touch it again
        return p

    def finish(self, p, timeout=20):
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            raise
        return subprocess.CompletedProcess(p.args, p.returncode,
                                           out.decode("utf-8").replace("\r\n", "\n"),
                                           err.decode("utf-8").replace("\r\n", "\n"))

    def run(self, script, args=(), stdin=None, extra_env=None, cwd=None, timeout=20):
        return self.finish(self.start(script, args, stdin, extra_env, cwd), timeout)

    def waiter(self, event="Stop", sid="sess-A", error=None, prompt="<task-notification></task-notification>",
               agent_id=None, **kw):
        """Start the background hook that wakes a paused session."""
        return self.start("hook.py", ["wait"], {"session_id": sid, "cwd": self.project, "prompt": prompt,
                                                "hook_event_name": event, "error": error, "agent_id": agent_id}, **kw)

    def window(self):
        """A stand-in for another Claude Code process. Returns it, and the environment of its hooks."""
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.running.append(p)
        return p, {"CLAUDE_PID": str(p.pid)}

    def close(self, window):
        window.kill()
        window.wait()

    def fake_claude(self, body):
        """A stand-in for the claude command, as a .cmd on Windows like npm installs."""
        script = os.path.join(self.home, "fake_claude.py")
        with open(script, "w") as f:
            f.write("import os, sys, time\n" + body + "\n")
        exe = os.path.join(self.home, "fake-claude" + (".cmd" if os.name == "nt" else ""))
        with open(exe, "w") as f:
            f.write(('@"%s" "%s" %%*\n' if os.name == "nt" else '#!/bin/sh\nexec "%s" "%s" "$@"\n')
                    % (sys.executable, script))
        os.chmod(exe, 0o755)
        return exe

    def hook(self, event, payload, **kw):
        base = {"session_id": "sess-A", "cwd": self.project,
                "transcript_path": self.transcript, "hook_event_name": event}
        base.update(payload)
        return self.run("hook.py", [event.lower()], base, **kw)

    def in_transcript(self, kind, *content, model="claude", **more):
        with open(self.transcript, "a", encoding="utf-8") as f:
            f.write(json.dumps(dict(more, type=kind, message={
                "role": kind, "content": content, "model": model})) + "\n")

    def claude_code_says(self, text, **more):
        """What Claude Code itself writes in Claude's place."""
        self.in_transcript("assistant", {"type": "text", "text": text}, model="<synthetic>", **more)

    def scheduled(self, **call):
        """Let Claude schedule a prompt in this session, as /loop does."""
        self.in_transcript("assistant", {"type": "tool_use", "name": "ScheduleWakeup", "input": call})

    def scheduled_prompt(self, prompt, **kw):
        """Submit a prompt that Claude had scheduled."""
        self.scheduled(prompt=prompt)
        return self.hook("UserPromptSubmit", dict(kw, prompt=prompt))

    def press_esc(self, ago=0):
        """What Claude Code notes when the user stops Claude, and only then."""
        seconds, ms = divmod(int((time.time() - ago) * 1000), 1000)
        when = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(seconds)) + ".%03dZ" % ms}
        self.in_transcript("assistant", {"type": "text", "text": "CONTINUOUS-CLAUDE CH"}, **when)
        self.in_transcript("user", {"type": "text", "text": "[Request interrupted by user]"}, **when)
        with open(self.transcript, "a", encoding="utf-8") as f:
            f.write('{"type": "last-prompt", "lastPrompt": "begin"}\n')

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

    def change_pause(self, change):
        """Edit pause.json the way the scripts do, since hooks may be reading it."""
        with cc.Lock():
            p = cc.load_pause()
            change(p)
            cc.write_json(cc.path("pause.json"), p)

    def set_resume_in_past(self):
        def end(p):
            for state in [p] + list(p.get("own", {}).values()):
                if cc.pause_active(state):
                    state["resume_at"] = time.time() - 5
        self.change_pause(end)

    def events(self):
        try:
            with open(os.path.join(self.state, "events.log"), encoding="utf-8") as f:
                return f.read()
        except OSError:
            return ""

    def record(self, sid="sess-A"):
        return (self.pause() or {}).get("sessions", {}).get(sid) or {}

    def wait_for(self, condition, seconds=10):
        end = time.time() + seconds
        while time.time() < end:
            if condition():
                return True
            time.sleep(0.05)
        raise AssertionError("timed out")

    def cleanup(self):
        for p in self.running:  # a hook that goes on would create the folder anew
            self.close(p)
        for _ in range(20):  # Windows keeps a folder while a process in it is ending
            shutil.rmtree(self.home, ignore_errors=True)
            if not os.path.exists(self.home):
                break
            time.sleep(0.1)


class ContinuousClaudeTests(unittest.TestCase):
    def setUp(self):
        self.e = Env()

    def tearDown(self):
        errors = "ERROR in" in self.e.events()
        self.e.cleanup()
        self.assertFalse(errors, "a hook failed inside")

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

    EDIT = {"tool_name": "Edit", "tool_input": {}}

    def test_typing_resumes_the_session_at_once(self):
        self._pause_with_checkpoint()
        w = self.e.waiter()
        r = self.e.hook("UserPromptSubmit", {"prompt": "Resume", "prompt_id": "turn-2"})
        self.assertEqual((r.returncode, r.stderr), (0, ""), "never blocked")
        out = json.loads(r.stdout)
        self.assertIn("Goal: X", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn("Continue it", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn("goes on", out["systemMessage"])
        for _ in range(2):
            self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "", "tools work again")
        self.assertEqual(self.e.finish(w).returncode, 0, "it is at work, so don't wake it")
        r = self.e.hook("UserPromptSubmit", {"prompt": "and the tests"})
        self.assertEqual((r.returncode, r.stdout), (0, ""), "said once")
        self.assertEqual(self.e.hook("UserPromptSubmit", {"prompt": self.NOTE % "ok"}).returncode, 0,
                         "its background tasks can report again")
        self.assertEqual(self.e.hook("Stop", {"last_assistant_message": "done"}).stdout, "")

    def test_no_hook_waits_after_the_user_has_typed(self):
        # It would be in the way of the one that waits for the next reset.
        self._pause_with_checkpoint()
        start = time.time()
        self.assertEqual(self.e.finish(self.e.waiter("UserPromptSubmit", prompt="go on")).returncode, 0)
        self.assertLess(time.time() - start, 5)

    def test_typing_resumes_only_that_session(self):
        self._pause_with_checkpoint()
        w = self.e.waiter()
        other = {"session_id": "sess-B"}
        r = self.e.hook("UserPromptSubmit", dict(other, prompt="a quick question"))
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("Goal: X", r.stdout)
        self.assertIn("1 other session", json.loads(r.stdout)["systemMessage"])
        self.assertEqual(self.e.hook("PreToolUse", dict(self.EDIT, **other)).stdout, "")
        self.assertIn("deny", self.e.hook("PreToolUse", self.EDIT).stdout)
        self.assertIn("because you typed something: sess-B\n", self.e.run("ccctl.py", ["status"]).stdout)
        time.sleep(0.4)
        self.assertIsNone(w.poll(), "still waits for the reset")
        self.e.set_resume_in_past()
        self.assertEqual(self.e.finish(w).returncode, 2)

    def test_typing_lets_held_subagents_go_on(self):
        self.e.statusline(five=97)
        p = self.freeze_subagent()
        self.assertEqual(self.e.hook("UserPromptSubmit", {"prompt": "go on"}).returncode, 0)
        self.assertEqual(self.e.finish(p, timeout=5).stdout, "")

    def queue(self, *operations, ago=0, **more):
        """Let Claude Code note in the transcript what happens to messages that have to wait."""
        when = time.strftime("%Y-%m-%dT%H:%M:%S.500Z", time.gmtime(time.time() - ago))
        with open(self.e.transcript, "a", encoding="utf-8") as f:
            f.write("".join(json.dumps(dict(more, type="queue-operation", operation=o, timestamp=when)) + "\n"
                            for o in operations))

    def test_message_from_a_program_does_not_end_the_wait_of_a_held_subagent(self):
        self.e.statusline(five=97)
        p = self.freeze_subagent(extra_env={"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"})
        self.e.change_pause(lambda p: p.update(paused_at=time.time() - 60))
        self.queue("enqueue", ago=30)
        time.sleep(0.6)
        self.assertIsNone(p.poll())

    def test_typing_reaches_a_session_that_waits_for_a_held_subagent(self):
        # Claude Code keeps such a message until the subagent is done, and runs no hook for it.
        self.e.scheduled_prompt("check the deploy")
        self.queue("enqueue", "popAll", ago=30, content="taken back to change it")
        self.queue("enqueue", ago=90)
        self.e.statusline(five=97)
        p = self.freeze_subagent()
        self.e.change_pause(lambda p: p.update(paused_at=time.time() - 60))
        self.queue("enqueue", ago=30, content=self.NOTE % "ok")
        self.queue("enqueue", ago=30, content="check the deploy")
        self.queue("enqueue", "dequeue", "dequeue", ago=30)
        self.queue("enqueue", "remove", ago=30, content="never mind")
        self.queue("enqueue", ago=-60)  # just now, and it is about to be delivered
        time.sleep(0.6)
        self.queue("dequeue")
        self.assertIsNone(p.poll(), "nothing that the user typed during the pause waits")
        with open(self.e.transcript, "a", encoding="utf-8") as f:
            f.write('{"type": "queue-operation", "operation": "enq')
            f.flush()
            time.sleep(0.4)
            f.write('ueue", "timestamp": "%s"}\n' % time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        r = self.e.finish(p, timeout=5)
        self.assertEqual((r.returncode, r.stdout), (0, ""), "the call goes ahead")
        self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")
        self.assertIn("deny", self.e.hook("PreToolUse", dict(self.EDIT, session_id="sess-B")).stdout)

    def test_message_typed_shortly_before_a_subagent_is_held(self):
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", dict(self.EDIT, session_id="sess-B"))
        self.e.change_pause(lambda p: p.update(paused_at=time.time() - 60))
        self.queue("enqueue", ago=30)
        r = self.e.hook("PreToolUse", dict(self.EDIT, agent_id="agent-1"))
        self.assertEqual((r.returncode, r.stdout), (0, ""), "the pause had begun, so it counts")

    def test_message_that_waits_still_gets_the_checkpoint(self):
        self._pause_with_checkpoint()
        p = self.freeze_subagent()
        self.queue("enqueue", content="Resume")
        self.e.finish(p, timeout=5)
        self.assertIn("Goal: X", self.e.hook("UserPromptSubmit", {"prompt": "Resume"}).stdout)

    def test_programs_that_send_messages_do_not_end_a_pause(self):
        self.e.statusline(five=97)
        p = self.freeze_subagent(extra_env={"CLAUDE_CODE_ENTRYPOINT": "sdk-ts"})
        self.queue("enqueue")
        time.sleep(2.5)
        self.assertIsNone(p.poll())

    def test_session_that_goes_on_pauses_for_another_limit(self):
        now = time.time()
        week = {"seven": 96, "seven_reset": int(now + 3 * 86400)}
        self.e.statusline(five=10, **week)
        self.e.hook("PreToolUse", self.EDIT)
        self.e.hook("Stop", {"last_assistant_message": "CONTINUOUS-CLAUDE CHECKPOINT\nGoal: X"})
        self.e.hook("UserPromptSubmit", {"prompt": "go on"})
        self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")
        self.e.statusline(five=95, five_reset=int(now + 1800), **week)
        r = self.e.hook("PreToolUse", self.EDIT)
        self.assertIn("5-hour usage is at 95%", r.stdout, "the user hasn't decided about this one")
        self.e.hook("Stop", {"last_assistant_message": "CONTINUOUS-CLAUDE CHECKPOINT\nGoal: Y"})
        self.assertAlmostEqual(cc.pause_for("sess-A", self.e.pause())["resume_at"], now + 1920, delta=3,
                               msg="until that limit resets, not for the whole week")
        self.assertAlmostEqual(self.e.pause()["resume_at"], now + 3 * 86400 + 120, delta=3)
        w = self.e.waiter()
        time.sleep(0.4)
        self.assertIsNone(w.poll())
        self.e.statusline(five=1, five_reset=int(now + 20000), **week)
        self.e.change_pause(lambda p: p["own"]["sess-A"].update(resume_at=time.time() - 1))
        self.assertIn("Goal: Y", self.e.finish(w).stderr)
        self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "", "the week's limit stays off here")
        self.assertIn("deny", self.e.hook("PreToolUse", dict(self.EDIT, session_id="sess-B")).stdout)

    def test_going_on_outlasts_the_next_pause_of_other_sessions(self):
        now, other = time.time(), dict(self.EDIT, session_id="sess-B")
        self.e.statusline(five=96, five_reset=int(now + 1800))
        self.assertIn("deny", self.e.hook("PreToolUse", self.EDIT).stdout)
        self.e.hook("Stop", {"last_assistant_message": "CONTINUOUS-CLAUDE CHECKPOINT\nGoal: X"})
        self.e.hook("UserPromptSubmit", {"prompt": "go on"})
        self.e.statusline(five=1, five_reset=int(now + 20000), seven=96)
        self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")
        self.e.set_resume_in_past()
        self.assertIn("weekly", self.e.hook("PreToolUse", other).stdout)
        self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")

    def test_watcher_resumes_a_session_that_waited_for_a_limit_of_its_own(self):
        self._pause_with_checkpoint()
        self.e.hook("UserPromptSubmit", {"prompt": "go on"})
        self.e.hook("StopFailure", {"error": "rate_limit", "last_assistant_message": "limit reached|%d" % (time.time() + 60)})
        self.e.change_pause(lambda p: p["own"]["sess-A"].update(resume_at=time.time() - 1))
        self.assertIn("Resuming sess-A", self.watch("--dry-run").stdout)

    def test_typing_covers_a_limit_that_nobody_knew_of_yet(self):
        for minutes_later in (1, 11):
            self.e.statusline(five=10, seven=96)
            self.assertIn("weekly", self.e.hook("PreToolUse", self.EDIT).stdout)
            self.e.hook("Stop", {"last_assistant_message": "CONTINUOUS-CLAUDE CHECKPOINT\nGoal: X"})
            self.e.hook("UserPromptSubmit", {"prompt": "go on"})
            self.e.change_pause(lambda p: p["own"]["sess-A"].update(went_on=time.time() - 60 * minutes_later))
            self.e.statusline(five=96, seven=96)
            r = self.e.hook("PreToolUse", self.EDIT)
            if minutes_later == 1:
                self.assertEqual(r.stdout, "", "or typing would lead straight into the next pause")
            else:
                self.assertIn("5-hour", r.stdout, "reached later, while Claude used no tools")
            self.e.run("ccctl.py", ["forget"])

    def test_typing_covers_that_limit_even_if_another_session_meets_it_first(self):
        self.refused(self.BUSY)
        self.e.hook("UserPromptSubmit", {"prompt": "continue"})
        self.e.statusline(five=96)
        self.assertIn("deny", self.e.hook("PreToolUse", self.OTHER).stdout)
        self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")

    def test_session_that_goes_on_into_the_hard_limit_waits_for_that_reset(self):
        now = time.time()
        self.e.statusline(five=10, seven=96, seven_reset=int(now + 3 * 86400))
        self.e.hook("PreToolUse", self.EDIT)
        self.e.hook("Stop", {"last_assistant_message": "CONTINUOUS-CLAUDE CHECKPOINT\nGoal: X"})
        self.e.hook("UserPromptSubmit", {"prompt": "go on"})
        self.e.hook("StopFailure", {"error": "rate_limit", "last_assistant_message": "limit reached|%d" % (now + 600)})
        self.assertAlmostEqual(cc.pause_for("sess-A", self.e.pause())["resume_at"], now + 720, delta=2)
        self.assertEqual(self.e.record()["state"], "paused")
        w = self.e.waiter("StopFailure", error="rate_limit")
        time.sleep(0.4)
        self.assertIsNone(w.poll())
        self.assertEqual(self.e.hook("UserPromptSubmit", {"prompt": self.NOTE % "ok"}).returncode, 2)
        self.assertEqual(self.e.hook("UserPromptSubmit", {"prompt": "I bought more usage"}).returncode, 0)
        self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")

    def test_usage_bought_at_the_hard_limit_is_not_blocked_by_the_threshold(self):
        reset = int(time.time() + 1800)
        self.e.statusline(five=90, five_reset=reset)  # the last reading before the limit was hit
        self.e.hook("StopFailure", {"error": "rate_limit", "last_assistant_message": "limit reached|%d" % reset})
        self.assertIn("If the limit still holds", self.e.hook("UserPromptSubmit", {"prompt": "go on"}).stdout)
        self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")
        for _ in range(2):
            self.e.statusline(five=100, five_reset=reset)
            self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")

    def test_typing_goes_on_even_if_the_reset_time_is_unknown(self):
        self.e.statusline(five=97)
        with open(os.path.join(self.e.state, "usage.json"), "r+", encoding="utf-8") as f:
            usage = json.load(f)
            usage["rate_limits"]["five_hour"]["resets_at"] = None
            f.seek(0)
            f.truncate()
            json.dump(usage, f)
        self.assertIn("isn't known", self.e.hook("PreToolUse", self.EDIT).stdout)
        self.e.hook("Stop", {"last_assistant_message": "CONTINUOUS-CLAUDE CHECKPOINT\nGoal: X"})
        self.assertIn("goes on", self.e.hook("UserPromptSubmit", {"prompt": "go on"}).stdout)
        for _ in range(2):
            self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")

    def test_typing_during_a_manual_pause_goes_on_too(self):
        self.e.run("ccctl.py", ["pause", "--minutes", "10"])
        self.assertIn("deny", self.e.hook("PreToolUse", self.EDIT).stdout)
        self.e.hook("Stop", {"last_assistant_message": "CONTINUOUS-CLAUDE CHECKPOINT\nGoal: X"})
        self.assertIn("Goal: X", self.e.hook("UserPromptSubmit", {"prompt": "go on"}).stdout)
        self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")
        self.e.run("ccctl.py", ["pause", "--minutes", "10"])
        self.assertIn("deny", self.e.hook("PreToolUse", self.EDIT).stdout, "a new decision")

    def test_pause_by_hand_does_not_undo_what_the_user_decided_before(self):
        self._pause_with_checkpoint()
        self.e.hook("UserPromptSubmit", {"prompt": "go on"})
        self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")
        self.e.run("ccctl.py", ["pause", "--minutes", "10"])
        self.assertIn("by hand", self.e.hook("PreToolUse", self.EDIT).stdout)
        own = self.e.pause()["own"]["sess-A"]
        self.assertAlmostEqual(own["resume_at"], time.time() + 600, delta=5, msg="not until the limit resets")
        self.e.change_pause(lambda p: p["own"]["sess-A"].update(resume_at=time.time() - 1))
        self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "", "goes on in spite of the limit, as before")

    def test_typing_just_after_the_reset_names_no_old_numbers(self):
        self._pause_with_checkpoint()
        self.e.change_pause(lambda p: p.update(resets_at=time.time() - 2))
        told = json.loads(self.e.hook("UserPromptSubmit", {"prompt": "go on"}).stdout)["systemMessage"]
        self.assertIn("has just reset", told)
        self.assertNotIn("97", told)

    @unittest.skipUnless(os.name == "nt", "only Windows locks files for readers")
    def test_typing_waits_for_a_state_file_that_another_program_has_open(self):
        import msvcrt
        self._pause_with_checkpoint()
        with open(os.path.join(self.e.state, "pause.json"), "r+b") as f:
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 100000)
            typed = self.e.start("hook.py", ["userpromptsubmit"], {"session_id": "sess-A", "prompt": "go on"})
            time.sleep(1.5)
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 100000)
        self.assertIn("Goal: X", self.e.finish(typed).stdout)

    def test_message_typed_just_before_the_pause_does_not_end_it(self):
        # Claude Code delivers what was typed while a tool ran right after that tool.
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", self.EDIT)
        r = self.e.hook("UserPromptSubmit", {"prompt": "also fix the header"})
        self.assertEqual(r.returncode, 0)
        self.assertIn("checkpoint", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertIn("deny", self.e.hook("PreToolUse", self.EDIT).stdout)
        self.e.change_pause(lambda p: p["sessions"]["sess-A"].update(denied_at=time.time() - 5))
        self.assertIn("goes on", self.e.hook("UserPromptSubmit", {"prompt": "go on"}).stdout, "a reaction to it")
        self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")

    def test_only_what_the_user_types_ends_a_pause(self):
        self._pause_with_checkpoint()
        others = [self.NOTE % "ok", self.AGENT % "[Subagent hand-back] all green",
                  '<cross-session-message from="uds:x" from-name="other">\nplease look\n</cross-session-message>',
                  '<teammate-message teammate_id="b">\nhello\n</teammate-message>',
                  '<channel source="chat">\nping\n</channel>', self.NOTE % "a" + "\n" + self.NOTE % "b",
                  "<system-note>\nresume\n</system-note>", "# Autonomous loop check\n\nLook at the todo list.",
                  "# /loop tick \u2014 tasks from d:\\x\\.claude\\loop.md\n\nLook at the todo list."]
        for prompt in others:
            r = self.e.hook("UserPromptSubmit", {"prompt": prompt})
            self.assertEqual(r.returncode, 2, prompt)
            self.assertIn("Type", r.stderr, "says how to go on")
        for source in ("loop_wakeup", "schedule_wakeup", "system"):
            r = self.e.hook("UserPromptSubmit", {"prompt": "look around", "source": source})
            self.assertEqual(r.returncode, 2, source)
        self.assertEqual(self.e.scheduled_prompt("check the \u201cdeploy\u201d").returncode, 2)
        os.makedirs(os.path.join(self.e.project, ".claude"))
        with open(os.path.join(self.e.project, ".claude", "scheduled_tasks.json"), "w", encoding="utf-8") as f:
            json.dump({"tasks": [{"id": "1", "cron": "*/7 * * * *", "prompt": "look at the queue"}]}, f)
        self.assertEqual(self.e.hook("UserPromptSubmit", {"prompt": "look at the queue"}).returncode, 2)
        self.assertIn("deny", self.e.hook("PreToolUse", self.EDIT).stdout, "still paused")
        r = self.e.hook("UserPromptSubmit", {"prompt": others[1] + "\nlook at this"})
        self.assertEqual(r.returncode, 0, "the user quotes one")

    def test_schedule_is_known_after_clear_too(self):
        # It lives on in the process, but the new transcript doesn't tell of it.
        new = {"session_id": "sess-new", "prompt": "look at the queue"}
        self.e.hook("PreToolUse", {"tool_name": "CronCreate", "tool_input": {
            "cron": "*/7 * * * *", "prompt": "look at the queue"}})
        self.e.hook("SessionEnd", {"reason": "clear"})
        self._pause_with_checkpoint()
        self.assertEqual(self.e.hook("UserPromptSubmit", new).returncode, 2)
        self.e.hook("SessionEnd", {"session_id": "sess-new", "reason": "other"})
        self.assertEqual(self.e.hook("UserPromptSubmit", new).returncode, 0, "the schedule ended with the process")

    def test_loop_that_was_ended_schedules_nothing(self):
        self._pause_with_checkpoint()
        self.e.scheduled(stop=True)
        self.assertIn("Goal: X", self.e.hook("UserPromptSubmit", {"prompt": "None"}).stdout, "answers a question")

    AGAIN = "Continue from where you left off."

    def test_prompt_that_claude_code_sends_after_a_reload_does_not_end_the_pause(self):
        # The window was reloaded during a turn. This session doesn't know of the pause yet.
        restarted = "Claude Code restarted in the middle of your last turn. %s Read a file again." % self.AGAIN
        for again in (self.AGAIN, restarted):
            self.e.statusline(five=97)
            self.e.hook("PreToolUse", dict(self.EDIT, session_id="sess-B"))
            self.e.hook("SessionStart", {"source": "resume"})
            w = self.e.waiter("UserPromptSubmit", prompt=again)
            self.assertEqual(self.e.hook("UserPromptSubmit", {"prompt": again}).returncode, 2)
            time.sleep(0.4)
            self.assertIsNone(w.poll(), "waits for the reset")
            self.e.set_resume_in_past()
            woken = self.e.finish(w).stderr
            self.assertIn("Continue the paused task", woken)
            self.assertEqual("Read a file again" in woken, again == restarted, "what else it says isn't lost")
            self.e.run("ccctl.py", ["forget"])

    def test_same_words_typed_by_the_user_end_the_pause(self):
        for how in ("second prompt", "a minute later", "never closed"):
            self._pause_with_checkpoint()
            if how != "never closed":
                self.e.hook("SessionStart", {"source": "resume"})
            if how == "second prompt":
                self.assertEqual(self.e.hook("UserPromptSubmit", {"prompt": self.AGAIN}).returncode, 2)
            elif how == "a minute later":
                self.e.change_pause(lambda p: p["opened"].update({"sess-A": time.time() - 61}))
            self.assertIn("Goal: X", self.e.hook("UserPromptSubmit", {"prompt": self.AGAIN}).stdout, how)
            self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")
            self.e.run("ccctl.py", ["forget"])

    def test_message_typed_before_the_pause_and_delivered_later_does_not_end_it(self):
        # Another window begins the pause while a long tool call runs here. Claude Code delivers
        # what was typed meanwhile after that call, in the same turn.
        message = {"prompt": "also fix the header", "prompt_id": "turn-1"}
        self.queue("enqueue", ago=30)
        self.e.in_transcript("user", {"type": "tool_result", "content": "ok"}, promptId="turn-1")
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", dict(self.EDIT, session_id="sess-B"))
        r = self.e.hook("UserPromptSubmit", message)
        self.assertEqual(r.returncode, 0)
        self.assertIn("before the pause began", r.stdout)
        self.assertIn("block", self.e.hook("Stop", {"last_assistant_message": "Will do."}).stdout, "a checkpoint first")
        self.assertIn("deny", self.e.hook("PreToolUse", self.EDIT).stdout)
        self.e.run("ccctl.py", ["forget"])
        self.e.hook("PreToolUse", dict(self.EDIT, session_id="sess-B"))
        self.assertIn("goes on", self.e.hook("UserPromptSubmit", dict(message, prompt_id="turn-2")).stdout,
                      "a turn of its own, so the other one was left behind by a process that was killed")
        self.e.run("ccctl.py", ["forget"])
        self.e.hook("PreToolUse", dict(self.EDIT, session_id="sess-B"))
        self.queue("enqueue", ago=-2)
        self.assertIn("goes on", self.e.hook("UserPromptSubmit", message).stdout, "one was typed during the pause")

    def test_automatic_prompt_at_the_moment_a_pause_begins_does_not_end_it(self):
        self._pause_with_checkpoint()  # after the hook has seen that there is none
        self.assertIsNone(cc.take_over("sess-A", "user-prompt"))
        self.assertIn("deny", self.e.hook("PreToolUse", self.EDIT).stdout)

    def test_an_image_alone_is_typed_too(self):
        self._pause_with_checkpoint()
        r = self.e.hook("UserPromptSubmit", {"prompt": "", "attachments": [{"type": "image"}]})
        self.assertIn("Goal: X", r.stdout)

    def test_words_that_mean_resume_are_always_typed(self):
        self._pause_with_checkpoint()
        self.assertEqual(self.e.scheduled_prompt("continue the paused work").returncode, 2)
        r = self.e.hook("UserPromptSubmit", {"prompt": "Continue.", "source": "loop_wakeup"})
        self.assertEqual(r.returncode, 2, "unless Claude Code says that it was a schedule")
        self.assertEqual(self.e.scheduled_prompt("Continue.").returncode, 0)

    def test_plugin_commands_leave_the_pause_as_it_is(self):
        self._pause_with_checkpoint()
        self.assertEqual(self.e.hook("UserPromptSubmit", {"prompt": "/continuous-claude:status"}).returncode, 0)
        self.assertIn("deny", self.e.hook("PreToolUse", self.EDIT).stdout)
        selected = "<ide_selection>The user selected from README.md:\n/continuous-claude:status\n</ide_selection>\n"
        self.assertIn("Goal: X", self.e.hook("UserPromptSubmit", {"prompt": selected + "Resume"}).stdout,
                      "it was only selected in the editor")

    # -- hard limit ----------------------------------------------------------

    def test_stopfailure_rate_limit_parses_reset(self):
        now = int(time.time())
        for text in ("Claude usage limit reached. Your limit will reset at " + time.strftime(
                "%I:%M%p", time.localtime(time.time() + 7200)), limit_message("5-hour", 7200),
                limit_message("session", 7200), limit_message("weekly", 3 * 86400), limit_message("usage", 7200)):
            self.assertEqual(self.refused(text).returncode, 0)
            p = self.e.pause()
            self.assertEqual((p["reason"], p["reset_known"]), ("hard_limit", True))
            self.assertAlmostEqual(p["resets_at"], now + (3 * 86400 if "weekly" in text else 7200), delta=62)
            self.assertTrue(os.path.exists(os.path.join(self.e.state, "checkpoints", "sess-A.md")))
            self.assertIn("deny", self.e.hook("PreToolUse", self.OTHER).stdout, "it holds for every session: " + text)
            self.e.run("ccctl.py", ["forget"])
        self.refused("API Error", error_details="limit reached|%d" % (now + 7200))
        self.assertEqual(self.e.pause()["resets_at"], now + 7200)

    OTHER = dict(EDIT, session_id="sess-B")
    BUSY = "API Error: Request rejected (429)"

    def refused(self, text, **more):
        return self.e.hook("StopFailure", dict(more, error="rate_limit", last_assistant_message=text))

    def test_refusal_that_is_not_about_the_plan_stops_no_other_session(self):
        self.e.statusline(five=30, seven=92)  # not to be taken for the limit that was hit
        for text, minutes in (
                ("API Error: Server is temporarily limiting requests (not your usage limit) \u00b7 Error", 30),
                ("API Error: Request rejected (429) \u00b7 Error", 30), ("You've hit your monthly spend limit", 30),
                ("Opus", 122), ("fast", 122)):
            self.refused(limit_message(text, 7200) if minutes == 122 else text)
            self.assertEqual(self.e.hook("PreToolUse", self.OTHER).stdout, "", text)
            ends = cc.pause_for("sess-A", self.e.pause())["resume_at"]
            self.assertAlmostEqual(ends, time.time() + minutes * 60, delta=65, msg=text)
            self.assertIn("Not paused", self.e.run("ccctl.py", ["status"]).stdout)
            self.e.run("ccctl.py", ["forget"])
        self.refused("API Error: Usage credits required for 1M context \u00b7 turn on usage credits")
        self.assertIsNone(self.e.pause(), "waiting doesn't help")

    def test_limit_of_the_plan_after_one_of_a_single_model(self):
        self.refused(limit_message("Opus", 3600))
        self.assertEqual(self.e.hook("PreToolUse", self.OTHER).stdout, "")
        self.refused(limit_message("5-hour", 7200))
        self.assertIn("deny", self.e.hook("PreToolUse", self.OTHER).stdout, "this one holds for every session")

    def test_limit_of_a_single_model(self):
        self.e.statusline(five=50, seven=40)
        w = self.e.waiter("StopFailure", error="rate_limit")
        self.refused(limit_message("Opus", 3 * 86400))
        held = self.freeze_subagent()
        out = self.e.run("ccctl.py", ["status"]).stdout
        self.assertIn("(until", out)
        self.assertIn("1 subagent(s) waiting", out)
        self.assertEqual(self.e.hook("UserPromptSubmit", {"prompt": self.NOTE % "ok"}).returncode, 2)
        self.e.statusline(five=97, seven=40)
        self.assertIn("5-hour", self.e.hook("PreToolUse", self.OTHER).stdout)
        self.e.statusline(five=2, seven=40, five_reset=int(time.time() + 18000))
        self.e.change_pause(lambda p: p.update(resume_at=time.time() - 1))
        time.sleep(0.4)
        self.assertIsNone(w.poll(), "a pause for all has come and gone, but this limit still holds")
        self.assertIn("Pause ended", self.e.run("ccctl.py", ["resume-now"]).stdout)
        self.assertIn("Background task", self.e.finish(w).stderr)
        self.assertEqual(self.e.finish(held).stdout, "")

    def test_limit_that_only_a_subagent_hits(self):
        # It can run on another model than the session, which hears that the subagent failed.
        for text in (limit_message("Opus", 3 * 86400), "API Error: Request rejected (429) \u00b7 You've hit your limit"):
            self.e.hook("StopFailure", {"error": "rate_limit", "last_assistant_message": text, "agent_id": "agent-1"})
            self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "", text)
        self.e.hook("StopFailure", {"error": "rate_limit", "last_assistant_message": limit_message("weekly", 3 * 86400),
                                    "agent_id": "agent-1"})
        self.assertIn("deny", self.e.hook("PreToolUse", self.EDIT).stdout, "this one holds for all")

    def test_refused_request_is_tried_again_after_a_while(self):
        self.refused("API Error: Rate limit reached")
        self.assertIn("because a limit was reached", self.e.hook("PreToolUse", self.EDIT).stdout)
        own = self.e.pause()["own"]["sess-A"]
        self.assertFalse(own["reset_known"])
        self.assertAlmostEqual(own["resume_at"], time.time() + 30 * 60, delta=5)
        self.e.set_resume_in_past()
        told = self.e.finish(self.e.waiter("StopFailure", error="rate_limit")).stderr
        self.assertIn("the pause is over", told)
        self.assertNotIn("has reset", told, "nobody knows that")

    def test_claude_code_goes_on_by_itself_soon_after_the_reset(self):
        # In a terminal it waits at the hard limit, too, but not as long as the plugin.
        own = {"prompt": "Your claude.ai usage limit has reset. Continue the task you were working on when the "
                         "limit was reached; do not repeat work that is already complete."}
        self.e.run("ccctl.py", ["pause", "--minutes", "1"])
        self.assertEqual(self.e.hook("UserPromptSubmit", own).returncode, 2, "the user wanted this pause")
        self.e.run("ccctl.py", ["forget"])
        self.e.statusline(five=90, seven=90)
        self.refused(limit_message("5-hour", 3600))
        w = self.e.waiter("UserPromptSubmit", **own)
        self.assertEqual(self.e.hook("UserPromptSubmit", own).returncode, 2, "the pause waits for another limit")
        self.assertNotIn("held", self.e.record(), "nothing that Claude would need later")
        time.sleep(0.4)
        self.assertIsNone(w.poll())
        self.e.change_pause(lambda p: p.update(resets_at=time.time() - 60, resume_at=time.time() + 60))
        r = self.e.hook("UserPromptSubmit", own)
        self.assertEqual(r.returncode, 0)
        told = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("the usage limit has reset", told)
        self.assertIn("continue from the last step", told)
        self.assertEqual(self.e.finish(w).returncode, 0, "it is at work")
        retry = {"CONTINUOUS_CLAUDE_RETRY_MINUTES": "0.01"}
        r = self.e.finish(self.e.waiter("StopFailure", error="server_error", extra_env=retry))
        self.assertIn("continue from the last step", r.stderr, "nobody else tries this again")
        self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")
        self.e.statusline(five=1, seven=96)
        self.assertIn("weekly", self.e.hook("PreToolUse", self.EDIT).stdout, "the user hasn't decided anything")

    def test_stopfailure_unknown_reset_takes_that_of_the_fullest_window(self):
        now = time.time()
        self.e.statusline(five=100, five_reset=int(now + 900), seven=92)
        self.e.hook("StopFailure", {"error": "rate_limit", "last_assistant_message": "API Error: Rate limit reached"})
        self.assertAlmostEqual(self.e.pause()["resume_at"], now + 900 + 120, delta=3)

    def test_stopfailure_other_errors_ignored(self):
        self.e.hook("StopFailure", {"error": "server_error"})
        self.assertIsNone(self.e.pause())

    # -- resume paths --------------------------------------------------------

    def _pause_with_checkpoint(self, **kw):
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}}, **kw)
        self.e.hook("Stop", {"last_assistant_message": "CONTINUOUS-CLAUDE CHECKPOINT\nGoal: X",
                             "stop_hook_active": False}, **kw)

    def _reopen(self, **kw):
        """Open the session again. Returns what the hook that waits in the background did."""
        w = self.e.waiter("SessionStart", **kw)
        self.assertEqual(self.e.hook("SessionStart", {"source": "resume"}, **kw).stdout, "", "Claude isn't told twice")
        return self.e.finish(w)

    def test_waiter_wakes_the_session_after_the_reset(self):
        self._pause_with_checkpoint()
        w = self.e.waiter()
        time.sleep(0.6)
        self.assertIsNone(w.poll(), "must keep waiting while paused")
        self.e.set_resume_in_past()
        r = self.e.finish(w)
        self.assertEqual(r.returncode, 2, "exit code 2 is what wakes an idle session")
        self.assertIn("usage limit has reset", r.stderr)
        self.assertIn("Goal: X", r.stderr)
        self.assertEqual(self.e.pause()["sessions"]["sess-A"]["state"], "resumed")

    def test_waiter_leaves_sessions_that_are_not_paused_alone(self):
        self.assertEqual(self.e.finish(self.e.waiter()).returncode, 0)
        self._pause_with_checkpoint()
        self.assertEqual(self.e.finish(self.e.waiter(sid="sess-B")).returncode, 0)

    def test_session_that_version_1_1_0_paused_goes_on_without_a_checkpoint(self):
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", self.EDIT)
        self.e.change_pause(as_version_1_1_0)
        self.e.set_resume_in_past()
        self.assertIn("Continue the paused task", self._reopen().stderr)

    def test_pause_that_was_ended_with_version_1_1_0(self):
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", self.EDIT)
        self.e.change_pause(as_version_1_1_0)
        self.e.change_pause(lambda p: p.update(cleared=True))
        self.refused(self.BUSY, session_id="sess-B")
        self.assertAlmostEqual(cc.pause_for("sess-B", self.e.pause())["resume_at"], time.time() + 1800, delta=5)
        self.assertIn("Continue the paused task", self._reopen().stderr)

    def test_a_session_is_woken_only_once(self):
        self._pause_with_checkpoint()
        waiters = [self.e.waiter(), self.e.waiter(), self.e.waiter("UserPromptSubmit")]
        time.sleep(0.6)
        self.e.set_resume_in_past()
        self.assertEqual(sorted(self.e.finish(w).returncode for w in waiters), [0, 0, 2])

    def test_typing_first_beats_the_waiter(self):
        self._pause_with_checkpoint()
        w = self.e.waiter(extra_env={"CONTINUOUS_CLAUDE_POLL": "3"})
        locks = os.path.join(self.e.state, "waiters")
        self.e.wait_for(lambda: os.path.isdir(locks) and os.listdir(locks))
        time.sleep(0.5)  # by now it has seen that the pause goes on
        self.e.set_resume_in_past()
        self.assertIn("Goal: X", self.e.hook("UserPromptSubmit", {"prompt": "go on"}).stdout)
        self.assertEqual(self.e.finish(w).returncode, 0)

    def test_waiter_stops_when_claude_code_has_gone(self):
        window, env = self.e.window()
        self._pause_with_checkpoint(extra_env=env)
        w = self.e.waiter(extra_env=env)
        time.sleep(0.6)
        self.assertIsNone(w.poll())
        self.e.close(window)
        self.assertEqual(self.e.finish(w, timeout=5).returncode, 0)
        self.assertEqual(self.e.record()["state"], "paused", "left for the window that reopens it")

    def test_waiter_does_not_wake_another_conversation(self):
        self._pause_with_checkpoint()
        w = self.e.waiter()
        time.sleep(0.4)
        self.e.hook("SessionEnd", {"reason": "clear"})
        self.assertEqual(self.e.finish(w, timeout=5).returncode, 0)

    def test_clear_wakes_nothing_even_if_its_own_hook_was_cut_off(self):
        # Claude Code gives SessionEnd hooks only 1.5 seconds.
        self._pause_with_checkpoint()
        w = self.e.waiter()
        time.sleep(0.4)
        self.e.hook("SessionStart", {"session_id": "sess-new", "source": "clear"})
        self.assertEqual(self.e.finish(w, timeout=5).returncode, 0)
        self.assertEqual(self.e.record()["state"], "cleared")

    def test_waiter_after_the_hard_limit(self):
        # Both hooks start together, so the waiter can be first.
        w = self.e.waiter("StopFailure", error="rate_limit")
        time.sleep(0.5)
        self.refused(limit_message("5-hour", 7200))
        time.sleep(0.4)
        self.assertIsNone(w.poll())
        self.e.set_resume_in_past()
        r = self.e.finish(w)
        self.assertEqual(r.returncode, 2)
        self.assertIn("continue from the last step", r.stderr)

    def test_session_opened_after_the_reset_continues_by_itself(self):
        # VS Code was closed during the pause.
        window, env = self.e.window()
        self._pause_with_checkpoint(extra_env=env)
        self.e.close(window)
        self.e.set_resume_in_past()
        r = self._reopen()
        self.assertEqual(r.returncode, 2)
        self.assertIn("Goal: X", r.stderr)
        self.assertEqual(self._reopen().returncode, 0, "only once")

    def test_session_paused_long_ago_is_left_alone(self):
        self._pause_with_checkpoint()
        self.e.change_pause(lambda p: p["sessions"]["sess-A"].update(registered_at=time.time() - 9 * 86400))
        self.e.set_resume_in_past()
        self.assertEqual(self._reopen().returncode, 0)
        self.e.hook("PreToolUse", {"session_id": "sess-B", "tool_name": "Edit", "tool_input": {}})
        self.assertEqual(list(self.e.pause()["sessions"]), ["sess-B"])

    def test_pauses_of_single_sessions_do_not_pile_up(self):
        # Someone without a subscription never gets a pause for all sessions.
        for days, went_on, kept in ((9, False, []), (1, True, []), (1, False, ["sess-A"])):
            self.refused(self.BUSY)
            if went_on:
                self.e.hook("UserPromptSubmit", {"prompt": "continue"})

            def get_older(p):
                p["sessions"]["sess-A"]["registered_at"] -= days * 86400
                own = p["own"]["sess-A"]
                own.update({key: own[key] - days * 86400 for key in ("paused_at", "resume_at", "went_on") if key in own})
            self.e.change_pause(get_older)
            self.refused(self.BUSY, session_id="sess-B")
            p = self.e.pause()
            self.assertEqual((sorted(p["sessions"]), list(p["own"])), (kept + ["sess-B"], ["sess-B"]))
            self.e.run("ccctl.py", ["forget"])

    def test_limit_of_one_session_does_not_undo_resume_now(self):
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", self.EDIT)
        self.e.run("ccctl.py", ["resume-now"])
        self.refused(self.BUSY, session_id="sess-B")
        self.e.statusline(five=97, seven=96)  # nobody knew of this one before
        self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")

    def test_subagent_that_still_waits_when_the_next_pause_begins(self):
        self.e.statusline(five=97)
        self.freeze_subagent(extra_env={"CONTINUOUS_CLAUDE_POLL": "60"})  # it can't notice what happens in between
        self.e.set_resume_in_past()
        self.e.statusline(five=5, seven=97)
        self.assertIn("deny", self.e.hook("PreToolUse", self.OTHER).stdout)
        self.assertIn("1 subagent(s) waiting", self.e.run("ccctl.py", ["status"]).stdout)

    def test_paused_session_opened_during_the_pause_gets_no_stale_notice(self):
        # Claude reads it only after the reset, and would take it for true.
        self._pause_with_checkpoint()
        self.assertEqual(self.e.hook("SessionStart", {"source": "resume"}).stdout, "")

    def test_newest_window_of_a_session_goes_first(self):
        _, old = self.e.window()
        new_window, new = self.e.window()
        self._pause_with_checkpoint(extra_env=old)
        first = self.e.waiter(extra_env=old)
        second = self.e.waiter("SessionStart", extra_env=new)
        self.e.hook("SessionStart", {"source": "resume"}, extra_env=new)
        time.sleep(0.5)
        self.e.hook("SessionEnd", {"reason": "other"}, extra_env=old)
        self.e.set_resume_in_past()
        self.assertEqual((self.e.finish(first).returncode, self.e.finish(second).returncode), (0, 2))

    def test_older_window_goes_on_when_the_newest_is_closed(self):
        _, old = self.e.window()
        new_window, new = self.e.window()
        self._pause_with_checkpoint(extra_env=old)
        w = self.e.waiter(extra_env=old)
        self.e.hook("SessionStart", {"source": "resume"}, extra_env=new)
        self.e.set_resume_in_past()
        time.sleep(0.8)
        self.assertIsNone(w.poll(), "the newer window goes first")
        self.e.close(new_window)
        self.assertEqual(self.e.finish(w).returncode, 2)

    def test_claude_code_that_does_not_tell_its_process_id(self):
        # Before version 2.1.214.
        self.e.env.pop("CLAUDE_PID")
        self._pause_with_checkpoint()
        w = self.e.waiter()
        time.sleep(0.4)
        self.assertIsNone(w.poll())
        self.e.set_resume_in_past()
        self.assertEqual(self.e.finish(w).returncode, 2)

    def test_wake_that_ends_in_an_api_error_is_tried_again(self):
        env = {"CONTINUOUS_CLAUDE_RETRY_MINUTES": "0.01,0.01"}
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        self.assertEqual(self.e.finish(self.e.waiter()).returncode, 2)
        for tries_left in (2, 1, 0):
            self.e.hook("UserPromptSubmit", {"prompt": self.NOTE % "ok"})  # it isn't the user who is there again
            r = self.e.finish(self.e.waiter("StopFailure", error="server_error", extra_env=env))
            self.assertEqual(r.returncode, 2 if tries_left else 0)
            self.assertEqual("Goal: X" in r.stderr, tries_left > 0)
        self.assertIn("Goal: X", self.e.hook("UserPromptSubmit", {"prompt": "go on"}).stdout)

    def _woken(self, **kw):
        self._pause_with_checkpoint(**kw)
        self.e.hook("UserPromptSubmit", {"prompt": self.AGENT % "also shorten the intro"}, **kw)
        self.e.set_resume_in_past()
        self.assertEqual(self.e.finish(self.e.waiter(**kw)).returncode, 2)

    def test_wake_without_a_turn_does_not_count(self):
        # Claude Code starts no turn in a process that is ending, nor in one that
        # VS Code started before its tab was used and drops two minutes later.
        self._woken()
        self.e.change_pause(lambda p: p["sessions"]["sess-A"].update(resumed_at=time.time() - 120))
        self.e.hook("SessionEnd", {"reason": "other"})
        told = self._reopen().stderr
        self.assertIn("Goal: X", told)
        self.assertIn("also shorten the intro", told)

    def test_what_the_user_stopped_does_not_go_on_by_itself(self):
        # The user presses Esc while Claude writes the checkpoint.
        for hears_of_a_task in (True, False):
            self.e.statusline(five=97)
            self.e.hook("PreToolUse", self.EDIT)
            self.e.press_esc()
            if hears_of_a_task:
                w = self.e.waiter("UserPromptSubmit")
                self.e.hook("UserPromptSubmit", {"prompt": self.NOTE % "ok"})
                time.sleep(0.4)
                self.e.set_resume_in_past()
                told = self.e.finish(w).stderr
                self.assertIn("Background task", told)
                self.assertNotIn("paused task", told)
            else:
                self.e.set_resume_in_past()
                self.assertNotIn("sess-A", self.watch("--dry-run").stdout)
                self.e.claude_code_says("No response requested.")  # it can do this when the session is opened
                self.assertEqual(self._reopen().returncode, 0)
                self.assertIn("A task was paused", self.e.hook("UserPromptSubmit", {"prompt": "go on"}).stdout)
            self.e.run("ccctl.py", ["forget"])

    def test_session_that_the_user_stopped_after_its_wake_is_not_started_again(self):
        self._woken()
        self.e.press_esc()
        self.e.hook("SessionEnd", {"reason": "other"})
        self.assertEqual(self._reopen().returncode, 0)

    def test_message_is_not_lost_because_the_user_once_pressed_esc(self):
        self.e.press_esc(ago=600)  # long before the pause
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", self.OTHER)
        self.assertEqual(self.e.hook("UserPromptSubmit", {"prompt": self.NOTE % "ok"}).returncode, 2)
        self.e.set_resume_in_past()
        for _ in range(2):
            self.assertIn("Background task", self._reopen().stderr)
            self.e.hook("SessionEnd", {"reason": "other"})  # before a turn began

    def test_limit_that_was_hit_some_time_after_the_user_pressed_esc(self):
        self.e.press_esc(ago=60)
        self.e.in_transcript("user", {"type": "text", "text": "Do it like this instead."})
        self.e.claude_code_says(limit_message("5-hour", 7200), isApiErrorMessage=True)
        self.refused(limit_message("5-hour", 7200))
        self.e.set_resume_in_past()
        self.assertIn("Continue the paused task", self.e.finish(self.e.waiter()).stderr)

    def test_stopped_session_still_hears_what_arrives_during_the_next_pause(self):
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", self.EDIT)
        self.e.press_esc()
        self.e.set_resume_in_past()
        self.assertEqual(self._reopen().returncode, 0)
        self.e.statusline(five=97, five_reset=int(time.time() + 7200))
        self.e.hook("PreToolUse", self.OTHER)
        w = self.e.waiter("UserPromptSubmit")
        self.assertEqual(self.e.hook("UserPromptSubmit", {"prompt": self.NOTE % "ok"}).returncode, 2)
        time.sleep(0.4)
        self.e.set_resume_in_past()
        self.assertIn("Background task", self.e.finish(w).stderr)

    def test_wake_in_a_process_that_was_killed_does_not_count(self):
        window, env = self.e.window()
        self._woken(extra_env=env)
        self.assertEqual(self._reopen().returncode, 0, "it is still at work in the other window")
        self.e.close(window)
        self.assertIn("Goal: X", self._reopen().stderr)

    def test_wake_that_was_lost_is_made_up_for_after_the_next_pause_too(self):
        window, env = self.e.window()
        self._woken(extra_env=env)
        self.e.close(window)
        self.e.statusline(five=97, five_reset=int(time.time() + 7200))
        self.assertIn("deny", self.e.hook("PreToolUse", {
            "session_id": "sess-B", "tool_name": "Edit", "tool_input": {}}).stdout)
        w = self.e.waiter("SessionStart")
        time.sleep(1)
        self.assertIsNone(w.poll())
        self.e.set_resume_in_past()
        self.assertIn("Goal: X", self.e.finish(w).stderr)

    def test_session_closed_while_it_was_at_work_is_not_started_again(self):
        self._woken()
        self.e.statusline(five=1)
        self.e.hook("PreToolUse", {"tool_name": "Read", "tool_input": {}, "agent_id": "agent-1"})
        self.assertFalse(self.e.record()["wake"]["began"], "an earlier subagent goes on by itself")
        self.assertEqual(self.e.hook("PreToolUse", {"tool_name": "Read", "tool_input": {}}).stdout, "")
        self.e.hook("SessionEnd", {"reason": "other"})
        self.assertEqual(self._reopen().returncode, 0)

    def test_closing_another_window_does_not_undo_a_wake(self):
        _, other = self.e.window()
        self._pause_with_checkpoint(extra_env=other)
        self.e.set_resume_in_past()
        self.assertEqual(self._reopen().returncode, 2)
        self.e.hook("SessionEnd", {"reason": "other"}, extra_env=other)
        self.assertEqual(self.e.record()["state"], "resumed")

    def test_api_error_of_a_subagent_does_not_wake_the_session_again(self):
        self._woken()
        w = self.e.waiter("StopFailure", error="server_error", agent_id="agent-1",
                          extra_env={"CONTINUOUS_CLAUDE_RETRY_MINUTES": "0.01"})
        self.assertEqual(self.e.finish(w).returncode, 0)
        self.assertEqual(self.e.record()["state"], "resumed")

    def test_api_error_after_the_woken_turn_is_none_of_our_business(self):
        for event, payload in (("Stop", {"last_assistant_message": "done"}), ("UserPromptSubmit", {"prompt": "hi"})):
            self._pause_with_checkpoint()
            self.e.set_resume_in_past()
            self.assertEqual(self.e.finish(self.e.waiter()).returncode, 2)
            self.e.hook(event, payload)
            w = self.e.waiter("StopFailure", error="server_error", extra_env={"CONTINUOUS_CLAUDE_RETRY_MINUTES": "0.01"})
            self.assertEqual(self.e.finish(w).returncode, 0)
            self.e.run("ccctl.py", ["forget"])

    @unittest.skipUnless(os.name == "nt", "only Windows locks files for readers")
    def test_waiter_survives_a_state_file_that_is_locked_for_a_while(self):
        import msvcrt
        _, other = self.e.window()
        self._pause_with_checkpoint()
        w = self.e.waiter()
        time.sleep(0.5)
        with open(os.path.join(self.e.state, "pause.json"), "r+b") as f:
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 100000)
            late = self.e.waiter("SessionStart", sid="sess-B", extra_env=other)
            command = self.e.start("ccctl.py", ["status"])
            time.sleep(1.5)
            self.assertIsNone(late.poll(), "nor does it when a session is opened")
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 100000)
        self.assertIsNone(w.poll(), "an unreadable file doesn't mean that the pause is over")
        self.assertEqual(self.e.finish(late).returncode, 0)
        self.assertIn("PAUSED", self.e.finish(command).stdout)
        self.e.set_resume_in_past()
        self.assertEqual(self.e.finish(w).returncode, 2)

    def test_resume_now_wakes_waiting_sessions(self):
        self._pause_with_checkpoint()
        w = self.e.waiter()
        time.sleep(0.4)
        self.e.run("ccctl.py", ["resume-now"])
        self.assertEqual(self.e.finish(w).returncode, 2)

    def test_resume_now_changes_nothing_if_nothing_is_paused(self):
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        self.assertIn("Nothing is paused", self.e.run("ccctl.py", ["resume-now"]).stdout)
        self.e.statusline(five=97, five_reset=int(time.time() + 7200))
        self.assertIn("deny", self.e.hook("PreToolUse", self.EDIT).stdout, "the threshold still holds")

    def test_resume_now_hands_over_to_the_session_that_ran_it(self):
        self._pause_with_checkpoint()
        w = self.e.waiter(extra_env={"CONTINUOUS_CLAUDE_POLL": "2"})
        time.sleep(0.4)
        r = self.e.run("ccctl.py", ["resume-now"], extra_env={"CLAUDE_CODE_SESSION_ID": "sess-A"})
        self.assertIn("Goal: X", r.stdout)
        self.assertEqual(self.e.finish(w).returncode, 0, "it is already running, so don't wake it")

    def test_resume_now_lasts_until_the_window_resets(self):
        edit = {"tool_name": "Edit", "tool_input": {}}
        now = time.time()
        self.e.statusline(five=96, five_reset=int(now + 1800), seven=60)
        self.assertIn("deny", self.e.hook("PreToolUse", edit).stdout)
        self.assertIn("5-hour", self.e.run("ccctl.py", ["resume-now"]).stdout)
        self.assertEqual(self.e.hook("PreToolUse", edit).stdout, "", "the user wants to use the rest")
        self.e.statusline(five=98, five_reset=int(now + 1801), seven=96)
        self.assertIn("weekly usage is at 96%", self.e.hook("PreToolUse", edit).stdout)
        self.e.run("ccctl.py", ["resume-now"])
        self.assertEqual(self.e.hook("PreToolUse", edit).stdout, "")
        self.e.statusline(five=96, five_reset=int(now + 1800 + 5 * 3600), seven=97)
        self.assertIn("5-hour usage is at 96%", self.e.hook("PreToolUse", edit).stdout, "a new window")

    def test_resume_now_does_not_claim_that_the_limit_has_reset(self):
        self._pause_with_checkpoint()
        self.e.run("ccctl.py", ["resume-now"])
        told = self.e.finish(self.e.waiter()).stderr
        self.assertIn("ended by hand", told)
        self.assertNotIn("has reset", told)

    # -- what arrives during a pause ------------------------------------------

    NOTE = ("<task-notification>\n<task-id>b1</task-id>\n<output-file>/tmp/b1.output</output-file>\n"
            "<status>completed</status>\n<summary>Background command \"render\" completed</summary>\n"
            "<result>%s</result>\n</task-notification>")
    AGENT = '<agent-message from="a5e">\n%s\n</agent-message>'

    def test_blocked_notifications_are_handed_over_on_resume(self):
        self._pause_with_checkpoint()
        w = self.e.waiter()
        r = self.e.hook("UserPromptSubmit", {"prompt": self.NOTE % "ok"})
        self.assertEqual(r.returncode, 2)
        time.sleep(0.4)
        self.e.set_resume_in_past()
        r = self.e.finish(w)
        self.assertIn("Output file: /tmp/b1.output", r.stderr)
        self.assertNotIn("<task-notification>", r.stderr)
        self.assertIn("Goal: X", r.stderr)
        self.assertNotIn("held", self.e.pause()["sessions"]["sess-A"])

    def test_reset_during_the_checkpoint_reply_still_resumes(self):
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        self.assertEqual(self.e.finish(self.e.waiter()).returncode, 2)

    def test_denied_task_continues_even_without_a_checkpoint(self):
        # The pause can end before the Stop hook has saved the checkpoint.
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        self.e.set_resume_in_past()
        self.assertIn("Continue the paused task", self.e.finish(self.e.waiter()).stderr)

    def test_idle_session_is_woken_for_a_message_that_was_blocked(self):
        # This session wasn't doing anything when the pause began.
        self._pause_with_checkpoint()
        w = self.e.waiter("UserPromptSubmit", sid="sess-B")
        r = self.e.scheduled_prompt("now fix the intro", session_id="sess-B")
        self.assertEqual(r.returncode, 2)
        self.assertIn("passed to Claude", r.stderr)
        time.sleep(0.4)
        self.e.set_resume_in_past()
        r = self.e.finish(w)
        self.assertEqual(r.returncode, 2)
        self.assertIn("now fix the intro", r.stderr)
        self.assertNotIn("Goal: X", r.stderr)
        self.assertNotIn("paused task", r.stderr, "it had none")

    def test_message_that_is_blocked_in_the_last_moment_of_a_pause(self):
        # The hook that waits can look a moment later than the one that blocks.
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", self.OTHER)
        self.assertEqual(self.e.hook("UserPromptSubmit", {"prompt": self.NOTE % "ok"}).returncode, 2)
        self.e.change_pause(lambda p: p.update(resume_at=time.time()))
        self.assertIn("Background task", self.e.finish(self.e.waiter("UserPromptSubmit")).stderr)

    def test_handover_stays_under_the_hook_output_limit(self):
        told = "".join(self.all_told([self.NOTE % ("%d-%s-%d" % (i, "x" * 5000, i)) for i in range(45)]))
        self.assertIn("Goal: X", told)
        for i in range(5, 45):
            self.assertIn("Result: %d-" % i, told)
            self.assertIn("-%d" % i, told)
        self.assertNotIn("Result: 4-", told, "the latest ones matter most")
        self.assertIn("5 more", told)

    def resume_with(self, prompts):
        """Submit these during a pause, end it and return what Claude is told."""
        self._pause_with_checkpoint()
        for p in prompts:
            r = self.e.scheduled_prompt(p)
            self.assertEqual(r.returncode, 2)
        self.e.set_resume_in_past()
        return self.e.finish(self.e.waiter()).stderr

    def all_told(self, prompts):
        """Like resume_with, plus what follows each time Claude ends its turn."""
        told = [self.resume_with(prompts)]
        while len(told) < 9:  # then Claude Code ends the turn all the same
            r = self.e.hook("Stop", {"last_assistant_message": "OK"})
            if not r.stdout:
                break
            told.append(json.loads(r.stdout)["reason"])
        self.assertLess(max(map(len, told)), 10000)
        self.assertNotIn(cc.MORE, told[-1])
        return told

    def test_long_message_is_kept_whole(self):
        message = "fix this: " + "log line\n" * 400 + "END"
        self.assertIn(message, self.resume_with([message]))

    def test_very_long_message_arrives_in_parts(self):
        lines = ["log line %d" % i for i in range(1200)] + ["Fix the cause, but do NOT restart the job."]
        told = self.all_told(["\n".join(lines)])
        self.assertGreater(len(told), 1)
        for part in told[:-1]:
            self.assertTrue(part.rstrip().endswith(cc.MORE), "the last thing that Claude reads")
        self.assertNotIn("Continue the paused task now", told[0])
        self.assertNotIn(cc.MORE, told[-1])
        text = "\n".join(told)
        self.assertIn(lines[-1], text)
        self.assertGreaterEqual(sum(line in text for line in lines), len(lines) - len(told))

    def test_last_word_counts_when_a_message_is_repeated(self):
        told = self.resume_with(["Use option A", "No, use option B", "Use option A"])
        self.assertEqual(told.count("Use option A"), 1)
        self.assertGreater(told.index("Use option A"), told.index("No, use option B"))

    def test_report_of_a_background_task_uses_the_free_room(self):
        report = " ".join("finding-%d" % i for i in range(400))
        self.assertIn(report, self.resume_with([self.NOTE % report]))

    def test_long_reports_arrive_with_their_conclusions(self):
        told = " ".join(self.all_told([self.NOTE % ("report %d " % i + "x" * 6000 + " conclusion %d" % i)
                                       for i in range(3)]))
        for i in range(3):
            self.assertIn("report %d" % i, told)
            self.assertIn("conclusion %d" % i, told)
        self.assertGreater(told.count("x"), 17900, "in full")

    def test_many_long_messages_all_arrive(self):
        told = "".join(self.all_told(["begin-%d %s end-%d" % (i, "y" * 4500, i) for i in range(12)]))
        for i in range(12):
            self.assertIn("begin-%d " % i, told)
            self.assertIn("end-%d" % i, told)

    def test_pause_that_begins_between_two_parts(self):
        for typed in (None, "go on"):
            self._pause_with_checkpoint()
            for i in range(3):
                self.e.scheduled_prompt("%d" % i + "y" * 4500)
            self.e.set_resume_in_past()
            r = self.e.hook("UserPromptSubmit", {"prompt": typed}) if typed else self.e.finish(self.e.waiter())
            self.assertIn(cc.MORE, r.stdout + r.stderr)
            self.e.statusline(five=5, seven=97)
            self.assertIn("deny", self.e.hook("PreToolUse", self.OTHER).stdout)
            self.assertIn(cc.CHECKPOINT_MARKER, self.e.hook("Stop", {"last_assistant_message": "OK"}).stdout)
            self.e.hook("Stop", {"last_assistant_message": cc.CHECKPOINT_MARKER + "\nGoal: Y"})
            self.e.set_resume_in_past()
            told = self.e.finish(self.e.waiter()).stderr
            self.assertIn("Goal: Y", told)
            self.assertIn("2" + "y" * 4500, told)
            self.e.run("ccctl.py", ["forget"])

    def test_last_part_says_what_comes_next(self):
        for typed in ("Forget that task. What time is it?", None):
            self._pause_with_checkpoint()
            for i in range(3):
                self.e.scheduled_prompt("%d" % i + "y" * 4500)
            if typed:
                self.assertIn(cc.MORE, self.e.hook("UserPromptSubmit", {"prompt": typed}).stdout)
            else:
                self.e.set_resume_in_past()
                self.e.finish(self.e.waiter())
            while cc.more_to_come(self.e.record()):
                last = json.loads(self.e.hook("Stop", {"last_assistant_message": "OK"}).stdout)["reason"]
            self.assertIn("the last of them", last)
            self.assertEqual("unless the user wants something else" in last, bool(typed))
            self.assertEqual("Continue the paused task now" in last, not typed)
            self.e.run("ccctl.py", ["forget"])

    def test_checkpoint_that_was_edited_with_another_program(self):
        self._pause_with_checkpoint()
        with open(os.path.join(self.e.state, "checkpoints", "sess-A.md"), "ab") as f:
            f.write(b"\ncaf\xe9\n")  # such as Windows PowerShell writes
        self.assertIn("Goal: X", self.e.hook("UserPromptSubmit", {"prompt": "go on"}).stdout)

    def test_half_a_character_does_not_lose_the_wake(self):
        # JSON can hold half an emoji, for example where a program cut a text.
        self._pause_with_checkpoint()
        w = self.e.start("hook.py", ["userpromptsubmit"], json.dumps(
            {"session_id": "sess-A", "hook_event_name": "UserPromptSubmit", "prompt": "<agent-message>cut \ud83d here</agent-message>"}))
        self.assertEqual(self.e.finish(w).returncode, 2)
        self.e.set_resume_in_past()
        r = self.e.finish(self.e.waiter())
        self.assertEqual(r.returncode, 2)
        self.assertIn("here", r.stderr)

    def test_resume_now_can_print_any_language(self):
        message = "\u099b\u09cb\u099f \u0995\u09b0\u09cb \U0001F3AC"
        self._pause_with_checkpoint()
        self.e.scheduled_prompt(message)
        r = self.e.run("ccctl.py", ["resume-now"], extra_env={"CLAUDE_CODE_SESSION_ID": "sess-A"})
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn(message, r.stdout)

    def test_one_shot_run_started_during_a_pause_begins(self):
        # `claude -p` would end at once if its prompt were blocked.
        env = {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}
        self._pause_with_checkpoint()
        run = {"session_id": "sess-run"}
        self.assertEqual(self.e.hook("UserPromptSubmit", dict(run, prompt="write the report"), extra_env=env).returncode, 0)
        self.assertIn("deny", self.e.hook("PreToolUse", dict(run, tool_name="Edit", tool_input={}), extra_env=env).stdout)
        self.assertEqual(self.e.hook("UserPromptSubmit", dict(run, prompt=self.NOTE % "ok"), extra_env=env).returncode, 2)

    def test_command_in_an_idle_session_needs_no_checkpoint(self):
        self._pause_with_checkpoint()
        other = {"session_id": "sess-B"}
        self.e.scheduled_prompt("fix the intro", **other)
        self.e.hook("UserPromptSubmit", dict(other, prompt="/continuous-claude:status"))
        self.assertEqual(self.e.hook("Stop", dict(other, last_assistant_message="Paused until 3pm.")).stdout, "")

    def test_other_stop_hooks_do_not_keep_claude_going_during_a_pause(self):
        # Such as a loop that sends Claude back to work until a goal is met.
        self._pause_with_checkpoint()
        r = self.e.hook("Stop", {"last_assistant_message": "still paused", "stop_hook_active": True})
        self.assertIs(json.loads(r.stdout)["continue"], False)
        r = self.e.hook("Stop", {"last_assistant_message": "still paused", "stop_hook_active": False})
        self.assertEqual(r.stdout, "")

    def test_message_is_not_crowded_out_by_notifications(self):
        text = self.resume_with([self.NOTE % ("%d " % i + "x" * 2000) for i in range(12)] + ["use blue instead"])
        self.assertIn("use blue instead", text)

    def test_messages_that_do_not_fit_follow_at_the_next_stop(self):
        messages = ["%d%s" % (i, "y" * 4000) for i in range(4)] + ["Stop, undo the change"]
        told = self.all_told(messages)
        text = "".join(told).replace("\n\n(continued) ", "").replace("(the rest follows) ", "")
        for m in messages:
            self.assertIn(m[:3000], text)
            self.assertIn(m[-1000:], text)
        self.assertIn(messages[-1], text)
        self.assertIn(cc.MORE, told[0])
        self.assertEqual(self.e.hook("Stop", {"last_assistant_message": "done"}).stdout, "", "nothing left")

    def _first_part(self):
        told = self.resume_with(["write it" + "y" * 6000, "z" * 6000 + " but don't publish it"])
        self.e.statusline(five=1)
        self.assertNotIn("don't publish it", told)

    def test_no_tool_runs_before_all_messages_have_arrived(self):
        self._first_part()
        call = {"tool_name": "Write", "tool_input": {}}
        for _ in range(2):  # Claude can make several calls at once
            self.assertIn("deny", self.e.hook("PreToolUse", call).stdout)
        self.assertEqual(self.e.hook("PreToolUse", dict(call, agent_id="agent-1")).stdout, "",
                         "a subagent goes on with its own work")
        self.assertIn("don't publish it", self.e.hook("Stop", {"last_assistant_message": "OK"}).stdout)
        self.assertEqual(self.e.hook("PreToolUse", call).stdout, "")

    def test_session_closed_between_two_messages_gets_them_all_again(self):
        self._first_part()
        self.e.hook("PreToolUse", {"tool_name": "Write", "tool_input": {}})
        self.e.hook("SessionEnd", {"reason": "other"})
        told = self._reopen().stderr
        self.assertIn("write it", told)
        self.assertIn("don't publish it", told + self.e.hook("Stop", {"last_assistant_message": "OK"}).stdout)

    def test_api_error_between_two_messages_is_tried_again(self):
        self._first_part()
        self.assertIn("block", self.e.hook("Stop", {"last_assistant_message": "OK"}).stdout)
        w = self.e.waiter("StopFailure", error="server_error", extra_env={"CONTINUOUS_CLAUDE_RETRY_MINUTES": "0.01"})
        self.assertIn("write it", self.e.finish(w).stderr)

    def test_repeated_scheduled_prompt_is_kept_once(self):
        self.assertEqual(self.resume_with(["check the deploy"] * 3).count("check the deploy"), 1)

    # -- subagents -----------------------------------------------------------

    def test_subagents_freeze_and_then_continue(self):
        self.e.statusline(five=97)
        p = self.freeze_subagent()
        self.assertEqual(self.e.record()["state"], "running", "not paused by this")
        self.assertIn("1 subagent(s) waiting", self.e.run("ccctl.py", ["status"]).stdout)
        self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        self.e.statusline(five=2)
        self.e.set_resume_in_past()
        r = self.e.finish(p)
        self.assertEqual((r.returncode, r.stdout), (0, ""), "the call goes ahead")
        r = self.e.hook("UserPromptSubmit", {"prompt": "continue"})
        self.assertIn("stood still during the pause: 1.", r.stdout)

    def freeze_subagent(self, agent="agent-1", **kw):
        def hook():
            return (self.e.record().get("agents") or {}).get(agent)
        before = hook()
        p = self.e.start("hook.py", ["pretooluse"], {
            "session_id": "sess-A", "cwd": self.e.project, "agent_id": agent,
            "transcript_path": self.e.transcript, "tool_name": "Edit", "tool_input": {}}, **kw)
        self.e.wait_for(lambda: hook() not in (None, False, before))
        time.sleep(0.2)
        self.assertIsNone(p.poll(), "held")
        return p

    def test_reopened_session_is_told_that_its_subagents_ended(self):
        window, env = self.e.window()
        self._pause_with_checkpoint(extra_env=env)
        p = self.freeze_subagent(extra_env=env)
        self.e.close(window)
        self.e.finish(p)
        self.e.hook("SessionStart", {"source": "resume"})
        w = self.e.waiter("SessionStart")
        time.sleep(0.4)
        self.e.set_resume_in_past()
        told = self.e.finish(w).stderr
        self.assertIn("still working when this session was closed: 1.", told)
        self.assertNotIn("stood still", told)

    def test_session_that_waited_for_subagents_resumes_when_reopened(self):
        # Only its subagent was held, so the session itself wasn't paused.
        self.e.statusline(five=97)
        for hook_survives in (True, False):
            window, env = self.e.window()
            p = self.freeze_subagent(extra_env=env)
            if not hook_survives:
                self.e.close(p)
            self.e.close(window)
            self.e.finish(p)
            w = self.e.waiter("SessionStart")
            self.e.hook("SessionStart", {"source": "resume"})
            time.sleep(0.4)
            self.e.set_resume_in_past()
            r = self.e.finish(w)
            self.assertEqual(r.returncode, 2)
            self.assertIn("Continue the paused task", r.stderr)
            self.assertIn("still working when this session was closed: 1.", r.stderr)
            self.e.run("ccctl.py", ["forget"])

    def test_subagents_that_finished_are_not_reported_as_ended(self):
        self.e.statusline(five=97)
        window, env = self.e.window()
        p = self.freeze_subagent(extra_env=env)
        self.e.statusline(five=2)
        self.e.set_resume_in_past()
        self.e.finish(p)
        self.e.close(window)
        self.assertEqual(self._reopen().returncode, 0, "nothing to continue")
        self.assertEqual(self.e.record()["state"], "running")
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        told = self.e.finish(self.e.waiter()).stderr
        self.assertIn("Goal: X", told)
        self.assertNotIn("ubagents", told, "it finished long ago")

    def test_subagent_that_went_on_before_the_window_was_closed(self):
        window, env = self.e.window()
        self._pause_with_checkpoint(extra_env=env)
        p = self.freeze_subagent(extra_env=env)
        self.e.statusline(five=2)
        self.e.set_resume_in_past()
        self.e.finish(p)
        self.e.close(window)
        told = self._reopen().stderr
        self.assertIn("Goal: X", told)
        self.assertNotIn("still working when", told, "Claude Code itself knows how it ended")

    def test_session_that_went_on_once_resumes_after_the_next_pause_too(self):
        # Then only its subagent was held, so the session itself wasn't paused again.
        for how in ("typed", "woken"):
            window, env = self.e.window()
            self._pause_with_checkpoint(extra_env=env)
            if how == "typed":
                self.e.hook("UserPromptSubmit", {"prompt": "go on"}, extra_env=env)
            else:
                self.e.set_resume_in_past()
                self.assertEqual(self.e.finish(self.e.waiter(extra_env=env)).returncode, 2)
                self.e.statusline(five=1)
            self.assertEqual(self.e.hook("PreToolUse", self.EDIT, extra_env=env).stdout, "")
            self.e.statusline(five=1, seven=96)
            p = self.freeze_subagent(extra_env=env)
            self.e.close(window)
            self.e.finish(p)
            self.e.set_resume_in_past()
            self.assertIn("Resuming sess-A", self.watch("--dry-run").stdout, how)
            r = self._reopen()
            self.assertEqual(r.returncode, 2, how)
            self.assertIn("still working when this session was closed: 1.", r.stderr)
            self.e.run("ccctl.py", ["forget"])

    def test_subagents_of_an_earlier_pause_are_not_waited_for(self):
        self._pause_with_checkpoint()
        p = self.freeze_subagent()
        self.e.statusline(five=1)
        self.e.set_resume_in_past()
        self.assertIn("stood still during the pause: 1.", self.e.finish(self.e.waiter()).stderr)
        self.e.finish(p)  # it goes on, and is done some time later
        self.assertEqual(self.e.hook("PreToolUse", self.EDIT).stdout, "")
        self._pause_with_checkpoint()  # in the same turn
        self.e.set_resume_in_past()
        told = self.e.finish(self.e.waiter()).stderr
        self.assertIn("Goal: X", told)
        self.assertNotIn("ubagents", told)

    def test_ended_and_living_subagents_are_told_apart(self):
        window, env = self.e.window()
        self._pause_with_checkpoint(extra_env=env)
        p = self.freeze_subagent(extra_env=env)
        self.e.close(window)
        self.e.finish(p)
        self.e.hook("SessionStart", {"source": "resume"})
        p = self.freeze_subagent("agent-2")
        self.assertIn("1 subagent(s) waiting", self.e.run("ccctl.py", ["status"]).stdout)
        told = self.e.hook("UserPromptSubmit", {"prompt": "go on"}).stdout
        self.assertIn("still working when this session was closed: 1.", told)
        self.assertIn("stood still during the pause: 1.", told)
        self.e.finish(p)

    def test_process_id_that_belongs_to_another_program_by_now(self):
        # The computer was shut down during the pause, so no hook noted that.
        self.e.statusline(five=97)
        _, env = self.e.window()
        self.e.close(self.freeze_subagent(extra_env=env))
        self.e.set_resume_in_past()
        r = self._reopen()
        self.assertEqual(r.returncode, 2)
        self.assertIn("still working when this session was closed: 1.", r.stderr)

    def test_watcher_can_reopen_a_session_that_waited_for_subagents(self):
        for how in ("closed", "killed", "killed with its hooks", "killed with its hooks after it went on once"):
            self.e.statusline(five=97)
            window, env = self.e.window()
            if "once" in how:
                self._pause_with_checkpoint(extra_env=env)
                self.e.hook("UserPromptSubmit", {"prompt": "go on"}, extra_env=env)
                self.assertEqual(self.e.hook("PreToolUse", self.EDIT, extra_env=env).stdout, "")
                self.e.statusline(five=1, seven=96)
            p = self.freeze_subagent(extra_env=env)
            if how == "closed":
                self.e.close(p)
                self.e.hook("SessionEnd", {"reason": "other"}, extra_env=env)
            elif "hooks" in how:
                self.e.close(p)
            self.e.close(window)
            self.e.finish(p, timeout=5)
            self.e.set_resume_in_past()
            r = self.e.run("ccctl.py", ["watch", "--once", "--mode", "print", "--grace", "0", "--poll", "0.1"])
            self.assertIn("--resume sess-A", r.stdout, how)
            self.e.run("ccctl.py", ["forget"])

    def test_subagent_that_the_user_stopped_is_not_waited_for(self):
        self.e.statusline(five=97)
        self.e.close(self.freeze_subagent())  # Claude Code kills the hook along with the subagent
        self.assertNotIn("waiting", self.e.run("ccctl.py", ["status"]).stdout)
        self.e.hook("Stop", {"last_assistant_message": "done without it"})
        self.e.hook("SessionEnd", {"reason": "other"})
        self.assertEqual(self.e.record().get("state"), "running", "nothing was left to do")
        self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        self.e.set_resume_in_past()
        self.assertNotIn("ubagents", self.e.finish(self.e.waiter()).stderr)

    def test_one_shot_run_waits_for_its_held_subagents(self):
        # `claude -p` ends 10 minutes after its last turn unless a hook like this still runs.
        self.e.statusline(five=97)
        p = self.freeze_subagent()
        w = self.e.waiter()
        time.sleep(0.8)
        self.assertIsNone(w.poll())
        self.e.statusline(five=2)
        self.e.set_resume_in_past()
        self.e.finish(p)
        self.assertEqual(self.e.finish(w).returncode, 0)

    def test_frozen_subagent_ends_with_claude_code(self):
        self._pause_with_checkpoint()
        claude = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        p = self.e.start("hook.py", ["pretooluse"],
                         {"session_id": "sess-A", "agent_id": "a", "tool_name": "Edit", "tool_input": {}},
                         extra_env={"CLAUDE_PID": str(claude.pid)})
        time.sleep(0.5)
        self.assertIsNone(p.poll())
        claude.kill()
        claude.wait()
        self.e.finish(p, timeout=5)

    # -- text and commands ---------------------------------------------------

    def test_checkpoint_with_quotes_emoji_and_bangla_survives(self):
        note = "CONTINUOUS-CLAUDE CHECKPOINT\nGoal: \u201cfinal\u201d \U0001F3AC \u09ac\u09be\u0982\u09b2\u09be"
        self.e.statusline(five=97)
        self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        self.e.hook("Stop", {"last_assistant_message": note})
        w = self.e.waiter()
        time.sleep(0.4)
        self.e.set_resume_in_past()
        self.assertIn(note, self.e.finish(w).stderr)

    def test_own_commands_pass_with_an_open_file_in_front(self):
        self._pause_with_checkpoint()
        for before in ("<ide_opened_file>The user opened a.py</ide_opened_file>\n", "d:\\x\\a.py\n", ""):
            r = self.e.hook("UserPromptSubmit", {"prompt": before + "/continuous-claude:resume-now"})
            self.assertEqual(r.returncode, 0, before)
        r = self.e.hook("PreToolUse", {"tool_name": "PowerShell", "tool_input": {
            "command": "python3 x/ccctl.py resume-now"}})
        self.assertEqual(r.stdout, "")

    def test_state_survives_many_processes_at_once(self):
        self._pause_with_checkpoint()
        procs = [self.e.start("hook.py", ["userpromptsubmit"], {
            "session_id": "sess-%d" % (i % 4), "cwd": self.e.project,
            "prompt": '<agent-message from="a">message %d</agent-message>' % i})
            for i in range(16)]
        for p in procs:
            self.assertEqual(self.e.finish(p).returncode, 2)
        held = [m for r in self.e.pause()["sessions"].values() for m in r.get("held", [])]
        self.assertEqual(len(held), 16)
        self.assertNotIn("ERROR", self.e.events())

    def test_user_prompt_after_reset_gets_checkpoint(self):
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        r = self.e.hook("UserPromptSubmit", {"prompt": "continue"})
        self.assertEqual(r.returncode, 0)
        self.assertIn("Goal: X", r.stdout)

    def watch(self, *args, **kw):
        return self.e.run("ccctl.py", ["watch", "--once", "--mode", "headless", "--grace", "0", "--poll", "0.1"]
                          + list(args), **kw)

    def test_watcher_resumes_unclaimed_session_headless(self):
        window, env = self.e.window()
        self._pause_with_checkpoint(extra_env=env)
        self.e.close(window)
        self.e.set_resume_in_past()
        record = os.path.join(self.e.home, "calls.txt")
        # Like Claude Code, it runs the SessionStart hook, whose output Claude gets with the prompt.
        fake = self.e.fake_claude(
            "import json, subprocess\n"
            "out = subprocess.run([sys.executable, %r, 'sessionstart'], stdout=subprocess.PIPE, input=json.dumps(\n"
            "    {'session_id': 'sess-A', 'source': 'resume', 'hook_event_name': 'SessionStart'}).encode()).stdout\n"
            "open(%r, 'a').write(os.getcwd() + '|' + ' '.join(sys.argv[1:]) + '|' + out.decode())"
            % (os.path.join(SCRIPTS, "hook.py"), record))
        r = self.watch("--", "--permission-mode", "acceptEdits", extra_env={"CONTINUOUS_CLAUDE_BIN": fake})
        self.assertEqual(r.returncode, 0, r.stderr)
        cwd, argv, told = open(record).read().split("|")
        self.assertEqual(os.path.realpath(cwd), os.path.realpath(self.e.project))
        self.assertIn("-p --resume sess-A The pause is over.", argv)
        self.assertTrue(argv.endswith("--permission-mode acceptEdits"), "--allowedTools would swallow the prompt")
        self.assertIn("Goal: X", told)
        self.assertEqual(self.e.record()["state"], "resumed")

    def test_watcher_ends_with_the_session_that_it_opened_in_its_terminal(self):
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        fake = self.e.fake_claude("print('Hello from', sys.argv[1:3], flush=True); sys.exit(3)")
        r = self.watch("--mode", "interactive", extra_env={"CONTINUOUS_CLAUDE_BIN": fake})
        self.assertIn("Hello from ['--resume', 'sess-A']", r.stdout)
        self.assertEqual(r.returncode, 3)

    def test_next_pause_begins_while_the_watcher_opens_a_session(self):
        self._pause_with_checkpoint()
        self.e.hook("UserPromptSubmit", {"prompt": self.NOTE % "ok"})
        self.e.set_resume_in_past()
        cc.claim_session("sess-A")
        self.e.statusline(five=97, five_reset=int(time.time() + 7200))
        for tool_call in (self.OTHER, self.EDIT):
            self.assertIn("deny", self.e.hook("PreToolUse", tool_call).stdout)
        self.e.set_resume_in_past()
        self.assertIn("Background task", self.e.finish(self.e.waiter()).stderr)

    def test_watcher_uses_up_no_session_that_it_cannot_resume(self):
        self._pause_with_checkpoint()
        r = self.watch(extra_env={"CONTINUOUS_CLAUDE_BIN": "no-such-command"})
        self.assertEqual(r.returncode, 1, "says so at once, not after the reset")
        self.assertIn("no-such-command", r.stdout)
        self.e.set_resume_in_past()
        self.assertIn("--resume sess-A", self.watch("--dry-run").stdout)
        self.assertEqual(self.e.record()["state"], "paused")
        fails = {"CONTINUOUS_CLAUDE_BIN": self.e.fake_claude("sys.exit(1)")}  # not logged in, for example
        for _ in range(2):
            self.assertIn("exit code 1", self.watch(extra_env=fails).stdout)
            self.assertEqual(self.e.record()["state"], "paused")

    def test_watcher_survives_a_program_that_does_not_start(self):
        # Such as the one of a VS Code extension that was updated during the pause.
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        broken = os.path.join(self.e.home, "broken.exe")
        with open(broken, "w") as f:
            f.write("not a program")
        os.chmod(broken, 0o755)
        for mode in ("headless", "interactive"):
            r = self.watch("--mode", mode, extra_env={"CONTINUOUS_CLAUDE_BIN": broken})
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            self.assertIn("couldn't be started", r.stdout)
            self.assertEqual(self.e.record()["state"], "paused")

    def test_watcher_waits_for_a_session_with_a_limit_of_its_own(self):
        self.refused(limit_message("Opus", 7200))
        w = self.e.start("ccctl.py", ["watch", "--once", "--mode", "print", "--grace", "0", "--poll", "0.1"])
        time.sleep(0.8)
        self.assertIsNone(w.poll())
        self.e.set_resume_in_past()
        out = self.e.finish(w).stdout.splitlines()
        self.assertEqual(out[-1].strip(), "claude --resume sess-A")
        folder = '"%s"' % self.e.project if os.name == "nt" else self.e.project
        self.assertEqual(out[-2].strip(), "cd " + folder, "lines that any shell understands")

    def test_dry_run_names_each_session_once(self):
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        w = self.e.start("ccctl.py", ["watch", "--dry-run", "--grace", "0", "--poll", "0.1"])
        while b"Resuming sess-A" not in w.stdout.readline():
            self.assertIsNone(w.poll())
        time.sleep(0.6)
        w.kill()
        self.assertNotIn(b"Resuming sess-A", w.communicate()[0])

    def test_watcher_waits_for_grace_period(self):
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        # The grace period counts from when the watcher sees that the pause is
        # over. The computer can have slept through the reset.
        self.e.change_pause(lambda p: p.update(resume_at=time.time() - 7200))
        proc = subprocess.Popen([sys.executable, os.path.join(SCRIPTS, "ccctl.py"), "watch",
                                 "--mode", "print", "--grace", "3600", "--poll", "0.1"],
                                env=self.e.env, stdout=subprocess.PIPE, text=True)
        self.assertIn("started", proc.stdout.readline())
        time.sleep(1.0)
        proc.kill()
        self.assertEqual(proc.communicate()[0], "")

    def test_resume_now_and_manual_pause(self):
        r = self.e.run("ccctl.py", ["pause", "--minutes", "10"])
        self.assertIn("Paused until", r.stdout)
        r = self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        self.assertIn("paused by hand", r.stdout)
        r = self.e.run("ccctl.py", ["resume-now"])
        self.assertIn("Pause ended", r.stdout)
        r = self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        self.assertEqual(r.stdout.strip(), "")

    def test_pause_by_hand_that_ends_by_itself(self):
        self.e.run("ccctl.py", ["pause", "--minutes", "10"])
        self.assertIn("deny", self.e.hook("PreToolUse", self.EDIT).stdout)
        self.e.set_resume_in_past()
        told = self.e.finish(self.e.waiter()).stderr
        self.assertIn("the pause is over", told)
        self.assertNotIn("has reset", told)

    def test_repause_after_resume(self):
        self._pause_with_checkpoint()
        self.e.set_resume_in_past()
        self.assertIn("Goal: X", self.e.hook("UserPromptSubmit", {"prompt": "continue"}).stdout)
        # New window, usage high again.
        self.e.statusline(five=98, five_reset=int(time.time() + 7200))
        r = self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        self.assertIn("deny", r.stdout)
        rec = self.e.pause()["sessions"]["sess-A"]
        self.assertEqual(rec["state"], "paused")
        self.assertNotIn("checkpoint_saved", rec)
        self.assertFalse(os.path.exists(os.path.join(self.e.state, "checkpoints", "sess-A.md")))

    # -- status line setup ---------------------------------------------------

    def test_status_line_copes_with_any_language(self):
        name = "\u09ac\u09be\u0982\u09b2\u09be \U0001F3AC"
        r = self.e.run("statusline.py", stdin={"model": {"display_name": name}, "rate_limits": {
            "five_hour": {"used_percentage": 50, "resets_at": int(time.time() + 99)}}})
        self.assertIn(name, r.stdout)
        self.assertTrue(os.path.exists(os.path.join(self.e.state, "usage.json")))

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

    def test_status_line_is_brought_up_to_date_after_an_update(self):
        copies = os.path.join(self.e.state, "bin")
        self.e.hook("Stop", {"last_assistant_message": "done"})
        self.assertFalse(os.path.exists(copies), "only for those who ran setup")
        self.e.run("ccctl.py", ["setup"])
        names = [os.path.join(copies, name) for name in ("cc_common.py", "statusline.py")]
        for name in names:
            with open(name, "w") as f:
                f.write("# an older version")
        written = []
        for _ in range(2):
            self.e.hook("Stop", {"last_assistant_message": "done"})
            written.append([os.stat(name).st_mtime_ns for name in names])
        self.assertEqual(written[0], written[1], "only if there is something new")
        for name in names:
            with open(name, encoding="utf-8") as copy, \
                    open(os.path.join(SCRIPTS, os.path.basename(name)), encoding="utf-8") as script:
                self.assertEqual(copy.read(), script.read())

    def test_status_line_of_the_user_with_the_same_file_name(self):
        settings, mine = os.path.join(self.e.home, ".claude", "settings.json"), "python3 ~/.claude/statusline.py"
        os.makedirs(os.path.dirname(settings))
        with open(settings, "w") as f:
            json.dump({"statusLine": {"type": "command", "command": mine}}, f)

        def command():
            with open(settings) as f:
                return json.load(f)["statusLine"]["command"]
        self.assertIn("NOT installed", self.e.run("ccctl.py", ["status"]).stdout)
        self.assertIn("left unchanged", self.e.run("ccctl.py", ["uninstall"]).stdout)
        self.assertEqual(command(), mine)
        for _ in range(2):
            self.e.run("ccctl.py", ["setup"])
            self.assertNotEqual(command(), mine)
            self.assertNotIn("NOT installed", self.e.run("ccctl.py", ["status"]).stdout)
        self.e.run("ccctl.py", ["uninstall"])
        self.assertEqual(command(), mine)

    def test_hooks_fail_open_on_garbage(self):
        r = self.e.run("hook.py", ["pretooluse"], stdin="not json")
        self.assertEqual(r.returncode, 0)
        with open(os.path.join(self.e.state, "pause.json"), "w") as f:
            f.write("{broken")
        r = self.e.hook("PreToolUse", {"tool_name": "Edit", "tool_input": {}})
        self.assertEqual(r.returncode, 0)


def as_version_1_1_0(pause):
    """Leave only what version 1.1.0 stored."""
    for key in set(pause) - {"id", "paused_at", "resume_at", "resets_at", "reason", "window", "used_percentage",
                             "reset_known", "sessions"}:
        del pause[key]
    for rec in pause["sessions"].values():
        for key in set(rec) - {"state", "registered_at", "cwd", "transcript_path", "checkpoint_saved"}:
            del rec[key]


class CachedUsageTests(unittest.TestCase):
    """Usage read from Claude Code's own cache, for apps with no status line (VS Code)."""

    def setUp(self):
        self.e = Env()
        self.config = os.path.join(self.e.home, ".claude")
        os.makedirs(self.config)
        self.calls = os.path.join(self.e.home, "refresh-calls.txt")

    tearDown = ContinuousClaudeTests.tearDown

    def cache(self, five, age=0, reset_in=1800, account="acct-1", seven=None, **more):
        def iso(seconds):
            return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + seconds))
        return {"oauthAccount": {"accountUuid": "acct-1"},
                "cachedUsageUtilization": {
                    "fetchedAtMs": int((time.time() - age) * 1000), "accountUuid": account,
                    "utilization": dict(more, five_hour={"utilization": five, "resets_at": iso(reset_in)},
                                        seven_day=seven and {"utilization": seven, "resets_at": iso(3 * 86400)})}}

    def write_cache(self, *args, **kw):
        with open(os.path.join(self.config, ".claude.json"), "w") as f:
            json.dump(self.cache(*args, **kw), f)

    def fake_claude(self, body):
        """Use a claude command that logs each call, then runs body."""
        self.e.env["CONTINUOUS_CLAUDE_BIN"] = self.e.fake_claude(
            "with open(%r, 'a') as f:\n    f.write(' '.join(sys.argv[1:]) + chr(10))\n%s" % (self.calls, body))

    def fake_refresh_to(self, five, after=0):
        fresh = os.path.join(self.e.home, "fresh.json")
        with open(fresh, "w") as f:
            json.dump(self.cache(five), f)
        self.fake_claude("import shutil\ntime.sleep(%r)\nshutil.copy(%r, %r)"
                         % (after, fresh, os.path.join(self.config, ".claude.json")))

    def call_count(self):
        try:
            with open(self.calls) as f:
                return len(f.readlines())
        except OSError:
            return 0

    def tool(self, session_id="sess-A", **kw):
        return self.e.hook("PreToolUse", {"session_id": session_id, "tool_name": "Edit", "tool_input": {}}, **kw)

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
        pid = os.path.join(self.e.home, "pid")
        self.fake_claude("open(%r, 'w').write(str(os.getpid())); time.sleep(60)" % pid)
        start = time.time()
        r = self.tool(extra_env={"CONTINUOUS_CLAUDE_REFRESH_TIMEOUT": "1", "CONTINUOUS_CLAUDE_REFRESH_LIMIT": "3"})
        self.assertEqual((r.returncode, r.stdout.strip()), (0, ""))
        self.assertLess(time.time() - start, 8)
        self.e.wait_for(lambda: os.path.exists(pid) and open(pid).read())
        self.e.wait_for(lambda: not cc.is_running(int(open(pid).read())))
        self.e.wait_for(lambda: "refresh: timeout" in self.e.events())
        self.assertEqual(self.call_count(), 1)

    def test_slow_refresh_counts_for_the_next_tool_call(self):
        # On a busy computer it can take longer than a tool call should have to wait.
        self.write_cache(40, age=600)
        self.fake_refresh_to(97, after=4)
        start = time.time()
        self.assertEqual(self.tool(extra_env={"CONTINUOUS_CLAUDE_REFRESH_TIMEOUT": "0.5"}).stdout, "")
        self.assertLess(time.time() - start, 3.9)
        state = os.path.join(self.config, ".claude.json")
        self.e.wait_for(lambda: (cc.read_cached_usage(cc.read_json(state) or {}) or {}).get("updated_at", 0) > start - 60, 20)
        self.assertIn("5-hour usage is at 97%", self.tool().stdout)
        self.assertEqual(self.call_count(), 1)

    def test_stuck_hook_lets_the_tool_call_through(self):
        # Claude Code itself would wait for days, to allow for held subagents.
        self.write_cache(40, age=600)
        pid = os.path.join(self.e.home, "pid")
        self.fake_claude("open(%r, 'w').write(str(os.getpid())); time.sleep(12)" % pid)
        start = time.time()
        r = self.tool(extra_env={"CONTINUOUS_CLAUDE_REFRESH_TIMEOUT": "60", "CONTINUOUS_CLAUDE_GIVE_UP": "2"})
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertLess(time.time() - start, 8)
        self.e.wait_for(lambda: os.path.exists(pid) and os.path.getsize(pid))
        with open(pid) as f:
            os.kill(int(f.read()), signal.SIGTERM)

    def test_no_refresh_without_a_subscription_login(self):
        self.fake_claude("")
        self.tool()
        with open(os.path.join(self.config, ".claude.json"), "w") as f:
            json.dump(dict(self.cache(40, age=600), oauthAccount=None), f)
        self.tool()
        self.assertEqual(self.call_count(), 0)

    def test_usage_is_refreshed_after_the_clock_was_ahead(self):
        stamp = os.path.join(self.e.state, "refresh.stamp")
        for ahead in ("cache", "stamp"):
            self.write_cache(40, age=-7200 if ahead == "cache" else 600)
            os.makedirs(self.e.state, exist_ok=True)
            with open(stamp, "w"):
                pass
            os.utime(stamp, (time.time() + (7200 if ahead == "stamp" else -600),) * 2)
            self.fake_refresh_to(97)
            self.assertIn("at 97%", self.tool().stdout, ahead)
            self.e.run("ccctl.py", ["forget"])

    def test_usage_entries_that_are_no_numbers_are_ignored(self):
        self.pause_at(96)
        self.write_cache(96, new_limit={"utilization": "ahead"}, other={"utilization": {"used": 5}})
        w = self.e.waiter()
        self.still_waits(w)
        self.assertIn("deny", self.tool().stdout)
        self.write_cache(1, new_limit={"utilization": "ahead"})
        self.assertEqual(self.e.finish(w).returncode, 2)

    def test_commands_know_the_options_of_the_plugin(self):
        # Claude Code tells them only to hooks.
        self.write_cache(72)
        cc.write_json(cc.path("config.json"), {"threshold": 60})
        self.assertIn("threshold 70%", self.tool(extra_env={"CLAUDE_PLUGIN_OPTION_THRESHOLD": "70"}).stdout)
        os.unlink(cc.path("config.json"))
        time.sleep(0.05)
        self.write_cache(72)
        out = self.e.run("ccctl.py", ["status"]).stdout
        self.assertIn("Threshold: 70%", out)
        self.assertIn("PAUSED", out)
        out = self.e.run("ccctl.py", ["status"], extra_env={"CONTINUOUS_CLAUDE_THRESHOLD": "80"}).stdout
        self.assertIn("Threshold: 80%", out)
        time.sleep(0.05)
        self.write_cache(72)
        self.assertIn("deny", self.tool(session_id="sess-B").stdout, "a window with other options doesn't end the pause")
        self.assertIn("Threshold: 95%", self.e.run("ccctl.py", ["status"]).stdout, "the option was taken back")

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

    def pause_at(self, percent=96):
        self.write_cache(percent)
        self.assertIn("deny", self.tool().stdout)
        self.e.hook("Stop", {"last_assistant_message": "CONTINUOUS-CLAUDE CHECKPOINT\nGoal: X"})
        time.sleep(0.05)  # readings from before the pause don't count

    def write_and_wait(self, waiter, write):
        """Write a reading, and wait until the waiting hook has taken it in. That must not wake the session."""
        before = time.time() - 0.01
        write()
        self.e.wait_for(lambda: (self.e.pause() or {}).get("read_at", 0) > before)
        self.still_waits(waiter, 0.3)

    def still_waits(self, waiter, seconds=0.8):
        time.sleep(seconds)
        self.assertIsNone(waiter.poll())

    def test_early_reset_wakes_the_session(self):
        self.pause_at(96)
        w = self.e.waiter()
        self.still_waits(w)
        self.write_cache(1)  # the user has reset their usage: same window, nothing used
        r = self.e.finish(w)
        self.assertEqual(r.returncode, 2)
        self.assertIn("the usage limit has reset", r.stderr)
        self.assertIn("Goal: X", r.stderr)
        self.assertEqual(self.tool(session_id="sess-B").stdout, "", "over for every session")
        self.assertIn("Not paused", self.e.run("ccctl.py", ["status"]).stdout)

    def test_early_reset_of_one_limit_does_not_end_the_wait_for_another(self):
        self.write_cache(96, seven=96)
        self.assertIn("deny", self.tool().stdout)
        w = self.e.waiter()
        self.still_waits(w)
        self.write_cache(1, seven=96)
        self.still_waits(w)

    def test_waiting_hook_looks_at_the_usage_again(self):
        self.pause_at(96)
        self.write_cache(96, age=100)
        self.fake_refresh_to(1)
        self.assertEqual(self.e.finish(self.e.waiter()).returncode, 2)
        self.assertEqual(self.call_count(), 1)

    def test_waiting_hook_looks_only_every_few_minutes(self):
        self.pause_at(96)
        self.write_cache(96, age=100)
        self.fake_claude("sys.exit(1)")  # no network, for example
        w = self.e.waiter()
        self.e.wait_for(self.call_count)
        self.still_waits(w, 1.5)
        self.assertEqual(self.call_count(), 1)
        self.e.close(w)
        w = self.e.waiter(extra_env={"CONTINUOUS_CLAUDE_RECHECK": "0.5"})
        self.e.wait_for(lambda: self.call_count() > 2, 30)
        self.assertIsNone(w.poll())

    def test_session_opened_after_an_early_reset_goes_on(self):
        self.pause_at(96)
        self.write_cache(96, age=100)
        self.fake_refresh_to(1)
        self.assertEqual(self.e.finish(self.e.waiter("SessionStart")).returncode, 2)

    def test_first_tool_call_notices_an_early_reset(self):
        # Such as in a session that the user goes on with, or in a new one.
        self.pause_at(96)
        self.write_cache(96, age=100)
        self.fake_refresh_to(1)
        self.assertEqual(self.tool(session_id="sess-B").stdout, "")

    def test_typing_after_an_early_reset_ends_the_pause_for_all(self):
        self.pause_at(96)
        w = self.e.waiter("Stop", extra_env={"CONTINUOUS_CLAUDE_POLL": "0.5"})
        self.still_waits(w)
        self.assertIn("Goal: X", self.e.hook("UserPromptSubmit", {"session_id": "sess-A", "prompt": "Resume"}).stdout)
        self.e.finish(w)
        self.write_cache(1)
        self.assertEqual(self.tool().stdout, "")
        self.assertIn("Not paused", self.e.run("ccctl.py", ["status"]).stdout)
        self.write_cache(97)
        self.assertIn("deny", self.tool().stdout, "the threshold holds again, here too")

    def test_held_subagent_goes_on_after_an_early_reset(self):
        self.write_cache(96)
        p = self.e.start("hook.py", ["pretooluse"], {"session_id": "sess-A", "agent_id": "a", "tool_name": "Edit",
                                                     "tool_input": {}, "cwd": self.e.project})
        self.still_waits(p)
        self.write_cache(1)
        self.assertEqual(self.e.finish(p, timeout=5).stdout, "")

    def test_watcher_notices_an_early_reset(self):
        self.pause_at(96)
        self.write_cache(1)
        r = self.e.run("ccctl.py", ["watch", "--once", "--mode", "print", "--grace", "0", "--poll", "0.1"])
        self.assertIn("--resume sess-A", r.stdout)

    def test_pause_that_version_1_1_0_began_can_end_early_too(self):
        self.pause_at(96)
        self.e.change_pause(as_version_1_1_0)
        w = self.e.waiter("SessionStart")
        self.still_waits(w)
        self.write_cache(1)
        self.assertEqual(self.e.finish(w).returncode, 2)
        self.assertIn("Not paused", self.e.run("ccctl.py", ["status"]).stdout)

    def test_typing_covers_a_limit_that_only_the_next_reading_shows(self):
        # Of two tool calls at once, one refreshes the usage and the other goes by the last reading.
        self.pause_at(96)
        self.write_cache(96, seven=90, age=100)
        self.e.hook("UserPromptSubmit", {"prompt": "go on"})
        with open(os.path.join(self.e.state, "refresh.stamp"), "w"):
            pass
        self.assertEqual(self.tool().stdout, "")
        self.write_cache(96, seven=96)
        self.assertEqual(self.tool().stdout, "")
        self.write_cache(96, seven=96)
        self.assertEqual(self.tool().stdout, "", "from now on, too")

    def test_reading_from_before_the_pause_does_not_end_it(self):
        self.write_cache(40, age=30)
        self.e.statusline(five=96, five_reset=int(time.time() + 1800))
        self.assertIn("deny", self.tool().stdout)
        self.still_waits(self.e.waiter())

    def test_small_differences_do_not_end_a_pause(self):
        # The status line and the cache round differently, for example.
        self.pause_at(96)
        self.write_cache(94)
        self.still_waits(self.e.waiter())

    def test_old_status_line_does_not_bring_an_ended_pause_back(self):
        old = {"five": 96, "five_reset": int(time.time() + 1800)}
        self.e.statusline(**old)
        self.write_cache(96)
        self.assertIn("deny", self.tool().stdout)
        self.write_cache(1, age=-1)
        self.assertEqual(self.tool().stdout, "")
        self.e.statusline(**old)  # a window that nobody used since then is drawn again
        self.assertEqual(self.tool().stdout, "")
        self.write_cache(2, age=100)
        self.fake_refresh_to(97)
        self.assertIn("deny", self.tool().stdout, "Claude Code's own reading counts, and is kept up to date")

    def test_early_reset_turns_the_threshold_on_again_after_resume_now(self):
        self.pause_at(96)
        self.e.run("ccctl.py", ["resume-now"])
        self.write_cache(97)
        self.assertEqual(self.tool().stdout, "", "off until the limit resets")
        self.write_cache(1)
        self.assertEqual(self.tool().stdout, "")
        self.write_cache(96)
        self.assertIn("deny", self.tool().stdout)

    def test_limit_that_resume_now_turned_off_does_not_prolong_the_next_pause(self):
        self.pause_at(96)
        self.e.run("ccctl.py", ["resume-now"])
        self.write_cache(96)
        self.assertEqual(self.tool().stdout, "")
        self.write_cache(96, seven=96)
        self.assertIn("weekly", self.tool().stdout)
        w = self.e.waiter()
        self.still_waits(w)
        self.write_cache(96, seven=1)
        self.assertEqual(self.e.finish(w).returncode, 2)

    def test_hard_limit_can_be_reset_early_too(self):
        self.write_cache(90)
        self.e.hook("StopFailure", {"error": "rate_limit", "last_assistant_message": "limit reached|%d" % (time.time() + 1800)})
        w = self.e.waiter("StopFailure", error="rate_limit")
        time.sleep(0.05)
        self.write_and_wait(w, lambda: self.write_cache(100))
        self.write_cache(0)
        self.assertEqual(self.e.finish(w).returncode, 2)

    def test_hard_limit_that_no_reading_has_shown_can_be_reset_early(self):
        # One large reply used up the rest, and the user has reset their usage before the next reading.
        self.write_cache(90)
        self.e.hook("StopFailure", {"error": "rate_limit", "last_assistant_message": limit_message("5-hour", 1800)})
        w = self.e.waiter("StopFailure", error="rate_limit")
        self.still_waits(w)
        self.write_cache(1)
        self.assertEqual(self.e.finish(w).returncode, 2)

    def test_limit_of_a_single_model_can_be_reset_early(self):
        def write(percent):
            when = "2099-01-01T00:00:00+00:00"
            self.write_cache(20, limits=[
                {"kind": "session", "percent": 20, "resets_at": when, "scope": None},
                {"kind": "weekly_scoped", "percent": percent, "resets_at": when, "scope": {
                    "model": {"id": None, "display_name": "Fable"}, "surface": None}}])

        def hit_the_limit():
            self.e.hook("StopFailure", {"error": "rate_limit", "last_assistant_message": limit})
            time.sleep(0.05)
            return self.e.waiter("StopFailure", error="rate_limit")
        limit = limit_message("Fable", 3 * 86400)
        w = hit_the_limit()
        write(100)
        self.still_waits(w)
        self.assertRegex(self.e.run("ccctl.py", ["status"]).stdout, "fable +100")
        write(0)
        self.assertEqual(self.e.finish(w).returncode, 2)
        w = hit_the_limit()
        write(0)
        self.still_waits(w)  # so the reading says nothing about this limit, and waking would go on for ever
        self.write_and_wait(w, lambda: write(100))
        write(0)
        self.assertEqual(self.e.finish(w).returncode, 2, "now it does")

    def test_limit_that_is_used_up_holds_even_if_the_user_went_on_before(self):
        self.write_cache(10, seven=96)
        self.assertIn("weekly", self.tool().stdout)
        self.e.hook("Stop", {"last_assistant_message": "CONTINUOUS-CLAUDE CHECKPOINT\nGoal: X"})
        self.e.hook("UserPromptSubmit", {"prompt": "go on"})
        self.assertEqual(self.tool().stdout, "")
        time.sleep(0.05)
        self.write_cache(96, seven=96)
        self.assertIn("5-hour", self.tool().stdout)
        self.e.hook("StopFailure", {"error": "rate_limit", "last_assistant_message": limit_message("weekly", 3 * 86400)})
        time.sleep(0.05)
        self.write_cache(1, seven=100)
        self.still_waits(self.e.waiter("StopFailure", error="rate_limit"))

    def test_limit_that_the_usage_does_not_show_lasts_until_its_reset(self):
        # There are limits for single models, for example.
        self.write_cache(20)
        self.e.hook("StopFailure", {"error": "rate_limit", "last_assistant_message": "limit reached|%d" % (time.time() + 1800)})
        w = self.e.waiter("StopFailure", error="rate_limit")
        time.sleep(0.3)
        self.write_cache(3)
        self.still_waits(w)

    def test_manual_pause_does_not_depend_on_the_usage(self):
        self.write_cache(96)
        self.e.run("ccctl.py", ["pause", "--minutes", "90"])
        self.assertIn("by hand", self.tool().stdout)
        time.sleep(0.05)
        self.write_cache(1)
        self.assertIn("PAUSED (manual)", self.e.run("ccctl.py", ["status"]).stdout)
        self.write_cache(1, age=1000)
        self.fake_claude("sys.exit(1)")
        self.assertIn("by hand", self.tool().stdout)
        self.still_waits(self.e.waiter())
        self.assertEqual(self.call_count(), 0, "no need to look")

    def test_status_notices_an_early_reset(self):
        self.pause_at(96)
        self.write_cache(96, age=100)
        self.fake_refresh_to(1)
        self.assertIn("Not paused", self.e.run("ccctl.py", ["status"]).stdout)

    def test_unknown_limit_ends_when_another_one_was_reset_early(self):
        # The usage doesn't show the limit that was hit, but the user has reset their usage.
        reset = time.time() + 1800
        self.pause_at(96)
        self.e.hook("UserPromptSubmit", {"prompt": "go on"})
        self.assertEqual(self.tool().stdout, "")
        self.e.hook("StopFailure", {"error": "rate_limit", "last_assistant_message": "limit reached|%d" % (reset + 9000)})
        w = self.e.waiter("StopFailure", error="rate_limit")
        self.still_waits(w)
        self.write_cache(1)
        self.assertEqual(self.e.finish(w).returncode, 2)

    def test_early_reset_does_not_end_a_later_pause_for_another_limit(self):
        def go_on():
            self.e.hook("UserPromptSubmit", {"prompt": "go on"})
            self.assertEqual(self.tool().stdout, "")
        self.write_cache(10, seven=96)
        self.assertIn("weekly", self.tool().stdout)
        self.e.hook("Stop", {"last_assistant_message": "CONTINUOUS-CLAUDE CHECKPOINT\nGoal: X"})
        go_on()
        time.sleep(0.05)
        self.write_cache(96, seven=96)
        self.assertIn("5-hour", self.tool().stdout)
        time.sleep(0.05)
        self.write_cache(1, seven=96)
        self.assertEqual(self.tool().stdout, "", "the 5-hour limit was reset early")
        self.e.hook("StopFailure", {"error": "rate_limit", "last_assistant_message": "limit reached|%d" % (time.time() + 900)})
        time.sleep(0.05)
        self.write_cache(2, seven=96)
        self.assertIn("deny", self.tool().stdout, "this one still holds, whatever it is")

    def test_waiting_for_another_try_needs_no_usage(self):
        self.pause_at(96)
        self.e.set_resume_in_past()
        self.assertEqual(self.e.finish(self.e.waiter()).returncode, 2)
        self.write_cache(96, age=1000)
        self.fake_claude("sys.exit(1)")
        self.still_waits(self.e.waiter("StopFailure", error="server_error"))
        self.assertEqual(self.call_count(), 0)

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
    def test_iso_time(self):
        self.assertEqual(cc._iso_to_epoch("2026-12-23T22:17:03.5Z"), 1798064223.5)
        self.assertEqual(cc._iso_to_epoch("2026-12-23T23:17:03+01:00"), 1798064223)
        self.assertIsNone(cc._iso_to_epoch("soon"))

    def test_parse_date_and_time(self):
        import cc_common as cc
        now = time.mktime((2026, 12, 16, 22, 42, 0, 0, 0, -1))
        t = time.localtime(cc.parse_reset_time("weekly limit \u00b7 resets Dec 18, 7pm (America/Vancouver)", now))
        self.assertEqual((t.tm_mon, t.tm_mday, t.tm_hour), (12, 18, 19))
        t = time.localtime(cc.parse_reset_time("resets Jan 2, 1:30am", now))
        self.assertEqual((t.tm_year, t.tm_mon, t.tm_mday, t.tm_min), (2027, 1, 2, 30))

    def test_time_that_has_just_passed(self):
        # The message gives no seconds, and this computer's clock can be ahead.
        now = time.mktime((2026, 12, 16, 15, 53, 20, 0, 0, -1))
        for text in ("resets 3:53pm (America/Vancouver)", "resets Dec 16, 3:45pm", "limit reached|%d" % (now - 2)):
            self.assertEqual(cc.parse_reset_time(text, now), now + 60, text)
        self.assertGreater(cc.parse_reset_time("resets 3:40pm", now), now + 23 * 3600, "tomorrow")
        midnight = time.mktime((2026, 12, 16, 0, 0, 30, 0, 0, -1))
        self.assertEqual(cc.parse_reset_time("resets 11:59pm", midnight), midnight + 60, "that was yesterday")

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


class LockTests(unittest.TestCase):
    def setUp(self):
        self.e = Env()

    def tearDown(self):
        self.e.cleanup()

    @unittest.skipUnless(os.name == "nt", "only Windows does this")
    def test_lock_that_is_refused_once_is_still_waited_for(self):
        # Windows refuses the file for a moment while its holder deletes it.
        start, refused, real = time.time(), [], os.open

        def open_(*args):
            if time.time() > start + 0.7 and not refused:
                refused.append(1)
                raise PermissionError
            return real(*args)
        with cc.Lock(), mock.patch.object(cc.os, "open", open_), cc.Lock(timeout=1.2) as second:
            self.assertFalse(second.held)
            self.assertGreater(time.time() - start, 1.1)

    def test_lock_that_a_killed_hook_left_behind_is_broken_in_time(self):
        with open(cc.path("pause.lock"), "w"):
            pass
        os.utime(cc.path("pause.lock"), (time.time() - 3.5,) * 2)
        start = time.time()
        with cc.Lock() as lock:
            self.assertTrue(lock.held)
        self.assertLess(time.time() - start, 1, "before the others give up waiting")


if __name__ == "__main__":
    unittest.main()
