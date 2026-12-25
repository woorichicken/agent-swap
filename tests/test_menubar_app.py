"""The menu bar app's callbacks, driven through a stand-in for ``rumps``.

The app class lives inside ``menubar.run``; these tests let ``run`` build it
against fake GUI modules and then press its menu rows. Background workers are
queued and run on demand, so nothing here waits or races.
"""

from __future__ import annotations

import os
import sys
import threading
import types

import pytest

from claude_swap import codex_accounts, menubar
from claude_swap.settings import set_setting, settings_path
from tests.test_autoswitch import EngineHarness
from tests.test_codex_accounts import PERSONAL, WORK, _auth, _two_saved


class FakeMenuItem:
    def __init__(self, title, callback=None, **_kwargs):
        self.title = title
        self.callback = callback
        self.state = 0
        self.children = []

    def add(self, item):
        self.children.append(item)


class FakeTimer:
    def __init__(self, callback, interval):
        self.callback = callback
        self.interval = interval

    def start(self):
        pass

    def stop(self):
        pass


class Gui:
    """What the user sees and answers, plus the queued background workers."""

    def __init__(self):
        self.app = None
        self.alerts: list[str] = []
        self.notifications: list[tuple[str, str, str]] = []
        self.workers: list = []

    def alert(self, title=None, message="", ok=None, cancel=None):
        self.alerts.append(message)
        return 1

    def notification(self, title, subtitle, message):
        self.notifications.append((title, subtitle, message))

    def run_workers(self):
        while self.workers:
            self.workers.pop(0)()

    def rows(self):
        def walk(items):
            for item in items:
                if item is not None:
                    yield item
                    yield from walk(item.children)
        return list(walk(self.app.menu.items))

    def row(self, text, *, under=None):
        items = self.rows()
        if under is not None:
            items = next(i for i in items if i.title == under).children
        return next(i for i in items if i is not None and text in i.title)

    def click(self, text, *, under=None):
        item = self.row(text, under=under)
        item.callback(item)


def _fake_rumps(gui: Gui) -> types.ModuleType:
    class Menu:
        def __init__(self):
            self.items = []

        def clear(self):
            self.items = []

    class App:
        def __init__(self, title, quit_button=None):
            self.title = title
            self._fake_menu = Menu()

        @property
        def menu(self):
            return self._fake_menu

        @menu.setter
        def menu(self, items):
            self._fake_menu.items = list(items)

        def run(self):
            gui.app = self

    module = types.ModuleType("rumps")
    module.App = App
    module.MenuItem = FakeMenuItem
    module.Timer = FakeTimer
    module.alert = gui.alert
    module.notification = gui.notification
    module.rumps = types.SimpleNamespace(NSApp=types.SimpleNamespace())
    return module


@pytest.fixture
def gui(monkeypatch):
    gui = Gui()

    class QueuedThread:
        def __init__(self, target, args=(), daemon=None):
            self._run = lambda: target(*args)

        def start(self):
            gui.workers.append(self._run)

    appkit = types.ModuleType("AppKit")
    appkit.NSApplicationActivationPolicyAccessory = 1
    appkit.NSApplication = types.SimpleNamespace(
        sharedApplication=lambda: types.SimpleNamespace(
            setActivationPolicy_=lambda _policy: None))
    monkeypatch.setitem(sys.modules, "rumps", _fake_rumps(gui))
    monkeypatch.setitem(sys.modules, "AppKit", appkit)
    monkeypatch.setattr("claude_swap.app_bundle.maybe_reexec", lambda _dir: None)
    monkeypatch.setattr("claude_swap.app_bundle.in_bundle", lambda: True)
    monkeypatch.setattr("claude_swap.agent_usage.read_other_agents", lambda **_k: {})
    monkeypatch.setattr(menubar, "framework_build_warning", lambda: None)
    monkeypatch.setattr(menubar, "agent_icon_path", lambda *_a: None)
    monkeypatch.setattr(menubar, "threading", types.SimpleNamespace(
        Thread=QueuedThread, Lock=threading.Lock))
    return gui


@pytest.fixture
def accounts(temp_home):
    """a@ in slot 1 (live), b@ in slot 2, c@ in slot 3; usage is never fetched."""
    harness = EngineHarness(temp_home)
    for number, email in ((1, "a@example.com"), (2, "b@example.com"), (3, "c@example.com")):
        harness.seed(number, email)
    harness.make_live("a@example.com", 1)
    switcher = harness.switcher
    read_store = switcher.accounts_snapshot
    switcher.accounts_snapshot = lambda fetch=None: read_store(fetch=set())
    return switcher


@pytest.fixture
def app(gui, accounts):
    menubar.run(accounts)
    gui.run_workers()
    gui.app.on_sync_tick(None)
    return gui.app


