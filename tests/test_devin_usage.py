"""Devin usage: real screen text, a fake devin in a real PTY, and the background read."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from claude_swap import agent_usage, app_bundle, devin_usage, menubar, snapshot_source

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: PTY and process groups")

NOW = 1_798_115_400.0
WEEKLY_LINE = " Weekly  ▰▱▱▱▱▱▱▱▱▱▱▱▱▱▱▱▱▱▱▱▱  7% used · resets in 2d 19h"
DAILY_LINE = " Daily   ▰▰▰▰▰▱▱▱▱▱▱▱▱▱▱▱▱▱▱▱▱  25% used · resets in 5h 10m"
PROMPT = "❯ Ask Devin to build features, fix bugs, or work on your code"
# The panel devin 3000.18.2 drew on 2026-12-24.
USAGE_SCREEN = f"""\
  Devin CLI
  v3000.18.2
   A few tips to get the most out of this tool:
    2. Confused by all the /models? Here are our tips to pick.
┃ /usage                                                                    21:30
 Usage
{WEEKLY_LINE}
 No usage yet in this session.
{PROMPT}
SWE-2 High                         Type @ to mention files and add them as context
"""


def _pid_gone(pid: int) -> bool:
    found = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True)
    return found.returncode != 0 or "Z" in found.stdout


def _wait_until(condition, seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.02)


@pytest.fixture(autouse=True)
def forget_last_start(monkeypatch):
    monkeypatch.setattr(devin_usage, "_last_start", None)


@pytest.fixture
def signed_in(tmp_path) -> Path:
    login = tmp_path / "devin-login" / "credentials.toml"
    login.parent.mkdir()
    login.write_text("fake = true\n")
    return login


@pytest.fixture
def fake_devin(tmp_path, monkeypatch, signed_in):
    def create(body: str) -> Path:
        binary = tmp_path / "fake devin"
        binary.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
        binary.chmod(0o755)
        monkeypatch.setenv("ASWAP_DEVIN_BIN", str(binary))
        return binary
    return create


def interactive(answer: str, *, before: str = "") -> str:
    """A devin that shows its prompt, echoes what is typed, and answers ``/usage``."""
    return f"""
import os, pathlib, sys, time, tty
{before}
tty.setraw(0)
def show(text):
    sys.stdout.write('\\x1b[2J\\x1b[H' + text.replace('\\n', '\\r\\n')); sys.stdout.flush()
show({PROMPT!r})
typed = ''
while not typed.endswith('\\r'):
    typed += os.read(0, 1).decode()
    show('❭ ' + typed.strip())
