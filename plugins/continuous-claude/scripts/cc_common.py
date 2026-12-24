"""Shared helpers for Continuous Claude (Python 3 stdlib only).

State lives in one directory shared by every Claude Code session on the
machine, because usage limits are per account, not per session:

    $CONTINUOUS_CLAUDE_HOME            (if set), otherwise
    $CLAUDE_CONFIG_DIR/continuous-claude  (if set), otherwise
    ~/.claude/continuous-claude

Files in it:
    usage.json        latest rate-limit snapshot written by the status line bridge
    pause.json        the active pause, if any, the sessions it paused, those the
                      user went on with, and the messages it blocked
    waiters/          a lock file for each hook that waits to wake a session, and
                      the prompts that Claude has scheduled in each process
    checkpoints/      one <session_id>.md per paused session
    config.json       optional overrides (see DEFAULTS)
    options.json      the plugin's options, as the hooks last saw them
    events.log        one line per pause / resume, for troubleshooting
"""

import contextlib
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

CHECKPOINT_MARKER = "CONTINUOUS-CLAUDE CHECKPOINT"

# Claude Code refetches its own usage cache at most about once a minute, so
# asking more often gains nothing.
REFRESH_SECONDS = 60
# During a pause, look at the usage this often, because a limit can be reset early.
RECHECK_SECONDS = float(os.environ.get("CONTINUOUS_CLAUDE_RECHECK") or 300)
# Usage only rises until its limit resets. If it was over the threshold and is
# now below this part of it, the limit was reset before its time.
FALLEN = 0.8
# A tool call waits this long for a refresh. On a busy computer that isn't enough, so
# the refresh goes on by itself, up to the limit, and counts for the next tool call.
REFRESH_TIMEOUT = float(os.environ.get("CONTINUOUS_CLAUDE_REFRESH_TIMEOUT") or 8)
REFRESH_LIMIT = float(os.environ.get("CONTINUOUS_CLAUDE_REFRESH_LIMIT") or 60)
# Two snapshots further apart than this aren't merged; the older is dropped.
MERGE_SECONDS = 15 * 60
# Windows refuses a file that another process has open just then. Try this often,
# 0.02 seconds apart.
SHARING_TRIES = 20
# How often a waiting hook looks at the pause again.
POLL_SECONDS = float(os.environ.get("CONTINUOUS_CLAUDE_POLL") or 5)
# If the turn that wakes a session ends with an API error, wake it again after
# this long. Claude Code allows 8 wake-ups in a row.
RETRY_MINUTES = [float(m) for m in (os.environ.get("CONTINUOUS_CLAUDE_RETRY_MINUTES")
                                    or "5,10,20,40,60,60").split(",")]
# No pause lasts longer than a week, so a session paused before that was left
# behind. Nothing continues it by itself any more.
FORGET_SECONDS = 8 * 86400
# What a pause blocks in a session is kept, up to these limits: characters in all, and
# the number of messages and of reports.
MAX_HELD_CHARS = 40000
MAX_KEPT = 40
# Claude Code cuts hook output at 10,000 characters. More follows each time Claude ends
# its turn, but that works only 8 times in a row, so this and MAX_HELD_CHARS go together.
MAX_HANDOVER_CHARS = 9000
# What Claude Code puts around prompts that come from elsewhere than the user.
WRAPPED = re.compile(r"<(task-notification|agent-message|cross-session-message|teammate-message|channel|"
                     r"system-note|system-reminder|mcp-polling-update|wake|relay)\b([^>]*)>(.*?)</\1>", re.DOTALL)

DEFAULTS = {
    # Pause when any watched window reaches this percentage.
    "threshold": 95.0,
    # Which status-line rate_limits windows to watch.
    "windows": ["five_hour", "seven_day"],
    # Seconds to wait after the reported reset time before resuming.
    "resume_buffer_seconds": 120,
    # When the hard limit is hit and no reset time is known, try again after
    # this many minutes.
    "unknown_reset_retry_minutes": 30,
    # Ignore a usage snapshot older than this many minutes.
    "max_snapshot_age_minutes": 360,
    # Status line command to run after recording usage (set by `setup`).
    "wrapped_statusline": None,
}

OPTION_TYPES = {
    "threshold": float,
    "windows": "list",
    "resume_buffer_seconds": int,
    "unknown_reset_retry_minutes": float,
    "max_snapshot_age_minutes": float,
}


# --------------------------------------------------------------------------
# Paths and config
# --------------------------------------------------------------------------

def state_dir():
    if os.environ.get("CONTINUOUS_CLAUDE_HOME"):
        d = os.environ["CONTINUOUS_CLAUDE_HOME"]
    elif os.environ.get("CLAUDE_CONFIG_DIR"):
        d = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "continuous-claude")
    else:
        d = os.path.join(os.path.expanduser("~"), ".claude", "continuous-claude")
    os.makedirs(os.path.join(d, "checkpoints"), exist_ok=True)
    return d


def path(name):
    return os.path.join(state_dir(), name)


def _coerce(key, value):
    kind = OPTION_TYPES.get(key)
    if value is None:
        return None
    try:
        if kind == "list":
            if isinstance(value, list):
                return [str(v).strip() for v in value if str(v).strip()]
            return [v.strip() for v in str(value).split(",") if v.strip()]
        if kind in (int, float):
            return kind(value)
    except (TypeError, ValueError):
        return None
    return value


def _from_environment(prefix):
    values = {k: _coerce(k, os.environ.get(prefix + k.upper()) or None) for k in OPTION_TYPES}
    return {k: v for k, v in values.items() if v is not None}


def _from_file(name):
    values = read_json(path(name))
    return values if isinstance(values, dict) else {}


def load_config(in_hook=False):
    """The settings. The plugin's options win over config.json, and CONTINUOUS_CLAUDE_* variables over both.

    Claude Code tells the options only to hooks, so these note them for the commands.
    """
    options = noted = _from_file("options.json")
    if in_hook:
        options = _from_environment("CLAUDE_PLUGIN_OPTION_")
        if options != noted:
            with contextlib.suppress(OSError):
                write_json(path("options.json"), options)
    cfg = dict(DEFAULTS)
    for values in (_from_file("config.json"), options, _from_environment("CONTINUOUS_CLAUDE_")):
        for k, v in values.items():
            v = _coerce(k, v)
            if k in cfg and v is not None:
                cfg[k] = v
    return cfg


# --------------------------------------------------------------------------
# JSON file helpers (atomic writes, tolerant reads)
# --------------------------------------------------------------------------

def _retry_sharing(action):
    for tries_left in range(SHARING_TRIES, 0, -1):
        try:
            return action()
        except PermissionError:
            if os.name != "nt" or tries_left == 1:
                raise
            time.sleep(0.02)


def read_json(p):
    def load():
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    try:
        return _retry_sharing(load)
    except (OSError, ValueError):
        return None


