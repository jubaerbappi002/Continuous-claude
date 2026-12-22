#!/usr/bin/env python3
"""Continuous Claude control script.

    ccctl.py status                 show usage, pause state and paused sessions
    ccctl.py setup [--settings F]   route the status line through Continuous Claude
    ccctl.py uninstall [--settings F]  put the original status line back
    ccctl.py pause [--minutes N]    pause by hand (default: until the next reset)
    ccctl.py resume-now             end the current pause early
    ccctl.py show SESSION_ID        print a session's checkpoint
    ccctl.py watch [options]        wait for the reset and resume sessions that
                                    no open Claude Code window picked up
    ccctl.py forget                 delete pause state (checkpoints are kept)
"""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cc_common as cc  # noqa: E402

RESUME_PROMPT = (
    "Continuous Claude: the usage limit has reset. Continue the task that was paused, "
    "starting from the checkpoint in your context."
)


def default_settings_path():
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return os.path.join(base, "settings.json")


def python_cmd():
    exe = sys.executable or "python3"
    if os.name == "nt":
        # Claude Code may run the command through Git Bash, which drops
        # unquoted backslashes, or PowerShell, which won't run a quoted path.
        exe = exe.replace("\\", "/")
        if " " in exe:
            exe = next((n for n in ("python3", "python") if shutil.which(n)), exe)
    return '"%s"' % exe if " " in exe else exe


# --------------------------------------------------------------------------

def cmd_status(args):
    cfg = cc.load_config()
    now = time.time()
    print("State directory: %s" % cc.state_dir())
    print("Threshold: %.0f%% on %s" % (cfg["threshold"], ", ".join(cfg["windows"])))
    try:
        cc.refresh_usage()
    except Exception as e:
        print("Couldn't refresh usage: %r" % (e,))
    snap = cc.current_usage()
    if snap:
        age = now - float(snap.get("updated_at") or 0)
        print("Usage (recorded %s ago):" % cc.fmt_delta(age))
        for name, w in sorted((snap.get("rate_limits") or {}).items()):
            if isinstance(w, dict):
                print("  %-11s %5s%%  resets %s" % (
                    name, w.get("used_percentage"), cc.fmt_time(w.get("resets_at"))))
    else:
        print("Usage: nothing recorded yet, so the early pause can't work. It needs a Pro, Max or "
              "Ultra login and the `claude` command; see events.log for refresh errors.")
    pause = cc.load_pause()
    if cc.pause_active(pause, now):
        print("PAUSED (%s). Resumes %s (in %s)." % (
            pause.get("reason"), cc.fmt_time(pause.get("resume_at")),
            cc.fmt_delta(float(pause["resume_at"]) - now)))
    else:
        print("Not paused.")
    sessions = (pause or {}).get("sessions") or {}
    if sessions:
        print("Sessions:")
        for sid, rec in sessions.items():
            print("  %s  %-8s  %s%s" % (sid, rec.get("state"), rec.get("cwd"),
                                       "  (checkpoint saved)" if rec.get("checkpoint_saved") else ""))
    sl = (cc.read_json(default_settings_path()) or {}).get("statusLine") or {}
    hooked = "statusline.py" in str(sl.get("command") or "")
    print("Status line bridge: %s" % ("installed" if hooked else "NOT installed (optional; run setup)"))


