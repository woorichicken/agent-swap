"""An answer to a y/N prompt applies to the accounts that exist by then."""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_swap.exceptions import ClaudeSwitchError, SessionError
from claude_swap.models import Platform
from tests.test_interrupted_switch import (
    EMAILS, LOGIN_1, LOGIN_2, _on_account_1, _stored, _switcher,
)

NEW_EMAIL = "c@example.com"
NEW_TOKEN = "sk-ant-oat01-c"


@pytest.fixture
def switcher(temp_home: Path):
    return _on_account_1(Platform.LINUX, LOGIN_1, LOGIN_2)


def _answer_yes_after(monkeypatch, change) -> None:
    def answer(_prompt=""):
        change(_switcher(Platform.LINUX))
        return "y"

    monkeypatch.setattr("builtins.input", answer)


def _emails(switcher) -> dict[str, str]:
    accounts = switcher._get_sequence_data()["accounts"]
    return {num: record["email"] for num, record in accounts.items()}


def test_remove_keeps_an_account_added_meanwhile(switcher, monkeypatch):
    _answer_yes_after(
        monkeypatch, lambda other: other.add_account_from_token(NEW_TOKEN, NEW_EMAIL)
    )

    switcher.remove_account("2")

    assert _emails(switcher) == {"1": EMAILS["1"], "3": NEW_EMAIL}
    assert switcher._get_sequence_data()["sequence"] == [1, 3]


def test_remove_refuses_when_the_slot_now_holds_another_account(switcher, monkeypatch):
    _answer_yes_after(monkeypatch, lambda other: other.swap_accounts("1", "2"))

    with pytest.raises(ClaudeSwitchError, match="changed"):
        switcher.remove_account("2")

    assert _emails(switcher) == {"1": EMAILS["2"], "2": EMAILS["1"]}
    assert switcher._read_account_credentials("1", EMAILS["2"]) == LOGIN_2
    assert switcher._read_account_credentials("2", EMAILS["1"]) == LOGIN_1


def _add_login(switcher) -> None:
    switcher.add_account(slot=2)


def _add_token(switcher) -> None:
    switcher.add_account_from_token(NEW_TOKEN, NEW_EMAIL, slot=2)


def _replace_slot_2(other) -> None:
    other.move_account("2", "5")
    other.add_account_from_token("sk-ant-oat01-d", "d@example.com", slot=2)


@pytest.mark.parametrize("add", [_add_login, _add_token], ids=["login", "token"])
def test_overwrite_refuses_when_the_slot_now_holds_another_account(
    switcher, monkeypatch, add
):
    _answer_yes_after(monkeypatch, _replace_slot_2)

    with pytest.raises(ClaudeSwitchError, match="changed"):
        add(switcher)

    assert _emails(switcher) == {
        "1": EMAILS["1"], "2": "d@example.com", "5": EMAILS["2"],
    }
    assert "sk-ant-oat01-d" in switcher._read_account_credentials("2", "d@example.com")


def test_purge_refuses_when_a_session_started_meanwhile(switcher, monkeypatch):
    from types import SimpleNamespace

    profile = switcher.backup_dir / "sessions" / "2-b"
    started = []
    monkeypatch.setattr(
        "claude_swap.session.scan_live_sessions",
        lambda _dir: ([SimpleNamespace(pid=4242)] if started else [], 0),
    )

    def session_starts(_other):
        profile.mkdir(parents=True)
        started.append(True)

    _answer_yes_after(monkeypatch, session_starts)

    with pytest.raises(SessionError, match="4242"):
        switcher.purge()

    assert profile.exists()
    assert _stored(switcher, "2") == LOGIN_2


def test_control_nothing_changed_meanwhile(switcher, monkeypatch):
    _answer_yes_after(monkeypatch, lambda other: None)

    switcher.remove_account("2")
    _add_token(switcher)
    switcher.add_account_from_token(NEW_TOKEN, "e@example.com", slot=2)

    assert _emails(switcher) == {"1": EMAILS["1"], "2": "e@example.com"}
