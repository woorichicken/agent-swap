"""An export that cannot read a stored login leaves the earlier file alone."""

from __future__ import annotations

import json

import pytest

from claude_swap import macos_keychain
from claude_swap.exceptions import CredentialReadError
from claude_swap.macos_keychain import KeychainError
from claude_swap.models import Platform
from claude_swap.transfer import export_accounts
from tests.test_interrupted_switch import EMAILS, LOGIN_1, LOGIN_2, _on_account_1


@pytest.mark.parametrize("account", [None, "2"], ids=["all", "only-that-one"])
def test_a_login_that_cannot_be_read_stops_the_export(temp_home, monkeypatch, account):
    switcher = _on_account_1(Platform.MACOS, LOGIN_1, LOGIN_2)
    out = temp_home / "out.cswap"
    export_accounts(switcher, str(out))
    whole = out.read_text()
    read = macos_keychain.get_password

    def refuse_account_2(service, name):
        if EMAILS["2"] in name:
            raise KeychainError("denied")
        return read(service, name)

    monkeypatch.setattr(macos_keychain, "get_password", refuse_account_2)

    with pytest.raises(CredentialReadError, match="could not be read"):
        export_accounts(switcher, str(out), account=account)

    assert out.read_text() == whole


def test_control_a_login_that_is_not_there_is_skipped(temp_home, capsys):
    switcher = _on_account_1(Platform.MACOS, LOGIN_1, LOGIN_2)
    switcher._delete_account_credentials("2", EMAILS["2"])
    out = temp_home / "out.cswap"

    export_accounts(switcher, str(out))

    assert [a["number"] for a in json.loads(out.read_text())["accounts"]] == [1]
    assert "Skipping Account-2" in capsys.readouterr().err
