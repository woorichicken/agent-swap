"""Re-adding an account to a slot keeps what the user set on it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_swap.switcher import ClaudeAccountSwitcher

EMAIL = "test@example.com"
TOKEN_EMAIL = "token@example.com"
SETTINGS = {"alias": "work", "disabled": True, "threshold": 60.0, "priority": 5}
NEW_TOKEN = "sk-ant-oat01-renewed"


def _record(email: str, **extra) -> dict:
    return {
        "email": email,
        "uuid": "",
        "organizationUuid": "",
        "organizationName": "",
        "added": "2024-01-01T00:00:00Z",
        **extra,
    }


def _switcher(accounts: dict[str, dict]) -> ClaudeAccountSwitcher:
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    switcher._write_json(
        switcher.sequence_file,
        {
            "activeAccountNumber": None,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": sorted(int(num) for num in accounts),
            "accounts": accounts,
        },
    )
    return switcher


def _settings(switcher: ClaudeAccountSwitcher, num: str) -> dict:
    record = switcher._get_sequence_data()["accounts"][num]
    return {key: record[key] for key in SETTINGS if key in record}


@pytest.fixture
def logged_in(temp_home: Path, mock_claude_config: Path) -> None:
    (temp_home / ".claude" / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "at", "refreshToken": "rt"}})
    )


def _add_login(switcher: ClaudeAccountSwitcher, slot: int | None) -> None:
    switcher.add_account(slot=slot, assume_yes=True)


def _add_token(switcher: ClaudeAccountSwitcher, slot: int | None) -> None:
    switcher.add_account_from_token(
        NEW_TOKEN, email=TOKEN_EMAIL, slot=slot, assume_yes=True
    )


BOTH_ADDS = pytest.mark.parametrize(
    "add, email",
    [(_add_login, EMAIL), (_add_token, TOKEN_EMAIL)],
    ids=["login", "token"],
)


@BOTH_ADDS
@pytest.mark.parametrize("slot", [2, 4], ids=["same-slot", "another-slot"])
def test_settings_survive_a_re_add(logged_in, add, email, slot):
    switcher = _switcher({"2": _record(email, **SETTINGS)})

    add(switcher, slot)

    assert _settings(switcher, str(slot)) == SETTINGS
    assert not switcher.switchable_account_numbers()


@BOTH_ADDS
def test_control_settings_survive_a_re_add_without_a_slot(logged_in, add, email):
    switcher = _switcher({"2": _record(email, **SETTINGS)})

    add(switcher, None)

    assert _settings(switcher, "2") == SETTINGS


@BOTH_ADDS
def test_control_another_account_does_not_inherit_the_slots_settings(
    logged_in, add, email
):
    switcher = _switcher({"2": _record("previous@example.com", **SETTINGS)})

    add(switcher, 2)

    assert switcher._get_sequence_data()["accounts"]["2"]["email"] == email
    assert _settings(switcher, "2") == {}
