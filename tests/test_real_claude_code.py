#!/usr/bin/env python3
"""Pause and resume inside the real Claude Code, run the way the VS Code extension runs it.

The Messages API is replaced by a small local server, so this needs no login,
costs nothing and leaves your own Claude Code settings alone. Skipped if Claude
Code isn't installed.

    python3 tests/test_real_claude_code.py -v
    CLAUDE_BIN=/path/to/claude python3 tests/test_real_claude_code.py -v
"""

import glob
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN = os.path.join(ROOT, "plugins", "continuous-claude")
SCRIPTS = os.path.join(PLUGIN, "scripts")
KEY = "sk-ant-not-a-real-key-local-test-only"
WOKEN = "so tool calls work again"  # only the wake-up message says this
DENIED = "Start the reply with the line"  # only the checkpoint request says this


def find_claude():
    if os.environ.get("CLAUDE_BIN"):
        return os.environ["CLAUDE_BIN"]
    found = glob.glob(os.path.expanduser(
        "~/.vscode/extensions/anthropic.claude-code-*/resources/native-binary/claude*"))
    return max(found, key=os.path.getmtime) if found else shutil.which("claude")


CLAUDE = find_claude()


def recent():
    """Whether this version shows a hook's messages to the user outside the terminal, runs the
    hooks for what is typed while a tool runs, and goes on with a turn that a reload cut off."""
    out = subprocess.run([CLAUDE, "--version"], stdout=subprocess.PIPE).stdout.decode()
    return [int(n) for n in out.split()[0].split(".")] >= [2, 1, 351]


def text(t):
    return {"type": "text", "text": t}


