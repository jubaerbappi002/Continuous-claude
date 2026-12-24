#!/usr/bin/env python3
"""Continuous Claude hook entry point.

Usage (from hooks/hooks.json):  hook.py <event>
Events: pretooluse, stop, stopfailure, sessionstart, sessionend, userpromptsubmit
`wait` runs beside some of them in the background until the pause ends, then
wakes the session.

Every handler fails open: if anything unexpected happens, the hook exits 0
with no output so Claude Code carries on normally.
"""

import json
import os
import re
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cc_common as cc  # noqa: E402

# The VS Code extension can put the open file or the selected text, in tags, before
# what was typed, so the command isn't always at the start.
PLUGIN_COMMAND = re.compile(r"(?:\A|</[\w-]+>)\s*/continuous-claude\b")
# What a /loop without a prompt of its own sends each time.
LOOP = re.compile(r"# (Autonomous loop (check|tick)|/loop tick)\b")
# What Claude Code itself sends when a session is opened again whose turn was cut off, for
# example because the VS Code window was reloaded.
CUT_OFF = re.compile(r"(Claude Code restarted in the middle of your last turn\. )?Continue from where you left off\.")
# At the hard limit, Claude Code itself can wait, too, in a terminal. It sends this 60 to 90
# seconds after the reset.
HAS_RESET = re.compile(r"Your claude\.ai usage limit has reset\..*", re.DOTALL)
RESUME = re.compile(r"(please )?(resume|continue|go on|go ahead|carry on|proceed)( now| please)?[.!]*$", re.IGNORECASE)
# What was typed before a tool call was denied arrives with the denial. Nobody
# reads that and answers it in this many seconds.
REACTION_SECONDS = 3
# Longer than checking the usage ever takes.
GIVE_UP_SECONDS = float(os.environ.get("CONTINUOUS_CLAUDE_GIVE_UP") or 25)
# The names that Claude Code's messages have for the limits of the plan. A limit with any
# other name, such as that of a model, doesn't concern sessions that don't use it.
PLAN_LIMITS = {"5-hour": "five_hour", "session": "five_hour", "weekly": "seven_day", "usage": None}
# These come with the same error, but have nothing to do with the usage.
NOT_THE_PLAN = re.compile(r"not your usage limit|\(429\)|spend limit|monthly", re.IGNORECASE)
# A session that is opened after the reset continues after this many seconds.
OPEN_DELAY = float(os.environ.get("CONTINUOUS_CLAUDE_OPEN_DELAY") or 5)


def emit(obj):
    sys.stdout.write(json.dumps(obj))
    sys.stdout.flush()


def this_claude():
    return cc.Process(cc.my_claude() or os.getppid())


def deny(reason):
    emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                 "permissionDecisionReason": reason}})


def session_fields(inp):
    """What it takes to reopen this session."""
    return {
        # Claude can move to another folder, but the session belongs to this one.
        "cwd": os.environ.get("CLAUDE_PROJECT_DIR") or inp.get("cwd"),
        "transcript_path": inp.get("transcript_path"),
    }


def describe_pause(pause, now=None):
    now = now or time.time()
    window = cc.WINDOW_NAMES.get(pause.get("window"), pause.get("window") or "")
    if pause.get("reason") == "threshold" and pause.get("used_percentage") is not None:
        why = "your %s usage is at %.0f%%" % (window, float(pause["used_percentage"]))
    elif pause.get("reason") == "hard_limit":
        why = "the usage limit was reached" if pause.get("reset_known") else "a limit was reached"
    else:
        why = "it was paused by hand"
    if pause.get("reason") == "manual":
        when = "The pause ends %s (in %s)." % (cc.fmt_time(pause.get("resume_at")),
                                               cc.fmt_delta(float(pause["resume_at"]) - now))
    elif pause.get("reset_known"):
        when = "It resets %s (in %s)." % (cc.fmt_time(pause.get("resets_at")),
                                         cc.fmt_delta(float(pause["resets_at"]) - now))
    else:
        when = "The reset time isn't known; Continuous Claude will try again %s." % (
            cc.fmt_time(pause.get("resume_at")))
    return why, when