assert typed == '/usage\\r', typed
show({answer!r})
time.sleep(60)
"""


@pytest.fixture
def no_background(monkeypatch) -> list[bool]:
    started: list[bool] = []
    monkeypatch.setattr(devin_usage, "_start_background_read", started.append)
    return started


def stored() -> dict:
    return json.loads(devin_usage._state_path().read_text())


# ---- the screen ---------------------------------------------------------------

def test_reads_the_real_usage_screen():
    reading = devin_usage.parse_devin_usage_screen(USAGE_SCREEN, now=NOW)
    assert reading == {
        "status": "ok", "daily": None, "fetchedAt": NOW,
        "weekly": {"usedPercent": 7.0, "resetsAt": round(NOW + (2 * 24 + 19) * 3600)},
    }
    headline, details = agent_usage.agent_menu_rows("devin", reading, now=NOW)
    assert headline == "weekly 7% (2d 19h)"
    assert len(details) == 1 and details[0].startswith("weekly 7% (resets 2d 19h, ")


def test_reads_a_daily_line_next_to_the_weekly_one():
    screen = USAGE_SCREEN.replace(WEEKLY_LINE, f"{DAILY_LINE}\n{WEEKLY_LINE}")
    reading = devin_usage.parse_devin_usage_screen(screen, now=NOW)
    headline, details = agent_usage.agent_menu_rows("devin", reading, now=NOW)
    assert headline == "daily 25% (5h 10m) · weekly 7% (2d 19h)"
    assert len(details) == 2


def test_a_window_without_a_reset_time_keeps_its_percent():
    reading = devin_usage.parse_devin_usage_screen(" Weekly  ▱▱  0% used", now=NOW)
    assert reading["weekly"] == {"usedPercent": 0.0, "resetsAt": None}
    full = devin_usage.parse_devin_usage_screen(" Weekly  ▰▰  100% used · limit reached", now=NOW)
    assert full["weekly"] == {"usedPercent": 100.0, "resetsAt": None}


@pytest.mark.parametrize("screen", [
    "", PROMPT, "Weekly report: tests rose 7%", "Context  40% used", "Timed out fetching account usage.",
])
def test_other_screens_are_not_usage(screen):
    assert devin_usage.parse_devin_usage_screen(screen, now=NOW) is None


# ---- what callers see ---------------------------------------------------------

def test_missing_devin_is_omitted(no_background):
    assert devin_usage.read_devin_usage() is None
    assert no_background == []


def test_without_a_login_devin_is_never_opened(fake_devin, signed_in, no_background):
    fake_devin("pass")
    signed_in.unlink()
    assert devin_usage.read_devin_usage() == {"status": "unavailable", "reason": "not signed in"}
    assert no_background == []


def test_first_read_starts_in_the_background_and_says_so(fake_devin, no_background):
    fake_devin("pass")
    reading = devin_usage.read_devin_usage()
    assert reading == {"status": "unavailable", "reason": devin_usage.CHECKING}
    assert no_background == [False]


def _store(binary: Path, **changes) -> None:
    state = {
        "schemaVersion": 1, "stamp": devin_usage._setup_stamp(str(binary)), "attemptAt": NOW,
        "pending": False, "failures": 0, "reason": None,
        "reading": devin_usage.parse_devin_usage_screen(USAGE_SCREEN, now=NOW), **changes,
    }
    devin_usage._write_private(devin_usage._state_path(), json.dumps(state))


def test_cached_reading_is_reused_then_refreshed_behind_the_old_value(fake_devin, no_background):
    _store(fake_devin("pass"))
    assert devin_usage.read_devin_usage(now=NOW + 599)["weekly"]["usedPercent"] == 7.0
    assert no_background == []
    assert devin_usage.read_devin_usage(now=NOW + 601)["weekly"]["usedPercent"] == 7.0
    assert no_background == [False]


def test_an_old_reading_is_not_shown(fake_devin, no_background):
    _store(fake_devin("pass"))
    later = NOW + devin_usage.DEVIN_MAX_READING_AGE_SECONDS + 1
    assert devin_usage.read_devin_usage(now=later)["reason"] == devin_usage.CHECKING


@pytest.mark.parametrize("failures, delay", [(1, 1800), (2, 7200), (3, 21600), (9, 21600)])
def test_failures_wait_longer_each_time(fake_devin, no_background, failures, delay):
    _store(fake_devin("pass"), failures=failures, reason=devin_usage.NO_START)
    reading = devin_usage.read_devin_usage(now=NOW + delay - 1)
    assert reading == {"status": "unavailable", "reason": devin_usage.NO_START}
    assert no_background == []
    devin_usage.read_devin_usage(now=NOW + delay)
    assert no_background == [False]


def test_refresh_now_skips_the_wait_but_not_a_running_read(fake_devin, no_background):
    binary = fake_devin("pass")
    _store(binary, failures=3)
    devin_usage.read_devin_usage(force=True, now=NOW + 5)
    assert no_background == [True]
    _store(binary, failures=3, pending=True)
    devin_usage.read_devin_usage(force=True, now=NOW + 5)
    assert no_background == [True]


def test_a_read_that_died_counts_as_a_failure(fake_devin, no_background):
    _store(fake_devin("pass"), failures=1, pending=True, reading=None)
    reading = devin_usage.read_devin_usage(now=NOW + devin_usage.DEVIN_PENDING_SECONDS)
    assert reading == {"status": "unavailable", "reason": "no response"}
    assert no_background == []


def test_a_background_read_that_never_starts_is_not_repeated(fake_devin, no_background):
    fake_devin("pass")
    assert devin_usage.read_devin_usage(now=NOW)["reason"] == devin_usage.CHECKING
    assert devin_usage.read_devin_usage(now=NOW + 59)["reason"] == devin_usage.CHECKING
    assert devin_usage.read_devin_usage(now=NOW + 61)["reason"] == devin_usage.READ_FAILED
    assert no_background == [False]
    devin_usage.read_devin_usage(now=NOW + 1800)
    assert no_background == [False, False]


def test_a_renewed_login_is_kept_until_the_user_signs_in_again(fake_devin, signed_in):
    fake_devin("pass")
    home = devin_usage._prepare_home(reset_config=False)
    link = home / ".local/share/devin/credentials.toml"
    assert os.readlink(link) == str(signed_in)
    link.unlink()
    link.write_text("renewed")
    os.utime(signed_in, (NOW, NOW))
    devin_usage._prepare_home(reset_config=False)
    assert link.read_text() == "renewed" and not link.is_symlink()
    os.utime(link, (NOW - 10, NOW - 10))
    devin_usage._prepare_home(reset_config=False)
    assert os.readlink(link) == str(signed_in)
    assert (link.parent / "credentials.previous.toml").read_text() == "renewed"


def test_another_login_drops_the_old_reading_and_the_wait(fake_devin, signed_in, no_background):
    _store(fake_devin("pass"), failures=3)
    signed_in.write_text("another = 'login'\n")
    assert devin_usage.read_devin_usage(now=NOW + 5)["reason"] == devin_usage.CHECKING
    assert no_background == [False]


# ---- opening devin ------------------------------------------------------------

def test_reads_a_pty_devin_in_its_own_home_and_stops_it(fake_devin, signed_in, tmp_path):
    seen = tmp_path / "seen.json"
    fake_devin(interactive(USAGE_SCREEN, before=f"""
