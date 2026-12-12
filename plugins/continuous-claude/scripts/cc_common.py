"""Shared helpers for Continuous Claude (Python 3 stdlib only).

State lives in one directory shared by every Claude Code session on the
machine, because usage limits are per account, not per session:

    $CONTINUOUS_CLAUDE_HOME            (if set), otherwise
    $CLAUDE_CONFIG_DIR/continuous-claude  (if set), otherwise
    ~/.claude/continuous-claude

Files in it:
    usage.json        latest rate-limit snapshot written by the status line bridge
    pause.json        the active pause, if any, and the sessions it paused
    checkpoints/      one <session_id>.md per paused session
    config.json       optional overrides (see DEFAULTS)
    events.log        one line per pause / resume, for troubleshooting
"""

import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta

CHECKPOINT_MARKER = "CONTINUOUS-CLAUDE CHECKPOINT"

DEFAULTS = {
    # Pause when any watched window reaches this percentage.
    "threshold": 95.0,
    # Which status-line rate_limits windows to watch.
    "windows": ["five_hour", "seven_day"],
    # Seconds to wait after the reported reset time before resuming.
    "resume_buffer_seconds": 120,
    # Refuse new prompts typed into a paused session (slash commands of this
    # plugin always get through).
    "block_prompts_while_paused": True,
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
    "block_prompts_while_paused": "bool",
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
        if kind == "bool":
            if isinstance(value, bool):
                return value
            return str(value).strip().lower() in ("1", "true", "yes", "on")
        if kind in (int, float):
            return kind(value)
    except (TypeError, ValueError):
        return None
    return value


def load_config():
    cfg = dict(DEFAULTS)
    file_cfg = read_json(path("config.json")) or {}
    for k, v in file_cfg.items():
        if k in cfg:
            c = _coerce(k, v) if k in OPTION_TYPES else v
            if c is not None:
                cfg[k] = c
    # Plugin userConfig values (exported to hooks) win over config.json,
    # and CONTINUOUS_CLAUDE_* environment variables win over both.
    for prefix in ("CLAUDE_PLUGIN_OPTION_", "CONTINUOUS_CLAUDE_"):
        for k in OPTION_TYPES:
            raw = os.environ.get(prefix + k.upper())
            if raw not in (None, ""):
                c = _coerce(k, raw)
                if c is not None:
                    cfg[k] = c
    return cfg


# --------------------------------------------------------------------------
# JSON file helpers (atomic writes, tolerant reads)
# --------------------------------------------------------------------------

def read_json(p):
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_json(p, data):
    d = os.path.dirname(p)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_text(p, text):
    d = os.path.dirname(p)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".md")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, p)


class Lock:
    """Coarse cross-process lock using O_EXCL on a lock file.

    Used around read-modify-write of pause.json so two sessions (or a hook
    and the watcher) never lose each other's changes. Stale locks older than
    10 seconds are broken.
    """

    def __init__(self, name="pause.lock", timeout=5.0):
        self.p = path(name)
        self.timeout = timeout
        self.held = False

    def __enter__(self):
        deadline = time.time() + self.timeout
        while True:
            try:
                fd = os.open(self.p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                self.held = True
                return self
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.p) > 10:
                        os.unlink(self.p)
                        continue
                except OSError:
                    continue
                if time.time() > deadline:
                    return self  # proceed unlocked rather than hang a hook
                time.sleep(0.05)

    def __exit__(self, *exc):
        if self.held:
            try:
                os.unlink(self.p)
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


def evaluate_usage(cfg, now=None):
    """Return the windows at or over the threshold, from the latest snapshot.

    Each entry is {"window", "used_percentage", "resets_at"}. A window whose
    reset time has already passed is ignored, because its percentage is
    from the previous window.
    """
    now = now or time.time()
    snap = read_json(path("usage.json"))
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
    return read_json(path("pause.json"))


def pause_active(pause, now=None):
    if not pause or pause.get("cleared"):
        return False
    now = now or time.time()
    return now < float(pause.get("resume_at") or 0)


