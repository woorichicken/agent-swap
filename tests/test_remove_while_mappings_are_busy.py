"""An account that is gone is reported as gone, even when its mappings stay."""

from __future__ import annotations

import functools
from pathlib import Path

import pytest

from claude_swap import cli, mappings
from claude_swap.locking import FileLock
from claude_swap.mappings import MappingStore, normalize_path
from claude_swap.models import Platform
from tests.test_interrupted_switch import EMAILS, KEY_1, LOGIN_1, LOGIN_2, _on_account_1


@pytest.fixture
def mapped(temp_home: Path, tmp_path, monkeypatch):
    """Two accounts; ``tmp_path`` is mapped to the second one."""
    switcher = _on_account_1(Platform.LINUX, LOGIN_1, LOGIN_2)
    switcher.map_directory(str(tmp_path), EMAILS["2"], "")
    monkeypatch.setattr(mappings, "FileLock", functools.partial(FileLock, timeout=0))
    return switcher


def _remove(switcher) -> None:
    switcher.remove_account("2", assume_yes=True)


def _overwrite(switcher) -> None:
    switcher.add_account_from_token(
        KEY_1, email="new@example.com", slot=2, assume_yes=True
    )


@pytest.mark.parametrize("leave", [_remove, _overwrite])
def test_the_command_succeeds_and_says_what_is_left(mapped, tmp_path, capsys, leave):
    with FileLock(mapped.backup_dir / ".mappings.lock"):
        leave(mapped)

    assert "cswap unmap <PATH>" in capsys.readouterr().out
    left = mapped._get_sequence_data()["accounts"].values()
    assert EMAILS["2"] not in [account["email"] for account in left]

    cli._map_command([])
    listed = capsys.readouterr().out
    assert normalize_path(tmp_path) in listed and "(account removed)" in listed
    cli._unmap_command([normalize_path(tmp_path)])
    assert MappingStore(mapped.backup_dir).all() == {}


def test_control_other_errors_are_not_hidden(mapped, monkeypatch):
    def no_space(self, table):
        raise OSError("No space left on device")

    monkeypatch.setattr(MappingStore, "_write", no_space)

    with pytest.raises(OSError, match="No space left"):
        _remove(mapped)


def test_control_free_mappings_are_removed(mapped, capsys):
    _remove(mapped)

    assert MappingStore(mapped.backup_dir).all() == {}
    assert "unmap" not in capsys.readouterr().out
