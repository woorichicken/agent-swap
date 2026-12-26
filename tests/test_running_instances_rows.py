"""One odd record does not hide the other running instances."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from claude_swap.models import Platform
from tests.test_interrupted_switch import KEY_1, KEY_2, _on_account_1


@pytest.fixture
def switcher(temp_home: Path):
    switcher = _on_account_1(Platform.LINUX, KEY_1, KEY_2)
    for folder in ("sessions", "ide"):
        (temp_home / ".claude" / folder).mkdir(parents=True, exist_ok=True)
    _session(temp_home, os.getpid(), cwd="/work/healthy")
    return switcher


def _session(home: Path, pid: int, **fields) -> None:
    record = {"pid": pid, "entrypoint": "cli", **fields}
    (home / ".claude" / "sessions" / f"{pid}.json").write_text(json.dumps(record))


def _ide(home: Path, **fields) -> None:
    record = {"pid": os.getpid(), "ideName": "Cursor", **fields}
    (home / ".claude" / "ide" / "1234.lock").write_text(json.dumps(record))


def test_control_every_record_is_ordinary(switcher, temp_home, capsys):
    _session(temp_home, os.getppid(), cwd="/work/second")
    _ide(temp_home, workspaceFolders=["/work/ide"])

    switcher.list_accounts()

    out = capsys.readouterr().out
    assert all(f"/work/{name}" in out for name in ("healthy", "second", "ide"))


@pytest.mark.parametrize("fields", [
    {"cwd": None}, {"cwd": 7}, {"cwd": "/work/second", "entrypoint": ["cli"]},
], ids=["cwd-null", "cwd-number", "entrypoint-list"])
def test_odd_session_record(switcher, temp_home, capsys, fields):
    _session(temp_home, os.getppid(), **fields)

    switcher.list_accounts()

    assert "/work/healthy" in capsys.readouterr().out


@pytest.mark.parametrize("folders", [None, [None], 7], ids=["null", "null-item", "number"])
def test_odd_ide_record(switcher, temp_home, capsys, folders):
    _ide(temp_home, workspaceFolders=folders)

    switcher.list_accounts()

    assert "/work/healthy" in capsys.readouterr().out
