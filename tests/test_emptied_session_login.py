"""A session that logged out does not cost the account its stored login."""

from __future__ import annotations

import json

import pytest

from tests.test_relocated_session_login import EMAIL_2, REFRESHED_2, STORED_2
from tests.test_relocated_session_login import switcher  # noqa: F401

# Claude Code empties the tokens in place and may keep a later expiry.
EMPTIED = json.dumps(
    {"claudeAiOauth": {"accessToken": "", "refreshToken": "", "expiresAt": 2000}}
)
MCP_ONLY = json.dumps({"mcpOAuth": {"server": {"accessToken": "mcp-token"}}})


def _session_holds(switcher, credentials: str) -> None:  # noqa: F811
    profile = switcher._session_dir("2", EMAIL_2)
    (profile / ".credentials.json").write_text(credentials)


@pytest.mark.parametrize("left", [EMPTIED, MCP_ONLY], ids=["emptied", "mcp-only"])
def test_the_stored_login_is_kept(switcher, left):  # noqa: F811
    _session_holds(switcher, left)

    adopted = switcher._adopt_session_credential("2", EMAIL_2, "")

    assert adopted is False
    assert switcher._read_account_credentials("2", EMAIL_2) == STORED_2


def test_the_account_can_still_be_switched_to(switcher):  # noqa: F811
    switcher._write_account_config(
        "2", EMAIL_2, json.dumps({"oauthAccount": {"emailAddress": EMAIL_2}})
    )
    _session_holds(switcher, EMPTIED)

    switcher._perform_switch(
        "2", emit_output=False, provenance={"live": None, "resolved": None}
    )

    assert "access-stored-2" in switcher._read_credentials()


def test_control_a_refreshed_login_is_still_taken(switcher):  # noqa: F811
    _session_holds(switcher, REFRESHED_2)

    assert switcher._adopt_session_credential("2", EMAIL_2, "") is True
    assert switcher._read_account_credentials("2", EMAIL_2) == REFRESHED_2