def start_or_extend_pause(reason, resets_at, cfg, window=None, used=None, now=None):
    """Create the pause, or push its resume time later. Returns the pause."""
    now = now or time.time()
    if resets_at:
        resume_at = float(resets_at) + cfg["resume_buffer_seconds"]
    else:
        resume_at = now + cfg["unknown_reset_retry_minutes"] * 60
    with Lock():
        pause = load_pause()
        if not pause_active(pause, now):
            sessions = (pause or {}).get("sessions") or {}
            # Keep sessions from an earlier pause that were never resumed.
            sessions = {k: v for k, v in sessions.items() if v.get("state") == "paused"}
            pause = {
                "paused_at": now,
                "sessions": sessions,
                "id": "%d" % int(now),
            }
            log_event("PAUSE reason=%s window=%s used=%s resets_at=%s" % (reason, window, used, resets_at))
        if float(pause.get("resume_at") or 0) < resume_at:
            pause["resume_at"] = resume_at
            pause["resets_at"] = resets_at
            pause["reason"] = reason
            pause["window"] = window
            pause["used_percentage"] = used
            pause["reset_known"] = bool(resets_at)
        pause.pop("cleared", None)
        write_json(path("pause.json"), pause)
        return pause


def register_session(session_id, cwd=None, transcript_path=None, **extra):
    """Attach a session to the current pause record (idempotent)."""
    if not session_id:
        return None
    with Lock():
        pause = load_pause() or {}
        sessions = pause.setdefault("sessions", {})
        rec = sessions.get(session_id)
        if rec is None:
            rec = {"state": "paused", "registered_at": time.time()}
            # A checkpoint left from an earlier pause would be stale now.
            try:
                os.unlink(checkpoint_path(session_id))
            except OSError:
                pass
        if cwd:
            rec["cwd"] = cwd
        if transcript_path:
            rec["transcript_path"] = transcript_path
        rec.update({k: v for k, v in extra.items() if v is not None})
        if rec.get("state") != "paused":
            # A session that was resumed and hits the limit again is paused anew.
            rec["state"] = "paused"
            rec.pop("claimed_by", None)
            rec.pop("checkpoint_saved", None)
        sessions[session_id] = rec
        write_json(path("pause.json"), pause)
        return rec


def update_session(session_id, **fields):
    with Lock():
        pause = load_pause()
        if not pause or session_id not in (pause.get("sessions") or {}):
            return None
        pause["sessions"][session_id].update(fields)
        write_json(path("pause.json"), pause)
        return pause["sessions"][session_id]


def claim_session(session_id, claimer, now=None):
    """Atomically mark a paused session as being resumed. True if we won."""
    now = now or time.time()
    with Lock():
        pause = load_pause()
        if not pause:
            return False
        rec = (pause.get("sessions") or {}).get(session_id)
        if not rec or rec.get("state") != "paused":
            return False
        if pause_active(pause, now):
            return False
        rec["state"] = "resuming"
        rec["claimed_by"] = claimer
        rec["claimed_at"] = now
        write_json(path("pause.json"), pause)
        log_event("RESUME session=%s by=%s" % (session_id, claimer))
        return True


def clear_pause(note="manual"):
    with Lock():
        pause = load_pause()
        if not pause:
            return None
        pause["cleared"] = True
        pause["resume_at"] = time.time()
        write_json(path("pause.json"), pause)
        log_event("CLEAR %s" % note)
        return pause


def checkpoint_path(session_id):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown")
    return os.path.join(state_dir(), "checkpoints", safe + ".md")


def read_checkpoint(session_id):
    try:
        with open(checkpoint_path(session_id), "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


# --------------------------------------------------------------------------
# Reset-time parsing for the hard limit (StopFailure)
# --------------------------------------------------------------------------

_EPOCH_RE = re.compile(r"\|(\d{10})\b")
_CLOCK_RE = re.compile(
    r"reset[s]?\s*(?:at\s*)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", re.IGNORECASE)


def parse_reset_time(text, now=None):
    """Best-effort reset time from a limit message. Returns epoch seconds or None.

    Handles "...limit reached|1738425600" and "resets 3pm" / "reset at 15:30".
    Clock times are read in local time and moved to the next day if past.
    """
    if not text:
        return None
    now = now or time.time()
    m = _EPOCH_RE.search(text)
    if m:
        ts = float(m.group(1))
        if ts > now:
            return ts
    m = _CLOCK_RE.search(text)
    if m:
        hour = int(m.group(1))
        minute = int(m.group(2) or 0)
        ampm = (m.group(3) or "").lower()
        if ampm == "pm" and hour < 12:
            hour += 12
        if ampm == "am" and hour == 12:
            hour = 0
        if 0 <= hour < 24 and 0 <= minute < 60:
            base = datetime.fromtimestamp(now)
            cand = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if cand.timestamp() <= now:
                cand += timedelta(days=1)
            return cand.timestamp()
    return None


def read_stdin_json():
    try:
        raw = sys.stdin.read()
        return json.loads(raw) if raw.strip() else {}
    except ValueError:
        return {}