def checkpoint_request(pause, cfg):
    why, when = describe_pause(pause)
    return (
        "Continuous Claude paused this session because %s (pause threshold %.0f%%). %s "
        "No more tool calls will run until then, unless the user writes something first. Reply now "
        "with a short checkpoint so the "
        "work can resume after the reset, then end your turn. This session is woken up by itself "
        "after the reset, so don't wait, poll or schedule anything. Subagents that are still "
        "running stand still until then and continue by themselves. Start the reply with the line "
        "'%s' and include these sections: Goal, Done so far, In progress (exact state of any "
        "half-finished edit), Next steps (in order), Files touched, Open questions. "
        "Keep it under 300 words."
        % (why, cfg["threshold"], when, cc.CHECKPOINT_MARKER)
    )


def guess_reset_from_snapshot(cfg, now):
    snap = cc.current_usage() or {}
    best = None
    for name in cfg["windows"]:
        w = (snap.get("rate_limits") or {}).get(name) or {}
        try:
            used = float(w.get("used_percentage"))
            resets = float(w.get("resets_at"))
        except (TypeError, ValueError):
            continue
        if resets > now and used >= min(cfg["threshold"], 90.0):
            if best is None or (used, resets) > (best[2], best[1]):
                best = (name, resets, used)
    return best


# --------------------------------------------------------------------------

def current_pause(sid, cfg, max_age=cc.REFRESH_SECONDS):
    """The active pause for this session, starting one if usage has reached the threshold."""
    # The timeout of this hook allows for holding a subagent for days, so
    # Claude Code won't end it if it gets stuck here. Let the tool call through.
    give_up = threading.Timer(GIVE_UP_SECONDS, os._exit, (0,))
    give_up.daemon = True
    give_up.start()
    try:
        cc.look_at_usage(cfg, sid, max_age)
        pause, now = cc.pause_for(sid, cc.load_pause()), time.time()
        if cc.pause_active(pause, now):
            return pause
        hits = cc.limits_reached(sid, cfg, now)
        if not hits:
            return None
        known = [h["resets_at"] for h in hits if h["resets_at"]]
        worst = max(hits, key=lambda h: (h["resets_at"] or 0))
        return cc.start_or_extend_pause(
            "threshold", max(known) if known else None, cfg,
            window=worst["window"], used=worst["used_percentage"], now=now, session_id=sid)
    finally:
        give_up.cancel()


def typed_meanwhile(queue, pause, inp):
    """Whether something waits that the user typed during the pause.

    What is delivered at once is no concern of this, because `userpromptsubmit` runs for it.
    """
    now = time.time()
    return not sent_by_a_program() and any(
        float(pause.get("paused_at") or now) < when < now - 1 and from_user(text.strip(), inp)
        for when, text in queue.read())


def hold_agent(inp, cfg):
    """Keep a subagent's tool call waiting until the pause is over.

    A subagent that is denied its tools ends, and its unfinished work is taken
    for a result. Waiting keeps it alive at no cost.
    """
    sid, agent = inp.get("session_id"), inp.get("agent_id")
    claude, failures = this_claude(), 0
    queue = cc.MessageQueue(inp.get("transcript_path"))
    while True:
        seconds = cc.POLL_SECONDS
        try:
            pause = current_pause(sid, cfg, cc.RECHECK_SECONDS)
            if not pause:
                break
            cc.note_agent(sid, agent, os.getpid(), **session_fields(inp))
            if typed_meanwhile(queue, pause, inp):
                queue.waiting = []
                cc.go_on(sid)
                continue
        except OSError:  # another program has the file open just now
            seconds, failures = 1, failures + 1
            if failures > 60:
                raise
        if not claude.sleep(seconds):
            cc.session_closed(sid)
            return
    cc.note_agent(sid, agent, False)


def on_pretooluse(inp, cfg):
    tool = inp.get("tool_name") or ""
    tool_input = inp.get("tool_input") or {}
    # Let this plugin's own control script run, so /continuous-claude:status
    # and /continuous-claude:resume-now work while paused.
    if tool in ("Bash", "PowerShell") and "ccctl.py" in str(tool_input.get("command") or ""):
        return

    if tool in ("ScheduleWakeup", "CronCreate") and tool_input.get("prompt"):
        cc.note_schedule(tool_input["prompt"])

    sid = inp.get("session_id")
    pause = current_pause(sid, cfg)
    if inp.get("agent_id"):
        if pause:
            hold_agent(inp, cfg)
    elif pause:
        cc.register_session(sid, task=True, **session_fields(inp))
        deny(checkpoint_request(pause, cfg))
    elif cc.more_to_come(cc.session_record(sid)):
        deny("Continuous Claude: this call didn't run. " + cc.MORE)
    else:
        cc.turn_began(sid)