def cmd_setup(args):
    settings_path = args.settings or default_settings_path()
    dest = os.path.join(cc.state_dir(), "bin")
    os.makedirs(dest, exist_ok=True)
    for name in ("statusline.py", "cc_common.py"):
        shutil.copy2(os.path.join(HERE, name), os.path.join(dest, name))
    bridge = os.path.join(dest, "statusline.py")
    command = "%s %s" % (python_cmd(), shlex.quote(bridge) if os.name != "nt"
                         else '"%s"' % bridge.replace("\\", "/"))

    settings = cc.read_json(settings_path)
    if settings is None:
        if os.path.exists(settings_path):
            print("Couldn't parse %s; leaving it alone." % settings_path)
            return 1
        settings = {}
    current = settings.get("statusLine") or {}
    cfg_file = cc.read_json(cc.path("config.json")) or {}
    if current.get("command") and "statusline.py" not in current["command"]:
        cfg_file["wrapped_statusline"] = current["command"]
        cfg_file["original_statusline"] = current
        print("Your existing status line will keep showing: %s" % current["command"])
    cc.write_json(cc.path("config.json"), cfg_file)

    new = {"type": "command", "command": command}
    for key in ("padding", "hideVimModeIndicator", "refreshInterval"):
        if key in current:
            new[key] = current[key]
    settings["statusLine"] = new
    if os.path.exists(settings_path):
        shutil.copy2(settings_path, settings_path + ".continuous-claude.bak")
    cc.write_json(settings_path, settings)
    print("Status line set in %s:\n  %s" % (settings_path, command))
    print("It takes effect on the next status line refresh (or restart Claude Code).")
    return 0


def cmd_uninstall(args):
    settings_path = args.settings or default_settings_path()
    settings = cc.read_json(settings_path) or {}
    cfg_file = cc.read_json(cc.path("config.json")) or {}
    original = cfg_file.pop("original_statusline", None)
    cfg_file.pop("wrapped_statusline", None)
    cc.write_json(cc.path("config.json"), cfg_file)
    if "statusline.py" in str((settings.get("statusLine") or {}).get("command") or ""):
        if original:
            settings["statusLine"] = original
        else:
            settings.pop("statusLine", None)
        cc.write_json(settings_path, settings)
        print("Status line restored in %s." % settings_path)
    else:
        print("The status line in %s isn't Continuous Claude's; left unchanged." % settings_path)
    return 0


def cmd_pause(args):
    cfg = cc.load_config()
    now = time.time()
    resets = None
    if args.minutes:
        resets = now + args.minutes * 60 - cfg["resume_buffer_seconds"]
    else:
        snap = cc.current_usage() or {}
        five = (snap.get("rate_limits") or {}).get("five_hour") or {}
        try:
            r = float(five.get("resets_at"))
            resets = r if r > now else None
        except (TypeError, ValueError):
            resets = None
    pause = cc.start_or_extend_pause("manual", resets, cfg, now=now)
    print("Paused until %s." % cc.fmt_time(pause.get("resume_at")))
    return 0


def cmd_resume_now(args):
    pause = cc.clear_pause("resume-now")
    if not pause:
        print("Nothing is paused.")
    else:
        print("Pause ended. Paused sessions: %s" % (", ".join(pause.get("sessions") or {}) or "none"))
    return 0


def cmd_show(args):
    text = cc.read_checkpoint(args.session_id)
    print(text if text else "No checkpoint for %s." % args.session_id)
    return 0 if text else 1


def cmd_forget(args):
    try:
        os.unlink(cc.path("pause.json"))
        print("Pause state deleted.")
    except OSError:
        print("No pause state.")
    return 0


# --------------------------------------------------------------------------
# watch
# --------------------------------------------------------------------------