def _write(p, suffix, fill):
    d = os.path.dirname(p)
    os.makedirs(d, exist_ok=True)
    # Not tempfile: on Windows that tries for ever if the folder can't be written.
    tmp = os.path.join(d, ".tmp-%d-%d%s" % (os.getpid(), time.time_ns(), suffix))
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as f:
            fill(f)
        _retry_sharing(lambda: os.replace(tmp, p))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_json(p, data):
    _write(p, ".json", lambda f: json.dump(data, f, indent=2, sort_keys=True))


def write_text(p, text):
    _write(p, ".md", lambda f: f.write(text))


def renew_status_line():
    """After an update of the plugin, bring the copies that `setup` made for the status line up to date."""
    for name in ("cc_common.py", "statusline.py"):
        copy = path(os.path.join("bin", name))
        with contextlib.suppress(OSError):
            with open(copy, "r", encoding="utf-8", errors="replace") as f:
                old = f.read()
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name), "r", encoding="utf-8") as f:
                new = f.read()
            if old != new:
                write_text(copy, new)


class Lock:
    """Coarse cross-process lock using O_EXCL on a lock file.

    Used around read-modify-write of pause.json so two sessions (or a hook
    and the watcher) never lose each other's changes. It is held for
    milliseconds. One that is 3 seconds old was left behind and is broken,
    before anybody gives up waiting for it.
    """

    def __init__(self, name="pause.lock", timeout=5.0):
        self.p = path(name)
        self.timeout = timeout
        self.held = False

    def __enter__(self):
        start, refused = time.time(), None
        while True:
            try:
                fd = os.open(self.p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                self.held = True
                return self
            except (FileExistsError, PermissionError) as e:
                # Windows reports a lock file that is just being deleted as
                # PermissionError. If that lasts, the folder can't be written.
                refused = (refused or time.time()) if isinstance(e, PermissionError) else None
                if refused and (os.name != "nt" or time.time() > refused + 0.5):
                    return self
                try:
                    if time.time() - os.path.getmtime(self.p) > 3:
                        os.unlink(self.p)
                        continue
                except OSError:
                    pass
                if time.time() > start + self.timeout:
                    return self  # proceed unlocked rather than hang a hook
                time.sleep(0.02)

    def __exit__(self, *exc):
        if self.held:
            try:
                _retry_sharing(lambda: os.unlink(self.p))
            except OSError:
                pass


def log_event(msg):
    try:
        with open(path("events.log"), "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (datetime.now().isoformat(timespec="seconds"), msg))
    except OSError:
        pass


# --------------------------------------------------------------------------
# Time formatting
# --------------------------------------------------------------------------

def fmt_time(epoch):
    if not epoch:
        return "an unknown time"
    dt = datetime.fromtimestamp(epoch)
    now = datetime.now()
    clock = dt.strftime("%H:%M")
    if dt.date() == now.date():
        return "today at %s" % clock
    if dt.date() == (now + timedelta(days=1)).date():
        return "tomorrow at %s" % clock
    return dt.strftime("%a %d %b at %H:%M")


def fmt_delta(seconds):
    seconds = max(0, int(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return "%dd %dh" % (d, h)
    if h:
        return "%dh %dm" % (h, m)
    return "%dm" % max(m, 1)


WINDOW_NAMES = {
    "five_hour": "5-hour",
    "seven_day": "weekly",
    "spend_limit": "spend",
}


# --------------------------------------------------------------------------
# Usage snapshot and threshold evaluation
# --------------------------------------------------------------------------

def save_usage_snapshot(statusline_input):
    """Record rate_limits from a status-line JSON payload. Returns True if saved."""
    rl = statusline_input.get("rate_limits") if isinstance(statusline_input, dict) else None
    if not isinstance(rl, dict) or not rl:
        return False
    write_json(path("usage.json"), {
        "updated_at": time.time(),
        "session_id": statusline_input.get("session_id"),
        "rate_limits": rl,
    })
    return True


def _iso_to_epoch(value):
    """Epoch seconds from an ISO 8601 string (or a number). None if unreadable."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        # Python 3.8 accepts neither "Z" nor arbitrary fractional digits.
        text, fraction = str(value).strip().replace("Z", "+00:00"), re.search(r"\.\d+", str(value))
        dt = datetime.fromisoformat(re.sub(r"\.\d+", "", text))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp() + float(fraction.group() if fraction else 0)


def claude_state_path():
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~")
    return os.path.join(base, ".claude.json")


def read_cached_usage(claude_state=None):
    """Usage that Claude Code cached itself, in usage.json's format, or None.

    Unlike the status line, this exists in every app, VS Code included.
    """
    state = claude_state if claude_state is not None else read_json(claude_state_path())
    if not isinstance(state, dict):
        return None
    cached = state.get("cachedUsageUtilization")
    if not isinstance(cached, dict) or not isinstance(cached.get("utilization"), dict):
        return None
    account = (state.get("oauthAccount") or {}).get("accountUuid")
    if cached.get("accountUuid") != account:
        return None  # left over from another login
    limits = {}
    for name, w in cached["utilization"].items():
        try:
            float(w["utilization"])
        except (KeyError, TypeError, ValueError):
            continue  # null for a limit that the plan doesn't have
        limits[name] = {"used_percentage": w["utilization"],
                        "resets_at": _iso_to_epoch(w.get("resets_at"))}
    more = cached["utilization"].get("limits")
    for w in more if isinstance(more, list) else []:
        with contextlib.suppress(AttributeError, KeyError, TypeError, ValueError):
            # The limit of a single model, under the name that it has in Claude Code's messages.
            limits[w["scope"]["model"]["display_name"].lower()] = {
                "used_percentage": float(w["percent"]), "resets_at": _iso_to_epoch(w.get("resets_at"))}
    try:
        updated_at = float(cached.get("fetchedAtMs") or 0) / 1000
    except (TypeError, ValueError):
        return None
    return {"updated_at": updated_at, "rate_limits": limits} if limits else None


def current_usage():
    """Combine the status line snapshot with Claude Code's cache, or None.

    Usage only rises within a window, so for the same window the higher
    reading is the later one; otherwise the window that resets later is newer.
    """
    status_line = read_json(path("usage.json"))
    snaps = [s for s in (status_line, read_cached_usage()) if s]
    if not snaps:
        return None
    reset_early = (load_pause() or {}).get("reset_early") or {}
    newest = max(float(s.get("updated_at") or 0) for s in snaps)
    merged = {}
    for s in snaps:
        if newest - float(s.get("updated_at") or 0) > MERGE_SECONDS:
            continue
        for name, w in (s.get("rate_limits") or {}).items():
            if not isinstance(w, dict):
                continue
            try:
                used, reset = float(w.get("used_percentage")), float(w.get("resets_at") or 0)
            except (TypeError, ValueError):
                continue
            if s is status_line and name in reset_early and abs(reset - reset_early[name]) < 600:
                continue  # may still show the number from before the reset
            old = merged.get(name)
            if old:
                old_reset = float(old["resets_at"] or 0)
                if abs(reset - old_reset) < 600:
                    if used <= float(old["used_percentage"]):
                        continue
                elif reset < old_reset:
                    continue
            merged[name] = w
    return {"updated_at": newest, "rate_limits": merged}


def _claude_command():
    for exe in (os.environ.get("CONTINUOUS_CLAUDE_BIN"), os.environ.get("CLAUDE_CODE_EXECPATH")):
        if exe and os.path.isfile(exe):
            return exe
    return shutil.which("claude")


def _start(argv, **options):
    """Start a program that shows nothing and doesn't end with this process."""
    return subprocess.Popen(argv, cwd=state_dir(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **options)


def _stop_tree(proc):
    """Kill a refresh that hung, with the children a .cmd launcher leaves behind."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    else:
        proc.kill()
    proc.wait(timeout=2)


def refresh_usage(session_id=None, max_age=REFRESH_SECONDS):
    """Bring Claude Code's usage cache up to date if it's older than max_age.

    One process does this; the others carry on with the last reading.
    """
    now = time.time()
    state = read_json(claude_state_path())
    if not isinstance(state, dict) or not state.get("oauthAccount"):
        return  # no subscription login, so there's no plan usage to fetch
    cached = read_cached_usage(state)
    # Not a time in the future, which is left if the clock was ahead and was corrected.
    if cached and abs(now - cached["updated_at"]) < max_age:
        return
    # Only this session's own status line proves its reading is recent: another
    # window can redraw an old number at any time. None of them proves that a
    # limit was reset early, though.
    snap = read_json(path("usage.json")) or {}
    if (session_id and snap.get("session_id") == session_id and not _until_reset(load_pause() or {})
            and now - float(snap.get("updated_at") or 0) < REFRESH_SECONDS):
        return
    exe = _claude_command()
    if not exe:
        return
    stamp = path("refresh.stamp")
    with Lock("refresh.lock"):
        try:
            if abs(now - os.path.getmtime(stamp)) < max_age:
                return
        except OSError:
            pass
        with open(stamp, "w"):
            pass
        os.utime(stamp, None)
    try:
        _start([sys.executable, os.path.abspath(__file__), exe]).wait(REFRESH_TIMEOUT)
    except subprocess.TimeoutExpired:
        pass


def _refresh(exe):
    """Run `claude -p /usage`, a local command that makes no model call."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
                        "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_MESSAGING_SOCKET",
                        "CLAUDE_CODE_MESSAGING_TOKEN")}
    env["CONTINUOUS_CLAUDE_REFRESHING"] = "1"
    # The budget cap is a backstop in case /usage ever stops being a local command.
    argv = [exe, "-p", "/usage", "--no-session-persistence", "--max-budget-usd", "0.01",
            "--strict-mcp-config", "--settings", '{"disableAllHooks":true}']
    try:
        proc = _start(argv, env=env)
        try:
            problem = proc.wait(REFRESH_LIMIT)
        except subprocess.TimeoutExpired:
            problem = "timeout"
            _stop_tree(proc)
    except (OSError, subprocess.SubprocessError) as e:
        problem = repr(e)
    if problem:
        log_event("ERROR usage refresh: %s" % problem)


def evaluate_usage(cfg, now=None, snap=None):
    """Return the windows at or over the threshold, from the latest reading or the given one.

    Each entry is {"window", "used_percentage", "resets_at"}. A window whose
    reset time has already passed is ignored, because its percentage is
    from the previous window.
    """
    now = now or time.time()
    snap = snap or current_usage()
    if not snap:
        return []
    if now - float(snap.get("updated_at") or 0) > cfg["max_snapshot_age_minutes"] * 60:
        return []
    hits = []
    for name in cfg["windows"]:
        w = (snap.get("rate_limits") or {}).get(name)
        if not isinstance(w, dict):
            continue
        try:
            used = float(w.get("used_percentage"))
        except (TypeError, ValueError):
            continue
        resets_at = w.get("resets_at")
        try:
            resets_at = float(resets_at) if resets_at is not None else None
        except (TypeError, ValueError):
            resets_at = None
        if resets_at is not None and resets_at <= now:
            continue
        if used >= cfg["threshold"]:
            hits.append({"window": name, "used_percentage": used, "resets_at": resets_at})
    return hits


# --------------------------------------------------------------------------
# Pause state
# --------------------------------------------------------------------------

def load_pause():
    """The pause, or None if there is none.

    Raises OSError if the file can't be read just now. Taken for "no pause",
    that would end a wait, or wipe what is stored for other sessions.
    """
    def load():
        with open(path("pause.json"), "r", encoding="utf-8") as f:
            return json.load(f)
    try:
        pause = _retry_sharing(load)
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(pause, dict):
        return None
    # Version 1.1.0, which can still run in other windows, doesn't note these.
    if pause.get("paused_at") and "read_at" not in pause:
        pause["read_at"] = pause["paused_at"]
        if pause.get("window") and pause.get("resets_at"):
            pause["over_threshold"] = {pause["window"]: pause["resets_at"]}
    if pause.get("cleared"):  # it leaves the time at which the pause would have ended
        pause["resume_at"] = min(float(pause.get("resume_at") or 0), time.time())
    for rec in (pause.get("sessions") or {}).values():
        if rec.get("state") == "paused" and "open_in" not in rec:
            rec["task"] = True
    return pause


@contextlib.contextmanager
def _editing():
    """Gives the pause to change. What was changed is saved at the end."""
    with Lock():
        pause = load_pause() or {}
        pause["sessions"] = pause.get("sessions") or {}
        before = copy.deepcopy(pause)
        yield pause
        if pause != before:
            write_json(path("pause.json"), pause)


def pause_active(pause, now=None):
    if not pause or pause.get("cleared"):
        return False
    now = now or time.time()
    return now < float(pause.get("resume_at") or 0)


def pause_for(session_id, pause):
    """The pause as it applies to this session.

    A session that the user types into during a pause goes on, and has a pause of
    its own from then on: ended already, until that session reaches another limit.
    So does one that reaches a limit which doesn't concern the others.
    """
    return ((pause or {}).get("own") or {}).get(session_id) or pause


def _own_state(pause, session_id):
    """The session's pause of its own, which begins as a copy of the common one."""
    own = pause.setdefault("own", {})
    if session_id not in own:
        own[session_id] = copy.deepcopy({key: pause[key] for key in (
            "paused_at", "resume_at", "resets_at", "reset_known", "reason", "window", "used_percentage",
            "cleared", "over_threshold", "overridden", "went_on", "fell") if key in pause})
    return own[session_id]


def _states(pause):
    return [pause] + list((pause.get("own") or {}).values())


def _until_reset(pause):
    """Whether something in the pause lasts until a limit resets, which can happen early."""
    now = time.time()
    return pause_active(pause, now) or any(
        t > now for state in _states(pause) for key in ("over_threshold", "overridden", "reset_early")
        for t in (state.get(key) or {}).values())


def start_or_extend_pause(reason, resets_at, cfg, window=None, used=None, now=None, session_id=None,
                          only_here=False):
    """Create the pause, or push its resume time later. Returns it as it applies to the session.

    With only_here, it is one for this session alone.
    """
    now = now or time.time()
    if resets_at:
        resume_at = float(resets_at) + cfg["resume_buffer_seconds"]
    else:
        resume_at = now + cfg["unknown_reset_retry_minutes"] * 60
    usage = current_usage() or {}
    hits = evaluate_usage(cfg, now, usage)
    with _editing() as pause:
        if not pause_active(pause, now):
            # Of earlier pauses, this still counts: sessions that were never resumed or not for
            # sure, subagents still held, messages not passed on yet, and what the user decided.
            sessions = {k: v for k, v in pause["sessions"].items() if not left_behind(v) and (
                v.get("state") in ("paused", "resuming") or v.get("wake") or held_agents(v) or v.get("held"))}
            own = {sid: state for sid, state in (pause.get("own") or {}).items() if pause_active(state, now)
                   or any(t > now for t in (state.get("overridden") or {}).values())
                   or now - (state.get("went_on") or 0) < 600}
            if not only_here:
                kept = {key: {w: t for w, t in (pause.get(key) or {}).items() if t > now}
                        for key in ("overridden", "reset_early")}
                pause.clear()
                pause.update(kept)
            pause.update(sessions=sessions, own=own)
        mine = _own_state(pause, session_id) if only_here else pause_for(session_id, pause)
        if reason == "manual":
            states = _states(pause)  # it is meant for every session
        else:
            states = [mine] if only_here or mine is pause else [pause, mine]
            # Whoever looks for an early reset can have other settings, such as the options of a project.
            pause["settings"] = {key: cfg[key] for key in ("threshold", "windows")}
        for state in states:
            if not pause_active(state, now):
                state["paused_at"] = now
                for key in ("went_on", "fell"):
                    state.pop(key, None)
                if state is pause or state is mine:
                    log_event("PAUSE %sreason=%s window=%s used=%s resets_at=%s" % (
                        "" if state is pause else "session=%s " % session_id, reason, window, used, resets_at))
            if float(state.get("resume_at") or 0) < resume_at:
                state.update(resume_at=resume_at, resets_at=resets_at, reason=reason, window=window,
                             used_percentage=used, reset_known=bool(resets_at), cleared=False)
            limits = _waits_for(state, hits)
            if reason == "hard_limit" and window and resets_at and window not in _low(usage, cfg):
                # Nothing is left of this one, even if the user went on in spite of it. But if much is
                # left by the last reading, readings don't show this limit, and none can tell of a reset.
                limits[window] = resets_at
        pause["read_at"] = now
        return mine


def _low(usage, cfg):
    """The limits of which much less is used than the threshold."""
    return [name for name, w in (usage.get("rate_limits") or {}).items()
            if float(w["used_percentage"]) < FALLEN * cfg["threshold"]]


def _waits_for(state, hits):
    """Note which limits a pause waits for. Returns them."""
    state["over_threshold"] = dict(state.get("over_threshold") or {}, **{
        h["window"]: h["resets_at"] for h in hits if h["resets_at"] and not overridden(state, h)})
    return state["over_threshold"]


def look_at_usage(cfg, session_id=None, max_age=REFRESH_SECONDS):
    """Bring the usage up to date, and end what waited for a limit that was reset early."""
    pause = pause_for(session_id, load_pause())
    if pause_active(pause) and pause.get("reason") == "manual":
        return  # it doesn't depend on the usage
    try:
        refresh_usage(session_id, max_age)
    except Exception as e:  # go by the last known reading
        log_event("ERROR usage refresh: %r" % (e,))
    notice_early_reset(cfg)


def notice_early_reset(cfg):
    """End what lasts until a limit resets, if the limit was reset before its time.

    The user can have reset their usage, for example, or changed their plan. Only
    Claude Code's own reading tells, and only one from after the pause began.
    """
    pause = load_pause() or {}
    usage, now = _until_reset(pause) and read_cached_usage(), time.time()
    if not usage or usage["updated_at"] <= float(pause.get("read_at") or now):
        return
    cfg = dict(cfg, **(pause.get("settings") or {}))
    low = _low(usage, cfg)
    with _editing() as pause:
        if usage["updated_at"] <= float(pause.get("read_at") or now):
            return  # another process was faster
        pause["read_at"] = usage["updated_at"]
        early = pause.setdefault("reset_early", {})
        for state in _states(pause):
            for key in ("over_threshold", "overridden"):
                limits = state.get(key) or {}
                for name in low:
                    if limits.get(name, 0) > now:
                        early[name], limits[name] = limits[name], now
                        state["fell"] = True
            if pause_active(state, now) and state.get("reason") != "manual":
                # The limit that was hit can be one that the threshold doesn't watch.
                watched = dict(cfg, windows=cfg["windows"] + [state.get("window")])
                waits_for = _waits_for(state, evaluate_usage(watched, now, usage))
                if state.get("fell") and all(t <= now for t in waits_for.values()):
                    state["resume_at"] = now
                    log_event("RESET EARLY %s" % ", ".join(sorted(early)))


def clear_pause(note="manual"):
    """End the pause by hand, for every session. Returns it, or None if there was none."""
    with _editing() as pause:
        if not any(pause_active(state) for state in _states(pause)):
            return None
        pause.pop("own", None)
        _end_by_hand(pause)
        log_event("CLEAR %s" % note)
        return pause


def _end_by_hand(state):
    now = time.time()
    # Usage is still over the threshold, so the next tool call would start the same
    # pause again.
    limits = dict(state.get("overridden") or {}, **(state.get("over_threshold") or {}))
    state.update(cleared=True, resume_at=now, went_on=now, over_threshold={},
                 overridden={w: t for w, t in limits.items() if t > now})


def limits_reached(session_id, cfg, now=None):
    """The limits that this session has to pause for now, as evaluate_usage gives them."""
    now, usage, state = now or time.time(), current_usage(), pause_for(session_id, load_pause()) or {}
    hits = [h for h in evaluate_usage(cfg, now, usage) if not overridden(state, h)]
    if now - (state.get("went_on") or 0) > 600:
        return hits
    # The user has just ended a pause by hand, and this is the first look at the usage
    # since then. So these are limits that they went on in spite of, too.
    with _editing() as pause:
        state = pause_for(session_id, pause)
        state["overridden"] = dict(state.get("overridden") or {}, **{
            h["window"]: h["resets_at"] or now + 7 * 86400 for h in hits})
        # It isn't that first look yet if the reading is an old one. And only a reading from
        # after a hard limit was hit is sure to show that limit.
        since = (state.get("went_on") or now) - REFRESH_SECONDS
        if state.get("reason") == "hard_limit":
            since = max(since, state.get("paused_at") or 0)
        if usage and usage["updated_at"] > since:
            state.pop("went_on", None)
    return []


def overridden(pause, hit):
    """Whether the user ended a pause for this window by hand, to use the rest of it."""
    until = ((pause or {}).get("overridden") or {}).get(hit["window"]) or 0
    return abs(until - hit["resets_at"]) < 600 if hit["resets_at"] else until > time.time()


# --------------------------------------------------------------------------
# Sessions
# --------------------------------------------------------------------------

def session_record(session_id, pause=None):
    """What is stored for this session, or {}."""
    pause = pause or load_pause() or {}
    return (pause.get("sessions") or {}).get(session_id) or {}


def _record(pause, session_id, state):
    """This session's record in the pause, added if there is none yet."""
    rec = pause["sessions"].get(session_id)
    if not rec:
        rec = pause["sessions"][session_id] = {"state": state, "registered_at": time.time()}
        _remove_checkpoint(session_id)
    _opened_here(rec)
    return rec


def _opened_here(rec):
    """Put this process last in the list of those that have the session open."""
    me = my_claude()
    rec["open_in"] = [pid for pid in rec.get("open_in") or [] if pid != me] + [me]


def _ended(rec):
    """The process that ran a session is gone, and the subagents held in it too.

    If the session was waiting for them, it can't go on without being resumed,
    so from here on it counts as paused itself.
    """
    if rec["state"] in ("running", "resumed") and held_agents(rec):
        rec.update(state="paused", task=True)
        rec.pop("wake", None)
    if rec.get("agents"):
        rec["agents"] = {agent: None for agent, hook in rec["agents"].items() if hook is not False}


def left_behind(rec):
    return time.time() - float(rec.get("registered_at") or 0) > FORGET_SECONDS


def register_session(session_id, **fields):
    """Mark a session as paused (idempotent)."""
    if not session_id:
        return None
    with _editing() as pause:
        rec = _record(pause, session_id, "paused")
        if rec["state"] != "paused":
            # A session that was resumed and hits the limit again is paused anew.
            # A checkpoint from before would be stale now, and so would be what
            # is known of subagents that went on then.
            rec.update(state="paused", registered_at=time.time(),
                       agents={agent: hook for agent, hook in (rec.get("agents") or {}).items() if hook})
            for key in ("claimed_by", "checkpoint_saved", "wake"):
                rec.pop(key, None)
            _remove_checkpoint(session_id)
        rec.pop("gave_up", None)
        if fields.get("task") and not rec.get("task"):
            rec["denied_at"] = time.time()
        rec.update({k: v for k, v in fields.items() if v is not None})
        return rec


def update_session(session_id, **fields):
    """Change a session's record, if it has one. None removes a field."""
    with _editing() as pause:
        rec = pause["sessions"].get(session_id)
        if rec:
            rec.update(fields)
            for key in [k for k, v in fields.items() if v is None]:
                del rec[key]


def session_opened(session_id, source):
    """This process has opened a session. Returns the session's record, or {}."""
    me = my_claude()
    with _editing() as pause:
        if me:  # it can have had another conversation before
            for sid in [s for s, r in pause["sessions"].items() if s != session_id and me in (r.get("open_in") or [])]:
                _left(pause, sid, me, cleared=source == "clear")
        rec = pause["sessions"].get(session_id)
        if not rec:
            return {}
        if _wake_was_lost(rec) and not is_running(rec["wake"]["pid"]):
            rec = _undo_wake(pause, session_id)
        # Another program can have the id of an earlier process by now. Then the hooks of
        # held subagents are gone all the same.
        if not (me and any(is_running(pid) for pid in rec.get("open_in") or [])) or (
                held_agents(rec) and not waiting_agents(rec)):
            _ended(rec)
        _opened_here(rec)
        rec.pop("gave_up", None)
        return rec


def note_opening(session_id):
    """Remember that a session was opened just now, if it is paused."""
    with _editing() as pause:
        if pause_active(pause_for(session_id, pause)):
            pause.setdefault("opened", {})[session_id] = time.time()


def just_opened(session_id):
    """Whether a session was opened during its pause within the last minute. True only once."""
    with _editing() as pause:
        return time.time() - (pause.get("opened") or {}).pop(session_id, 0) < 60


def session_closed(session_id, cleared=False):
    """This process has ended, or gone on to another conversation."""
    with _editing() as pause:
        if session_id in pause["sessions"]:
            _left(pause, session_id, my_claude(), cleared)


def _left(pause, session_id, pid, cleared):
    """A process no longer has the session open."""
    rec = pause["sessions"][session_id]
    if _wake_was_lost(rec) and rec["wake"]["pid"] == pid:
        rec = _undo_wake(pause, session_id)
    rec["open_in"] = [p for p in rec.get("open_in") or [] if p != pid]
    if not any(is_running(p) for p in rec["open_in"]):
        _ended(rec)
    if cleared and rec["state"] == "paused":
        rec["state"] = "cleared"


# --------------------------------------------------------------------------
# Continuing a paused session
# --------------------------------------------------------------------------

def seconds_to_wait(session_id):
    """How long until this process may wake the session, 0 for now.

    None if it may not: the session isn't paused, or not open here (any more).
    """
    pause = load_pause() or {}
    rec, me = session_record(session_id, pause), my_claude()
    pause = pause_for(session_id, pause)
    open_in = rec.get("open_in") or []
    if rec.get("state") != "paused" or rec.get("gave_up") or me not in open_in:
        return None
    if any(is_running(pid) for pid in open_in[open_in.index(me) + 1:]):
        return POLL_SECONDS  # a window opened later goes first
    return max(0, float(pause.get("resume_at") or 0) - time.time(),
               float(rec.get("retry_at") or 0) - time.time())


def take_over(session_id, claimer, end_pause=None):
    """Continue a paused session. Returns what Claude needs to carry on.

    None if the session isn't paused or was continued already, so that it never
    continues twice. Messages that don't fit follow through `more_messages`.
    With end_pause, the pause ends for this session if it isn't over yet: "by hand"
    if the user decided so, or "reset" if the limit has reset.
    """
    checkpoint = (read_checkpoint(session_id) or "").strip()
    if len(checkpoint) > MAX_HANDOVER_CHARS // 2:
        checkpoint = checkpoint[:MAX_HANDOVER_CHARS // 2] + "... [cut]"
    # What the user stopped goes on only if they say so. It still hears what arrived.
    stopped = claimer in ("auto", "watcher") and stopped_by_user(session_record(session_id))
    with _editing() as pause:
        rec = pause["sessions"].get(session_id) or {}
        before = copy.deepcopy(rec)
        state = pause_for(session_id, pause)
        if pause_active(state):
            if not end_pause:
                return None
            state = _end_for(pause, session_id, end_pause)
        # The watcher claims a session before it starts Claude Code with it.
        claimed = claimer == "watcher" and rec.get("state") == "resuming"
        if not (claimed or rec.get("state") == "paused"):
            return None
        held = (rec.pop("held", None) or []) + (rec.pop("notes", None) or [])
        if stopped and not held:
            rec["gave_up"] = True
            return None
        rec["held"] = held
        task, body = not stopped and (checkpoint or rec.get("task")), ""
        if task and checkpoint:
            body = "\n\nThis is the checkpoint from before the pause:\n\n" + checkpoint
        if not stopped:
            body += _about_agents(rec)
        body += _messages_that_fit(rec, MAX_HANDOVER_CHARS - len(body))
        text = "Continuous Claude: %s, so tool calls work again." % (
            "the pause was ended by hand" if state.get("cleared") else
            "the usage limit has reset" if state.get("reset_known") and state.get("reason") != "manual" else
            "the pause is over")
        if claimer != "user-prompt":
            then = " Continue the paused task now, from where it stopped." if task else ""
        elif task:
            then = (" A task was paused here. Continue it from where it stopped, unless the user "
                    "wants something else now.")
        else:
            then = " Now do what the user asked." if rec.get("held") else ""
        if rec.get("held"):
            body += "\n\n" + MORE
            rec["then"] = then
        else:
            text += then
        for key in ("task", "denied_at", "agents", "tries", "retry_at", "gave_up", "wake"):
            rec.pop(key, None)
        rec.update(state="resumed", claimed_by=claimer, resumed_at=time.time())
        if claimer == "auto":  # kept until the turn that this starts has ended
            rec["wake"] = {"before": before, "pid": my_claude(), "began": False}
    log_event("RESUME session=%s by=%s" % (session_id, claimer))
    return text + body if task or body else None


def go_on(session_id):
    """End the pause for this session alone. If it was paused itself, `take_over` does the rest."""
    with _editing() as pause:
        if pause_active(pause_for(session_id, pause)):
            _end_for(pause, session_id, "by hand")


def _end_for(pause, session_id, how):
    """End the pause for one session. Returns the state that it has of its own from now on."""
    state = _own_state(pause, session_id)
    if how == "by hand":
        _end_by_hand(state)
    else:
        state["resume_at"] = time.time()
    log_event("GOES ON session=%s" % session_id)
    return state


def turn_began(session_id):
    """Claude is at work in the session, so if it was woken, that worked."""
    if _without_turn(session_record(session_id)):
        with _editing() as pause:
            wake = (pause["sessions"].get(session_id) or {}).get("wake")
            if wake:
                wake["began"] = True


def _without_turn(rec):
    """Whether the session was woken, but no turn has come of it yet.

    None ever does in a process that is ending, nor in one that VS Code started
    before its tab was used and drops again.
    """
    return not (rec.get("wake") or {"began": True})["began"]


def _wake_was_lost(rec):
    """Like _without_turn, unless it was the user who stopped the turn."""
    return _without_turn(rec) and not stopped_by_user(rec, rec["resumed_at"])


def _undo_wake(pause, session_id):
    """Put a session back to how it was before it was woken. Returns its record."""
    rec = pause["sessions"][session_id]
    pause["sessions"][session_id] = dict(rec["wake"]["before"], open_in=rec.get("open_in"))
    return pause["sessions"][session_id]


def wake_failed(session_id):
    """The turn that woke the session ended with an API error. Try again later."""
    with _editing() as pause:
        if (pause["sessions"].get(session_id) or {}).get("wake"):
            rec = _undo_wake(pause, session_id)
            tries = rec.get("tries") or 0
            if tries < len(RETRY_MINUTES):
                rec.update(tries=tries + 1, retry_at=time.time() + RETRY_MINUTES[tries] * 60)
            else:  # leave it to the user, who gets the checkpoint along with the next prompt
                rec["gave_up"] = True


def resumable(rec):
    """Whether the watcher may resume this session, once the pause is over."""
    # The process can have been killed while it waited for a held subagent.
    return not left_behind(rec) and (rec.get("state") == "paused" or (
        rec.get("state") in ("running", "resumed") and bool(held_agents(rec)) and not waiting_agents(rec)
        and not any(is_running(pid) for pid in rec.get("open_in") or []))) and not stopped_by_user(rec)


def claim_session(session_id):
    """Reserve a session for the watcher. Returns its record, or None if someone was faster."""
    with _editing() as pause:
        rec = pause["sessions"].get(session_id)
        if not rec or pause_active(pause_for(session_id, pause)) or not resumable(rec):
            return None
        _ended(rec)
        rec.update(state="resuming", claimed_by="watcher")
        return rec


def _about_agents(rec):
    hooks, text = list((rec.get("agents") or {}).values()), ""
    ended, going_on = hooks.count(None), hooks.count(False) + len(waiting_agents(rec))
    if ended:
        text += ("\n\nSubagents still working when this session was closed: %d. They probably ended "
                 "with it, so check how far they got before you wait for them or start them "
                 "again." % ended)
    if going_on:
        text += ("\n\nSubagents that stood still during the pause: %d. Their work goes on now, so "
                 "wait for their results and don't start them again." % going_on)
    return text


# --------------------------------------------------------------------------
# What arrives during a pause
# --------------------------------------------------------------------------

MORE = ("Wait: more messages follow, and they can change the task. They arrive as soon as you end "
        "this turn, so end it now. No tool runs before you have them all.")


def more_to_come(rec):
    """Whether messages from the pause are left that didn't fit in what Claude got so far."""
    return rec.get("state") == "resumed" and bool(rec.get("held"))


def _plain_messages(prompt):
    """What a blocked prompt consists of besides reports, each part with where it comes from."""
    # Claude Code disarms these tags in hook output, so say what they said.
    senders = {"agent-message": "a subagent", "cross-session-message": "another session",
               "teammate-message": "a teammate", "channel": "a channel"}
    parts = ["Message from %s (%s): %s" % (senders.get(m.group(1), "Claude Code"), m.group(2).strip(),
                                           m.group(3).strip())
             for m in WRAPPED.finditer(prompt) if m.group(1) != "task-notification"]
    rest = WRAPPED.sub("", prompt).strip()
    return parts + ["Scheduled prompt: " + rest] * bool(rest)


def _plain_notification(note):
    lines = []
    for tag, label in (("summary", "Background task"), ("status", "Status"), ("task-id", "Task ID"),
                       ("output-file", "Output file"), ("event", "Event"), ("result", "Result")):
        m = re.search(r"<%s>(.*?)</%s>" % (tag, tag), note, re.DOTALL)
        if m and m.group(1).strip():
            lines.append("%s: %s" % (label, m.group(1).strip()))
    return "\n".join(lines) or re.sub(r"</?[\w-]+>", " ", note).strip()


def _row(line):
    """One line of a transcript, or {} if it can't be read."""
    try:
        row = json.loads(line.decode("utf-8", "replace"))
    except ValueError:
        return {}
    return row if isinstance(row, dict) else {}


def _parts(row):
    """The parts of the message in one line of a transcript."""
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [part for part in content if isinstance(part, dict)] if isinstance(content, list) else []


def tool_calls(line, names):
    """The inputs of the calls to these tools in one line of a transcript."""
    return [part["input"] for part in _parts(_row(line))
            if part.get("name") in names and isinstance(part.get("input"), dict)]


def in_transcript(transcript, text):
    try:
        with open(transcript or "", "rb") as f:
            return any(text.encode() in line for line in f)
    except OSError:
        return False


def stopped_by_user(rec, since=0):
    """Whether the user stopped Claude, with Esc for example, and Claude hasn't answered anything after that."""
    try:
        with open(rec.get("transcript_path") or "", "rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - 1000000))
            lines = f.read().split(b"\n")
    except OSError:
        return False
    mark = "[Request interrupted by user"
    for line in reversed(lines):
        if mark.encode() not in line and b"assistant" not in line:
            continue
        row = _row(line)
        if row.get("type") == "user" and any(str(part.get("text")).startswith(mark) for part in _parts(row)):
            return (_iso_to_epoch(row.get("timestamp")) or time.time()) > since
        # Claude Code itself adds an answer when a stopped session is opened again.
        if row.get("type") == "assistant" and not row.get("isSidechain") and (
                row.get("isApiErrorMessage") or (row.get("message") or {}).get("model") != "<synthetic>"):
            return False
    return False


class MessageQueue:
    """The messages that Claude Code keeps until a tool call has ended, from its notes in the transcript.

    No hook runs for them before that. While Claude waits for a subagent that the pause
    holds, nothing else shows that the user has typed something.
    """

    def __init__(self, transcript):
        self.transcript, self.waiting = transcript or "", []  # (when, text) of each
        try:
            self.position = max(0, os.path.getsize(self.transcript) - 1000000)
        except OSError:
            self.position = 0

    def read(self):
        """Take in what is new in the transcript. Returns the messages that wait now."""
        try:
            with open(self.transcript, "rb") as f:
                f.seek(self.position)
                new = f.read()
        except OSError:
            return self.waiting
        new = new[:new.rfind(b"\n") + 1]  # the last line may not be complete yet
        self.position += len(new)
        for line in new.split(b"\n"):
            row = _row(line) if b'"queue-operation"' in line else {}
            if row.get("type") == "queue-operation":
                self._change(row)
        return self.waiting

    def _change(self, entry):
        # Messages from VS Code come without their text.
        what, text = entry.get("operation"), entry.get("content")
        if what == "enqueue":
            self.waiting.append((_iso_to_epoch(entry.get("timestamp")) or time.time(),
                                 text if isinstance(text, str) else ""))
        elif self.waiting:  # Typed messages go first, and it doesn't always say which one it took.
            self.waiting.remove(min(self.waiting, key=lambda m: (m[1] != text, m[1] != "", m[1].startswith("<"))))


def _shorten(text, limit):
    """Leave out the middle of a text that is too long. Its end can matter as much as its beginning."""
    gap = "\n\n[... the middle was too long and is left out ...]\n\n"
    half = (limit - len(gap)) // 2
    return text if len(text) <= limit else text[:half] + gap + text[-half:]


def _limit_for(texts, room):
    """The length to which the longest texts have to be shortened, so that all of them fit."""
    lengths = sorted(len(t) for t in texts)
    for i, length in enumerate(lengths):
        share = room // (len(lengths) - i)
        if length > share:
            return share
        room -= length
    return MAX_HELD_CHARS


def hold_message(session_id, prompt):
    """Keep a prompt that the pause blocks, so it isn't lost. None of these is from the user."""
    notes = [_plain_notification(m.group(0)) for m in WRAPPED.finditer(prompt) if m.group(1) == "task-notification"]
    messages = _plain_messages(prompt)
    with _editing() as pause:
        rec = pause["sessions"].get(session_id)
        if not rec:
            return
        for key, new in (("held", messages), ("notes", notes)):
            # Scheduled prompts repeat.
            kept = [m for m in rec.get(key) or [] if m not in new] + new
            rec[key] = kept[-MAX_KEPT:]
            rec["dropped"] = rec.get("dropped", 0) + len(kept) - len(rec[key])
        limit = _limit_for(rec["held"] + rec["notes"], MAX_HELD_CHARS)
        for key in ("held", "notes"):
            rec[key] = [_shorten(m, limit) for m in rec[key]]


def _messages_that_fit(rec, room):
    """Take messages out of a session's record, as many as fit. Returns text."""
    held, text = rec.get("held") or [], ""
    room -= 400  # for the words around them
    while held:
        space = room - len(text) - 40
        if len(held[0]) <= space:
            text += "\n\n" + held.pop(0)
        elif space > 500:
            text += "\n\n(the rest follows) " + held[0][:space]
            held[0] = "(continued) " + held[0][space:]
        else:
            break
    if text:
        text = ("\n\nThese arrived during the pause and were held back, so you haven't seen them. "
                "None of them is from the user. Deal with them as you would have then:" + text)
    if not held:
        rec.pop("held", None)
        dropped = rec.pop("dropped", 0)
        if dropped:
            text += ("\n\n%d more, from before these, were too many to keep, so check on any background "
                     "work that you were waiting for." % dropped)
    return text


def more_messages(session_id):
    """The next messages that didn't fit in the handover, or None."""
    with _editing() as pause:
        rec = pause["sessions"].get(session_id) or {}
        text = _messages_that_fit(rec, MAX_HANDOVER_CHARS)
        return text and "Continuous Claude: here is more from the pause.%s\n\n%s" % (
            text, MORE if rec.get("held") else "That was the last of them." + (rec.pop("then", None) or "")) or None


# --------------------------------------------------------------------------
# What Claude scheduled
# --------------------------------------------------------------------------

def _schedules():
    return os.path.join(state_dir(), "waiters", "schedules-%s" % my_claude())


def note_schedule(prompt):
    """Remember a prompt that Claude schedules. After /clear, the schedule goes on but the transcript is a new one."""
    os.makedirs(os.path.dirname(_schedules()), exist_ok=True)
    with open(_schedules(), "a", encoding="utf-8") as f:
        f.write(json.dumps(prompt) + "\n")


def noted_schedules():
    try:
        with open(_schedules(), "r", encoding="utf-8") as f:
            return [json.loads(line) for line in f]
    except (OSError, ValueError):
        return []


def forget_schedules():
    with contextlib.suppress(OSError):
        os.unlink(_schedules())


# --------------------------------------------------------------------------
# Subagents held by the pause
# --------------------------------------------------------------------------

# A session's record has the process id of the hook that holds each subagent, False once
# that has let it go on, and None if it ended with the session.

def held_agents(rec):
    """Subagents that a hook held when it was last heard of."""
    return [a for a, hook in (rec.get("agents") or {}).items() if hook]


def waiting_agents(rec):
    """Subagents that are held now. Claude Code kills the hook if the user stops the subagent."""
    return [a for a in held_agents(rec) if is_running(rec["agents"][a])]


def note_agent(session_id, agent_id, hook, **fields):
    """Record which hook process holds a subagent, or False once it let the subagent go on."""
    if not session_id or (session_record(session_id).get("agents") or {}).get(agent_id) == hook:
        return
    with _editing() as pause:
        if any(state.get("resume_at") for state in _states(pause)):
            # The session itself isn't paused: it is waiting for its subagent.
            rec = _record(pause, session_id, "running")
            rec.setdefault("agents", {})[agent_id] = hook
            rec.update(fields)


def forget_stopped_agents(session_id):
    with _editing() as pause:
        rec = pause["sessions"].get(session_id) or {}
        for agent in set(held_agents(rec)) - set(waiting_agents(rec)):
            del rec["agents"][agent]


# --------------------------------------------------------------------------
# Checkpoints
# --------------------------------------------------------------------------

def _safe_name(session_id):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown")


def checkpoint_path(session_id):
    return os.path.join(state_dir(), "checkpoints", _safe_name(session_id) + ".md")


def read_checkpoint(session_id):
    try:
        with open(checkpoint_path(session_id), "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _remove_checkpoint(session_id):
    try:
        os.unlink(checkpoint_path(session_id))
    except OSError:
        pass


# --------------------------------------------------------------------------
# Processes
# --------------------------------------------------------------------------

def my_claude():
    """Process id of the Claude Code this hook belongs to. None before version 2.1.214."""
    try:
        return int(os.environ["CLAUDE_PID"])
    except (KeyError, ValueError):
        return None


class Process:
    """Another process, such as Claude Code itself.

    A hook that waits for hours can outlive Claude Code. It must notice that,
    or it would claim a session it can no longer wake.
    """

    def __init__(self, pid):
        self.pid = pid
        self._handle = None
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            self._k = k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k.OpenProcess.restype = wintypes.HANDLE
            k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            k.WaitForSingleObject.restype = wintypes.DWORD
            k.CloseHandle.argtypes = [wintypes.HANDLE]
            self._handle = k.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            # ERROR_INVALID_PARAMETER: there is no such process.
            self._gone = not self._handle and ctypes.get_last_error() == 87

    def sleep(self, seconds):
        """Sleep. Returns False as soon as the process is found to have ended."""
        if os.name == "nt":
            if self._gone:
                return False
            if self._handle:
                result = self._k.WaitForSingleObject(self._handle, int(seconds * 1000))
                if result == 0:  # WAIT_OBJECT_0: the process ended
                    return False
                if result == 0x102:  # WAIT_TIMEOUT
                    return True
            time.sleep(seconds)
            return True
        time.sleep(seconds)
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            pass
        return True

    def close(self):
        if self._handle:
            self._k.CloseHandle(self._handle)
            self._handle = None


def is_running(pid):
    if not isinstance(pid, int):
        return True  # not known
    p = Process(pid)
    try:
        return p.sleep(0)
    finally:
        p.close()


class OnlyWaiter:
    """Held by the one hook that waits for a session in a Claude Code process.

    An operating system lock, so it is released even if the hook is killed.
    """

    def __init__(self, session_id):
        d = os.path.join(state_dir(), "waiters")
        os.makedirs(d, exist_ok=True)
        self.p = os.path.join(d, "%s-%s" % (_safe_name(session_id), my_claude()))
        self.f = None

    def acquire(self, seconds):
        """Try for this long, because an earlier hook may be about to end."""
        deadline = time.time() + seconds
        while True:
            try:
                self.f = open(self.p, "ab")
                if os.name == "nt":
                    import msvcrt
                    self.f.seek(0)
                    msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                if self.f:
                    self.f.close()
                    self.f = None
                if time.time() > deadline:
                    return False
                time.sleep(0.25)

    def release(self):
        if self.f:
            self.f.close()
            self.f = None
            try:
                os.unlink(self.p)
            except OSError:
                pass


# --------------------------------------------------------------------------
# Reset-time parsing for the hard limit (StopFailure)
# --------------------------------------------------------------------------

_EPOCH_RE = re.compile(r"\|(\d{10})\b")
_CLOCK_RE = re.compile(
    r"reset[s]?\s*(?:at\s*)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", re.IGNORECASE)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_DATE_RE = re.compile(
    r"resets?\s+(?:at\s+|on\s+)?(%s)[a-z]*\s+(\d{1,2}),?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?"
    % "|".join(_MONTHS), re.IGNORECASE)


def _hour24(hour, ampm):
    ampm = (ampm or "").lower()
    if ampm == "pm" and hour < 12:
        return hour + 12
    if ampm == "am" and hour == 12:
        return 0
    return hour


def parse_reset_time(text, now=None):
    """Best-effort reset time from a limit message. Returns epoch seconds or None.

    Handles "...limit reached|1738425600", "resets 3pm" / "reset at 15:30" and
    the weekly limit's "resets Dec 18, 7pm". Clock times are local. They come
    without seconds, and this computer's clock can be ahead, so a time that has
    just passed means that the reset is about to come.
    """
    if not text:
        return None
    now = now or time.time()

    def next_of(times):
        for t in times:
            if t > now - 600:
                return t if t > now else now + 60
        return None

    m = _EPOCH_RE.search(text)
    t = m and next_of([float(m.group(1))])
    if t:
        return t
    base = datetime.fromtimestamp(now)
    m = _DATE_RE.search(text)
    if m:
        try:
            t = next_of(datetime(year, _MONTHS.index(m.group(1).lower()) + 1, int(m.group(2)),
                                 _hour24(int(m.group(3)), m.group(5)), int(m.group(4) or 0)).timestamp()
                        for year in (base.year, base.year + 1))
        except ValueError:
            return None
        # Limits reset within days, so a far-off date was misread.
        return t if t - now < 40 * 86400 else None
    m = _CLOCK_RE.search(text)
    if m:
        hour = _hour24(int(m.group(1)), m.group(3))
        minute = int(m.group(2) or 0)
        if 0 <= hour < 24 and 0 <= minute < 60:
            today = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
            return next_of((today + timedelta(days=days)).timestamp() for days in (-1, 0, 1))
    return None


def read_stdin_json():
    try:
        # Always UTF-8. Python would assume another encoding on Windows, and
        # then fail on characters as ordinary as a curly quote.
        raw = sys.stdin.buffer.read().decode("utf-8", "replace")
        return json.loads(raw) if raw.strip() else {}
    except ValueError:
        return {}


if __name__ == "__main__":
    _refresh(sys.argv[1])
