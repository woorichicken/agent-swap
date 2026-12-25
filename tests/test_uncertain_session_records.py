"""A session record that cannot be read never counts as "nothing is running"."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from claude_swap import session as session_mod
from claude_swap.exceptions import SessionError
from tests.test_session import (  # noqa: F401
    ACCOUNT_EMAIL, ACCOUNT_NUM, ROTATED_CREDS, macos_platform, make_live, seeded_switcher,
)

NOTHING_READABLE = ([], 1)
RUNNING = ([SimpleNamespace(pid=4242)], 0)


@pytest.fixture
def profile(seeded_switcher):
    profile = session_mod.session_dir_for(
        seeded_switcher.backup_dir, ACCOUNT_NUM, ACCOUNT_EMAIL
    )
    profile.mkdir(parents=True)
    (profile / ".credentials.json").write_text("session login")
    return profile


@pytest.mark.parametrize("scans", [
    [NOTHING_READABLE, RUNNING], [RUNNING, NOTHING_READABLE],
], ids=["read-on-second-scan", "read-on-first-scan"])
def test_a_record_readable_in_one_scan_only_refuses(
    seeded_switcher, profile, monkeypatch, scans
):
    pending = list(scans)
    monkeypatch.setattr(session_mod, "scan_live_sessions", lambda _dir: pending.pop(0))

    with pytest.raises(SessionError):
        seeded_switcher._ensure_no_live_session(ACCOUNT_NUM, ACCOUNT_EMAIL, "retry")


def _renew_backup(switcher) -> None:
    switcher._write_account_credentials(ACCOUNT_NUM, ACCOUNT_EMAIL, ROTATED_CREDS)
