"""A refresh spends the stored token, so its answer must reach the account."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_swap import oauth
from claude_swap.models import Platform
from tests.test_interrupted_switch import LOGIN_1, _on_account_1, _switcher

EMAIL = "b@example.com"


def _generation(name: str, expires_at: int) -> str:
    return json.dumps(
        {
            "claudeAiOauth": {
                "accessToken": f"access-{name}",
                "refreshToken": f"refresh-{name}",
                "expiresAt": expires_at,
            }
        }
    )


SPENT = _generation("spent", 1000)
RENEWED = _generation("renewed", 9999999999999)


class Server:
    """Hands out RENEWED for SPENT once; anything else is an invalid grant."""

    def __init__(self, monkeypatch):
        self.posts = []
        self.during_post = lambda: None
        monkeypatch.setattr(oauth, "try_refresh_oauth_credentials", self._refresh)

    def _refresh(self, credentials, **_kwargs):
        self.posts.append(credentials)
        if credentials != SPENT or len(self.posts) > 1:
            return oauth.RefreshOutcome(None, "invalid_grant")
        self.during_post()
        return oauth.RefreshOutcome(RENEWED, None)


@pytest.fixture
def server(monkeypatch) -> Server:
    return Server(monkeypatch)


@pytest.fixture
def switcher(temp_home: Path):
    return _on_account_1(Platform.LINUX, LOGIN_1, SPENT)


def _refresh_again(switcher, num: str):
    return switcher.consume_backup_grant(num, EMAIL, SPENT)


def _break_first_store_write(switcher, monkeypatch, error: BaseException) -> None:
    write, broken = switcher._write_account_credentials, []

    def failing(*args):
        if not broken:
            broken.append(True)
            raise error
        write(*args)

    monkeypatch.setattr(switcher, "_write_account_credentials", failing)


def test_interrupted_while_storing(switcher, server, monkeypatch):
    _break_first_store_write(switcher, monkeypatch, KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        switcher.consume_backup_grant("2", EMAIL, SPENT)
    outcome = _refresh_again(_switcher(Platform.LINUX), "2")

    assert outcome.error is None
    assert switcher._read_account_credentials("2", EMAIL) == RENEWED
    assert server.posts == [SPENT]


def test_control_store_write_fails_with_an_ordinary_error(switcher, server, monkeypatch):
    _break_first_store_write(switcher, monkeypatch, OSError("No space left on device"))

    switcher.consume_backup_grant("2", EMAIL, SPENT)
    _refresh_again(_switcher(Platform.LINUX), "2")

    assert switcher._read_account_credentials("2", EMAIL) == RENEWED
    assert server.posts == [SPENT]
