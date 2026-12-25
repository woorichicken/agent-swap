"""A switch that stops half way must not cost any slot its stored login."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_swap import macos_keychain
from claude_swap.credentials import (
    CLAUDE_CODE_KEYCHAIN_SERVICE,
    CLAUDE_CODE_MANAGED_KEYCHAIN_SERVICE,
)
from claude_swap.exceptions import ClaudeSwitchError, CredentialWriteError
from claude_swap.models import Platform
from claude_swap.paths import get_credentials_path, get_global_config_path
from claude_swap.switcher import ClaudeAccountSwitcher

EMAILS = {"1": "a@example.com", "2": "b@example.com"}
KEY_1 = "sk-ant-api03-" + "a1b2c3d4e5" * 4
KEY_2 = "sk-ant-api03-" + "z9y8x7w6v5" * 4


def _login(name: str, **siblings) -> str:
    return json.dumps(
        {
            "claudeAiOauth": {
                "accessToken": f"access-{name}",
                "refreshToken": f"refresh-{name}",
                "expiresAt": 9999999999999,
            },
            **siblings,
        }
    )


LOGIN_1 = _login("1")
LOGIN_2 = _login("2")
SETUP_TOKEN_2 = json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat01-setup-2"}})
SHARED_MCP = {"mcpOAuth": {"server": {"accessToken": "mcp-token"}}}


class _Killed(BaseException):
    """Stands in for SIGKILL: no `except Exception` handler gets to run."""


def _config_for(num: str) -> dict:
    return {
        "oauthAccount": {
            "emailAddress": EMAILS[num],
            "accountUuid": f"uuid-{num}",
            "organizationUuid": "",
        }
    }


def _switcher(platform: Platform) -> ClaudeAccountSwitcher:
    switcher = ClaudeAccountSwitcher()
    switcher.platform = platform
    return switcher


def _on_account_1(
    platform: Platform, stored_1: str, stored_2: str, live: str | None = None
) -> ClaudeAccountSwitcher:
    """Two stored accounts, with account 1 as the live default login."""
    switcher = _switcher(platform)
    switcher._setup_directories()
    switcher._write_json(
        switcher.sequence_file,
        {
            "activeAccountNumber": 1,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": [1, 2],
            "accounts": {
                num: {
                    "email": email,
                    "uuid": f"uuid-{num}",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                }
                for num, email in EMAILS.items()
            },
        },
    )
    for num, stored in (("1", stored_1), ("2", stored_2)):
        switcher._write_account_credentials(num, EMAILS[num], stored)
        switcher._write_account_config(num, EMAILS[num], json.dumps(_config_for(num)))
    get_global_config_path().write_text(json.dumps(_config_for("1")))
    switcher._write_credentials(live or stored_1)
    return switcher


def _stored(switcher: ClaudeAccountSwitcher, num: str) -> str:
    return switcher._read_account_credentials(num, EMAILS[num])


def _live_email() -> str:
    config = json.loads(get_global_config_path().read_text())
    return config["oauthAccount"]["emailAddress"]


def _kill_after_the_login_is_written(switcher, monkeypatch) -> None:
    config_path = switcher._get_claude_config_path()
    write_json = switcher._write_json

    def die_on_config(path, data):
        if path == config_path:
            raise _Killed
        write_json(path, data)

    monkeypatch.setattr(switcher, "_write_json", die_on_config)


class TestSwitchRepeatedAfterAKill:
    @pytest.mark.parametrize("platform", [Platform.LINUX, Platform.MACOS])
    @pytest.mark.parametrize(
        "stored_2",
        [LOGIN_2, SETUP_TOKEN_2, KEY_2],
        ids=["login", "setup-token", "api-key"],
    )
    def test_outgoing_slot_keeps_its_own_login(
        self, temp_home: Path, monkeypatch, platform, stored_2
    ):
        killed = _on_account_1(
            platform, LOGIN_1, stored_2, live=_login("1", **SHARED_MCP)
        )
        _kill_after_the_login_is_written(killed, monkeypatch)
        with pytest.raises(_Killed):
            killed._perform_switch("2", emit_output=False)
        assert _live_email() == EMAILS["1"]

        again = _switcher(platform)
        again._perform_switch("2", emit_output=False)

        assert "refresh-1" in _stored(again, "1")
        assert _stored(again, "2") == stored_2
        assert _live_email() == EMAILS["2"]

    def test_control_unattributed_rotation_is_still_backed_up(self, temp_home: Path):
        rotated = _login("1-rotated")
        switcher = _on_account_1(Platform.LINUX, LOGIN_1, LOGIN_2, live=rotated)

        switcher._perform_switch("2", emit_output=False)

        assert _stored(switcher, "1") == rotated
        assert _stored(switcher, "2") == LOGIN_2


class TestApiKeyWriteThatFailsHalfWay:
    """On macOS the key reaches the Keychain before the config is updated."""

    @pytest.fixture(params=[1, 99], ids=["config-fails-once", "config-keeps-failing"])
    def config_failures(self, request) -> int:
        return request.param

    @staticmethod
    def _break_config(switcher, monkeypatch, failures: int) -> None:
        update = switcher._store._update_global_config
        left = [failures]

        def failing(mutator):
            if left[0]:
                left[0] -= 1
                raise CredentialWriteError("No space left on device")
            update(mutator)

        monkeypatch.setattr(switcher._store, "_update_global_config", failing)

    @staticmethod
    def _keychain(service: str) -> str | None:
        return macos_keychain.get_password(
            service, macos_keychain.keychain_account_name()
        )

    @pytest.mark.parametrize("force", [False, True], ids=["switch", "direct"])
    def test_previous_key_is_live_again(
        self, temp_home: Path, monkeypatch, config_failures, force
    ):
        switcher = _on_account_1(Platform.MACOS, KEY_1, KEY_2)
        self._break_config(switcher, monkeypatch, config_failures)

        with pytest.raises(ClaudeSwitchError, match="No space left"):
            switcher._perform_switch("2", emit_output=False, force_activate=force)

        assert self._keychain(CLAUDE_CODE_MANAGED_KEYCHAIN_SERVICE) == KEY_1
        assert _live_email() == EMAILS["1"]
        assert _stored(switcher, "1") == KEY_1

    @pytest.mark.parametrize("force", [False, True], ids=["switch", "direct"])
    def test_new_key_does_not_stay_beside_the_previous_login(
        self, temp_home: Path, monkeypatch, config_failures, force
    ):
        switcher = _on_account_1(Platform.MACOS, LOGIN_1, KEY_2)
        self._break_config(switcher, monkeypatch, config_failures)

        with pytest.raises(ClaudeSwitchError, match="No space left"):
            switcher._perform_switch("2", emit_output=False, force_activate=force)

        assert self._keychain(CLAUDE_CODE_MANAGED_KEYCHAIN_SERVICE) is None
        assert self._keychain(CLAUDE_CODE_KEYCHAIN_SERVICE) == LOGIN_1

    def test_control_a_later_step_failing_is_rolled_back(
        self, temp_home: Path, monkeypatch
    ):
        switcher = _on_account_1(Platform.MACOS, KEY_1, KEY_2)
        config_path = switcher._get_claude_config_path()
        write_json = switcher._write_json

        def fail_on_config(path, data):
            if path == config_path:
                raise OSError("No space left on device")
            write_json(path, data)

        monkeypatch.setattr(switcher, "_write_json", fail_on_config)
        with pytest.raises(ClaudeSwitchError, match="rolled back"):
            switcher._perform_switch("2", emit_output=False)

        assert self._keychain(CLAUDE_CODE_MANAGED_KEYCHAIN_SERVICE) == KEY_1
