"""`cswap add` must not store a live credential that carries no login."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_swap.exceptions import CredentialError, CredentialReadError
from claude_swap.models import Platform
from tests.test_interrupted_switch import (
    EMAILS, LOGIN_1, LOGIN_2, SHARED_MCP, _login, _on_account_1, _stored,
)

WIPED = json.dumps(
    {"claudeAiOauth": {"accessToken": "", "refreshToken": "", "expiresAt": 1}}
)
NO_LOGIN = pytest.mark.parametrize(
    "live", [WIPED, json.dumps(SHARED_MCP)], ids=["wiped", "mcp-only"]
)
PLATFORMS = pytest.mark.parametrize("platform", [Platform.LINUX, Platform.MACOS])


@PLATFORMS
@NO_LOGIN
@pytest.mark.parametrize("slot", [None, 1, 3], ids=["in-place", "same-slot", "move"])
def test_the_stored_login_survives(temp_home: Path, platform, live, slot):
    switcher = _on_account_1(platform, LOGIN_1, LOGIN_2, live=live)

    with pytest.raises(CredentialError, match="Nothing was changed") as refused:
        switcher.add_account(slot=slot, assume_yes=True)
    # The menu bar explains that one as a blocked Keychain.
    assert not isinstance(refused.value, CredentialReadError)

    assert _stored(switcher, "1") == LOGIN_1
    assert switcher.account_email("1") == EMAILS["1"]


@PLATFORMS
@pytest.mark.parametrize("slot", [None, 1], ids=["in-place", "same-slot"])
def test_control_a_new_login_is_stored(temp_home: Path, platform, slot):
    relogin = _login("1-again")
    switcher = _on_account_1(platform, LOGIN_1, LOGIN_2, live=relogin)

    switcher.add_account(slot=slot, assume_yes=True)

    assert _stored(switcher, "1") == relogin
