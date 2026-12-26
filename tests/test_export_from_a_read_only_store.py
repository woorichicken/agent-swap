"""An export that cannot lock the account store says so and writes nothing."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import cli
from claude_swap.models import Platform
from tests.test_interrupted_switch import LOGIN_1, LOGIN_2, _on_account_1

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs POSIX permission semantics (non-root)",
)


def _export(out: Path) -> int:
    with patch.object(sys, "argv", ["claude-swap", "--export", str(out)]), \
         patch("claude_swap.update_check.check_for_update", return_value=None):
        try:
            cli.main()
        except SystemExit as stopped:
            return stopped.code
    return 0


@pytest.fixture
def switcher(temp_home: Path):
    return _on_account_1(Platform.LINUX, LOGIN_1, LOGIN_2)


@pytest.fixture
def someone_elses_folder(switcher, monkeypatch):
    """Readable, but neither writable nor ours to chmod."""
    store, chmod = switcher.backup_dir, os.chmod

    def refuse(path, mode, **kwargs):
        if store in (Path(path), *Path(path).parents):
            raise PermissionError(1, "Operation not permitted", str(path))
        chmod(path, mode, **kwargs)

    chmod(store, 0o500)
    monkeypatch.setattr(os, "chmod", refuse)
    yield
    chmod(store, 0o700)


@pytest.fixture
def someone_elses_lock_file(switcher):
    switcher.lock_file.touch()
    switcher.lock_file.chmod(0o400)


@pytest.mark.parametrize("earlier", [None, "an earlier export"])
@pytest.mark.parametrize("damage", ["someone_elses_folder", "someone_elses_lock_file"])
def test_refused_in_one_line(temp_home, switcher, request, capsys, damage, earlier):
    out = temp_home / "out.cswap"
    if earlier:
        out.write_text(earlier)
    request.getfixturevalue(damage)

    assert _export(out) == 1

    assert "nothing was exported" in capsys.readouterr().err
    assert (out.read_text() if out.exists() else None) == earlier


def test_control_a_writable_store_is_exported(temp_home, switcher):
    assert _export(temp_home / "out.cswap") == 0

    assert (temp_home / "out.cswap").exists()
