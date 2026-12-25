"""A token added without --email never replaces another slot's token."""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_swap.exceptions import ConfigError
from claude_swap.switcher import ClaudeAccountSwitcher

SETUP = ("setup-token", "sk-ant-oat01-first", "sk-ant-oat01-second")
API_KEY = ("api-key", "sk-ant-api03-" + "a1" * 20, "sk-ant-api03-" + "b2" * 20)
KINDS = pytest.mark.parametrize(
    "label, first, second", [SETUP, API_KEY], ids=["setup-token", "api-key"]
)


@pytest.fixture
def switcher(temp_home: Path) -> ClaudeAccountSwitcher:
    return ClaudeAccountSwitcher()


def _token_in(switcher, num: str) -> str:
    return switcher._read_account_credentials(num, switcher.account_email(num))


@KINDS
def test_slot_given_while_its_default_name_moved_away(switcher, label, first, second):
    switcher.add_account_from_token(first, slot=1)
    switcher.move_account("1", "2")

    with pytest.raises(ConfigError, match="--email"):
        switcher.add_account_from_token(second, slot=1)

    assert first in _token_in(switcher, "2")


@KINDS
def test_next_slot_whose_default_name_is_taken(switcher, label, first, second):
    switcher.add_account_from_token(first, "a@example.com", slot=1)
    switcher.add_account_from_token(first, slot=3)
    switcher.move_account("3", "2")

    with pytest.raises(ConfigError, match="--email"):
        switcher.add_account_from_token(second)

    assert first in _token_in(switcher, "2")


@KINDS
def test_control_an_explicit_name_is_accepted(switcher, label, first, second):
    switcher.add_account_from_token(first, slot=1)
    switcher.move_account("1", "2")

    switcher.add_account_from_token(second, "b@example.com", slot=1)

    assert first in _token_in(switcher, "2")
    assert second in _token_in(switcher, "1")


@KINDS
def test_control_same_slot_is_renewed(switcher, label, first, second):
    switcher.add_account_from_token(first, slot=1)
    switcher.add_account_from_token(second, slot=1)

    assert switcher.account_email("1") == f"{label}-1@token.local"
    assert second in _token_in(switcher, "1")


def test_control_an_explicit_name_still_moves_its_account(switcher):
    switcher.add_account_from_token(SETUP[1], "a@example.com", slot=1)
    switcher.add_account_from_token(SETUP[2], "a@example.com", slot=4)

    assert switcher.account_email("1") == ""
    assert SETUP[2] in _token_in(switcher, "4")
