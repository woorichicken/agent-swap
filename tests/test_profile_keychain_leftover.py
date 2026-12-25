"""A profile never starts while another login may shadow it in the Keychain."""

from __future__ import annotations

import pytest

from claude_swap import macos_keychain
from claude_swap import session as session_mod
from claude_swap.exceptions import SessionError
from claude_swap.macos_keychain import KeychainError
from tests.test_session import (  # noqa: F401
    ACCOUNT_EMAIL, ACCOUNT_NUM, ROTATED_CREDS, _mark_stale, auth_status_tracks_seed,
    macos_platform, manager, refresh_rotates, seeded_switcher,
)

OTHER_LOGIN = "login of another account"


@pytest.fixture
def profile(seeded_switcher):
    return session_mod.session_dir_for(
        seeded_switcher.backup_dir, ACCOUNT_NUM, ACCOUNT_EMAIL
    )


@pytest.fixture
def undeletable(profile, monkeypatch):
    service = session_mod.keychain_service_name(profile)
    delete = macos_keychain.delete_password

    def refusing(name, account):
        if name == service:
            raise KeychainError("denied")
        delete(name, account)

    monkeypatch.setattr(macos_keychain, "delete_password", refusing)
    return service


def _plant(keychain, service: str) -> None:
    keychain.set_password(service, session_mod._keychain_account_name(), OTHER_LOGIN)


def test_new_profile_refuses(
    manager, undeletable, auth_status_tracks_seed, refresh_rotates, block_real_keychain
):
    _plant(block_real_keychain, undeletable)

    with pytest.raises(SessionError, match="Keychain"):
        manager.setup_session(ACCOUNT_NUM, share=False)


def test_stale_profile_refuses_and_stays_stale(
    manager, profile, undeletable, auth_status_tracks_seed, refresh_rotates,
    block_real_keychain,
):
    manager.setup_session(ACCOUNT_NUM, share=False)
    _plant(block_real_keychain, undeletable)
    _mark_stale(profile)

    with pytest.raises(SessionError, match="Keychain"):
        manager.setup_session(ACCOUNT_NUM, share=False)

    assert session_mod.is_session_stale(profile)


def test_a_reset_that_could_not_finish_is_left_marked(
    seeded_switcher, profile, undeletable, block_real_keychain
):
    profile.mkdir(parents=True)
    _plant(block_real_keychain, undeletable)

    seeded_switcher._write_account_credentials(ACCOUNT_NUM, ACCOUNT_EMAIL, ROTATED_CREDS)

    assert session_mod.is_session_stale(profile)


def test_control_nothing_to_delete_starts(
    manager, profile, undeletable, auth_status_tracks_seed, refresh_rotates
):
    manager.setup_session(ACCOUNT_NUM, share=False)

    assert (profile / ".credentials.json").read_text() == ROTATED_CREDS