def _emails(switcher) -> dict[str, str]:
    return {num: acc["email"]
            for num, acc in switcher._get_sequence_data()["accounts"].items()}


SWITCHED = {"switched": True, "reason": "switched", "message": "", "warnings": []}
REMOVE = "Remove"
DISABLE = "Disable / enable"


def test_remove_row_removes_the_account_it_shows(app, gui, accounts):
    gui.click("b@example.com", under=REMOVE)

    assert _emails(accounts) == {"1": "a@example.com", "3": "c@example.com"}


def test_remove_row_refuses_after_the_numbers_were_swapped(app, gui, accounts):
    accounts.swap_accounts("2", "3")

    gui.click("b@example.com", under=REMOVE)

    assert _emails(accounts) == {
        "1": "a@example.com", "2": "c@example.com", "3": "b@example.com"}
    assert "no longer b@example.com" in gui.alerts[-1]
    gui.run_workers()
    gui.app.on_sync_tick(None)
    assert gui.row("c@example.com", under=REMOVE).title.startswith("2")


def test_switch_row_refuses_after_the_numbers_were_swapped(app, gui, accounts, monkeypatch):
    switched = []
    monkeypatch.setattr(accounts, "switch_to",
                        lambda num, **_k: switched.append(num) or SWITCHED)
    gui.click("3  c@example.com")
    accounts.swap_accounts("2", "3")

    gui.click("2  b@example.com")

    assert switched == ["3"]
    assert "no longer b@example.com" in gui.alerts[-1]


def test_disable_row_refuses_after_the_numbers_were_swapped(app, gui, accounts):
    accounts.swap_accounts("2", "3")

    gui.click("b@example.com", under=DISABLE)

    disabled = [acc["email"] for acc in accounts._get_sequence_data()["accounts"].values()
                if acc.get("disabled")]
    assert disabled == []


def test_disable_row_still_works_when_nothing_moved(app, gui, accounts):
    gui.click("b@example.com", under=DISABLE)

    assert accounts._get_sequence_data()["accounts"]["2"]["disabled"] is True


@pytest.fixture
def codex_logins(gui, accounts, tmp_path, monkeypatch):
    """me@gmail.com saved as 1 and live, me@company.dev saved as 2."""
    home = tmp_path / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(codex_accounts, "read_slot_usage",
                        lambda _slot, **_k: {"status": "unavailable"})
    monkeypatch.setattr("claude_swap.agent_usage.read_other_agents",
                        lambda **_k: {"codex": {}})
    monkeypatch.setattr("claude_swap.agent_usage.agent_menu_rows",
                        lambda _agent, _reading: ("", []))
    _two_saved(home, tmp_path)
    return home


def _live_email() -> str:
    return codex_accounts.live_identity().email


def test_codex_row_switches_to_the_login_it_shows(codex_logins, app, gui):
    gui.click(WORK[0])

    assert _live_email() == WORK[0]


def test_codex_row_refuses_after_its_number_went_to_another_login(
    codex_logins, app, gui, tmp_path,
):
    codex_accounts.remove("2")
    other = tmp_path / "third.json"
    other.write_bytes(_auth("third@example.com", "acct-third", "t1"))
    assert codex_accounts.add(other)[0].number == 2

    gui.click(WORK[0])

    assert _live_email() == PERSONAL[0]
    assert gui.notifications[-1][1] == "Codex switch failed"


class RecordingEngine:
    started: list["RecordingEngine"] = []

    def __init__(self, _switcher, settings, _on_event, *, dry_run=False):
        self.settings = settings
        self.stopped = False
        RecordingEngine.started.append(self)

    def run_loop(self):
        pass

    def stop(self):
        self.stopped = True


@pytest.fixture
def engines(monkeypatch):
    RecordingEngine.started = []
    monkeypatch.setattr("claude_swap.autoswitch.AutoSwitchEngine", RecordingEngine)
    return RecordingEngine.started


AUTO_SWITCH = "Claude auto-switch"


def test_a_line_set_in_the_terminal_reaches_the_running_engine(engines, app, gui, accounts):
    gui.click("Enabled", under=AUTO_SWITCH)
    app.on_sync_tick(None)
    assert [engine.settings.threshold for engine in engines] == [90]

    set_setting(accounts.backup_dir, "autoswitch.threshold", "80")
    app.on_sync_tick(None)
    app.on_sync_tick(None)

    assert gui.row("Switch at 80%", under=AUTO_SWITCH).state == 1
    assert [(e.settings.threshold, e.stopped) for e in engines] == [(90, True), (80, False)]


def test_an_unrelated_setting_does_not_restart_the_engine(engines, app, gui, accounts):
    gui.click("Enabled", under=AUTO_SWITCH)
    set_setting(accounts.backup_dir, "ui.theme", "light")
    app.on_sync_tick(None)

    assert [engine.stopped for engine in engines] == [False]


