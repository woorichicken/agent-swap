"""An exported entry holds the login of the account it names, at its newest."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.models import Platform
from claude_swap.paths import get_global_config_path
from claude_swap.transfer import export_accounts
from tests.test_interrupted_switch import (
    EMAILS, LOGIN_1, LOGIN_2, _config_for, _on_account_1, _switcher,
)
from tests.test_relocated_session_login import (
    EMAIL_1, EMAIL_2, REFRESHED_2, STORED_2, _login,
)
from tests.test_relocated_session_login import switcher as _with_profile  # noqa: F401


def _exported(path: Path) -> dict[str, str]:
    return {
        entry["email"]: entry["credentials"]["claudeAiOauth"]["accessToken"]
        for entry in json.loads(path.read_text())["accounts"]
    }


@pytest.fixture
def on_account_1(temp_home: Path):
    return _on_account_1(Platform.LINUX, LOGIN_1, LOGIN_2)


def _before_the_live_login_is_read(switcher, monkeypatch, action) -> None:
    read = switcher._read_credentials

    def act_then_read():
        action()
        return read()

    monkeypatch.setattr(switcher, "_read_credentials", act_then_read)


def test_a_switch_during_the_export(temp_home, on_account_1, monkeypatch):
    switching = threading.Thread(target=lambda: _switcher(Platform.LINUX)._perform_switch(
        "2", emit_output=False, provenance={"live": None, "resolved": None}
    ))

    def switch_meanwhile():
        switching.start()
        switching.join(timeout=0.5)

    _before_the_live_login_is_read(on_account_1, monkeypatch, switch_meanwhile)
    export_accounts(on_account_1, str(temp_home / "out.cswap"))
    switching.join(timeout=15)

    assert not switching.is_alive()
    assert _exported(temp_home / "out.cswap") == {
        EMAILS["1"]: "access-1", EMAILS["2"]: "access-2",
    }


def test_a_login_in_claude_during_the_export(temp_home, on_account_1, monkeypatch):
    def log_in_as_2():
        on_account_1._write_credentials(LOGIN_2)
        get_global_config_path().write_text(json.dumps(_config_for("2")))

    _before_the_live_login_is_read(on_account_1, monkeypatch, log_in_as_2)

    with pytest.raises(ClaudeSwitchError, match="changed"):
        export_accounts(on_account_1, str(temp_home / "out.cswap"))

    assert not (temp_home / "out.cswap").exists()


def test_control_nothing_else_running(temp_home, on_account_1):
    export_accounts(on_account_1, str(temp_home / "out.cswap"))

    assert _exported(temp_home / "out.cswap") == {
        EMAILS["1"]: "access-1", EMAILS["2"]: "access-2",
    }


@pytest.fixture
def with_profile(_with_profile):  # noqa: F811
    for num, email in (("1", EMAIL_1), ("2", EMAIL_2)):
        _with_profile._write_account_config(
            num, email, json.dumps({"oauthAccount": {"emailAddress": email}})
        )
    return _with_profile


@pytest.mark.parametrize("in_profile, expected", [
    (REFRESHED_2, "access-refreshed-2"),
    (_login("older-2", 500), "access-stored-2"),
], ids=["refreshed-by-the-session", "control-older"])
def test_the_newest_login_is_exported(temp_home, with_profile, in_profile, expected):
    profile = with_profile._session_dir("2", EMAIL_2)
    (profile / ".credentials.json").write_text(in_profile)

    export_accounts(with_profile, str(temp_home / "out.cswap"))

    assert _exported(temp_home / "out.cswap")[EMAIL_2] == expected
    assert with_profile._read_account_credentials("2", EMAIL_2) == STORED_2


def test_control_a_missing_login_is_skipped(temp_home, capsys):
    switcher = _on_account_1(Platform.MACOS, LOGIN_1, LOGIN_2)
    switcher._store._delete_account_credentials("2", EMAILS["2"])

    export_accounts(switcher, str(temp_home / "out.cswap"))

    assert _exported(temp_home / "out.cswap") == {EMAILS["1"]: "access-1"}
    assert "Skipping Account-2" in capsys.readouterr().err
