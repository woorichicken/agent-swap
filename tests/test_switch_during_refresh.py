"""Switching to an account whose login is being renewed installs the renewed one."""

from __future__ import annotations

import json
import threading

import pytest

from claude_swap import switcher as switcher_module
from claude_swap.exceptions import LockError
from claude_swap.models import Platform
from claude_swap.paths import get_credentials_path
from tests.test_interrupted_switch import _switcher
from tests.test_refresh_keeps_the_new_token import (  # noqa: F401
    EMAIL, RENEWED, SPENT, _break_first_store_write, server, switcher,
)


def _switch_to_2() -> None:
    _switcher(Platform.LINUX)._perform_switch(
        "2", emit_output=False, provenance={"live": None, "resolved": None}
    )


def _live_refresh_token() -> str:
    live = json.loads(get_credentials_path().read_text())
    return live["claudeAiOauth"]["refreshToken"]


def test_switched_while_the_refresh_is_in_flight(switcher, server):
    switching = threading.Thread(target=_switch_to_2)

    def switch_meanwhile():
        switching.start()
        switching.join(timeout=0.5)

    server.during_post = switch_meanwhile
    switcher.consume_backup_grant("2", EMAIL, SPENT)
    switching.join(timeout=15)

    assert not switching.is_alive()
    assert _live_refresh_token() == "refresh-renewed"
    assert server.posts == [SPENT]


def test_switched_while_the_renewed_login_waits_to_be_stored(
    switcher, server, monkeypatch
):
    _break_first_store_write(switcher, monkeypatch, OSError("No space left on device"))
    switcher.consume_backup_grant("2", EMAIL, SPENT)

    _switch_to_2()

    assert _live_refresh_token() == "refresh-renewed"


def test_control_switched_after_the_refresh(switcher, server):
    switcher.consume_backup_grant("2", EMAIL, SPENT)

    _switch_to_2()

    assert _live_refresh_token() == json.loads(RENEWED)["claudeAiOauth"]["refreshToken"]


def test_a_refresh_that_outlasts_the_wait_is_named(switcher, server, monkeypatch):
    monkeypatch.setattr(switcher_module, "REFRESH_WAIT_TIMEOUT", 0.0, raising=False)
    before = get_credentials_path().read_text()
    refusals = []

    def switch_meanwhile():
        with pytest.raises(LockError) as refused:
            _switch_to_2()
        refusals.append(str(refused.value))

    server.during_post = switch_meanwhile
    switcher.consume_backup_grant("2", EMAIL, SPENT)

    assert "Account-2's login is being refreshed right now" in refusals[0]
    assert get_credentials_path().read_text() == before
