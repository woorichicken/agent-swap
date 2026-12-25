"""Removing an account's data includes the previous generation of its login."""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_swap.credentials import SECURITY_SERVICE
from claude_swap.models import Platform
from tests.test_interrupted_switch import (
    EMAILS, LOGIN_1, LOGIN_2, _login, _on_account_1,
)


@pytest.fixture
def stored(temp_home: Path, monkeypatch, block_real_keychain):
    """Both slots renewed once, so each keeps a previous generation."""
    switcher = _on_account_1(Platform.MACOS, LOGIN_1, LOGIN_2)
    for num, email in EMAILS.items():
        switcher._write_account_credentials(num, email, _login(f"{num}-renewed"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")
    return switcher, block_real_keychain


def _items(keychain) -> set[str]:
    return {name for service, name in keychain.data if service == SECURITY_SERVICE}


def test_control_renewing_keeps_the_previous_generation(stored):
    _switcher, keychain = stored
    assert {f"account-{num}-{email}.prev" for num, email in EMAILS.items()} <= _items(keychain)


def test_purge_leaves_no_stored_login(stored):
    switcher, keychain = stored
    switcher.purge()
    assert _items(keychain) == set()


def test_control_remove_leaves_nothing_for_the_slot(stored):
    switcher, keychain = stored
    switcher.remove_account("2")
    assert not {name for name in _items(keychain) if EMAILS["2"] in name}


@pytest.mark.parametrize("target", ["2", "5"], ids=["swap", "move"])
def test_control_relocating_leaves_nothing_under_the_old_number(stored, target):
    switcher, keychain = stored
    switcher.move_account("1", target)
    assert not {name for name in _items(keychain) if name.startswith(f"account-1-{EMAILS['1']}")}
    assert not {name for name in _items(keychain) if name.endswith(".prev") and EMAILS["1"] in name}