def _engine_lines(engines):
    return [(engine.settings.threshold, engine.stopped) for engine in engines]


def _write_a_second_later(path, text):
    """Two quick writes can get the same file time where its clock is coarse."""
    path.write_text(text, encoding="utf-8")
    written = path.stat().st_mtime_ns + 1_000_000_000
    os.utime(path, ns=(written, written))


def test_a_damaged_settings_file_leaves_the_engine_alone_until_it_reads_again(
    engines, app, gui, accounts,
):
    set_setting(accounts.backup_dir, "autoswitch.threshold", "80")
    gui.click("Enabled", under=AUTO_SWITCH)
    app.on_sync_tick(None)
    stored = settings_path(accounts.backup_dir)
    whole = stored.read_text(encoding="utf-8")

    _write_a_second_later(stored, whole[: len(whole) // 2])
    app.on_sync_tick(None)
    app.on_sync_tick(None)
    assert _engine_lines(engines) == [(80, False)]

    _write_a_second_later(stored, whole.replace("80", "70"))
    app.on_sync_tick(None)
    assert _engine_lines(engines) == [(80, True), (70, False)]


def test_a_removed_settings_file_puts_the_engine_on_the_defaults(engines, app, gui, accounts):
    set_setting(accounts.backup_dir, "autoswitch.threshold", "80")
    gui.click("Enabled", under=AUTO_SWITCH)
    app.on_sync_tick(None)

    settings_path(accounts.backup_dir).unlink()
    app.on_sync_tick(None)

    assert _engine_lines(engines) == [(80, True), (90, False)]


def test_a_line_set_while_auto_switch_is_off_starts_nothing(engines, app, accounts):
    set_setting(accounts.backup_dir, "autoswitch.threshold", "80")
    app.on_sync_tick(None)

    assert engines == []


CODEX_FULL = {"status": "ok", "windows": [{"label": "5h", "usedPercent": 100}]}
CODEX_LOW = {"status": "ok", "windows": [{"label": "5h", "usedPercent": 10}]}
CODEX_UNREAD = {"status": "unavailable", "reason": "HTTP 503"}


@pytest.mark.parametrize("between, notices", [
    (CODEX_FULL, 1), (CODEX_UNREAD, 1), (CODEX_LOW, 2),
])
def test_codex_at_its_limit_is_said_once_per_stretch(
    codex_logins, app, gui, monkeypatch, between, notices,
):
    readings = iter([CODEX_FULL, between, CODEX_FULL])

    def read_all_usage():
        reading = next(readings)
        return {1: reading, 2: CODEX_UNREAD}

    monkeypatch.setattr(codex_accounts, "read_all_usage", read_all_usage)
    app.settings.codex_auto_switch_enabled = True

    for _ in range(3):
        app._refresh_codex_account_usage()
        app.on_sync_tick(None)

    said = [n for n in gui.notifications if "no saved login has room" in n[2]]
    assert len(said) == notices


def _during_the_slow_read(app, monkeypatch, action) -> list[int]:
    """Run ``action`` inside the next slow agents read; returns the read count."""
    reads = []

    def slow_read(**_kwargs):
        reads.append(1)
        if len(reads) == 1:
            action()
        return {}

    monkeypatch.setattr("claude_swap.agent_usage.read_other_agents", slow_read)
    app.on_refresh_now(None)
    return reads


def test_a_change_made_during_a_slow_read_shows_when_it_ends(app, gui, monkeypatch):
    _during_the_slow_read(app, monkeypatch, lambda: gui.click("b@example.com", under=DISABLE))
    gui.run_workers()
    app.on_sync_tick(None)

    assert gui.row("b@example.com", under=DISABLE).state == 1


def test_requests_during_a_read_collapse_into_one_more_pass(app, gui, monkeypatch):
    def ask_three_times():
        for _ in range(3):
            app.on_refresh_now(None)

    reads = _during_the_slow_read(app, monkeypatch, ask_three_times)
    gui.run_workers()

    assert len(reads) == 2
    assert app._refreshing is False


def test_the_timer_does_not_queue_behind_a_slow_read(app, gui, monkeypatch):
    reads = _during_the_slow_read(app, monkeypatch, lambda: app.on_refresh_tick(None))
    gui.run_workers()

    assert len(reads) == 1


def test_a_failed_pass_does_not_block_later_refreshes(app, gui, monkeypatch):
    def broken(_raw):
        raise RuntimeError("snapshot unusable")

    monkeypatch.setattr(menubar, "_adapt_snapshot", broken)
    app.on_refresh_now(None)
    gui.run_workers()

    assert app._refreshing is False


def _said(gui) -> list[str]:
    return [subtitle for _title, subtitle, _message in gui.notifications]


@pytest.mark.parametrize("row", ["Rotate to next", "Switch to best", "Next available"])
def test_a_menu_switch_with_nowhere_to_go_is_not_called_a_switch(app, gui, accounts, row):
    for number in ("2", "3"):
        accounts.set_account_disabled(number, True)

    gui.click(row)

    assert accounts.current_account_number() == "1"
    assert _said(gui) == ["Claude account not switched"]
    assert gui.notifications[-1][2]


def test_a_menu_switch_from_an_unsaved_login_saves_it_and_says_so(
    app, gui, accounts, monkeypatch,
):
    saved = []
    monkeypatch.setattr(accounts, "_get_current_account", lambda: ("new@example.com", ""))
    monkeypatch.setattr(accounts, "add_account", lambda: saved.append("new@example.com"))

    gui.click("Rotate to next")

    assert saved == ["new@example.com"]
    assert _said(gui) == ["Claude account not switched"]
    assert "saved first" in gui.notifications[-1][2]


def test_a_menu_switch_that_switched_says_so(app, gui, accounts, monkeypatch):
    monkeypatch.setattr(accounts, "switch", lambda **_k: SWITCHED)

    gui.click("Rotate to next")

    assert _said(gui) == ["Claude account switched"]


def test_a_menu_switch_shows_the_warnings_that_came_with_it(app, gui, accounts, monkeypatch):
    monkeypatch.setattr(accounts, "switch",
                        lambda **_k: {**SWITCHED, "warnings": ["Account-1 needs a fresh login"]})

    gui.click("Rotate to next")

    assert _said(gui) == ["Claude account switched"]
    assert "Account-1 needs a fresh login" in gui.notifications[-1][2]


def test_a_rotation_past_an_account_the_user_disabled_does_not_mention_it(
    app, gui, accounts, monkeypatch,
):
    accounts.set_account_disabled("2", True)
    went_to = []

    def perform(number, *_a, **_k):
        went_to.append(str(number))
        return {"from": None, "to": {"number": 3, "email": "c@example.com"}, "warnings": []}

    monkeypatch.setattr(accounts, "_perform_switch", perform)

    gui.click("Rotate to next")

    assert went_to == ["3"]
    assert _said(gui) == ["Claude account switched"]
    assert "Account-2" not in gui.notifications[-1][2]


@pytest.mark.parametrize("row", ["Switch to best", "Next available"])
def test_menu_picks_weigh_the_configured_model(app, gui, accounts, monkeypatch, row):
    seen = []
    monkeypatch.setattr(accounts, "switch",
                        lambda **kwargs: seen.append(kwargs.get("models")) or SWITCHED)
    set_setting(accounts.backup_dir, "autoswitch.model", "Fable")

    gui.click(row)

    assert seen == [("Fable",)]


@pytest.mark.parametrize("live_usage, headline", [
    (CODEX_FULL, "usage of the new login"), (CODEX_LOW, "usage of the old login"),
])
def test_the_codex_headline_follows_an_automatic_switch(
    codex_logins, app, gui, monkeypatch, live_usage, headline,
):
    def reading(owner):
        return {"status": "ok", "headline": f"usage of the {owner} login"}

    monkeypatch.setattr("claude_swap.agent_usage.read_other_agents",
                        lambda **_k: {"codex": reading("old")})
    monkeypatch.setattr("claude_swap.agent_usage.read_codex_usage", lambda: reading("new"))
    monkeypatch.setattr("claude_swap.agent_usage.agent_menu_rows",
                        lambda _agent, shown: (shown["headline"], []))
    monkeypatch.setattr(codex_accounts, "read_all_usage",
                        lambda: {1: live_usage, 2: CODEX_LOW})
    app.settings.codex_auto_switch_enabled = True

    app.on_refresh_now(None)
    gui.run_workers()
    app.on_sync_tick(None)

    assert any(headline in item.title for item in gui.rows())


@pytest.mark.parametrize("now_signed_in, kept", [("ali***", True), ("bob***", False)])
def test_the_menu_keeps_an_antigravity_reading_only_for_its_account(
    app, monkeypatch, now_signed_in, kept,
):
    quota = {"groups": [{"name": "x"}]}
    app._other_agents = {"antigravity": {"account": "ali***", "quota": quota}}
    app._agy_probe_at = menubar.time.time()
    monkeypatch.setattr(
        "claude_swap.agent_usage.read_other_agents",
        lambda **_k: {"antigravity": {
            "account": now_signed_in, "quota": None, "reason": "cache expired"}})

    app._refresh_other_agents(True)

    assert app._other_agents["antigravity"]["quota"] == (quota if kept else None)