def tool(name, **inp):
    return {"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex[:20], "name": name, "input": inp}


def bash(command, **more):
    return tool("Bash", command=command, description="test", **more)


def flat(content):
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text") or flat(b.get("content") or "") for b in content or [])


class FakeAPI:
    """Answers each request with `reply(new_text, request)`: content blocks, or an int for an error."""

    def __init__(self, reply, at_first=None):
        self.seen = []  # (time, text since the last reply) of each main conversation request
        api = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def answer(self, status, body, kind="application/json"):
                self.send_response(status)
                self.send_header("content-type", kind)
                self.send_header("content-length", str(len(body)))
                self.send_header("x-should-retry", "false")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.answer(404, b"{}")

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                if not self.path.startswith("/v1/messages") or "count_tokens" in self.path:
                    return self.answer(200, b'{"input_tokens": 1}')
                req = json.loads(body.decode("utf-8"))
                new = []
                for m in reversed(req["messages"]):
                    if m["role"] == "assistant":
                        break
                    new.insert(0, flat(m["content"]))
                new = "\n".join(new)
                if any(t.get("name") == "Bash" for t in req.get("tools") or []):
                    if at_first and not api.seen:
                        at_first()
                    api.seen.append((time.time(), new))
                    out = reply(new, req)
                else:
                    out = [text("a title")]
                if isinstance(out, int):
                    kind, message = (("rate_limit_error", "You've hit your limit") if out == 429
                                     else ("api_error", "Internal server error"))
                    return self.answer(out, json.dumps({"type": "error", "error": {
                        "type": kind, "message": message}}).encode())
                self.answer(200, api.stream(req, out).encode("utf-8"), "text/event-stream")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *args: None  # Claude Code drops connections when it exits
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.server.server_port

    @staticmethod
    def stream(req, blocks):
        stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        usage = {"input_tokens": 1, "output_tokens": 1}
        events = [("message_start", {"message": {
            "id": "msg_" + uuid.uuid4().hex[:20], "type": "message", "role": "assistant", "content": [],
            "model": req.get("model"), "stop_reason": None, "stop_sequence": None, "usage": usage}})]
        for i, b in enumerate(blocks):
            if b["type"] == "text":
                start, delta = text(""), {"type": "text_delta", "text": b["text"]}
            else:
                start = dict(b, input={})
                delta = {"type": "input_json_delta", "partial_json": json.dumps(b["input"])}
            events += [("content_block_start", {"index": i, "content_block": start}),
                       ("content_block_delta", {"index": i, "delta": delta}),
                       ("content_block_stop", {"index": i})]
        events += [("message_delta", {"delta": {"stop_reason": stop, "stop_sequence": None}, "usage": usage}),
                   ("message_stop", {})]
        return "".join("event: %s\ndata: %s\n\n" % (n, json.dumps(dict(d, type=n))) for n, d in events)


@unittest.skipUnless(CLAUDE, "Claude Code isn't installed")
class RealClaudeCodeTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="cc-real-")
        self.state = os.path.join(self.home, "state")
        self.project = os.path.join(self.home, "project")
        config = os.path.join(self.home, "config")
        for d in (self.state, self.project, config):
            os.makedirs(d)
        self.claude_state = os.path.join(config, ".claude.json")
        with open(self.claude_state, "w") as f:
            json.dump({"hasCompletedOnboarding": True,
                       "customApiKeyResponses": {"approved": [KEY[-20:]], "rejected": []}}, f)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.upper().startswith(("CLAUDE", "ANTHROPIC", "CONTINUOUS_CLAUDE"))}
        self.env.update(
            CLAUDE_CONFIG_DIR=config, ANTHROPIC_API_KEY=KEY, CLAUDE_CODE_ENTRYPOINT="claude-vscode",
            CLAUDE_CODE_MAX_RETRIES="0", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            DISABLE_AUTOUPDATER="1", NO_PROXY="127.0.0.1", CONTINUOUS_CLAUDE_HOME=self.state,
            CONTINUOUS_CLAUDE_POLL="0.5", CONTINUOUS_CLAUDE_RESUME_BUFFER_SECONDS="1",
            CONTINUOUS_CLAUDE_OPEN_DELAY="1", CONTINUOUS_CLAUDE_RETRY_MINUTES="0.03,0.03")
        self.running, self.at_first = [], None

    def tearDown(self):
        for p in self.running:
            self.kill(p)
        time.sleep(0.5)
        log = self.events()
        shutil.rmtree(self.home, ignore_errors=True)
        self.assertNotIn("ERROR in", log)

    # -- helpers -------------------------------------------------------------

    def open(self, reply=None, resume=None):
        """Open a session window. With `resume`, reopen that session."""
        if reply:
            self.api = FakeAPI(reply, self.at_first)
            self.env["ANTHROPIC_BASE_URL"] = self.api.url
        argv = [CLAUDE, "--output-format", "stream-json", "--input-format", "stream-json", "--verbose",
                "--permission-prompt-tool", "stdio", "--permission-mode", "bypassPermissions",
                "--allow-dangerously-skip-permissions", "--include-partial-messages",
                "--plugin-dir", PLUGIN] + (["--resume=" + resume] if resume else [])
        p = subprocess.Popen(argv, cwd=self.project, env=self.env, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        p.session, p.notices = resume, []
        self.running.append(p)

        def read():
            for line in p.stdout:
                try:
                    message = json.loads(line.decode("utf-8"))
                except ValueError:
                    continue
                p.session = message.get("session_id") or p.session
                if message.get("subtype") == "informational":
                    p.notices.append(message.get("content"))
        threading.Thread(target=read, daemon=True).start()
        self.send(p, {"type": "control_request", "request_id": "1", "request": {"subtype": "initialize"}})
        return p

    def send(self, p, message):
        p.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        p.stdin.flush()

    def say(self, p, t):
        self.send(p, {"type": "user", "message": {"role": "user", "content": [text(t)]},
                      "parent_tool_use_id": None, "session_id": p.session or ""})

    def press_esc(self, p):
        self.send(p, {"type": "control_request", "request_id": "2", "request": {"subtype": "interrupt"}})

    def pause(self, minutes):
        subprocess.run([sys.executable, os.path.join(SCRIPTS, "ccctl.py"), "pause", "--minutes", str(minutes)],
                       env=self.env, stdout=subprocess.DEVNULL)

    def reload_window(self, p):
        """What the VS Code extension does during a turn when its window is reloaded. Returns the new process."""
        self.send(p, {"type": "control_request", "request_id": "2",
                      "request": {"subtype": "end_session", "reason": "host_closing"}})
        p.stdin.close()
        try:
            p.wait(4)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(10)
        self.env.update(CLAUDE_CODE_RESUME_INTERRUPTED_TURN="1", CLAUDE_CODE_RESUME_INTERRUPTED_TURN_MAX_AGE_MS="3600000")
        return self.open(resume=p.session)

    def close_tab(self, p):
        """What the VS Code extension does when a tab is closed."""
        p.stdin.close()
        time.sleep(2)
        p.terminate()
        p.wait(10)

    def kill(self, p):
        """End Claude Code and everything it started, as a shutdown of the computer does."""
        if p.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
            else:
                p.kill()
            p.wait(10)

    def usage(self, percent, resets_in):
        with open(os.path.join(self.state, "usage.json"), "w") as f:
            json.dump({"updated_at": time.time(), "rate_limits": {"five_hour": {
                "used_percentage": percent, "resets_at": time.time() + resets_in}}}, f)

    def usage_from_first_request(self, percent, resets_in):
        """Like `usage`, but the time runs only once Claude Code is up. Its very first start can take long."""
        self.at_first = lambda: self.usage(percent, resets_in)

    def cached_usage(self, percent, age=0):
        """What Claude Code stores about the usage of someone with a subscription."""
        with open(self.claude_state, encoding="utf-8") as f:
            state = json.load(f)
        state["oauthAccount"] = {"accountUuid": "test"}
        state["cachedUsageUtilization"] = {
            "fetchedAtMs": (time.time() - age) * 1000, "accountUuid": "test", "utilization": {
                "five_hour": {"utilization": percent, "resets_at": time.strftime(
                    "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 3600))}}}
        with open(self.claude_state, "w", encoding="utf-8") as f:
            json.dump(state, f)

    def session(self, p):
        try:
            with open(os.path.join(self.state, "pause.json"), encoding="utf-8") as f:
                return json.load(f)["sessions"].get(p.session) or {}
        except (OSError, ValueError):
            return {}

    def wait_for(self, what, condition, seconds=25):
        end = time.time() + seconds
        while time.time() < end:
            if condition():
                return
            time.sleep(0.1)
        self.fail("timed out waiting for: %s\nrequests:\n%s\nevents.log:\n%s" % (
            what, "\n".join("  " + ascii(t[-300:]) for _, t in self.api.seen), self.events()))

    def events(self):
        try:
            with open(os.path.join(self.state, "events.log"), encoding="utf-8") as f:
                return f.read()
        except OSError:
            return "(none)"

    def got(self, needle):
        return [t for _, t in self.api.seen if needle in t]

    CHECKPOINT = "CONTINUOUS-CLAUDE CHECKPOINT\nGoal: the \u201cfinal\u201d cut \U0001F3AC \u09ac\u09be\u0982\u09b2\u09be"

    def resumed(self):
        return os.path.exists(os.path.join(self.project, "resumed.txt"))

    def worker(self, new, req):
        """Tries a tool, checkpoints when it is denied, and goes on when woken."""
        if WOKEN in new:
            return [bash("echo resumed > resumed.txt")]
        if DENIED in new:
            return [text(self.CHECKPOINT)]
        if "begin" in new:
            return [bash("echo first > first.txt")]
        return [text("done")]

    # -- tests ---------------------------------------------------------------

    def test_threshold_pause_resumes_by_itself(self):
        self.env["CLAUDE_CODE_HOST_STARTED_AHEAD"] = "1"  # as for most new chats in VS Code
        self.usage_from_first_request(96, resets_in=7)
        p = self.open(self.worker)
        self.say(p, "begin")
        self.wait_for("the checkpoint", lambda: self.session(p).get("checkpoint_saved"))
        self.wait_for("work to go on", self.resumed)
        self.assertFalse(os.path.exists(os.path.join(self.project, "first.txt")), "denied while paused")
        self.assertIn(self.CHECKPOINT, self.got(WOKEN)[0])
        time.sleep(2)
        self.assertEqual(len(self.got("Goal: the")), 1, "woken once")

    def test_typing_resumes_at_once(self):
        self.usage(96, resets_in=3600)
        p = self.open(self.worker)
        self.say(p, "begin")
        self.wait_for("the checkpoint", lambda: self.session(p).get("checkpoint_saved"))
        self.say(p, "Resume")
        self.wait_for("work to go on", self.resumed)
        self.assertEqual(len(self.got("Resume")), 1)
        self.assertIn(self.CHECKPOINT, self.got("Resume")[0])
        if recent():
            self.assertIn("this session goes on", "\n".join(p.notices))
        self.say(p, "begin")
        self.wait_for("more work", lambda: os.path.exists(os.path.join(self.project, "first.txt")))
        time.sleep(2)
        self.assertEqual(len(self.got("Goal: the")), 1, "told once")

    def test_typing_reaches_a_session_that_waits_for_a_subagent(self):
        self.env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"  # so that Claude waits for it

        def reply(new, req):
            if "SUBTASK" in flat(req["messages"][0]["content"]):
                if "from-subagent" in new:
                    return [text("SUBAGENT RESULT")]
                self.usage(96, resets_in=3600)
                return [bash("echo from-subagent")]
            if "begin" in new:
                return [tool("Agent", description="part", prompt="SUBTASK", subagent_type="general-purpose")]
            return [text("ok")]
        p = self.open(reply)
        self.say(p, "begin")
        self.wait_for("the subagent to stand still", lambda: self.session(p).get("agents"))
        time.sleep(1)
        self.assertFalse(self.got("SUBAGENT RESULT"))
        self.say(p, "Resume")
        self.wait_for("the subagent's result", lambda: self.got("SUBAGENT RESULT"))
        self.wait_for("the message", lambda: self.got("Resume"))

    def test_message_typed_before_the_pause_does_not_end_it(self):
        def reply(new, req):
            if "begin" in new and DENIED not in new:  # the first command may run even now
                return [bash("sleep 1.5; echo ccctl.py"), bash("echo b")]
            return self.worker(new, req)
        self.usage(96, resets_in=3600)
        p = self.open(reply)
        self.say(p, "begin")
        self.wait_for("the pause", lambda: self.session(p).get("denied_at"))
        self.say(p, "also fix the header")
        self.wait_for("the checkpoint", lambda: self.session(p).get("checkpoint_saved"))
        self.assertIn("also fix the header", self.got(DENIED)[0])
        if recent():
            self.assertIn("before the pause began", self.got(DENIED)[0])
        time.sleep(4)
        self.assertEqual(self.session(p).get("state"), "paused")
        self.say(p, "go on")
        self.wait_for("work to go on", self.resumed)

    def test_message_typed_before_another_session_pauses_does_not_end_the_pause(self):
        if not recent():
            self.skipTest("no hook runs for the message")
        p = self.open(lambda new, req: [bash("sleep 6")] if "begin" in new else self.worker(new, req))
        self.say(p, "begin")
        self.wait_for("the first request", lambda: self.api.seen)
        time.sleep(1)
        self.say(p, "also fix the header")
        time.sleep(1)
        self.pause(0.25)
        self.wait_for("the message", lambda: self.got("also fix the header"))
        self.assertIn("before the pause began", self.got("also fix the header")[0])
        self.assertEqual(self.session(p).get("state"), "paused")
        self.wait_for("work to go on", self.resumed)

    def test_reload_during_a_turn_does_not_end_the_pause(self):
        if not recent():
            self.skipTest("the turn isn't continued")
        p = self.open(lambda new, req: [bash("sleep 20")] if "begin" in new else self.worker(new, req))
        self.say(p, "begin")
        self.wait_for("the first request", lambda: self.api.seen)
        time.sleep(2)
        self.pause(0.25)
        self.reload_window(p)  # Claude Code then sends "Continue from where you left off."
        self.wait_for("the prompt to be blocked", lambda: self.session(p).get("task"))
        self.assertEqual(self.got("left off"), [])
        self.wait_for("work to go on", self.resumed)
        self.assertIn("Continue the paused task", self.got(WOKEN)[0])

    def test_task_that_the_user_stopped_does_not_go_on_but_hears_what_arrived(self):
        def reply(new, req):
            if WOKEN in new:
                return [text("ok")]
            if "begin" in new and "running in background" not in new:
                return [bash("sleep 6; echo x", run_in_background=True)]
            if "running in background" in new and DENIED not in new:
                self.usage(96, resets_in=12)
                return [bash("echo first > first.txt")]
            time.sleep(6)  # the user presses Esc before the checkpoint is written
            return self.worker(new, req)
        p = self.open(reply)
        self.say(p, "begin")
        self.wait_for("the checkpoint request", lambda: self.got(DENIED))
        time.sleep(1)
        self.press_esc(p)
        self.wait_for("the notification to be kept", lambda: self.session(p).get("notes"))
        self.wait_for("the notification", lambda: self.got(WOKEN))
        self.assertIn("Status: completed", self.got(WOKEN)[0])
        self.assertNotIn("Continue the paused task", self.got(WOKEN)[0])

    def test_typing_at_the_hard_limit_tries_again_and_then_waits(self):
        self.env["CONTINUOUS_CLAUDE_UNKNOWN_RESET_RETRY_MINUTES"] = "0.2"
        limit = [True]
        p = self.open(lambda new, req: 429 if limit else self.worker(new, req))
        self.say(p, "begin")
        self.wait_for("the pause", lambda: self.session(p).get("state") == "paused")
        tries = len(self.api.seen)
        self.say(p, "go on")
        self.wait_for("another try", lambda: len(self.api.seen) > tries)
        self.wait_for("the pause", lambda: self.session(p).get("state") == "paused")
        limit.clear()
        self.assertFalse(self.resumed())
        self.wait_for("work to go on", self.resumed)

    def test_limit_that_is_reset_early_resumes_the_session(self):
        # The user has bought a reset or changed their plan, for example.
        self.cached_usage(96)
        p = self.open(self.worker)
        self.say(p, "begin")
        self.wait_for("the checkpoint", lambda: self.session(p).get("checkpoint_saved"))
        time.sleep(3)
        self.assertFalse(self.resumed())
        self.cached_usage(1)
        self.wait_for("work to go on", self.resumed)
        self.assertIn("the usage limit has reset", self.got(WOKEN)[0])

    def test_slow_usage_check_counts_for_the_next_tool_call(self):
        # It goes on after its hook has ended, and Claude Code must not end it.
        started = os.path.join(self.home, "started")
        checker = os.path.join(self.home, "checker" + (".cmd" if os.name == "nt" else ""))
        with open(checker, "w") as f:
            f.write("@echo x> \"%s\"\n" % started if os.name == "nt" else "#!/bin/sh\necho x > \"%s\"\n" % started)
        os.chmod(checker, 0o755)
        self.env.update(CONTINUOUS_CLAUDE_BIN=checker, CONTINUOUS_CLAUDE_REFRESH_TIMEOUT="0.01")
        self.cached_usage(40, age=600)

        def reply(new, req):
            if DENIED in new:
                return [text(self.CHECKPOINT)]
            if "begin" in new:
                return [bash("sleep 4")]
            return [bash("echo resumed > resumed.txt")]
        p = self.open(reply)
        self.say(p, "begin")
        self.wait_for("the check", lambda: os.path.exists(started))
        self.cached_usage(96)
        self.wait_for("the checkpoint", lambda: self.session(p).get("checkpoint_saved"))
        self.assertFalse(self.resumed(), "the second call was denied")

    def test_hard_limit_resumes_by_itself(self):
        self.env["CONTINUOUS_CLAUDE_UNKNOWN_RESET_RETRY_MINUTES"] = "0.08"
        p = self.open(lambda new, req: 429 if "begin" in new and WOKEN not in new
                      else self.worker(new, req))
        self.say(p, "begin")
        self.wait_for("work to go on", self.resumed)
        self.assertIn("continue from the last step", self.got(WOKEN)[0])

    def test_failed_checkpoint_reply_does_not_leave_the_session_asleep(self):
        self.usage_from_first_request(96, resets_in=7)
        p = self.open(lambda new, req: 500 if DENIED in new and WOKEN not in new else self.worker(new, req))
        self.say(p, "begin")
        self.wait_for("work to go on", self.resumed)

    def test_wake_that_ends_in_an_api_error_is_tried_again(self):
        self.usage_from_first_request(96, resets_in=7)
        p = self.open(lambda new, req: 500 if WOKEN in new and len(self.got(WOKEN)) < 3 else self.worker(new, req))
        self.say(p, "begin")
        self.wait_for("work to go on", self.resumed)
        self.assertEqual(len(self.got(WOKEN)), 3)

    def test_stop_hook_that_loops_is_quiet_during_the_pause(self):
        loop = os.path.join(self.home, "loop.py")
        with open(loop, "w") as f:
            f.write("import json, os\nif not os.path.exists(%r):\n    print(json.dumps("
                    "{'decision': 'block', 'reason': 'LOOP: keep working'}))\n"
                    % os.path.join(self.project, "resumed.txt"))
        with open(os.path.join(self.env["CLAUDE_CONFIG_DIR"], "settings.json"), "w") as f:
            json.dump({"hooks": {"Stop": [{"hooks": [
                {"type": "command", "command": "python3", "args": [loop]}]}]}}, f)
        self.usage_from_first_request(96, resets_in=10)
        p = self.open(self.worker)
        self.say(p, "begin")
        self.wait_for("work to go on", self.resumed)
        self.assertLess(len([t for t in self.got("LOOP") if WOKEN not in t]), 4)

    def test_run_started_during_a_pause_waits_and_then_works(self):
        self.usage_from_first_request(96, resets_in=8)
        self.api = FakeAPI(self.worker, self.at_first)
        p = subprocess.run([CLAUDE, "-p", "begin", "--permission-mode", "bypassPermissions",
                            "--allow-dangerously-skip-permissions", "--plugin-dir", PLUGIN],
                           cwd=self.project, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=60,
                           env=dict({k: v for k, v in self.env.items() if k != "CLAUDE_CODE_ENTRYPOINT"},
                                    ANTHROPIC_BASE_URL=self.api.url))
        self.assertEqual(p.returncode, 0)
        self.assertTrue(self.resumed(), p.stdout)

    def test_subagent_stands_still_and_then_finishes(self):
        started = []

        def reply(new, req):
            if "SUBTASK" in flat(req["messages"][0]["content"]):
                if "from-subagent" in new:
                    return [text("SUBAGENT RESULT")]
                started.append(1)
                self.usage(96, resets_in=6)
                return [bash("echo from-subagent")]
            if "begin" in new:
                return [tool("Agent", description="part", prompt="SUBTASK", subagent_type="general-purpose")]
            return [text("ok")]
        p = self.open(reply)
        begun = time.time()
        self.say(p, "begin")
        self.wait_for("the subagent's result", lambda: self.got("SUBAGENT RESULT"))
        self.assertGreater(time.time() - begun, 6, "held until the reset")
        self.assertEqual(len(started), 1, "not started over")

    def test_background_task_that_ends_during_the_pause_is_reported(self):
        p = self.open(lambda new, req: [bash("sleep 4; echo x", run_in_background=True)]
                      if "begin" in new and "running in background" not in new else [text("ok")])
        self.say(p, "begin")
        self.wait_for("the task to start", lambda: self.got("running in background"))
        self.pause(0.17)
        self.wait_for("the notification to be kept", lambda: self.session(p).get("notes"))
        self.wait_for("the wake-up", lambda: self.got(WOKEN))
        self.assertIn("Status: completed", self.got(WOKEN)[0])

    def test_reopened_window_resumes_by_itself(self):
        self.usage_from_first_request(96, resets_in=14)
        p = self.open(self.worker)
        self.say(p, "begin")
        self.wait_for("the checkpoint", lambda: self.session(p).get("checkpoint_saved"))
        p.kill()  # what Windows does when VS Code closes or reloads: the hooks live on
        p.wait(10)
        again = self.open(resume=p.session)
        self.wait_for("work to go on", self.resumed)
        self.assertIsNone(again.poll())

    def test_window_opened_after_the_reset_resumes_by_itself(self):
        def reply(new, req):
            if "begin" in new and "running in background" not in new:
                return [bash("sleep 5; echo x", run_in_background=True)]
            if "running in background" in new and DENIED not in new:
                self.usage(96, resets_in=8)
                return [bash("echo first > first.txt")]
            return self.worker(new, req)
        p = self.open(reply)
        self.say(p, "begin")
        self.wait_for("the checkpoint", lambda: self.session(p).get("checkpoint_saved"))
        self.wait_for("the notification to be kept", lambda: self.session(p).get("notes"))
        self.kill(p)
        time.sleep(9)
        self.assertEqual(self.got(WOKEN), [])
        self.open(resume=p.session)
        self.wait_for("work to go on", self.resumed)
        self.assertIn("Status: completed", self.got(WOKEN)[0])

    def test_process_left_behind_by_an_old_window_does_not_use_up_the_wake(self):
        # Some programs leave Claude Code running without input when they end.
        self.usage_from_first_request(96, resets_in=12)
        p = self.open(self.worker)
        self.say(p, "begin")
        self.wait_for("the checkpoint", lambda: self.session(p).get("checkpoint_saved"))
        p.stdin.close()
        self.open(resume=p.session)
        self.wait_for("work to go on", self.resumed)
        self.assertEqual(len(self.got("Goal: the")), 1, "woken once")

    def test_window_prepared_but_never_used_does_not_use_up_the_wake(self):
        # VS Code can start a session before its tab is used, and drops it after two
        # minutes. Claude Code starts no turn in it until something is typed.
        self.usage_from_first_request(96, resets_in=5)
        p = self.open(self.worker)
        self.say(p, "begin")
        self.wait_for("the checkpoint", lambda: self.session(p).get("checkpoint_saved"))
        self.kill(p)
        self.env["CLAUDE_CODE_HOST_STARTED_AHEAD"] = "1"
        prepared = self.open(resume=p.session)
        self.wait_for("the wake-up", lambda: self.session(p).get("state") == "resumed")
        time.sleep(1)
        self.close_tab(prepared)
        del self.env["CLAUDE_CODE_HOST_STARTED_AHEAD"]
        self.open(resume=p.session)
        self.wait_for("work to go on", self.resumed)

    def test_window_closed_on_a_held_subagent_resumes_when_reopened(self):
        def reply(new, req):
            if "SUBTASK" in flat(req["messages"][0]["content"]):
                self.usage(96, resets_in=14)
                return [bash("echo from-subagent")]
            if "begin" in new:
                return [tool("Agent", description="part", prompt="SUBTASK", subagent_type="general-purpose")]
            return self.worker(new, req)
        p = self.open(reply)
        self.say(p, "begin")
        self.wait_for("the subagent to be held", lambda: self.session(p).get("agents"))
        p.kill()
        p.wait(10)
        self.open(resume=p.session)
        self.wait_for("work to go on", self.resumed)
        self.assertIn("still working when this session was closed: 1.", self.got(WOKEN)[0])

    def test_closed_window_stays_paused(self):
        for close in (self.close_tab, self.kill):
            self.usage_from_first_request(96, resets_in=7)
            p = self.open(self.worker)
            self.say(p, "begin")
            self.wait_for("the checkpoint", lambda: self.session(p).get("checkpoint_saved"))
            close(p)
            time.sleep(9)
            self.assertEqual(self.session(p).get("state"), "paused")
            self.assertEqual(self.got(WOKEN), [])


if __name__ == "__main__":
    unittest.main()