def on_stop(inp, cfg):
    cc.renew_status_line()
    sid, pause = inp.get("session_id"), cc.load_pause()
    rec = cc.session_record(sid, pause)
    pause = cc.pause_for(sid, pause)
    active = cc.pause_active(pause)
    if cc.held_agents(rec):
        cc.forget_stopped_agents(sid)
    if cc.more_to_come(rec):
        if not active:
            emit({"decision": "block", "reason": cc.more_messages(sid)})
            return
        rec = cc.register_session(sid, task=True, **session_fields(inp))  # the rest follows after this pause
    if rec.get("wake"):
        cc.update_session(sid, wake=None)
    if rec.get("state") != "paused" or not rec.get("task"):
        return
    if rec.get("checkpoint_saved"):
        if active and inp.get("stop_hook_active"):
            # Another Stop hook keeps sending Claude back to work.
            emit({"continue": False, "stopReason": "Continuous Claude: paused"})
        return
    msg = inp.get("last_assistant_message") or ""
    if cc.CHECKPOINT_MARKER in msg or inp.get("stop_hook_active"):
        body = msg[msg.index(cc.CHECKPOINT_MARKER):] if cc.CHECKPOINT_MARKER in msg else msg
        header = "<!-- session %s, cwd %s, saved %s -->\n" % (
            sid, inp.get("cwd") or rec.get("cwd"), time.strftime("%Y-%m-%d %H:%M:%S"))
        cc.write_text(cc.checkpoint_path(sid), header + body.strip() + "\n")
        cc.update_session(sid, checkpoint_saved=True)
        cc.log_event("CHECKPOINT session=%s bytes=%d" % (sid, len(body)))
        return
    if active:
        emit({"decision": "block", "reason": checkpoint_request(pause, cfg)})


def on_stopfailure(inp, cfg):
    if (inp.get("error") or "") != "rate_limit":
        return
    now = time.time()
    text = " ".join(str(inp.get(k) or "") for k in ("last_assistant_message", "error_details"))
    if "credits required" in text:
        return  # waiting doesn't help
    name = re.search(r"hit your ([\w-]+) limit", text)
    name = name.group(1).lower() if name else "usage"
    of_the_plan = name in PLAN_LIMITS and not NOT_THE_PLAN.search(text)
    resets, window, used = cc.parse_reset_time(text, now), PLAN_LIMITS.get(name, name), None
    if not resets and of_the_plan:
        guess = guess_reset_from_snapshot(cfg, now)
        if guess:
            window, resets, used = guess
    # As long as it isn't certain that a limit holds for the other sessions, they find out themselves.
    sid, only_here = inp.get("session_id"), not (resets and of_the_plan)
    if only_here and inp.get("agent_id"):
        return  # nor is it certain for the session of a subagent, which hears that the subagent failed
    cc.start_or_extend_pause("hard_limit", resets, cfg, window=window, used=used, now=now, session_id=sid,
                             only_here=only_here)
    cc.register_session(sid, **session_fields(inp))
    if not cc.read_checkpoint(sid):
        cc.write_text(cc.checkpoint_path(sid), (
            "%s\n\nThe usage limit stopped this session before a checkpoint was written "
            "(limit message: %s). The conversation history above holds the task; continue "
            "from the last step that was in progress.\n") % (cc.CHECKPOINT_MARKER, text.strip()[:300]))


def on_sessionstart(inp, cfg):
    sid = inp.get("session_id")
    rec = cc.session_opened(sid, inp.get("source"))
    if inp.get("source") == "resume":
        cc.note_opening(sid)
    # `wait` continues the session. Only the watcher starts it with a prompt, so
    # that Claude reads this at once.
    text = rec.get("state") == "resuming" and cc.take_over(sid, "watcher")
    if text:
        emit({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}})


def on_sessionend(inp, cfg):
    # The process can live on with another conversation, which must not be
    # woken with this one's task. Reopening this session continues it, unless
    # it was cleared.
    cc.session_closed(inp.get("session_id"), cleared=inp.get("reason") == "clear")
    if inp.get("reason") not in ("clear", "resume"):  # the process ends, and its schedules with it
        cc.forget_schedules()


