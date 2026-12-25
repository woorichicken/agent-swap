"""Leaving an account while the Keychain fails keeps its newest stored login."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_swap import macos_keychain
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.macos_keychain import KeychainError
from claude_swap.models import Platform
from claude_swap.paths import get_credentials_path
from tests.test_interrupted_switch import (
    EMAILS, KEY_1, LOGIN_2, _on_account_1, _stored, _switcher,
)


def _generation(name: str, expires_at: int) -> str:
    return json.dumps({"claudeAiOauth": {
        "accessToken": f"access-{name}", "refreshToken": f"refresh-{name}",
        "expiresAt": expires_at,
    }})


OLD, STORED, NEW = (
    _generation(name, expires_at)
    for name, expires_at in [("old", 1000), ("stored", 2000), ("new", 3000)]
)


SETUP_TOKEN = json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat01-setup-1"}})


def _switch_to_2(switcher) -> dict:
    return switcher._perform_switch(
        "2", emit_output=False, provenance={"live": None, "resolved": None}
    )


def _switch_while_the_keychain_fails(switcher) -> dict:
    def refuse(*args, **kwargs):
        raise KeychainError("timed out")

    with pytest.MonkeyPatch.context() as patched:
        for name in ("get_password", "set_password", "delete_password"):
            patched.setattr(macos_keychain, name, refuse)
        return _switch_to_2(switcher)


def _set_aside(switcher) -> list[str]:
    store = switcher._store
    return [
        store._read_unclaimed_credential(entry)[0]
        for entry in store._list_unclaimed_credentials()
    ]


class TestStoredInFiles:
    """A Mac whose Keychain never worked keeps every login in files."""

    def _switcher(self, on_disk: str):
        switcher = _on_account_1(Platform.LINUX, STORED, LOGIN_2, live=on_disk)
        switcher.platform = Platform.MACOS
        return switcher

    def test_an_older_login_on_disk_is_not_stored(self, temp_home: Path):
        switcher = self._switcher(OLD)

        result = _switch_while_the_keychain_fails(switcher)

        assert _stored(switcher, "1") == STORED
        assert any("stored backup was kept" in text for text in result["warnings"])

    @pytest.mark.parametrize(
        "on_disk", [OLD, SETUP_TOKEN, KEY_1],
        ids=["expires-earlier", "setup-token", "api-key"],
    )
    def test_a_login_that_is_not_stored_is_set_aside(self, temp_home: Path, on_disk):
        switcher = self._switcher(on_disk)

        result = _switch_while_the_keychain_fails(switcher)

        assert _stored(switcher, "1") == STORED
        assert _set_aside(switcher) == [on_disk]
        assert any("set aside" in text for text in result["warnings"])

    def test_the_same_login_is_set_aside_once(self, temp_home: Path):
        for _ in range(2):
            switcher = self._switcher(OLD)
            _switch_while_the_keychain_fails(switcher)

        assert _set_aside(switcher) == [OLD]

    def test_a_login_for_an_empty_slot_is_set_aside(self, temp_home: Path):
        """A silent Keychain cannot say whether it holds a login for the slot."""
        switcher = self._switcher(SETUP_TOKEN)
        switcher._delete_account_credentials("1", EMAILS["1"])

        result = _switch_while_the_keychain_fails(switcher)

        assert _set_aside(switcher) == [SETUP_TOKEN]
        assert any("set aside" in text for text in result["warnings"])

    def test_control_a_newer_login_on_disk_is_stored(self, temp_home: Path):
        switcher = self._switcher(NEW)

        result = _switch_while_the_keychain_fails(switcher)

        assert _stored(switcher, "1") == NEW
        assert result["warnings"] == []


class TestStoredInTheKeychain:
    def _switcher(self, on_disk: str):
        switcher = _on_account_1(Platform.MACOS, STORED, LOGIN_2, live=NEW)
        get_credentials_path().write_text(on_disk)
        return switcher

    def test_a_switch_that_fails_changes_no_stored_login(self, temp_home: Path):
        switcher = self._switcher(OLD)

        with pytest.raises(ClaudeSwitchError):
            _switch_while_the_keychain_fails(switcher)

        assert _stored(_switcher(Platform.MACOS), "1") == STORED
        assert _set_aside(switcher) == []

    @pytest.mark.parametrize("on_disk", [OLD, NEW], ids=["old-file", "new-file"])
    def test_a_login_that_cannot_be_compared_is_set_aside(
        self, temp_home: Path, on_disk
    ):
        """The target alone is in a file, so the switch itself goes through."""
        switcher = self._switcher(on_disk)
        switcher._store._write_backup_enc("2", EMAILS["2"], LOGIN_2)

        result = _switch_while_the_keychain_fails(switcher)

        assert _stored(_switcher(Platform.MACOS), "1") == STORED
        assert _set_aside(switcher) == [on_disk]
        assert any("set aside" in text for text in result["warnings"])

    @pytest.mark.parametrize("on_disk", [OLD, NEW], ids=["old-file", "new-file"])
    def test_control_a_readable_keychain_answers(self, temp_home: Path, on_disk):
        switcher = self._switcher(on_disk)

        _switch_to_2(switcher)

        assert _stored(switcher, "1") == NEW

    @pytest.mark.parametrize(
        "live", [OLD, SETUP_TOKEN, KEY_1],
        ids=["expires-earlier", "setup-token", "api-key"],
    )
    def test_control_a_readable_keychain_stores_any_new_login(
        self, temp_home: Path, live
    ):
        switcher = _on_account_1(Platform.MACOS, STORED, LOGIN_2, live=live)

        _switch_to_2(switcher)

        assert _stored(switcher, "1") == live
        assert _set_aside(switcher) == []
