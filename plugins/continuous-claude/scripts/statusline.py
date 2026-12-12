#!/usr/bin/env python3
"""Continuous Claude status line bridge.

Claude Code sends the status line command a JSON payload that includes
`rate_limits` (5-hour and 7-day usage percentage and reset time) for Pro,
Max and Ultra subscribers. This is the only place Claude Code exposes that
data, so this script records it for the hooks, then either runs your own
status line command (saved by `ccctl.py setup`) with the same input, or
prints a compact default line.

`ccctl.py setup` copies this file and cc_common.py into the state directory
so the status line keeps working when the plugin updates.
"""

import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cc_common as cc  # noqa: E402


def default_line(data, cfg):
    parts = []
    model = ((data.get("model") or {}).get("display_name")) or ""
    if model:
        parts.append("[%s]" % model)
    ctx = (data.get("context_window") or {}).get("used_percentage")
    if ctx is not None:
        parts.append("ctx %d%%" % int(float(ctx)))
    rl = data.get("rate_limits") or {}
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        w = rl.get(key) or {}
        if w.get("used_percentage") is not None:
            parts.append("%s %d%%" % (label, int(float(w["used_percentage"]))))
    pause = cc.load_pause()
    if cc.pause_active(pause):
        parts.append("PAUSED until %s" % cc.fmt_time(pause.get("resume_at")))
    elif rl:
        parts.append("cc>%d%%" % int(cfg["threshold"]))
    return " | ".join(parts)


def main():
    raw = sys.stdin.read()
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        data = {}
    try:
        cc.save_usage_snapshot(data)
    except Exception as e:
        cc.log_event("ERROR statusline snapshot: %r" % (e,))
    cfg = cc.load_config()
    wrapped = cfg.get("wrapped_statusline")
    if wrapped:
        try:
            out = subprocess.run(wrapped, shell=True, input=raw, capture_output=True,
                                 text=True, timeout=10)
            sys.stdout.write(out.stdout)
            return
        except Exception as e:
            cc.log_event("ERROR wrapped statusline: %r" % (e,))
    try:
        sys.stdout.write(default_line(data, cfg) + "\n")
    except Exception:
        sys.stdout.write("continuous-claude\n")


if __name__ == "__main__":
    main()
