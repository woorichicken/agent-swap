"""A swap refused before it starts leaves both session profiles in place."""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_swap.exceptions import ConfigError
from claude_swap.models import Platform
from tests.test_interrupted_switch import EMAILS, LOGIN_1, LOGIN_2, _on_account_1

EMAIL = EMAILS["1"]


@pytest.fixture
def switcher(temp_home: Path, monkeypatch):
    """One email in two organizations, each slot with its own history."""
    monkeypatch.setitem(EMAILS, "2", EMAIL)
    switcher = _on_account_1(Platform.LINUX, LOGIN_1, LOGIN_2)
    data = switcher._get_sequence_data()
    data["accounts"]["1"]["organizationUuid"] = "org-1"
    data["accounts"]["2"]["organizationUuid"] = "org-2"
    switcher._write_json(switcher.sequence_file, data)
    for num in EMAILS:
        profile = switcher._session_dir(num, EMAIL)
        profile.mkdir(parents=True)
        (profile / "history.jsonl").write_text(f"history of {num}")
    return switcher


def _histories(switcher) -> dict[str, str]:
    return {
        num: (switcher._session_dir(num, EMAIL) / "history.jsonl").read_text()
        for num in EMAILS
    }


@pytest.mark.parametrize("attempts", [1, 2])
def test_leftover_staging_refuses_without_touching_histories(switcher, attempts):
    leftover = switcher.credentials_dir / ".swap-staging-creds-1.json"
    leftover.write_text("left by an interrupted swap")

    for _ in range(attempts):
        with pytest.raises(ConfigError, match="leftover staging"):
            switcher.swap_accounts("1", "2")
        assert _histories(switcher) == {"1": "history of 1", "2": "history of 2"}

    assert leftover.read_text() == "left by an interrupted swap"


def test_control_a_failure_after_the_move_puts_histories_back(switcher, monkeypatch):
    def fail(*_args):
        raise OSError("No space left on device")

    monkeypatch.setattr(switcher, "_write_account_config", fail)
    monkeypatch.setattr(switcher, "_write_json", fail)

    with pytest.raises(OSError):
        switcher.swap_accounts("1", "2")

    assert _histories(switcher) == {"1": "history of 1", "2": "history of 2"}


def test_control_a_completed_swap_moves_histories(switcher):
    switcher.swap_accounts("1", "2")

    assert _histories(switcher) == {"1": "history of 2", "2": "history of 1"}
