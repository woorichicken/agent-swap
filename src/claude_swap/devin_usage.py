"""Read-only Devin usage, taken from the ``/usage`` panel of the ``devin`` CLI.

``devin`` has no non-interactive usage command, so the panel is read in a PTY the
way Antigravity's is. Opening it takes several seconds, and on macOS a Gatekeeper
dialog can hold the program until someone clicks it. Callers therefore never wait:
``read_devin_usage`` returns what the state file holds and, when a new reading is
due, starts ``python -m claude_swap.devin_usage`` in the background. That process
opens ``devin``, reads the panel, stops ``devin``, and rewrites the state file.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from claude_swap import paths
from claude_swap.agent_usage import _number, _parse_duration_seconds, _unavailable

DEVIN_QUERY_TIMEOUT_SECONDS = 30.0
DEVIN_INTERVAL_SECONDS = 600.0
# Wait after the 1st, 2nd, and 3rd+ failure in a row: each try may raise a macOS dialog.
DEVIN_FAILURE_DELAYS_SECONDS = (1800.0, 7200.0, 21600.0)
# A reading older than this is not shown while a new one is being taken.
DEVIN_MAX_READING_AGE_SECONDS = 3600.0
# After this long an unfinished background read is taken for a dead one.
DEVIN_PENDING_SECONDS = 60.0

NO_START = "no response — run devin once in Terminal"
NO_RESPONSE = "no response"
NOT_SIGNED_IN = "not signed in"
CHECKING = "checking, ready in about 15s"
UNEXPECTED_SCREEN = "unexpected devin screen"
READ_FAILED = "background read failed"

_STATE_VERSION = 1
_PTY_COLS = 160
_PTY_ROWS = 50
_SETTLE_SECONDS = 1.0
# Another process's read may have started this much before ours and made ours exit.
_SAME_ATTEMPT_SECONDS = 5.0
_WINDOW_RE = re.compile(
    r"^\s*(Daily|Weekly)\b.*?(\d+(?:\.\d+)?)\s*%\s*used\b(.*)$", re.IGNORECASE
)
_RESET_RE = re.compile(r"\bresets\s+in\s+(.+)", re.IGNORECASE)
_TYPED_COMMAND_RE = re.compile(r"^\s*[❭❯›>]\s*/usage(?![\w-])", re.MULTILINE)
_PROMPT_MARKERS = ("Ask Devin to", "Type @ to mention")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Keep other tools' instructions and skills out of the session devin opens.
_ISOLATED_CONFIG = {
    "version": 1,
    "read_config_from": {
        source: False
        for source in (
            "agents_standard", "cursor", "windsurf", "claude", "copilot",
            "codex", "kiro", "opencode", "zed", "cloud",
        )
    },
    "shell": {"setup_complete": True},
    "theme_mode": "dark",
}


def _state_path() -> Path:
    configured = os.environ.get("ASWAP_DEVIN_CACHE")
    if configured:
        return Path(configured)
    return paths.get_backup_root() / "cache" / "devin_usage.json"


def _isolated_home() -> Path:
    return _state_path().parent / "devin-home"


def _credentials_path() -> Path:
    configured = os.environ.get("ASWAP_DEVIN_HOME")
    if configured:
        return Path(configured) / "credentials.toml"
    data_home = os.environ.get("XDG_DATA_HOME")
    base = Path(data_home) if data_home else Path.home() / ".local" / "share"
    return base / "devin" / "credentials.toml"


# Last background read this process started, as (setup stamp, time).
_last_start: tuple[str, float] | None = None


def _find_binary() -> str | None:
    return shutil.which(os.environ.get("ASWAP_DEVIN_BIN", "devin"))


def _setup_stamp(binary: str) -> str | None:
    """Changes when the login or the installed version does; None without a login."""
    try:
        login = _credentials_path().stat()
    except OSError:
        return None
    return f"{login.st_mtime_ns}:{login.st_size}:{os.path.realpath(binary)}"


def _read_state(stamp: str) -> dict:
    """The stored state, or ``{}`` when there is none for this login and version."""
    try:
        state = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if (
        not isinstance(state, dict) or state.get("schemaVersion") != _STATE_VERSION
        or state.get("stamp") != stamp or not _number(state.get("attemptAt"))
        or not isinstance(state.get("failures"), int)
    ):
        return {}
    return state


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(tmp, path)


def _is_running(state: dict, now: float) -> bool:
    return bool(state.get("pending")) and 0 <= now - state["attemptAt"] < DEVIN_PENDING_SECONDS


def _is_due(state: dict, now: float) -> bool:
    if not state:
        return True
    failures = state["failures"]
    if failures > 0:
        delay = DEVIN_FAILURE_DELAYS_SECONDS[min(failures, len(DEVIN_FAILURE_DELAYS_SECONDS)) - 1]
    else:
        delay = DEVIN_INTERVAL_SECONDS
    return not 0 <= now - state["attemptAt"] < delay


def _shown_reading(state: dict, now: float) -> dict:
    reading = state.get("reading")
    if state.get("failures") and not _is_running(state, now):
        return _unavailable(state.get("reason") or NO_RESPONSE)
    if (
        isinstance(reading, dict) and _number(reading.get("fetchedAt"))
        and now - reading["fetchedAt"] < DEVIN_MAX_READING_AGE_SECONDS
    ):
        return reading
    return _unavailable(CHECKING)


def read_devin_usage(*, force: bool = False, now: float | None = None) -> dict | None:
    """The last Devin reading; starts a background read when one is due.

    Returns ``None`` when ``devin`` is not installed so the row is omitted.
    ``force`` (the menu's "Refresh now") skips the wait after a failure.
    """
    binary = _find_binary()
    if binary is None:
        return None
    if os.name != "posix":
        return _unavailable("not supported on this platform")
    if importlib.util.find_spec("pyte") is None:
        return _unavailable("pyte not installed")
    stamp = _setup_stamp(binary)
    if stamp is None:
        return _unavailable(NOT_SIGNED_IN)
    global _last_start
    current = time.time() if now is None else now
    state = _read_state(stamp)
    if not force and _read_left_no_trace(stamp, state, current):
        started = _last_start[1]
        return _unavailable(CHECKING if current - started < DEVIN_PENDING_SECONDS else READ_FAILED)
    running = bool(state) and _is_running(state, current)
    if not running and (force or _is_due(state, current)):
        _start_background_read(force)
        _last_start = (stamp, current)
        state = {**state, "attemptAt": current, "pending": True}
    return _shown_reading(state, current)


def _read_left_no_trace(stamp: str, state: dict, now: float) -> bool:
    """Whether our last background read never wrote its state, so another would not either."""
    if _last_start is None or _last_start[0] != stamp:
        return False
    started = _last_start[1]
    return (
        state.get("attemptAt", 0) < started - _SAME_ATTEMPT_SECONDS
        and 0 <= now - started < DEVIN_FAILURE_DELAYS_SECONDS[0]
    )


def _start_background_read(force: bool) -> None:
    # -P: without it, -m would import a json.py lying in the folder aswap was called from.
    command = [sys.executable, "-P", "-m", "claude_swap.devin_usage"]
    if force:
        command.append("--force")
    process = subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )
    # The menu bar lives for days: reap the finished read instead of leaving a zombie.
    threading.Thread(target=process.wait, daemon=True).start()


def parse_devin_usage_screen(screen_text: str, *, now: float) -> dict | None:
    """Read the ``Weekly … 7% used · resets in 2d 19h`` lines; None when there are none."""
    windows: dict[str, dict] = {}
    for line in screen_text.splitlines():
        match = _WINDOW_RE.match(line)
        if match is None:
            continue
        reset = _RESET_RE.search(match.group(3))
        seconds = _parse_duration_seconds(reset.group(1)) if reset else None
        windows[match.group(1).lower()] = {
            "usedPercent": float(match.group(2)),
            "resetsAt": None if seconds is None else round(now + seconds),
        }
    if not windows:
        return None
    return {
        "status": "ok", "daily": windows.get("daily"), "weekly": windows.get("weekly"),
        "fetchedAt": now,
    }


def _prepare_home(*, reset_config: bool) -> Path:
    """A home of our own that holds only a link to the login.

    ``devin`` sends the names and descriptions under ``~/.agents/skills`` to its
    server and has no setting to stop it (3000.18.2), so it must not see the real home.
    """
    home = _isolated_home()
    data_dir = home / ".local" / "share" / "devin"
    for folder in (home, data_dir):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    link = data_dir / "credentials.toml"
    login = _credentials_path().absolute()
    if link.exists() and not link.is_symlink():
        # devin replaced the link with a login it renewed. Use it until the user signs in
        # again, and never delete it: it may be the only copy that still works.
        if link.stat().st_mtime < login.stat().st_mtime:
            os.replace(link, link.with_name("credentials.previous.toml"))
    if not link.exists() or (link.is_symlink() and os.readlink(link) != str(login)):
        link.unlink(missing_ok=True)
        link.symlink_to(login)
    config = home / ".config" / "devin" / "config.json"
    if reset_config or not config.exists():
        # devin stores the chosen organization here, which belongs to one login.
        _write_private(config, json.dumps(_ISOLATED_CONFIG, indent=2))
    return home


def _stop(process: subprocess.Popen) -> None:
    """Stop the process group we started, and nothing else."""
    for sig, wait_seconds in ((signal.SIGTERM, 1.0), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass  # macOS reports EPERM for a group whose members have all exited
        try:
            process.wait(timeout=wait_seconds)
        except subprocess.TimeoutExpired:
            pass


def _probe(binary: str, home: Path, workspace: str, *, timeout: float) -> tuple[dict | None, str | None]:
    """Open ``devin`` in a PTY, run ``/usage``, and return ``(reading, failure reason)``."""
    import fcntl
    import pty
    import struct
    import termios

    import pyte

    deadline = time.monotonic() + timeout
    master_fd, slave_fd = pty.openpty()
    process: subprocess.Popen | None = None

    class Terminal(pyte.Screen):
        def write_process_input(self, data: str) -> None:
            os.write(master_fd, data.encode())  # answers cursor and device queries

    screen = Terminal(_PTY_COLS, _PTY_ROWS)
    stream = pyte.ByteStream(screen)
    received = False

    def text() -> str:
        return "\n".join(line.rstrip() for line in screen.display)

    def wait_for(condition, seconds: float) -> bool:
        nonlocal received
        phase_end = min(deadline, time.monotonic() + seconds)
        while not condition():
            remaining = phase_end - time.monotonic()
            if remaining <= 0:
                return False
            if select.select([master_fd], [], [], min(0.2, remaining))[0]:
                try:
                    chunk = os.read(master_fd, 65536)
                except OSError:
                    chunk = b""
                if not chunk:
                    return condition()
                received = True
                stream.feed(chunk)
        return True

    def not_signed_in() -> bool:
        low = text().lower()
        return "not logged in" in low or "log in to devin" in low

    def failure(reason: str) -> tuple[None, str]:
        if not_signed_in():
            return None, NOT_SIGNED_IN
        if not received:
            return None, NO_START if process.poll() is None else "devin exited"
        _write_private(home / "last-failed-screen.txt", _EMAIL_RE.sub("***", text()))
        return None, "devin exited" if process.poll() is not None else reason

    try:
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", _PTY_ROWS, _PTY_COLS, 0, 0))
        env = {k: v for k, v in os.environ.items() if not k.startswith("XDG_")}
        env.update(HOME=str(home), PWD=workspace, TERM="xterm-256color")
        # Through sh, because Popen returns only once exec succeeds and the macOS
        # dialog holds the exec of devin itself. Opening the tty makes it the
        # controlling one, so devin gets a hangup if this process dies.
        process = subprocess.Popen(
            ["/bin/sh", "-c", 'tty=$1; shift; exec "$@" <"$tty"', "sh", os.ttyname(slave_fd),
             binary, "--respect-workspace-trust", "false"],
            stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
            start_new_session=True, env=env, cwd=workspace,
        )
        os.close(slave_fd)
        slave_fd = -1

        # Type only at devin's own prompt: Enter on a login or update question would answer it.
        at_prompt = wait_for(
            lambda: not_signed_in() or any(marker in text() for marker in _PROMPT_MARKERS), timeout
        )
        if not at_prompt or not_signed_in():
            return failure(UNEXPECTED_SCREEN)
        wait_for(lambda: False, _SETTLE_SECONDS)
        os.write(master_fd, b"/usage")
        if not wait_for(lambda: _TYPED_COMMAND_RE.search(text()) is not None, 5.0):
            return failure(UNEXPECTED_SCREEN)
        wait_for(lambda: False, _SETTLE_SECONDS)
        os.write(master_fd, b"\r")
        if not wait_for(
            lambda: not_signed_in() or parse_devin_usage_screen(text(), now=0) is not None, timeout
        ):
            return failure("no usage shown")
        wait_for(lambda: False, _SETTLE_SECONDS)  # let a second line finish drawing
        reading = parse_devin_usage_screen(text(), now=time.time())
        return (reading, None) if reading is not None else failure("no usage shown")
    except OSError as exc:
        return None, f"query failed: {type(exc).__name__}"
    finally:
        if process is not None:
            _stop(process)
        for fd in (slave_fd, master_fd):
            if fd >= 0:
                os.close(fd)


def refresh_devin_state(*, force: bool = False, timeout: float = DEVIN_QUERY_TIMEOUT_SECONDS) -> None:
    """Take one reading and store it. Runs in the background process, one at a time."""
    import fcntl

    binary = _find_binary()
    stamp = _setup_stamp(binary) if binary else None
    if binary is None or stamp is None:
        return
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        previous = _read_state(stamp)
        started = time.time()
        if not force and not _is_due(previous, started):
            return
        # Counted as a failure until it succeeds, so a crash also waits before the next try.
        state = {
            "schemaVersion": _STATE_VERSION, "stamp": stamp, "attemptAt": started, "pending": True,
            "failures": previous.get("failures", 0) + 1, "reason": None,
            "reading": previous.get("reading"),
        }
        _write_private(path, json.dumps(state))
        try:
            home = _prepare_home(reset_config=not previous)
            # Outside the real home, so no parent folder leads devin to the user's own skills.
            with tempfile.TemporaryDirectory(prefix="agent-swap-devin-") as workspace:
                reading, reason = _probe(binary, home, workspace, timeout=timeout)
        except Exception as exc:
            reading, reason = None, f"query failed: {type(exc).__name__}"
        state["pending"] = False
        if reading is not None:
            state.update(failures=0, reading=reading)
        else:
            state["reason"] = reason
        # devin may renew its own login while it runs; that is still the same login.
        state["stamp"] = _setup_stamp(binary) or stamp
        _write_private(path, json.dumps(state))


if __name__ == "__main__":
    refresh_devin_state(force="--force" in sys.argv[1:])