def scheduled_prompts(inp):
    """The prompts that Claude scheduled in this session, or that are scheduled in this project."""
    project = os.environ.get("CLAUDE_PROJECT_DIR") or inp.get("cwd") or "."
    saved = cc.read_json(os.path.join(project, ".claude", "scheduled_tasks.json"))
    tasks = saved.get("tasks") if isinstance(saved, dict) else None
    calls = [t for t in tasks or [] if isinstance(t, dict)] + [{"prompt": p} for p in cc.noted_schedules()]
    try:
        with open(inp.get("transcript_path") or "", "rb") as f:
            for line in f:
                if b'"ScheduleWakeup"' in line or b'"CronCreate"' in line:
                    calls += cc.tool_calls(line, ("ScheduleWakeup", "CronCreate"))
    except OSError:
        pass
    return {str(c["prompt"]).strip() for c in calls if c.get("prompt")}  # one that ends a loop has none


def from_user(prompt, inp):
    """Whether the user sent this.

    Background tasks, other agents and schedules send prompts too, and most versions of
    Claude Code don't tell the hook.
    """
    if inp.get("source") in ("loop_wakeup", "schedule_wakeup", "system"):
        return False
    rest = cc.WRAPPED.sub("", prompt).strip()
    if not rest:
        return not prompt  # such as an image alone
    if RESUME.match(rest):
        return True
    return not LOOP.match(rest) and not HAS_RESET.match(rest) and rest not in scheduled_prompts(inp)


def typed_before(pause, inp):
    """Whether the user typed this before the pause began.

    While a tool runs, Claude Code keeps what the user types, and delivers it after that
    within the same turn. Its hook then gets the id of a turn that the transcript knows.
    """
    waiting = [when for when, text in cc.MessageQueue(inp.get("transcript_path")).read()
               if from_user(text.strip(), inp)]
    return bool(waiting and inp.get("prompt_id")) and max(waiting) < float(pause.get("paused_at") or 0) and (
        cc.in_transcript(inp["transcript_path"], inp["prompt_id"]))


def sent_by_a_program():
    """Whether messages come from a program, such as a script that runs `claude -p`."""
    return os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk-")


def going_on(sid, pause):
    """What to tell the user whose message ends the pause for this session."""
    mine = cc.pause_for(sid, pause)
    if mine.get("reason") != "manual" and mine.get("reset_known") and float(mine["resets_at"]) <= time.time():
        return "Continuous Claude: the usage limit has just reset, so this session goes on."
    text = "Continuous Claude: this session goes on, although %s." % describe_pause(mine)[0]
    if mine.get("reason") == "threshold":
        text += " It won't pause for this limit again"
        text += " before the reset %s." % cc.fmt_time(mine["resets_at"]) if mine.get("reset_known") else "."
    elif mine.get("reason") == "hard_limit":
        text += " If the limit still holds, it pauses again"
        text += " until the reset %s." % cc.fmt_time(mine["resets_at"]) if mine.get("reset_known") else "."
    others = sum(1 for s, rec in (pause.get("sessions") or {}).items()
                 if s != sid and rec.get("state") == "paused" and not cc.left_behind(rec)
                 and cc.pause_active(cc.pause_for(s, pause)))
    if others:
        text += " %d other session%s still paused." % (others, " is" if others == 1 else "s are")
    return text


def on_userpromptsubmit(inp, cfg):
    cc.SHARING_TRIES = 150  # 3 seconds, because what the user types counts only now
    pause = cc.load_pause()
    if not pause:
        return
    prompt = (inp.get("prompt") or "").strip()
    sid, out = inp.get("session_id"), {}
    rec, mine, end_pause = cc.session_record(sid, pause), cc.pause_for(sid, pause), None
    has_reset = HAS_RESET.match(prompt)
    if cc.pause_active(mine):
        # With this, Claude Code itself goes on with a task.
        go_on = cc.just_opened(sid) and CUT_OFF.match(prompt) or has_reset
        if PLUGIN_COMMAND.search(prompt):
            return
        if has_reset and mine.get("reason") != "manual" and float(mine.get("resets_at") or 0) < time.time():
            end_pause = "reset"  # it only didn't wait as long as this plugin would have
        elif go_on or not from_user(prompt, inp):
            cc.register_session(sid, **session_fields(inp))
            if go_on:  # the task goes on after the pause
                cc.register_session(sid, task=True, denied_at=0)
            if not go_on or go_on.end() < len(prompt):
                cc.hold_message(sid, prompt)
            sys.stderr.write(
                "Continuous Claude: paused because %s. %s This message is saved and will be passed to "
                "Claude when the session resumes by itself. Type anything to go on now, or run "
                "/continuous-claude:status for details.\n" % describe_pause(mine))
            sys.exit(2)
        elif sent_by_a_program():
            return  # the first tool call is denied, and then it waits for the reset
        elif typed_before(mine, inp) or not rec.get("checkpoint_saved") and (
                time.time() - float(rec.get("denied_at") or 0) < REACTION_SECONDS):
            cc.register_session(sid, task=True, **session_fields(inp))
            emit({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": (
                "Continuous Claude: the user wrote this before the pause began. Don't act on it yet. Put it "
                "into the Next steps of the checkpoint.")}})
            return
        else:
            end_pause, out["systemMessage"] = "by hand", going_on(sid, pause)
    elif rec.get("wake") and from_user(prompt, inp):
        cc.update_session(sid, wake=None)
    text = cc.take_over(sid, "auto" if has_reset else "user-prompt", end_pause)
    if text:
        out["hookSpecificOutput"] = {"hookEventName": "UserPromptSubmit", "additionalContext": text}
    if out:
        emit(out)


