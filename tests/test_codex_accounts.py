from __future__ import annotations

import base64
import json
import stat
from pathlib import Path

import pytest

from claude_swap import cli, codex_accounts


def _jwt(claims: dict) -> str:
    def encode(part: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(part).encode()).decode().rstrip("=")
    return f"{encode({'alg': 'none'})}.{encode(claims)}.sig"


def _auth(email: str, account_id: str, refresh: str, plan: str = "plus") -> bytes:
    id_token = _jwt({
        "email": email,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id, "chatgpt_plan_type": plan,
        },
    })
    return json.dumps({
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": id_token, "access_token": "access", "refresh_token": refresh,
            "account_id": account_id,
        },
    }).encode()


PERSONAL = ("me@gmail.com", "acct-personal")
WORK = ("me@company.dev", "acct-work")


@pytest.fixture
def codex_home(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home


def _live(codex_home: Path) -> bytes:
    return (codex_home / "auth.json").read_bytes()


def _set_live(codex_home: Path, raw: bytes) -> None:
    (codex_home / "auth.json").write_bytes(raw)


def test_store_is_inside_the_isolated_backup_root(codex_home):
    assert codex_accounts.auth_path() == codex_home / "auth.json"
    assert str(codex_accounts.store_dir()).startswith(str(Path.home()))


def test_add_saves_private_copy_and_updates_same_account_in_place(codex_home):
    _set_live(codex_home, _auth(*PERSONAL, "r1"))
    slot, created = codex_accounts.add()
    assert created and slot.number == 1
    assert slot.identity.email == PERSONAL[0]
    assert stat.S_IMODE(slot.path.stat().st_mode) == 0o600

    _set_live(codex_home, _auth(*PERSONAL, "r2"))
    again, created = codex_accounts.add()
    assert not created and again.number == 1
    assert json.loads(again.path.read_bytes())["tokens"]["refresh_token"] == "r2"


def test_add_from_another_home_leaves_live_login_untouched(codex_home, tmp_path):
    _set_live(codex_home, _auth(*PERSONAL, "r1"))
    codex_accounts.add()
    other = tmp_path / "other-home" / "auth.json"
    other.parent.mkdir()
    other.write_bytes(_auth(*WORK, "w1"))

    slot, created = codex_accounts.add(other)

    assert created and slot.number == 2 and slot.identity.email == WORK[0]
    assert _live(codex_home) == _auth(*PERSONAL, "r1")


def test_switch_captures_refreshed_tokens_before_installing_target(codex_home):
    _set_live(codex_home, _auth(*PERSONAL, "r1"))
    codex_accounts.add()
    _set_live(codex_home, _auth(*WORK, "w1"))
    codex_accounts.add()
    _set_live(codex_home, _auth(*WORK, "w2-refreshed"))

    codex_accounts.switch("1")

    assert _live(codex_home) == _auth(*PERSONAL, "r1")
    work_slot = codex_accounts.resolve(WORK[0])
    assert json.loads(work_slot.path.read_bytes())["tokens"]["refresh_token"] == "w2-refreshed"
    assert stat.S_IMODE((codex_home / "auth.json").stat().st_mode) == 0o600

    codex_accounts.switch(WORK[0])
    assert json.loads(_live(codex_home))["tokens"]["refresh_token"] == "w2-refreshed"


def test_switch_refuses_to_overwrite_an_unsaved_login(codex_home, tmp_path):
    other = tmp_path / "work.json"
    other.write_bytes(_auth(*WORK, "w1"))
    codex_accounts.add(other)
    unsaved = _auth(*PERSONAL, "r1")
    _set_live(codex_home, unsaved)

    with pytest.raises(codex_accounts.CodexAccountError, match="not saved"):
        codex_accounts.switch("1")
    assert _live(codex_home) == unsaved


def test_switch_refuses_non_chatgpt_live_file(codex_home, tmp_path):
    other = tmp_path / "work.json"
    other.write_bytes(_auth(*WORK, "w1"))
    codex_accounts.add(other)
    api_key_login = json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": "sk-x"}).encode()
    _set_live(codex_home, api_key_login)

    with pytest.raises(codex_accounts.CodexAccountError, match="refusing to overwrite"):
        codex_accounts.switch("1")
    assert _live(codex_home) == api_key_login


def test_switch_to_the_live_account_only_refreshes_its_slot(codex_home):
    _set_live(codex_home, _auth(*PERSONAL, "r1"))
    codex_accounts.add()
    _set_live(codex_home, _auth(*PERSONAL, "r2"))

    codex_accounts.switch("1")

    assert json.loads(_live(codex_home))["tokens"]["refresh_token"] == "r2"
    slot = codex_accounts.resolve("1")
    assert json.loads(slot.path.read_bytes())["tokens"]["refresh_token"] == "r2"


def test_remove_refuses_the_live_login(codex_home, tmp_path):
    _set_live(codex_home, _auth(*PERSONAL, "r1"))
    codex_accounts.add()
    other = tmp_path / "work.json"
    other.write_bytes(_auth(*WORK, "w1"))
    codex_accounts.add(other)

    with pytest.raises(codex_accounts.CodexAccountError, match="live one"):
        codex_accounts.remove("1")
    removed = codex_accounts.remove(WORK[0])
    assert removed.number == 2
    assert [slot.number for slot in codex_accounts.list_slots()] == [1]


def test_mask_email_hides_the_local_part():
    assert codex_accounts.mask_email("someone@example.com") == "so***@example.com"


def _run_cli(monkeypatch, *argv: str) -> None:
    monkeypatch.setattr("sys.argv", ["aswap", "codex", *argv])
    cli.main()


def test_cli_list_marks_live_login_and_masks_emails(codex_home, monkeypatch, capsys):
    _set_live(codex_home, _auth(*PERSONAL, "r1"))
    _run_cli(monkeypatch, "add")
    _run_cli(monkeypatch, "list")

    out = capsys.readouterr().out
    assert "* 1: me***@gmail.com (plus)" in out
    assert PERSONAL[0] not in out


def test_cli_switch_without_tty_needs_yes_while_codex_runs(codex_home, tmp_path, monkeypatch):
    _set_live(codex_home, _auth(*PERSONAL, "r1"))
    codex_accounts.add()
    other = tmp_path / "work.json"
    other.write_bytes(_auth(*WORK, "w1"))
    codex_accounts.add(other)
    monkeypatch.setattr(cli, "_running_codex_processes", lambda: ["123"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    with pytest.raises(SystemExit):
        _run_cli(monkeypatch, "switch", "2")
    assert _live(codex_home) == _auth(*PERSONAL, "r1")

    _run_cli(monkeypatch, "switch", "2", "--yes")
    assert _live(codex_home) == _auth(*WORK, "w1")
