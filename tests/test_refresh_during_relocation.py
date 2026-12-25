"""A slot renumbered around a refresh still ends up with the renewed login."""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.models import Platform
from tests.test_interrupted_switch import EMAILS, LOGIN_1, _on_account_1, _switcher
from tests.test_refresh_keeps_the_new_token import (  # noqa: F401
    EMAIL, RENEWED, SPENT, _break_first_store_write, _refresh_again, server, switcher,
)

RELOCATIONS = pytest.mark.parametrize(
    "relocate, expected_slot",
    [
        (lambda s: s.move_account("2", "5"), "5"),
        (lambda s: s.move_account("2", "1"), "1"),
        (lambda s: s.swap_accounts("1", "2"), "1"),
    ],
    ids=["move", "move-onto-occupied", "swap"],
)


@RELOCATIONS
def test_relocated_while_the_refresh_is_in_flight(switcher, server, relocate, expected_slot):
    refused = []

    def relocate_meanwhile():
        try:
            relocate(_switcher(Platform.LINUX))
        except ClaudeSwitchError as error:
            refused.append(str(error))

    server.during_post = relocate_meanwhile
    switcher.consume_backup_grant("2", EMAIL, SPENT)
    if refused:
        assert "nothing was changed" in refused[0]
        relocate(switcher)
    _refresh_again(switcher, expected_slot)

    assert switcher.account_email(expected_slot) == EMAIL
    assert switcher._read_account_credentials(expected_slot, EMAIL) == RENEWED
    assert server.posts == [SPENT]


@RELOCATIONS
def test_relocated_while_the_renewed_login_waits_to_be_stored(
    switcher, server, monkeypatch, relocate, expected_slot
):
    _break_first_store_write(switcher, monkeypatch, OSError("No space left on device"))
    switcher.consume_backup_grant("2", EMAIL, SPENT)

    relocate(_switcher(Platform.LINUX))
    _refresh_again(switcher, expected_slot)

    assert switcher._read_account_credentials(expected_slot, EMAIL) == RENEWED
    assert server.posts == [SPENT]


def test_same_email_swap_never_answers_with_the_other_organization(
    temp_home: Path, server, monkeypatch
):
    monkeypatch.setitem(EMAILS, "1", EMAIL)
    switcher = _on_account_1(Platform.LINUX, LOGIN_1, SPENT)
    data = switcher._get_sequence_data()
    data["accounts"]["1"]["organizationUuid"] = "org-1"
    switcher._write_json(switcher.sequence_file, data)

    def swap_meanwhile():
        try:
            _switcher(Platform.LINUX).swap_accounts("1", "2")
        except ClaudeSwitchError:
            pass

    server.during_post = swap_meanwhile
    outcome = switcher.consume_backup_grant("2", EMAIL, SPENT)

    assert outcome.credentials == RENEWED


@RELOCATIONS
def test_control_relocated_after_the_refresh(switcher, server, relocate, expected_slot):
    switcher.consume_backup_grant("2", EMAIL, SPENT)

    relocate(switcher)

    assert switcher._read_account_credentials(expected_slot, EMAIL) == RENEWED


def test_relocation_does_not_wait_for_the_refresh(switcher, server):
    """The refresh takes its own lock first, so waiting for it could deadlock."""
    import time

    waited = []

    def relocate_meanwhile():
        started = time.monotonic()
        with pytest.raises(ClaudeSwitchError):
            _switcher(Platform.LINUX).move_account("2", "5")
        waited.append(time.monotonic() - started)

    server.during_post = relocate_meanwhile
    switcher.consume_backup_grant("2", EMAIL, SPENT)

    assert waited[0] < 2
