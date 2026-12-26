"""Backfilling a missing organization keeps the one the slot was saved with."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_swap.models import Platform
from tests.test_interrupted_switch import (
    EMAILS, LOGIN_1, LOGIN_2, _login, _on_account_1, _stored,
)


def _oauth_account(org: str | None) -> dict:
    account = {"emailAddress": EMAILS["1"], "accountUuid": "uuid-1"}
    if org is not None:
        account |= {"organizationUuid": org, "organizationName": f"{org} name"}
    return {"oauthAccount": account}


@pytest.fixture
def switcher(temp_home: Path):
    """Slot 1 predates organization fields; the live login is org-live."""
    switcher = _on_account_1(Platform.LINUX, LOGIN_1, LOGIN_2, live=_login("live"))
    data = switcher._get_sequence_data()
    for key in ("organizationUuid", "organizationName"):
        data["accounts"]["1"].pop(key, None)
    switcher._write_json(switcher.sequence_file, data)
    (temp_home / ".claude.json").write_text(json.dumps(_oauth_account("org-live")))
    return switcher


def _organization(switcher) -> tuple[str, str]:
    record = switcher._get_sequence_data_migrated()["accounts"]["1"]
    return record["organizationUuid"], record["organizationName"]


def test_the_saved_organization_wins(switcher):
    switcher._write_account_config("1", EMAILS["1"], json.dumps(_oauth_account("org-saved")))

    assert _organization(switcher) == ("org-saved", "org-saved name")


def test_add_does_not_replace_the_other_organizations_login(switcher):
    switcher._write_account_config("1", EMAILS["1"], json.dumps(_oauth_account("org-saved")))

    switcher.add_account(assume_yes=True)

    assert _stored(switcher, "1") == LOGIN_1
    assert _stored(switcher, "2") == LOGIN_2


@pytest.mark.parametrize("saved", [None, ""], ids=["absent", "empty"])
def test_control_the_live_organization_fills_an_unknown_one(switcher, saved):
    switcher._write_account_config("1", EMAILS["1"], json.dumps(_oauth_account(saved)))

    assert _organization(switcher)[0] == "org-live"