import json, subprocess
helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
home = pathlib.Path(os.environ['HOME'])
pathlib.Path({str(seen)!r}).write_text(json.dumps({{
    'pids': [os.getpid(), helper.pid], 'home': str(home), 'cwd': os.getcwd(),
    'login': os.readlink(home / '.local/share/devin/credentials.toml'),
    'sources': json.loads((home / '.config/devin/config.json').read_text())['read_config_from'],
    'foreground': os.tcgetpgrp(0) == os.getpgrp(), 'args': sys.argv[1:],
}}))
"""))
    devin_usage.refresh_devin_state(timeout=20.0)
    state = stored()
    assert state["reason"] is None and state["failures"] == 0 and state["pending"] is False
    assert state["reading"]["weekly"]["usedPercent"] == 7.0
    assert devin_usage._state_path().stat().st_mode & 0o777 == 0o600

    run = json.loads(seen.read_text())
    home = devin_usage._isolated_home()
    assert run["home"] == str(home) and not Path(run["cwd"]).is_relative_to(home)
    assert not Path(run["cwd"]).exists()
    assert run["login"] == str(signed_in)
    assert not any(run["sources"].values())
    assert run["foreground"] is True  # controlling terminal: a hangup reaches devin
    assert run["args"] == ["--respect-workspace-trust", "false"]
    for pid in run["pids"]:
        _wait_until(lambda: _pid_gone(pid))


def test_silent_devin_times_out_is_stopped_and_backs_off(fake_devin, tmp_path):
    pid_file = tmp_path / "pid"
    fake_devin(f"""
import os, pathlib, signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))
time.sleep(60)
""")
    devin_usage.refresh_devin_state(timeout=5.0)
    assert stored()["reason"] == devin_usage.NO_START
    assert stored()["failures"] == 1
    _wait_until(lambda: _pid_gone(int(pid_file.read_text())))
    devin_usage.refresh_devin_state(force=True, timeout=0.2)
    assert stored()["failures"] == 2


def test_unknown_question_gets_no_keys(fake_devin, tmp_path):
    typed = tmp_path / "typed"
    fake_devin(f"""
import os, pathlib, select, time, tty
tty.setraw(0)
print('Update now? [Y/n]  someone@example.com', flush=True)
if select.select([0], [], [], 10)[0]:
    pathlib.Path({str(typed)!r}).write_bytes(os.read(0, 100))
""")
    devin_usage.refresh_devin_state(timeout=5.0)
    assert stored()["reason"] == devin_usage.UNEXPECTED_SCREEN
    assert not typed.exists()
    saved = (devin_usage._isolated_home() / "last-failed-screen.txt").read_text()
    assert "Update now?" in saved and "example.com" not in saved


def test_enter_needs_the_command_in_the_input_line(fake_devin, tmp_path):
    entered = tmp_path / "entered"
    fake_devin(f"""
