"""Damaged profile files are rebuilt, whatever the damage."""

from __future__ import annotations

import json
import sys

import pytest

from claude_swap.session import SHARE_MANIFEST, session_dir_for
from tests.test_session import (  # noqa: F401
    ACCOUNT_EMAIL, ACCOUNT_NUM, auth_status_tracks_seed, macos_platform, manager,
    refresh_rotates, seeded_switcher, share_setup,
)

DAMAGED = pytest.mark.parametrize(
    "content", [b"\xff\xfe{}", b"[1]", b"{"], ids=["not-utf8", "not-an-object", "cut-short"]
)


@pytest.fixture
def config(seeded_switcher):
    profile = session_dir_for(seeded_switcher.backup_dir, ACCOUNT_NUM, ACCOUNT_EMAIL)
    profile.mkdir(parents=True)
    return profile / ".claude.json"


@DAMAGED
def test_config(manager, config, auth_status_tracks_seed, refresh_rotates, content):
    config.write_bytes(content)

    manager.setup_session(ACCOUNT_NUM, share=False)

    assert json.loads(config.read_text())["oauthAccount"]["emailAddress"] == ACCOUNT_EMAIL


@pytest.mark.skipif(sys.platform == "win32", reason="symlink mode is POSIX-only")
@DAMAGED
def test_share_manifest(share_setup, content):
    _source, profile, manager = share_setup
    (profile / SHARE_MANIFEST).write_bytes(content)

    manager._sync_sharing(profile, share=True)

    assert (profile / "CLAUDE.md").is_symlink()


def test_control_readable_config_keeps_its_history(
    manager, config, auth_status_tracks_seed, refresh_rotates
):
    config.write_text(json.dumps({"projects": {"/work": {}}}))

    manager.setup_session(ACCOUNT_NUM, share=False)

    assert json.loads(config.read_text())["projects"] == {"/work": {}}
