"""Directory mappings changed by two commands at once."""

from __future__ import annotations

import contextlib
import threading
from pathlib import Path

import pytest

from claude_swap import cli, mappings
from claude_swap.mappings import MappingStore, normalize_path
from claude_swap.models import Platform
from claude_swap.switcher import ClaudeAccountSwitcher
from tests.test_interrupted_switch import EMAILS, LOGIN_1, LOGIN_2, _on_account_1, _switcher


def _run_during(monkeypatch, owner, name: str, other, *, after: bool = False):
    """Start ``other`` once, around the first call of ``owner.name``."""
    real, started = getattr(owner, name), []

    def start():
        if not started:
            started.append(threading.Thread(target=other))
            started[0].start()
            started[0].join(timeout=0.5)

    def hooked(*args, **kwargs):
        if not after:
            start()
        result = real(*args, **kwargs)
        if after:
            start()
        return result

    monkeypatch.setattr(owner, name, hooked)
    return lambda: started[0].join(timeout=15)


@pytest.mark.parametrize("change", [
    lambda store, d: store.set(d / "one", "a@example.com", ""),
    lambda store, d: store.remove(d / "gone"),
    lambda store, d: store.prune_account("gone@example.com", ""),
], ids=["map", "unmap", "remove-account"])
def test_two_changes_at_once_both_land(tmp_path, monkeypatch, change):
    MappingStore(tmp_path).set(tmp_path / "gone", "gone@example.com", "")
    finish = _run_during(
        monkeypatch, mappings, "atomic_write_text",
        lambda: MappingStore(tmp_path).set(tmp_path / "two", "b@example.com", ""),
    )

    change(MappingStore(tmp_path), tmp_path)
    finish()

    assert normalize_path(tmp_path / "two") in MappingStore(tmp_path).all()


def test_mapping_an_account_removed_meanwhile_leaves_no_mapping(
    temp_home: Path, tmp_path, monkeypatch
):
    switcher = _on_account_1(Platform.LINUX, LOGIN_1, LOGIN_2)
    finish = _run_during(
        monkeypatch, ClaudeAccountSwitcher, "resolve_account",
        lambda: _switcher(Platform.LINUX).remove_account("2", assume_yes=True),
        after=True,
    )

    with contextlib.suppress(SystemExit):
        cli._map_command(["2", str(tmp_path)])
    finish()

    assert "2" not in switcher._get_sequence_data()["accounts"]
    assert MappingStore(switcher.backup_dir).all() == {}


def test_control_mapping_without_a_race(temp_home: Path, tmp_path):
    switcher = _on_account_1(Platform.LINUX, LOGIN_1, LOGIN_2)

    cli._map_command(["2", str(tmp_path)])

    mapped = MappingStore(switcher.backup_dir).all()
    assert [entry["email"] for entry in mapped.values()] == [EMAILS["2"]]
