"""A real file or folder the user put in place of a shared link is theirs."""

from __future__ import annotations

import json
import sys

import pytest

from claude_swap.session import SHARE_MANIFEST
from tests.test_session import macos_platform, seeded_switcher, share_setup  # noqa: F401

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="symlink mode is POSIX-only"
)


@pytest.fixture
def own_skills(share_setup):
    source, profile, manager = share_setup
    manager._sync_sharing(profile, share=True)
    (profile / "skills").unlink()
    (profile / "skills").mkdir()
    (profile / "skills" / "mine.md").write_text("only copy")
    return source, profile, manager


def _shared(profile) -> list[str]:
    return json.loads((profile / SHARE_MANIFEST).read_text())["items"]


@pytest.mark.parametrize("runs", [1, 2])
def test_survives_the_next_run(own_skills, runs):
    _source, profile, manager = own_skills

    for _ in range(runs):
        manager._sync_sharing(profile, share=True)

    assert (profile / "skills" / "mine.md").read_text() == "only copy"
    assert "skills" not in _shared(profile)
    assert (profile / "CLAUDE.md").is_symlink()


def test_survives_turning_sharing_off(own_skills):
    _source, profile, manager = own_skills

    manager._sync_sharing(profile, share=False)

    assert (profile / "skills" / "mine.md").read_text() == "only copy"
    assert not (profile / "CLAUDE.md").exists()


def test_survives_the_shared_source_disappearing(own_skills):
    source, profile, manager = own_skills
    (source / "skills" / "a.md").unlink()
    (source / "skills").rmdir()

    manager._sync_sharing(profile, share=True)

    assert (profile / "skills" / "mine.md").read_text() == "only copy"
