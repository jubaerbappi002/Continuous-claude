#!/usr/bin/env python3
"""Continuous Claude hook entry point.

Usage (from hooks/hooks.json):  hook.py <event>
Events: pretooluse, stop, stopfailure, sessionstart, userpromptsubmit

Every handler fails open: if anything unexpected happens, the hook exits 0
with no output so Claude Code carries on normally.
"""

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cc_common as cc  # noqa: E402

PLUGIN_CMD_PREFIX = "/continuous-claude"


def emit(obj):
    sys.stdout.write(json.dumps(obj))
    sys.stdout.flush()


def describe_pause(pause, now=None):
    now = now or time.time()
    window = cc.WINDOW_NAMES.get(pause.get("window"), pause.get("window") or "")
    if pause.get("reason") == "threshold" and pause.get("used_percentage") is not None:
        why = "your %s usage is at %.0f%%" % (window, float(pause["used_percentage"]))
    elif pause.get("reason") == "hard_limit":
        why = "the usage limit was reached"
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
        "No more tool calls will run until then. Reply now with a short checkpoint so the "
        "work can resume after the reset, then end your turn. Start the reply with the line "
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
            if best is None or resets > best[1]:
                best = (name, resets, used)
    return best


# --------------------------------------------------------------------------

def on_pretooluse(inp, cfg):
    now = time.time()
    pause = cc.load_pause()
    if not cc.pause_active(pause, now):
        try:
            cc.refresh_usage(inp.get("session_id"))
        except Exception as e:  # still check the last known reading
            cc.log_event("ERROR usage refresh: %r" % (e,))
        now = time.time()
        hits = cc.evaluate_usage(cfg, now)
        if not hits:
            return
        known = [h["resets_at"] for h in hits if h["resets_at"]]
        worst = max(hits, key=lambda h: (h["resets_at"] or 0))
        pause = cc.start_or_extend_pause(
            "threshold", max(known) if known else None, cfg,
            window=worst["window"], used=worst["used_percentage"], now=now)

    tool = inp.get("tool_name") or ""
    tool_input = inp.get("tool_input") or {}
    # Let this plugin's own control script run, so /continuous-claude:status
    # and /continuous-claude:resume-now work while paused.
    if tool == "Bash" and "ccctl.py" in str(tool_input.get("command") or ""):
        return

    sid = inp.get("session_id")
    cc.register_session(sid, cwd=inp.get("cwd"), transcript_path=inp.get("transcript_path"),
                        checkpoint=cc.checkpoint_path(sid))
    emit({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": checkpoint_request(pause, cfg),
        }
    })


def on_stop(inp, cfg):
    pause = cc.load_pause()
    sid = inp.get("session_id")
    rec = ((pause or {}).get("sessions") or {}).get(sid)
    if not rec or rec.get("state") != "paused" or rec.get("checkpoint_saved"):
        return
    msg = inp.get("last_assistant_message") or ""
    if cc.CHECKPOINT_MARKER in msg or inp.get("stop_hook_active"):
        body = msg[msg.index(cc.CHECKPOINT_MARKER):] if cc.CHECKPOINT_MARKER in msg else msg
        header = "<!-- session %s, cwd %s, saved %s -->\n" % (
            sid, inp.get("cwd") or rec.get("cwd"), time.strftime("%Y-%m-%d %H:%M:%S"))
        cc.write_text(cc.checkpoint_path(sid), header + body.strip() + "\n")
        cc.update_session(sid, checkpoint_saved=True, checkpoint_saved_at=time.time())
        cc.log_event("CHECKPOINT session=%s bytes=%d" % (sid, len(body)))
        return
    if cc.pause_active(pause):
        emit({"decision": "block", "reason": checkpoint_request(pause, cfg)})


def on_stopfailure(inp, cfg):
    if (inp.get("error") or "") != "rate_limit":
        return
    now = time.time()
    text = " ".join(str(inp.get(k) or "") for k in ("last_assistant_message", "error_details"))
    resets = cc.parse_reset_time(text, now)
    window, used = None, None
    if not resets:
        guess = guess_reset_from_snapshot(cfg, now)
        if guess:
            window, resets, used = guess
    cc.start_or_extend_pause("hard_limit", resets, cfg, window=window, used=used, now=now)
    sid = inp.get("session_id")
    cc.register_session(sid, cwd=inp.get("cwd"), transcript_path=inp.get("transcript_path"),
                        checkpoint=cc.checkpoint_path(sid), hit_hard_limit=True)
    if not cc.read_checkpoint(sid):
        cc.write_text(cc.checkpoint_path(sid), (
            "%s\n\nThe usage limit stopped this session before a checkpoint was written "
            "(limit message: %s). The conversation history above holds the task; continue "
            "from the last step that was in progress.\n") % (cc.CHECKPOINT_MARKER, text.strip()[:300]))


def resume_context(sid, rec):
    cp = cc.read_checkpoint(sid) or ""
    return (
        "Continuous Claude: this session was paused at the usage limit and the limit has "
        "now reset. Continue the paused task from where it stopped. Checkpoint written at "
        "pause time:\n\n" + cp.strip()
    )


def on_sessionstart(inp, cfg):
    now = time.time()
    pause = cc.load_pause()
    if not pause:
        return
    sid = inp.get("session_id")
    rec = (pause.get("sessions") or {}).get(sid)
    if cc.pause_active(pause, now):
        why, when = describe_pause(pause, now)
        emit({"hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": "Continuous Claude: work is paused because %s. %s "
                                 "Tool calls are blocked until then." % (why, when)}})
        return
    if rec and rec.get("state") in ("paused", "resuming"):
        if rec.get("state") == "paused" and not cc.claim_session(sid, "sessionstart", now):
            return
        cc.update_session(sid, state="resumed", resumed_at=now)
        emit({"hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": resume_context(sid, rec)}})


def on_userpromptsubmit(inp, cfg):
    now = time.time()
    pause = cc.load_pause()
    if not pause:
        return
    prompt = (inp.get("prompt") or "").strip()
    sid = inp.get("session_id")
    if cc.pause_active(pause, now):
        if prompt.startswith(PLUGIN_CMD_PREFIX) or not cfg["block_prompts_while_paused"]:
            return
        why, when = describe_pause(pause, now)
        sys.stderr.write(
            "Continuous Claude: paused because %s. %s Run /continuous-claude:resume-now to "
            "resume early, or /continuous-claude:status for details.\n" % (why, when))
        sys.exit(2)
    rec = (pause.get("sessions") or {}).get(sid)
    if rec and rec.get("state") == "paused" and cc.claim_session(sid, "user-prompt", now):
        cc.update_session(sid, state="resumed", resumed_at=now)
        emit({"hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": resume_context(sid, rec)}})


HANDLERS = {
    "pretooluse": on_pretooluse,
    "stop": on_stop,
    "stopfailure": on_stopfailure,
    "sessionstart": on_sessionstart,
    "userpromptsubmit": on_userpromptsubmit,
}


def main():
    event = (sys.argv[1] if len(sys.argv) > 1 else "").lower()
    handler = HANDLERS.get(event)
    if not handler or os.environ.get("CONTINUOUS_CLAUDE_REFRESHING"):
        return 0  # the refresh starts Claude Code, which must not run these hooks
    inp = cc.read_stdin_json()
    try:
        handler(inp, cc.load_config())
    except SystemExit:
        raise
    except Exception as e:  # fail open
        cc.log_event("ERROR in %s: %r" % (event, e))
    return 0


if __name__ == "__main__":
    sys.exit(main())