def on_wait(inp, cfg):
    """Runs in the background until the pause ends, then wakes the session.

    Claude Code shows the output of an `asyncRewake` hook that exits with code
    2 to Claude, and starts a turn if the session is idle.
    """
    cc.SHARING_TRIES = 500  # nobody waits for this hook, so it can be patient
    sid, event, prompt = inp.get("session_id"), inp.get("hook_event_name"), (inp.get("prompt") or "").strip()
    not_before = registered_by = time.time()
    if event == "SessionStart":
        rec = cc.session_opened(sid, inp.get("source"))
        if rec.get("state") != "paused" or cc.left_behind(rec):
            return
        not_before += OPEN_DELAY  # leave the user a moment to type first
    elif event == "StopFailure" and inp.get("error") != "rate_limit":
        if inp.get("agent_id"):
            return  # only a subagent failed
        cc.wake_failed(sid)
    elif event != "Stop":
        # The hook that registers the session runs at the same time, for up to 10 seconds.
        registered_by += 12
        if event == "UserPromptSubmit":
            ends = float((cc.pause_for(sid, cc.load_pause()) or {}).get("resume_at") or 0)
            # That hook may just have blocked the prompt, even if the pause is over now.
            if ends < not_before - 12 or from_user(prompt, inp) and not CUT_OFF.match(prompt):
                return  # a turn begins, and the hook that runs at its end waits if need be

    claude, waiter, max_age = this_claude(), cc.OnlyWaiter(sid), cc.REFRESH_SECONDS
    if not waiter.acquire(2):
        return
    try:
        while True:
            now = time.time()
            try:
                paused = cc.pause_active(cc.pause_for(sid, cc.load_pause()))
                left = cc.seconds_to_wait(sid)
                if left and paused:
                    cc.look_at_usage(cfg, sid, max_age)
                    left, max_age = cc.seconds_to_wait(sid), cc.RECHECK_SECONDS
                if left is None:
                    if now < registered_by:
                        left = 0.1
                    # `claude -p` doesn't wait long for its subagents, but it does wait for hooks.
                    elif event == "Stop" and paused and cc.waiting_agents(cc.session_record(sid)):
                        left = cc.POLL_SECONDS
                    else:
                        return
                left = max(left, not_before - now)
                if left <= 0:
                    text = cc.take_over(sid, "auto")
                    if text:
                        break
                    left = 0.1
            except OSError as e:  # another program has the file open just now
                cc.log_event("wait: %r" % (e,))
                left = 1
            if not claude.sleep(min(left, cc.POLL_SECONDS)):
                return
    finally:
        waiter.release()
    sys.stderr.buffer.write(text.encode("utf-8", "replace"))
    sys.stderr.flush()
    sys.exit(2)


HANDLERS = {
    "pretooluse": on_pretooluse,
    "stop": on_stop,
    "stopfailure": on_stopfailure,
    "sessionstart": on_sessionstart,
    "sessionend": on_sessionend,
    "userpromptsubmit": on_userpromptsubmit,
    "wait": on_wait,
}


def main():
    event = (sys.argv[1] if len(sys.argv) > 1 else "").lower()
    handler = HANDLERS.get(event)
    if not handler or os.environ.get("CONTINUOUS_CLAUDE_REFRESHING"):
        return 0  # the refresh starts Claude Code, which must not run these hooks
    inp = cc.read_stdin_json()
    try:
        handler(inp, cc.load_config(in_hook=True))
    except SystemExit:
        raise
    except Exception as e:  # fail open
        cc.log_event("ERROR in %s: %r" % (event, e))
    return 0


if __name__ == "__main__":
    sys.exit(main())