import os, pathlib, sys, time, tty
tty.setraw(0)
print('Tip: try /usage to see your limits\\r\\n/usage\\r\\n{PROMPT}', flush=True)
typed = b''
while not typed.endswith(b'\\r'):
    typed += os.read(0, 1)
pathlib.Path({str(entered)!r}).write_bytes(typed)
""")
    devin_usage.refresh_devin_state(timeout=15.0)
    assert stored()["reason"] == devin_usage.UNEXPECTED_SCREEN
    assert not entered.exists()


def test_devin_that_says_not_logged_in(fake_devin):
    fake_devin(interactive("Not logged in."))
    devin_usage.refresh_devin_state(timeout=15.0)
    assert stored()["reason"] == "not signed in"


def test_devin_that_exits_at_once(fake_devin):
    fake_devin("raise SystemExit(1)")
    devin_usage.refresh_devin_state(timeout=10.0)
    assert stored()["reason"] == "devin exited"


def test_only_one_read_runs_at_a_time(fake_devin):
    import fcntl
    fake_devin("raise SystemExit('must not run')")
    lock_path = devin_usage._state_path().with_suffix(".lock")
    lock_path.parent.mkdir(parents=True)
    with open(lock_path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        devin_usage.refresh_devin_state(timeout=2.0)
    assert not devin_usage._state_path().exists()


def test_stuck_devin_does_not_hold_up_the_other_agents(fake_devin, monkeypatch, tmp_path):
    monkeypatch.setenv("TMPDIR", str(tmp_path))  # the killed read leaves its folder behind
    pid_file = tmp_path / "pid"
    fake_devin(f"""
