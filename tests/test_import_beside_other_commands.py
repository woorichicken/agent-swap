"""An import and another command that changes the account list."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from claude_swap.transfer import export_accounts, import_accounts
from tests.test_transfer import _linux_switcher, _seed_account


@pytest.fixture
def switcher(temp_home: Path):
    switcher = _linux_switcher(temp_home)
    for num, name in enumerate("abc", start=1):
        _seed_account(switcher, num, f"{name}@example.com")
    export_accounts(switcher, str(temp_home / "c.cswap"), account="3")
    switcher.remove_account("3", assume_yes=True)
    return switcher


def _slots(switcher) -> dict[str, str]:
    accounts = switcher._get_sequence_data()["accounts"]
    return {num: record["email"] for num, record in accounts.items()}


def test_a_swap_during_the_import_is_not_undone(temp_home, switcher, monkeypatch):
    other = _linux_switcher(temp_home)
    swapping = threading.Thread(target=other.swap_accounts, args=("1", "2"))
    write = switcher._write_account_credentials

    def swap_meanwhile(*args):
        swapping.start()
        swapping.join(timeout=0.5)
        write(*args)

    monkeypatch.setattr(switcher, "_write_account_credentials", swap_meanwhile)
    import_accounts(switcher, str(temp_home / "c.cswap"))
    swapping.join(timeout=15)

    assert not swapping.is_alive()
    assert _slots(switcher) == {
        "1": "b@example.com", "2": "a@example.com", "3": "c@example.com",
    }
    for num, email in _slots(switcher).items():
        assert json.loads(switcher._read_account_credentials(num, email))["_marker"] == email


def test_control_one_after_the_other(temp_home, switcher):
    import_accounts(switcher, str(temp_home / "c.cswap"))
    switcher.swap_accounts("1", "2")

    assert _slots(switcher) == {
        "1": "b@example.com", "2": "a@example.com", "3": "c@example.com",
    }
