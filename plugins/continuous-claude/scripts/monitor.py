#!/usr/bin/env python3
"""Continuous Claude session monitor.

Claude Code starts this as a plugin monitor in each interactive session and
keeps it running in the background. It stays silent until a pause has
passed its resume time, then claims the paused session it belongs to (by
session id when Claude Code exposes it, otherwise by working folder) and
prints one line. Claude Code delivers the line
to Claude as a notification, which wakes the idle session so it carries on.

If the session was closed in the meantime, the line goes nowhere and the
session stays unclaimed for `ccctl.py watch` to resume.
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cc_common as cc  # noqa: E402

POLL_SECONDS = float(os.environ.get("CONTINUOUS_CLAUDE_MONITOR_POLL", "15"))
# A monitor that can't tell its own session id matches paused sessions by
# folder instead, but only after this many seconds past the resume time.
FALLBACK_DELAY = float(os.environ.get("CONTINUOUS_CLAUDE_MONITOR_FALLBACK", "45"))


def norm(p):
    try:
        return os.path.normcase(os.path.realpath(p))
    except Exception:
        return p


def my_session_ids():
    ids = set()
    for k in ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        if os.environ.get(k):
            ids.add(os.environ[k])
    return ids


def in_scope(cwd, roots):
    c = norm(cwd or "")
    return any(c == r or c.startswith(r.rstrip(os.sep) + os.sep) for r in roots if r)


def tick(roots, mine):
    pause = cc.load_pause()
    if not pause or cc.pause_active(pause):
        return
    for sid, rec in (pause.get("sessions") or {}).items():
        if rec.get("state") != "paused":
            continue
        if sid in mine:
            pass  # exact match on this session's id
        elif time.time() < float(pause.get("resume_at") or 0) + FALLBACK_DELAY:
            continue  # give the session's own monitor first claim
        elif not in_scope(rec.get("cwd"), roots):
            continue
        if cc.claim_session(sid, "monitor"):
            cc.update_session(sid, state="resumed", resumed_at=time.time())
            ctl = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ccctl.py")
            print("Continuous Claude: the usage limit has reset, so session %s can continue. "
                  "Pick the paused task back up from the checkpoint written before the pause "
                  "(it is in this conversation; if not, run: python3 \"%s\" show %s)."
                  % (sid, ctl, sid), flush=True)


def main():
    roots = {norm(os.getcwd())}
    if os.environ.get("CLAUDE_PROJECT_DIR"):
        roots.add(norm(os.environ["CLAUDE_PROJECT_DIR"]))
    mine = my_session_ids()
    while True:
        try:
            tick(roots, mine)
        except Exception as e:
            cc.log_event("ERROR monitor: %r" % (e,))
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