import os, pathlib, time
pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))
time.sleep(60)
""")
    for name in ("codex", "muse", "antigravity", "byteplus"):
        monkeypatch.setattr(agent_usage, f"read_{name}_usage", lambda **_kw: {"status": "ok"})
    # The real background process, so the caller's own time is what is measured.
    real_start, processes = subprocess.Popen, []
    monkeypatch.setattr(devin_usage.subprocess, "Popen",
                        lambda *a, **kw: processes.append(real_start(*a, **kw)) or processes[-1])
    started = time.monotonic()
    agents = REAL_READ_OTHER_AGENTS()
    assert time.monotonic() - started < 2.0
    assert list(agents) == ["codex", "muse", "antigravity", "byteplus", "devin"]
    assert agents["devin"]["reason"] == devin_usage.CHECKING
    _wait_until(lambda: pid_file.exists() and pid_file.read_text(), seconds=15.0)
    processes[0].kill()  # the read dies without cleaning up: the hangup must end devin
    _wait_until(lambda: _pid_gone(int(pid_file.read_text())))


def test_a_module_in_the_current_folder_is_not_imported(fake_devin, tmp_path, monkeypatch):
    fake_devin("raise SystemExit(1)")
    folder = tmp_path / "someone's repo"
    folder.mkdir()
    (folder / "json.py").write_text("import pathlib; pathlib.Path('ran').write_text('x')\n")
    monkeypatch.chdir(folder)
    devin_usage.read_devin_usage()
    _wait_until(lambda: devin_usage._state_path().exists() and not stored()["pending"], seconds=25.0)
    assert not (folder / "ran").exists()


def test_background_read_fills_the_row(fake_devin):
    fake_devin(interactive(USAGE_SCREEN))
    assert devin_usage.read_devin_usage()["reason"] == devin_usage.CHECKING
    _wait_until(lambda: devin_usage.read_devin_usage()["status"] == "ok", seconds=25.0)
    lines = agent_usage.format_other_agents({"devin": devin_usage.read_devin_usage()})
    assert len(lines) == 1 and lines[0].startswith("Devin · weekly 7% (2d ")


def test_hidden_devin_is_not_read(fake_devin, no_background, monkeypatch):
    fake_devin("pass")
    for name in ("codex", "muse", "antigravity", "byteplus"):
        monkeypatch.setattr(agent_usage, f"read_{name}_usage", lambda **_kw: {"status": "ok"})
    assert "devin" not in REAL_READ_OTHER_AGENTS(include_devin=False)
    assert no_background == []


# ---- the menu bar app, on a stand-in rumps ------------------------------------

@pytest.fixture
def menu_app(tmp_path, monkeypatch):
    apps = []

    class App:
        def __init__(self, *_args, **_kwargs):
            self.menu = []

        def run(self):
            apps.append(self)

    class MenuItem:
        def __init__(self, title, callback=None, **_kwargs):
            self.title, self.callback, self.items = title, callback, []

        def add(self, item):
            self.items.append(item)

    timer = SimpleNamespace(start=lambda: None, stop=lambda: None, interval=60)
    rumps = ModuleType("rumps")
    rumps.App, rumps.MenuItem = App, MenuItem
    rumps.Timer = lambda *_args: timer
    rumps.rumps = SimpleNamespace(NSApp=None)
    app_kit = ModuleType("AppKit")
    app_kit.NSApplicationActivationPolicyAccessory = 1
    app_kit.NSApplication = SimpleNamespace(
        sharedApplication=lambda: SimpleNamespace(setActivationPolicy_=lambda _policy: None))
    monkeypatch.setitem(sys.modules, "rumps", rumps)
    monkeypatch.setitem(sys.modules, "AppKit", app_kit)
    monkeypatch.setattr(app_bundle, "maybe_reexec", lambda _dir: None)
    monkeypatch.setattr(app_bundle, "in_bundle", lambda: True)
    monkeypatch.setattr(menubar, "framework_build_warning", lambda: None)
    monkeypatch.setattr(menubar, "agent_icon_path", lambda _name: None)
    monkeypatch.setattr(snapshot_source, "SnapshotSource", lambda _switcher: None)
    # The app's own refresh thread stays off; tests call the refresh steps themselves.
    monkeypatch.setattr(menubar.threading.Thread, "start", lambda _thread: None)
    logger = SimpleNamespace(debug=lambda *a, **_kw: pytest.fail(str(a)), warning=lambda *_a: None)
    menubar.run(SimpleNamespace(
        backup_dir=tmp_path, _logger=logger, _get_claude_config_path=lambda: tmp_path / "none.json"))
    return apps[0]


def _titles(app) -> list[str]:
    app.rebuild_menu()
    return [item.title for item in app.menu if item is not None]


def test_menu_shows_devin_and_hiding_it_stops_the_reads(menu_app, monkeypatch):
    reads = []
    reading = devin_usage.parse_devin_usage_screen(USAGE_SCREEN, now=time.time())
    monkeypatch.setattr(devin_usage, "read_devin_usage", lambda **kw: reads.append(kw) or reading)
    menu_app._other_agents_at = time.time()  # between the 5-minute reads
    menu_app._other_agents = {"muse": {"status": "unavailable", "reason": "x"}}
    assert menu_app._refresh_other_agents(False) is True
    assert any(title.startswith("Devin · weekly 7% (2d ") for title in _titles(menu_app))
    assert menu_app._refresh_other_agents(False) is False  # nothing new, no redraw
    assert len(reads) == 2

    menu_app._make_toggle_agent("devin")(None)
    assert not any(title.startswith("Devin") for title in _titles(menu_app))
    assert any(title.startswith("Muse") for title in _titles(menu_app))
    assert menu_app._refresh_other_agents(False) is False
    assert len(reads) == 2


def test_only_the_refresh_now_click_skips_the_devin_wait(menu_app, monkeypatch):
    calls = []
    monkeypatch.setattr(agent_usage, "read_other_agents", lambda **kw: calls.append(kw) or {})
    menu_app.on_refresh_now(object())
    menu_app._refresh_other_agents(True)
    menu_app._refresh_other_agents(True)
    menu_app.on_refresh_now(None)  # what the Codex actions do
    menu_app._refresh_other_agents(True)
    assert [call["force_devin"] for call in calls] == [True, False, False]
    menu_app._make_toggle_agent("devin")(None)
    menu_app._refresh_other_agents(True)
    assert calls[-1]["include_devin"] is False
    assert calls[-1]["include_antigravity"] is True
    menu_app._make_toggle_agent("antigravity")(None)
    menu_app._refresh_other_agents(True)
    assert calls[-1]["include_antigravity"] is False


# conftest replaces read_other_agents for every test; keep the real one from import time.
REAL_READ_OTHER_AGENTS = agent_usage.read_other_agents
