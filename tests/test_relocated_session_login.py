"""Renumbering a slot takes along the login its exited session refreshed."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_swap.exceptions import ConfigError
from claude_swap.switcher import ClaudeAccountSwitcher

EMAIL_1 = "account1@example.com"
EMAIL_2 = "account2@example.com"


def _login(name: str, expires_at: int) -> str:
    return json.dumps(
        {
            "claudeAiOauth": {
                "accessToken": f"access-{name}",
                "refreshToken": f"refresh-{name}",
                "expiresAt": expires_at,
            }
        }
    )


STORED_1 = _login("stored-1", 1000)
STORED_2 = _login("stored-2", 1000)
REFRESHED_2 = _login("refreshed-2", 2000)


@pytest.fixture
def switcher(temp_home: Path, sample_sequence_data: dict) -> ClaudeAccountSwitcher:
    """Account 2 with an exited session profile, on the stored login."""
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    switcher._write_json(switcher.sequence_file, sample_sequence_data)
    switcher._write_account_credentials("1", EMAIL_1, STORED_1)
    switcher._write_account_credentials("2", EMAIL_2, STORED_2)
    profile = switcher._session_dir("2", EMAIL_2)
    profile.mkdir(parents=True)
    (profile / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"emailAddress": EMAIL_2}})
    )
    (profile / ".credentials.json").write_text(STORED_2)
    return switcher


def _session_refreshed_its_login(switcher: ClaudeAccountSwitcher) -> Path:
    profile = switcher._session_dir("2", EMAIL_2)
    (profile / ".credentials.json").write_text(REFRESHED_2)
    return profile


RELOCATIONS = pytest.mark.parametrize(
    "relocate, new_slot",
    [
        (lambda s: s.move_account("2", "5"), "5"),
        (lambda s: s.move_account("2", "1"), "1"),
        (lambda s: s.swap_accounts("1", "2"), "1"),
        (lambda s: s.swap_accounts("2", "1"), "1"),
    ],
    ids=["move-to-empty", "move-to-occupied", "swap-second", "swap-first"],
)


@RELOCATIONS
def test_refreshed_login_moves_with_the_account(switcher, relocate, new_slot):
    _session_refreshed_its_login(switcher)

    relocate(switcher)

    assert switcher._read_account_credentials(new_slot, EMAIL_2) == REFRESHED_2


@RELOCATIONS
def test_unattributable_refreshed_login_stops_the_move(switcher, relocate, new_slot):
    profile = _session_refreshed_its_login(switcher)
    (profile / ".claude.json").write_text("{torn")
    switcher._get_sequence_data_migrated()  # any command fills in missing organizations
    before = switcher.sequence_file.read_text()

    with pytest.raises(ConfigError, match="no slot was moved"):
        relocate(switcher)

    assert (profile / ".credentials.json").read_text() == REFRESHED_2
    assert switcher._read_account_credentials("2", EMAIL_2) == STORED_2
    assert switcher.sequence_file.read_text() == before


@RELOCATIONS
def test_control_stored_login_moves_when_the_session_never_refreshed(
    switcher, relocate, new_slot
):
    relocate(switcher)

    assert switcher._read_account_credentials(new_slot, EMAIL_2) == STORED_2


def test_control_another_accounts_login_is_not_taken_along(switcher):
    profile = _session_refreshed_its_login(switcher)
    (profile / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"emailAddress": "other@example.com"}})
    )

    switcher.move_account("2", "5")

    assert switcher._read_account_credentials("5", EMAIL_2) == STORED_2
