"""Importing a login for a known account keeps what the user set on it."""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_swap.transfer import export_accounts, import_accounts
from tests.test_transfer import _linux_switcher, _seed_account

EMAIL = "a@example.com"
SETTINGS = {"alias": "work", "disabled": True, "threshold": 60, "priority": 2}


@pytest.fixture
def switcher(temp_home: Path):
    """An account exported first and configured afterwards."""
    switcher = _linux_switcher(temp_home)
    _seed_account(switcher, 1, EMAIL)
    export_accounts(switcher, str(temp_home / "backup.cswap"))
    data = switcher._get_sequence_data()
    data["accounts"]["1"].update(SETTINGS)
    switcher._write_json(switcher.sequence_file, data)
    return switcher


def _settings(switcher) -> dict:
    record = switcher._get_sequence_data()["accounts"]["1"]
    return {key: record[key] for key in SETTINGS if key in record}


def test_forced(temp_home, switcher):
    import_accounts(switcher, str(temp_home / "backup.cswap"), force=True)

    assert _settings(switcher) == SETTINGS


def test_replacing_a_dead_token(temp_home, switcher, monkeypatch):
    monkeypatch.setattr(switcher, "_slot_token_dead", lambda *_: True)

    import_accounts(switcher, str(temp_home / "backup.cswap"))

    assert _settings(switcher) == SETTINGS


def test_control_skipped(temp_home, switcher):
    import_accounts(switcher, str(temp_home / "backup.cswap"))

    assert _settings(switcher) == SETTINGS


def test_control_an_alias_in_the_file_wins(temp_home, switcher):
    data = switcher._get_sequence_data()
    export_accounts(switcher, str(temp_home / "backup.cswap"))
    data["accounts"]["1"]["alias"] = "renamed"
    switcher._write_json(switcher.sequence_file, data)

    import_accounts(switcher, str(temp_home / "backup.cswap"), force=True)

    assert _settings(switcher)["alias"] == "work"