def resume_session(sid, rec, args, interactive):
    cwd = rec.get("cwd") or os.getcwd()
    if not os.path.isdir(cwd):
        print("Skipping %s: its folder %s no longer exists." % (sid, cwd))
        return
    claude = args.claude
    extra = list(args.claude_args or [])
    if interactive:
        argv = [claude, "--resume", sid] + extra + [RESUME_PROMPT]
    else:
        argv = [claude, "-p", "--resume", sid] + extra + [RESUME_PROMPT]
    print("[%s] Resuming %s in %s\n  %s" % (time.strftime("%H:%M:%S"), sid, cwd,
                                           " ".join(shlex.quote(a) for a in argv)), flush=True)
    if args.dry_run:
        return
    if interactive:
        os.chdir(cwd)
        os.execvp(argv[0], argv)  # hands the terminal to Claude Code
    log_path = os.path.join(cc.state_dir(), "resume-%s.log" % sid)
    with open(log_path, "a", encoding="utf-8") as log:
        log.write("\n=== %s ===\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
        log.flush()
        rc = subprocess.call(argv, cwd=cwd, stdout=log, stderr=subprocess.STDOUT)
    print("  finished with exit code %s; output in %s" % (rc, log_path), flush=True)


def cmd_watch(args):
    print("Continuous Claude watcher started. Ctrl+C to stop.", flush=True)
    announced = None
    while True:
        now = time.time()
        pause = cc.load_pause()
        sessions = (pause or {}).get("sessions") or {}
        waiting = {s: r for s, r in sessions.items() if r.get("state") == "paused"}
        if pause and cc.pause_active(pause, now):
            if announced != pause.get("resume_at"):
                announced = pause.get("resume_at")
                print("Paused (%s). Will resume %d session(s) %s." % (
                    pause.get("reason"), len(waiting), cc.fmt_time(announced)), flush=True)
        elif waiting:
            ready_at = float(pause.get("resume_at") or 0) + args.grace
            if now >= ready_at:
                mode = args.mode
                if mode == "auto":
                    mode = "interactive" if sys.stdout.isatty() and len(waiting) == 1 else "headless"
                for sid, rec in waiting.items():
                    if args.session and sid not in args.session:
                        continue
                    if not cc.claim_session(sid, "watcher", now):
                        continue
                    if mode == "print":
                        print("Ready to resume: cd %s && %s --resume %s" % (
                            shlex.quote(rec.get("cwd") or "."), args.claude, sid), flush=True)
                        continue
                    resume_session(sid, rec, args, interactive=(mode == "interactive"))
                if args.once:
                    return 0
        elif args.once and not (pause and cc.pause_active(pause, now)):
            print("Nothing is paused.")
            return 0
        time.sleep(args.poll)


def main(argv=None):
    p = argparse.ArgumentParser(prog="ccctl.py", description="Continuous Claude control")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("status")
    s = sub.add_parser("setup")
    s.add_argument("--settings", help="settings.json to edit (default: user settings)")
    u = sub.add_parser("uninstall")
    u.add_argument("--settings")
    pa = sub.add_parser("pause")
    pa.add_argument("--minutes", type=float)
    sub.add_parser("resume-now")
    sh = sub.add_parser("show")
    sh.add_argument("session_id")
    sub.add_parser("forget")
    w = sub.add_parser("watch")
    w.add_argument("--mode", choices=["auto", "interactive", "headless", "print"], default="auto",
                   help="interactive reopens the session in this terminal; headless runs "
                        "`claude -p --resume` and logs the output; print only shows the command")
    w.add_argument("--once", action="store_true", help="exit after one resume round")
    w.add_argument("--grace", type=float, default=90,
                   help="seconds after the resume time to leave for an open window to resume itself")
    w.add_argument("--poll", type=float, default=20)
    w.add_argument("--claude", default=os.environ.get("CONTINUOUS_CLAUDE_BIN", "claude"))
    w.add_argument("--session", action="append", help="only resume this session id (repeatable)")
    w.add_argument("--dry-run", action="store_true")
    w.add_argument("claude_args", nargs="*",
                   help="extra arguments for claude, after `--`, e.g. -- --permission-mode acceptEdits")
    args = p.parse_args(argv)
    handlers = {
        "status": cmd_status, "setup": cmd_setup, "uninstall": cmd_uninstall,
        "pause": cmd_pause, "resume-now": cmd_resume_now, "show": cmd_show,
        "watch": cmd_watch, "forget": cmd_forget,
    }
    if not args.cmd:
        p.print_help()
        return 0
    try:
        return handlers[args.cmd](args) or 0
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
