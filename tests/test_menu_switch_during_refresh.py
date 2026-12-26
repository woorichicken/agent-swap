"""A switch from the menu bar that waits for a login being renewed leaves the menu usable.

The renewal holds its real lock, and the switch waits for it on a real thread.
"""

from __future__ import annotations

import json
import threading
import time
import types

import pytest

from claude_swap import switcher as switcher_module
from claude_swap.paths import get_credentials_path
from tests.test_menubar_app import _said, accounts, app, gui  # noqa: F401
from tests.test_refresh_keeps_the_new_token import EMAIL, SPENT, server  # noqa: F401

ROW = f"2  {EMAIL}"
GIVE_UP_S = 10.0
NOT_HELD_UP_S = 2.0


@pytest.fixture
def renewal(app, accounts, server):
    """Account 2's login is being renewed until ``finish`` is called."""
    accounts._write_account_credentials("2", EMAIL, SPENT)
    asked, answer = threading.Event(), threading.Event()

    def server_takes_its_time():
        asked.set()
        answer.wait(GIVE_UP_S)

    server.during_post = server_takes_its_time
    renewing = threading.Thread(
        target=accounts.consume_backup_grant, args=("2", EMAIL, SPENT), daemon=True)
    renewing.start()
    assert asked.wait(GIVE_UP_S)

    def finish():
        answer.set()
        renewing.join(GIVE_UP_S)

    yield types.SimpleNamespace(finish=finish)
    finish()


@pytest.fixture
def reached_the_lock(accounts, monkeypatch) -> threading.Event:
    reached, take_lock = threading.Event(), accounts._no_refresh_in_flight

    def noted(*numbers, **kwargs):
        reached.set()
        return take_lock(*numbers, **kwargs)

    monkeypatch.setattr(accounts, "_no_refresh_in_flight", noted)
    return reached


def _seconds(action) -> float:
    began = time.monotonic()
    action()
    return time.monotonic() - began


def test_the_menu_keeps_working_until_the_renewed_login_is_installed(
    app, gui, accounts, renewal, reached_the_lock,
):
    assert _seconds(lambda: gui.click(ROW)) < NOT_HELD_UP_S
    switching = threading.Thread(target=gui.workers.pop(), daemon=True)
    switching.start()
    assert reached_the_lock.wait(GIVE_UP_S)

    accounts.remove_account("3", assume_yes=True)
    app.refresh_async()
    gui.run_workers()
    app._on_engine_event(types.SimpleNamespace(kind="all-exhausted", human=lambda: "all full"))
    assert _seconds(lambda: app.on_sync_tick(None)) < NOT_HELD_UP_S

    assert not any("c@example.com" in item.title for item in gui.rows())
    assert _said(gui) == ["All accounts exhausted"]
    assert switching.is_alive()
    assert accounts.current_account_number() == "1"

    renewal.finish()
    switching.join(GIVE_UP_S)
    app.on_sync_tick(None)

    assert _said(gui) == ["All accounts exhausted", "Claude account switched"]
    assert accounts.current_account_number() == "2"
    live = json.loads(get_credentials_path().read_text(encoding="utf-8"))
    assert live["claudeAiOauth"]["refreshToken"] == "refresh-renewed"


def test_a_renewal_that_outlasts_the_wait_is_told(
    app, gui, accounts, renewal, monkeypatch,
):
    monkeypatch.setattr(switcher_module, "REFRESH_WAIT_TIMEOUT", 0.2, raising=False)

    gui.click(ROW)
    gui.run_workers()
    app.on_sync_tick(None)

    _title, subtitle, message = gui.notifications[-1]
    assert subtitle == "Claude account not switched"
    assert "Account-2's login is being refreshed right now" in message
    assert accounts.current_account_number() == "1"
