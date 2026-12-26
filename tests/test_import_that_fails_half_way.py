"""An import that stops before the account is listed leaves nothing behind a purge."""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_swap.credentials import SECURITY_SERVICE
from claude_swap.models import Platform
from claude_swap.transfer import export_accounts, import_accounts
from tests.test_transfer import _linux_switcher, _seed_account

EMAIL = "a@example.com"


class _Killed(BaseException):
    """Stands in for SIGKILL: no handler gets to run."""


@pytest.mark.parametrize("killed", [True, False], ids=["killed", "control"])
def test_purge_finds_a_login_that_never_got_listed(
    temp_home: Path, monkeypatch, block_real_keychain, killed
):
    switcher = _linux_switcher(temp_home)
    _seed_account(switcher, 1, EMAIL)
    export_accounts(switcher, str(temp_home / "backup.cswap"))
    switcher.remove_account("1", assume_yes=True)
    switcher.platform = Platform.MACOS
    write_json = switcher._write_json

    def die_on_the_account_list(path, data):
        if killed and data.get("accounts"):
            raise _Killed
        write_json(path, data)

    with monkeypatch.context() as patched:
        patched.setattr(switcher, "_write_json", die_on_the_account_list)
        try:
            import_accounts(switcher, str(temp_home / "backup.cswap"))
        except _Killed:
            pass
    key = (SECURITY_SERVICE, f"account-1-{EMAIL}")
    assert key in block_real_keychain.data, "premise: the login was stored"

    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")
    switcher.purge()

    assert key not in block_real_keychain.data
