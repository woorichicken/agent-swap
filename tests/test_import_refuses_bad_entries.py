"""An import checks every entry before it writes anything.

An entry that cannot be used is left out by name; the others still arrive.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_swap.exceptions import TransferError
from claude_swap.transfer import export_accounts, import_accounts
from tests.test_transfer import _linux_switcher, _seed_account

API_KEY = "sk-ant-api03-" + "a1b2c3d4e5" * 4
LOGIN = {"claudeAiOauth": {"accessToken": "access-new", "refreshToken": "refresh-new"}}
SETUP_TOKEN = {"claudeAiOauth": {"accessToken": "sk-ant-oat01-setup"}}
LOGGED_OUT = {"claudeAiOauth": {"accessToken": "", "refreshToken": ""}}


def _entry(number: int, email: str, credentials=LOGIN, **config) -> dict:
    return {
        "number": number, "email": email, "organizationUuid": "",
        "credentials": credentials,
        "config": config or {"oauthAccount": {"emailAddress": email}},
    }


@pytest.fixture
def switcher(temp_home: Path):
    switcher = _linux_switcher(temp_home)
    _seed_account(switcher, 1, "a@example.com")
    return switcher


@pytest.fixture
def import_entries(temp_home: Path, switcher):
    def run(*entries: dict, force: bool = False) -> None:
        source = temp_home / "backup.cswap"
        source.write_text(json.dumps({"version": 1, "accounts": list(entries)}))
        import_accounts(switcher, str(source), force=force)

    return run


def _emails(switcher) -> list[str]:
    accounts = switcher._get_sequence_data()["accounts"]
    return [accounts[num]["email"] for num in sorted(accounts, key=int)]


@pytest.mark.parametrize("empty", [{}, LOGGED_OUT, {"mcpOAuth": {"server": {}}}],
                         ids=["empty", "logged-out", "mcp-only"])
def test_an_entry_without_a_login(switcher, import_entries, capsys, empty):
    stored = switcher._read_account_credentials("1", "a@example.com")

    import_entries(
        _entry(2, "b@example.com"), _entry(1, "a@example.com", empty), force=True
    )

    assert switcher._read_account_credentials("1", "a@example.com") == stored
    assert _emails(switcher) == ["a@example.com", "b@example.com"]
    said = capsys.readouterr().err
    assert "Skipped a@example.com" in said
    assert "1 imported, 0 overwritten, 1 skipped" in said


def test_nothing_is_left_to_import(switcher, import_entries):
    with pytest.raises(TransferError, match="b@example.com"):
        import_entries(_entry(2, "b@example.com", LOGGED_OUT))

    assert _emails(switcher) == ["a@example.com"]


def test_an_exported_account_without_a_login_is_skipped(temp_home, switcher, capsys):
    _seed_account(switcher, 2, "b@example.com", creds=LOGGED_OUT)
    exported = temp_home / "out.cswap"

    export_accounts(switcher, str(exported))

    entry, = json.loads(exported.read_text())["accounts"]
    assert entry["email"] == "a@example.com"
    assert "Skipping Account-2 (b@example.com)" in capsys.readouterr().err


def test_exporting_only_an_account_without_a_login_is_refused(temp_home, switcher):
    _seed_account(switcher, 2, "b@example.com", creds=LOGGED_OUT)

    with pytest.raises(TransferError, match="login is empty"):
        export_accounts(switcher, str(temp_home / "out.cswap"), account="2")

    assert not (temp_home / "out.cswap").exists()


@pytest.mark.parametrize("credentials", [LOGIN, SETUP_TOKEN, API_KEY],
                         ids=["login", "setup-token", "api-key"])
def test_control_every_kind_of_login(switcher, import_entries, credentials):
    import_entries(_entry(2, "b@example.com", credentials))

    assert _emails(switcher) == ["a@example.com", "b@example.com"]


@pytest.mark.parametrize("digits", [300, 5000])
def test_a_slot_number_no_file_name_can_hold(
    temp_home, switcher, import_entries, digits
):
    source = temp_home / "backup.cswap"
    document = json.dumps({"version": 1, "accounts": [
        _entry(2, "b@example.com"), _entry(3, "c@example.com"),
    ]})
    source.write_text(document.replace('"number": 3', f'"number": {"9" * digits}'))

    with pytest.raises(TransferError):
        import_accounts(switcher, str(source))

    assert _emails(switcher) == ["a@example.com"]


def test_control_a_large_slot_number(switcher, import_entries):
    import_entries(_entry(12345, "b@example.com"))

    assert _emails(switcher) == ["a@example.com", "b@example.com"]


@pytest.mark.parametrize("named", [
    {"emailAddress": "other@example.com"},
    {"emailAddress": "c@example.com", "organizationUuid": "org-2"},
], ids=["email", "organization"])
def test_an_entry_that_names_two_accounts(switcher, import_entries, capsys, named):
    wrong = _entry(3, "c@example.com", oauthAccount=named)
    wrong["organizationUuid"] = "org-1"

    import_entries(_entry(2, "b@example.com"), wrong)

    assert _emails(switcher) == ["a@example.com", "b@example.com"]
    assert "Skipped c@example.com" in capsys.readouterr().err


def test_an_exported_account_whose_config_names_another(temp_home, switcher, capsys):
    other = {"oauthAccount": {"emailAddress": "other@example.com"}}
    _seed_account(switcher, 2, "b@example.com", config=other)
    exported = temp_home / "out.cswap"

    export_accounts(switcher, str(exported))

    entry, = json.loads(exported.read_text())["accounts"]
    assert entry["email"] == "a@example.com"
    assert "Skipping Account-2 (b@example.com)" in capsys.readouterr().err
    with pytest.raises(TransferError, match="another account"):
        export_accounts(switcher, str(temp_home / "only.cswap"), account="2")


@pytest.mark.parametrize("config", [
    {"numStartups": 1},
    {"oauthAccount": {"accountUuid": "uuid-2"}},
    {"oauthAccount": {"emailAddress": "b@example.com", "organizationUuid": None}},
    {"oauthAccount": {"emailAddress": "b@example.com", "organizationUuid": "org-1"}},
], ids=["no-identity", "no-email", "no-organization", "organization-not-in-entry"])
def test_control_older_files(switcher, import_entries, config):
    import_entries(_entry(2, "b@example.com", **config))

    assert _emails(switcher) == ["a@example.com", "b@example.com"]
