"""Switching between API keys while the Keychain refuses the new one."""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_swap import macos_keychain
from claude_swap.credentials import CLAUDE_CODE_MANAGED_KEYCHAIN_SERVICE
from claude_swap.macos_keychain import KeychainError
from claude_swap.models import Platform
from tests.test_interrupted_switch import (
    EMAILS, KEY_1, KEY_2, LOGIN_1, _on_account_1, _switcher,
)

BOTH_PATHS = pytest.mark.parametrize("force", [False, True], ids=["switch", "direct"])


def _refuse(monkeypatch, *operations: str) -> None:
    for name in operations:
        real = getattr(macos_keychain, name)

        def refusing(service, *args, _real=real):
            if service == CLAUDE_CODE_MANAGED_KEYCHAIN_SERVICE:
                raise KeychainError("denied")
            return _real(service, *args)

        monkeypatch.setattr(macos_keychain, name, refusing)


@BOTH_PATHS
def test_the_next_process_reads_the_new_key(temp_home: Path, monkeypatch, force):
    switcher = _on_account_1(Platform.MACOS, KEY_1, KEY_2)
    _refuse(monkeypatch, "set_password")

    switcher._perform_switch("2", emit_output=False, force_activate=force)

    assert _switcher(Platform.MACOS)._read_credentials() == KEY_2


@BOTH_PATHS
def test_a_key_that_cannot_be_cleared_is_reported(
    temp_home: Path, monkeypatch, capsys, force
):
    switcher = _on_account_1(Platform.MACOS, KEY_1, KEY_2)
    _refuse(monkeypatch, "set_password", "delete_password")

    result = switcher._perform_switch("2", emit_output=False, force_activate=force)

    assert any("previous API key" in text for text in result["warnings"])


def test_a_key_that_cannot_be_cleared_is_printed(temp_home: Path, monkeypatch, capsys):
    switcher = _on_account_1(Platform.MACOS, KEY_1, KEY_2)
    _refuse(monkeypatch, "set_password", "delete_password")

    switcher._perform_switch("2")

    captured = capsys.readouterr()
    assert "previous API key" in captured.out + captured.err


@pytest.mark.parametrize("refused", [(), ("set_password", "delete_password")])
def test_control_no_warning_without_a_previous_key(temp_home: Path, monkeypatch, refused):
    switcher = _on_account_1(Platform.MACOS, LOGIN_1, KEY_2)
    _refuse(monkeypatch, *refused)

    result = switcher._perform_switch("2", emit_output=False)

    assert not any("previous API key" in text for text in result["warnings"])
    assert _switcher(Platform.MACOS)._read_credentials() == KEY_2


class TestSwitchingAgainInTheSameProcess:
    """The menu bar keeps one switcher for days."""

    def test_to_a_login_does_not_warn_again(self, temp_home: Path, monkeypatch):
        switcher = _on_account_1(Platform.MACOS, KEY_1, KEY_2)
        with monkeypatch.context() as patched:
            _refuse(patched, "set_password", "delete_password")
            first = switcher._perform_switch("2", emit_output=False)
        switcher._write_account_credentials("1", EMAILS["1"], LOGIN_1)

        later = switcher._perform_switch("1", emit_output=False, force_activate=True)

        assert any("previous API key" in text for text in first["warnings"])
        assert not any("previous API key" in text for text in later["warnings"])

    def test_control_a_key_still_in_the_way_warns_again(
        self, temp_home: Path, monkeypatch
    ):
        switcher = _on_account_1(Platform.MACOS, KEY_1, KEY_2)
        _refuse(monkeypatch, "set_password", "delete_password")
        switcher._perform_switch("2", emit_output=False)

        later = switcher._perform_switch("2", emit_output=False, force_activate=True)

        assert any("previous API key" in text for text in later["warnings"])
