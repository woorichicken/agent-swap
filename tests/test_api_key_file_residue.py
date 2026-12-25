"""MCP logins left in ``.credentials.json`` are not the live login of an API-key account."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_swap.models import Platform
from claude_swap.paths import get_credentials_path
from tests.test_interrupted_switch import (
    KEY_1, LOGIN_2, SHARED_MCP, _login, _on_account_1, _stored,
)

RESIDUE = json.dumps(SHARED_MCP)


@pytest.fixture(params=[Platform.LINUX, Platform.MACOS], ids=["linux", "macos-file-mode"])
def switcher(request, temp_home: Path, monkeypatch):
    if request.param is Platform.MACOS:
        monkeypatch.setattr(
            "claude_swap.credentials.CredentialStore._use_keychain", lambda _self: False
        )
    return _on_account_1(request.param, KEY_1, LOGIN_2)


def test_switching_away_keeps_the_stored_key(switcher):
    get_credentials_path().write_text(RESIDUE)

    switcher._perform_switch("2", emit_output=False)

    assert _stored(switcher, "1") == KEY_1


def test_live_read_answers_with_the_key(switcher):
    get_credentials_path().write_text(RESIDUE)

    assert switcher._read_credentials() == KEY_1


def test_control_a_login_in_the_file_wins_over_a_key(switcher):
    login = _login("new", **SHARED_MCP)
    get_credentials_path().write_text(login)

    assert switcher._read_credentials() == login


def test_control_residue_without_a_key_is_returned_as_is(switcher):
    switcher._store._clear_managed_key()
    get_credentials_path().write_text(RESIDUE)

    assert switcher._read_credentials() == RESIDUE
