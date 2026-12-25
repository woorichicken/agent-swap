"""Changing one account must not undo what another command does meanwhile."""

from __future__ import annotations

import functools
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from claude_swap import switcher as switcher_module
from claude_swap.exceptions import ConfigError, LockError
from claude_swap.locking import FileLock
from claude_swap.models import Platform
from tests.test_interrupted_switch import (
    EMAILS, LOGIN_1, LOGIN_2, _on_account_1, _switcher,
)

NEW_EMAIL = "c@example.com"
NEW_TOKEN = "sk-ant-oat01-c"
WAITS = 0.5

# Another process: reads the list, and writes it back later, both under the lock.
OTHER_COMMAND = """
import json, sys
from pathlib import Path
from claude_swap.locking import FileLock

lock, accounts, change = Path(sys.argv[1]), Path(sys.argv[2]), json.loads(sys.argv[3])
with FileLock(lock):
    data = json.loads(accounts.read_text())
    print("has read", flush=True)
    sys.stdin.readline()
    for num, fields in change.items():
        data["accounts"].setdefault(num, {}).update(fields)
    accounts.write_text(json.dumps(data))
"""
CHANGED_ELSEWHERE = {"2": {"priority": 7}}


@pytest.fixture
def switcher(temp_home: Path):
    switcher = _on_account_1(Platform.LINUX, LOGIN_1, LOGIN_2)
    data = switcher._get_sequence_data()
    data["accounts"]["1"]["alias"] = "work"
    switcher._write_json(switcher.sequence_file, data)
    return switcher


def _accounts(switcher) -> dict:
    return json.loads(switcher.sequence_file.read_text())["accounts"]


def _while_another_command_writes(switcher, act, change: dict) -> BaseException | None:
    """Start ``act`` after the other process has read and before it writes."""
    other = subprocess.Popen(
        [sys.executable, "-c", OTHER_COMMAND, str(switcher.lock_file),
         str(switcher.sequence_file), json.dumps(change)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    raised: list[BaseException] = []

    def run():
        try:
            act(switcher)
        except Exception as error:
            raised.append(error)

    acting = threading.Thread(target=run)
    try:
        assert other.stdout.readline().strip() == "has read"
        acting.start()
        acting.join(timeout=WAITS)
    finally:
        other.communicate("\n", timeout=30)
        if acting.ident is not None:
            acting.join(timeout=30)
    assert other.returncode == 0 and not acting.is_alive()
    return raised[0] if raised else None


def _add_token(switcher, **where) -> None:
    switcher.add_account_from_token(NEW_TOKEN, NEW_EMAIL, assume_yes=True, **where)


@pytest.mark.parametrize("act, landed", [
    (lambda s: s.set_alias("1", "home"), lambda a: a["1"].get("alias") == "home"),
    (lambda s: s.unset_alias("1"), lambda a: "alias" not in a["1"]),
    (lambda s: s.set_account_threshold("1", 60), lambda a: a["1"].get("threshold") == 60),
    (lambda s: s.set_account_priority("1", 3), lambda a: a["1"].get("priority") == 3),
    (lambda s: s.set_account_disabled("1", True), lambda a: a["1"].get("disabled") is True),
    (_add_token, lambda a: a.get("3", {}).get("email") == NEW_EMAIL),
    (lambda s: _add_token(s, slot=5), lambda a: a.get("5", {}).get("email") == NEW_EMAIL),
], ids=["alias", "unalias", "threshold", "priority", "disable", "add", "add-to-slot"])
def test_both_changes_survive(switcher, act, landed):
    error = _while_another_command_writes(switcher, act, CHANGED_ELSEWHERE)

    assert error is None
    accounts = _accounts(switcher)
    assert accounts["2"].get("priority") == 7, "the other command's change is gone"
    assert landed(accounts), "this command's change is gone"


def test_a_setting_changed_while_the_login_is_checked_survives(switcher, monkeypatch):
    """The check asks the network, so other commands can run during it."""

    def checked_meanwhile(credentials, *_identity):
        _switcher(Platform.LINUX).set_account_priority("2", 7)
        return credentials

    monkeypatch.setattr(
        switcher, "_reject_foreign_credential_capture", checked_meanwhile
    )
    switcher.add_account()

    assert _accounts(switcher)["2"].get("priority") == 7


def test_filling_in_organizations_keeps_the_other_change(switcher):
    data = switcher._get_sequence_data()
    del data["accounts"]["1"]["organizationUuid"]
    switcher._write_json(switcher.sequence_file, data)

    error = _while_another_command_writes(
        switcher, lambda s: s._get_sequence_data_migrated(), CHANGED_ELSEWHERE
    )

    assert error is None
    accounts = _accounts(switcher)
    assert accounts["2"].get("priority") == 7
    assert accounts["1"].get("organizationUuid") == ""


def test_an_account_added_elsewhere_is_not_written_over(switcher, monkeypatch):
    """The free number was chosen before the other account took it."""
    choose, before = switcher._get_next_account_number, _accounts(switcher)
    theirs = {**before["2"], "email": "d@example.com"}

    def then_another_command_adds():
        number = choose()
        data = switcher._get_sequence_data()
        data["accounts"][str(number)] = theirs
        data["sequence"].append(number)
        switcher._write_json(switcher.sequence_file, data)
        return number

    monkeypatch.setattr(switcher, "_get_next_account_number", then_another_command_adds)
    with pytest.raises(ConfigError, match="changed"):
        _add_token(switcher)

    assert _accounts(switcher) == {**before, "3": theirs}
    assert not switcher._read_account_credentials("3", NEW_EMAIL)


@pytest.mark.parametrize("act", [
    lambda s: s.set_alias("1", "home"),
    lambda s: s.set_account_disabled("1", True),
    _add_token,
], ids=["alias", "disable", "add"])
def test_nothing_changes_when_the_lock_stays_taken(switcher, monkeypatch, act):
    monkeypatch.setattr(
        switcher_module, "FileLock", functools.partial(FileLock, timeout=0.2)
    )
    before = _accounts(switcher)

    with FileLock(switcher.lock_file), pytest.raises(LockError):
        act(switcher)

    assert _accounts(switcher) == before


def test_control_no_command_waits_for_its_own_lock(switcher, monkeypatch):
    monkeypatch.setattr(
        switcher_module, "FileLock", functools.partial(FileLock, timeout=0.2)
    )

    switcher.set_alias("1", "home")
    switcher.set_account_threshold("home", 60)
    switcher.set_account_priority("1", 3)
    switcher.set_account_disabled("1", True)
    switcher.set_account_disabled("1", False)
    _add_token(switcher)
    _add_token(switcher)
    _add_token(switcher, slot=2)
    switcher.swap_accounts("1", "2")
    switcher.move_account("1", "7")
    switcher.unset_alias("home")

    accounts = _accounts(switcher)
    assert {num: record["email"] for num, record in accounts.items()} == {
        "2": EMAILS["1"], "7": NEW_EMAIL,
    }
    assert accounts["2"]["threshold"] == 60
