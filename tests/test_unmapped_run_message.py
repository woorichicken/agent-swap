"""`cswap run` in an unmapped folder names the login that really starts."""

from __future__ import annotations

import json

import pytest

from claude_swap import cli
from claude_swap.session import SessionManager


@pytest.fixture
def run_here(temp_home, monkeypatch, capsys):
    def run() -> str:
        monkeypatch.chdir(temp_home)
        monkeypatch.setattr(SessionManager, "exec_default", lambda self, args: None)
        cli._run_command([])
        return capsys.readouterr().out

    return run


def test_inside_a_session_the_session_account_is_named(run_here, temp_home, monkeypatch):
    profile = temp_home / "profile"
    profile.mkdir()
    (profile / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"emailAddress": "a@example.com"}})
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))

    out = run_here()

    assert "a@example.com" in out
    assert "default account" not in out


def test_a_folder_without_a_login_is_not_called_the_default(
    run_here, temp_home, monkeypatch
):
    profile = temp_home / "profile"
    profile.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))

    out = run_here()

    assert "CLAUDE_CONFIG_DIR" in out
    assert "default account" not in out


def test_control_a_plain_shell_starts_the_default_account(run_here, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    assert "launching the default account." in run_here()
