from __future__ import annotations

import base64
import contextlib
import errno
import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from claude_swap import cli, codex_accounts
from claude_swap.locking import FileLock

posix_modes = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="POSIX file modes")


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


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    import urllib.request

    def refuse(request, timeout):
        raise OSError("network disabled in tests")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)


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
    assert sys.platform == "win32" or stat.S_IMODE(slot.path.stat().st_mode) == 0o600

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
    assert sys.platform == "win32" or stat.S_IMODE((codex_home / "auth.json").stat().st_mode) == 0o600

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
    assert "* 1: me***@gmail.com (plus)  unavailable" in out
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


def _two_saved(codex_home: Path, tmp_path: Path) -> None:
    _set_live(codex_home, _auth(*PERSONAL, "r1"))
    codex_accounts.add()
    other = tmp_path / "work.json"
    other.write_bytes(_auth(*WORK, "w1"))
    codex_accounts.add(other)


def _refresh_live_on_read(monkeypatch, codex_home: Path, replacements: list[bytes]) -> None:
    """After the switch's first read of auth.json, Codex rewrites it once per replacement."""
    real_read = codex_accounts._read_bytes
    auth = codex_home / "auth.json"
    calls = {"auth": 0}

    def read(path: Path):
        if path == auth:
            calls["auth"] += 1
            if 2 <= calls["auth"] < 2 + len(replacements):
                auth.write_bytes(replacements[calls["auth"] - 2])
        return real_read(path)

    monkeypatch.setattr(codex_accounts, "_read_bytes", read)


def test_switch_keeps_tokens_refreshed_while_saving(codex_home, tmp_path, monkeypatch):
    _two_saved(codex_home, tmp_path)
    _refresh_live_on_read(monkeypatch, codex_home, [_auth(*PERSONAL, "r2-during-switch")])

    codex_accounts.switch(WORK[0])

    personal = codex_accounts.resolve(PERSONAL[0])
    assert json.loads(personal.path.read_bytes())["tokens"]["refresh_token"] == "r2-during-switch"
    assert _live(codex_home) == _auth(*WORK, "w1")


def test_switch_stops_when_live_login_turns_into_unsaved_account(codex_home, tmp_path, monkeypatch):
    _two_saved(codex_home, tmp_path)
    stranger = _auth("x@other.dev", "acct-other", "s1")
    _refresh_live_on_read(monkeypatch, codex_home, [stranger])

    with pytest.raises(codex_accounts.CodexAccountError, match="unsaved account"):
        codex_accounts.switch(WORK[0])
    assert _live(codex_home) == stranger


def test_switch_gives_up_when_live_file_keeps_changing(codex_home, tmp_path, monkeypatch):
    _two_saved(codex_home, tmp_path)
    churn = [_auth(*PERSONAL, f"r{n}") for n in range(2, 12)]
    _refresh_live_on_read(monkeypatch, codex_home, churn)

    with pytest.raises(codex_accounts.CodexAccountError, match="kept changing"):
        codex_accounts.switch(WORK[0])
    assert json.loads(_live(codex_home))["tokens"]["refresh_token"] != "w1"


def test_same_workspace_different_people_get_separate_slots(codex_home, tmp_path):
    shared = "acct-company-workspace"
    first = tmp_path / "a.json"
    first.write_bytes(_auth("a@company.dev", shared, "a1"))
    second = tmp_path / "b.json"
    second.write_bytes(_auth("b@company.dev", shared, "b1"))

    codex_accounts.add(first)
    slot, created = codex_accounts.add(second)

    assert created and slot.number == 2


def _refreshed_since_saved(codex_home: Path, tmp_path: Path) -> dict[str, bytes]:
    """Two saved logins, the live one newer than its copy, so any switch writes both files."""
    _two_saved(codex_home, tmp_path)
    _set_live(codex_home, _auth(*PERSONAL, "r2"))
    return _logins(codex_home)


def _logins(codex_home: Path) -> dict[str, bytes]:
    saved = {slot.path.name: slot.path.read_bytes() for slot in codex_accounts.list_slots()}
    return {"live": _live(codex_home), **saved}


def test_switch_reports_a_held_lock_instead_of_hanging(codex_home, tmp_path, monkeypatch):
    before = _refreshed_since_saved(codex_home, tmp_path)
    monkeypatch.setattr(codex_accounts, "LOCK_ATTEMPTS", 2)
    monkeypatch.setattr(codex_accounts, "LOCK_RETRY_SECONDS", 0)
    with FileLock(codex_home / "auth.json.lock"):
        with pytest.raises(codex_accounts.CodexAccountError, match="held by another process"):
            codex_accounts.switch(WORK[0])
    assert _logins(codex_home) == before


def test_switch_is_refused_where_files_cannot_be_locked(codex_home, tmp_path, monkeypatch):
    before = _refreshed_since_saved(codex_home, tmp_path)

    def unsupported(*_args):
        raise OSError(errno.ENOLCK, "No locks available")

    if sys.platform == "win32":
        import msvcrt
        monkeypatch.setattr(msvcrt, "locking", unsupported)
    else:
        import fcntl
        monkeypatch.setattr(fcntl, "flock", unsupported)

    with pytest.raises(codex_accounts.CodexAccountError, match="cannot lock .*No locks available"):
        codex_accounts.switch(WORK[0])

    assert _logins(codex_home) == before


def test_switch_holds_the_lock_while_it_writes(codex_home, tmp_path, monkeypatch):
    _refreshed_since_saved(codex_home, tmp_path)
    real_write = codex_accounts._write_private
    free_during_write = []

    def lock_is_free() -> bool:
        other = FileLock(codex_home / "auth.json.lock")
        acquired = other.acquire(timeout=0)
        other.release()
        return acquired

    def write(path: Path, raw: bytes) -> None:
        free_during_write.append((path.name, lock_is_free()))
        real_write(path, raw)

    monkeypatch.setattr(codex_accounts, "_write_private", write)

    codex_accounts.switch(WORK[0])

    assert free_during_write == [("1.json", False), ("auth.json", False)]
    assert lock_is_free()


_ON_WINDOWS = """
import errno, os, sys, types
from claude_swap import fsutil, paths

locked, broken = set(), []

def locking(fd, mode, _nbytes):
    key = os.fstat(fd).st_ino
    if broken:
        raise OSError(errno.ENOLCK, "No locks available")
    if mode == msvcrt.LK_UNLCK:
        locked.remove(key)
    elif key in locked:
        raise PermissionError(errno.EACCES, "Permission denied")
    else:
        locked.add(key)

msvcrt = types.ModuleType("msvcrt")
msvcrt.LK_UNLCK, msvcrt.LK_NBLCK, msvcrt.locking = 0, 2, locking
sys.modules["msvcrt"], sys.modules["fcntl"] = msvcrt, None
sys.platform = "win32"

from claude_swap import codex_accounts
codex_accounts.LOCK_ATTEMPTS, codex_accounts.LOCK_RETRY_SECONDS = 2, 0
with codex_accounts._auth_lock():
    try:
        with codex_accounts._auth_lock():
            print("entered twice")
    except codex_accounts.CodexAccountError as exc:
        print("held by another process" in str(exc))
with codex_accounts._auth_lock():
    print("free again")
broken.append(True)
try:
    with codex_accounts._auth_lock():
        print("entered without a lock")
except codex_accounts.CodexAccountError as exc:
    print("cannot lock" in str(exc))
"""


def test_the_lock_works_where_fcntl_does_not_exist(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
           "CODEX_HOME": str(tmp_path / "codex-home")}

    done = subprocess.run([sys.executable, "-c", _ON_WINDOWS],
                          capture_output=True, text=True, env=env, timeout=60)

    assert done.stdout.splitlines() == ["True", "free again", "True"], done.stderr


def test_menubar_rows_check_the_live_login(codex_home, tmp_path):
    from claude_swap.menubar import codex_account_rows

    _two_saved(codex_home, tmp_path)

    rows = codex_account_rows()

    assert [row[:3] for row in rows] == [
        ("1  me@gmail.com  (plus)", True, "1"),
        ("2  me@company.dev  (plus)", False, "2"),
    ]


def test_menubar_rows_empty_without_saved_logins(codex_home):
    from claude_swap.menubar import codex_account_rows

    assert codex_account_rows() == []


class _FakeResponse:
    def __init__(self, body: dict):
        self._raw = json.dumps(body).encode()

    def read(self, _limit: int) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


USAGE_BODY = {
    "plan_type": "plus",
    "rate_limit": {
        "primary_window": {"used_percent": 13, "limit_window_seconds": 18000, "reset_at": 1_000_000 + 7_740},
        "secondary_window": {"used_percent": 24, "limit_window_seconds": 604800, "reset_at": 1_000_000 + 460_800},
    },
}


def test_slot_usage_reads_windows_with_access_token_only(codex_home, tmp_path, monkeypatch):
    import urllib.request

    _two_saved(codex_home, tmp_path)
    seen = []

    def fake_urlopen(request, timeout):
        seen.append((request.full_url, request.get_header("Chatgpt-account-id")))
        return _FakeResponse(USAGE_BODY)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    usage = codex_accounts.read_all_usage()

    assert seen == [(codex_accounts.USAGE_URL, PERSONAL[1]), (codex_accounts.USAGE_URL, WORK[1])]
    assert codex_accounts.format_usage(usage[1], now=1_000_000) == "5h 13% (2h 9m) · 7d 24% (5d 8h)"
    assert json.loads(codex_accounts.resolve("1").path.read_bytes())["tokens"]["refresh_token"] == "r1"


def test_slot_usage_rejected_token_reads_as_expired(codex_home, tmp_path, monkeypatch):
    import urllib.error
    import urllib.request

    _two_saved(codex_home, tmp_path)

    def rejected(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", None, None)

    monkeypatch.setattr(urllib.request, "urlopen", rejected)

    usage = codex_accounts.read_slot_usage(codex_accounts.resolve("2"))

    assert usage == {"status": "token_expired"}
    assert codex_accounts.format_usage(usage, now=0).startswith("token expired")


def test_menubar_row_carries_usage_like_claude_rows(codex_home, tmp_path):
    from claude_swap.menubar import codex_account_rows

    _two_saved(codex_home, tmp_path)
    usage = {1: {"status": "ok", "windows": [
        {"label": "7d", "usedPercent": 24, "resetsAt": 1_000_000 + 460_800}]}}

    rows = codex_account_rows(usage, now=1_000_000)

    assert rows[0] == ("1  me@gmail.com  (plus)  7d 24% (5d 8h)", True, "1",
                       ("acct-personal", "me@gmail.com"))
    assert rows[1] == ("2  me@company.dev  (plus)", False, "2",
                       ("acct-work", "me@company.dev"))


def _usage(*percents: float) -> dict:
    return {"status": "ok", "windows": [
        {"label": "5h", "usedPercent": pct, "resetsAt": None} for pct in percents]}


def test_auto_target_moves_off_a_full_login_to_the_one_with_most_room():
    usage = {1: _usage(100, 44), 2: _usage(0, 30), 3: _usage(0, 10)}

    assert codex_accounts.pick_auto_target(usage, live_number=1, threshold=99) == 3


def test_auto_target_stays_below_the_line_or_without_a_usable_alternative():
    assert codex_accounts.pick_auto_target(
        {1: _usage(98), 2: _usage(0)}, live_number=1, threshold=99) is None
    assert codex_accounts.pick_auto_target(
        {1: _usage(100), 2: _usage(99)}, live_number=1, threshold=99) is None
    assert codex_accounts.pick_auto_target(
        {1: _usage(100), 2: {"status": "token_expired"}}, live_number=1, threshold=99) is None
    assert codex_accounts.pick_auto_target(
        {1: {"status": "unavailable"}, 2: _usage(0)}, live_number=1, threshold=99) is None


def test_auto_switch_installs_the_target_and_keeps_the_full_login_saved(codex_home, tmp_path):
    _two_saved(codex_home, tmp_path)

    slot = codex_accounts.auto_switch(99, {1: _usage(100), 2: _usage(5)})

    assert slot is not None and slot.number == 2
    assert _live(codex_home) == _auth(*WORK, "w1")
    assert (codex_accounts.store_dir() / "1.json").read_bytes() == _auth(*PERSONAL, "r1")


def test_auto_switch_leaves_a_login_under_the_line_alone(codex_home, tmp_path):
    _two_saved(codex_home, tmp_path)

    assert codex_accounts.auto_switch(99, {1: _usage(50), 2: _usage(0)}) is None
    assert _live(codex_home) == _auth(*PERSONAL, "r1")


def test_cli_auto_dry_run_reports_without_switching(codex_home, tmp_path, monkeypatch, capsys):
    _two_saved(codex_home, tmp_path)
    monkeypatch.setattr(codex_accounts, "read_all_usage",
                        lambda: {1: _usage(100), 2: _usage(0)})

    _run_cli(monkeypatch, "auto", "--dry-run")

    assert "Would switch login 1 -> 2" in capsys.readouterr().out
    assert _live(codex_home) == _auth(*PERSONAL, "r1")


def test_live_at_threshold_reads_the_live_slot(codex_home, tmp_path):
    _two_saved(codex_home, tmp_path)

    assert codex_accounts.live_at_threshold({1: _usage(100), 2: {"status": "token_expired"}}, 99)
    assert not codex_accounts.live_at_threshold({1: _usage(40), 2: _usage(0)}, 99)


def _rollout(codex_home: Path, day: str, session_id: str, cwd: str, originator: str,
             modified_at: float) -> Path:
    import os

    year, month, dom = day.split("-")
    folder = codex_home / "sessions" / year / month / dom
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"rollout-{day}T10-00-00-{session_id}.jsonl"
    meta = {"type": "session_meta",
            "payload": {"id": session_id, "cwd": cwd, "originator": originator}}
    path.write_text(json.dumps(meta) + "\n" + json.dumps({"type": "turn"}) + "\n")
    os.utime(path, (modified_at, modified_at))
    return path


def test_recent_sessions_lists_newest_first_with_resume_commands(codex_home):
    from datetime import datetime

    now = datetime(2026, 12, 15, 15, 0).timestamp()
    _rollout(codex_home, "2026-12-15", "tui-1", "/work/my app", "codex-tui", now - 60)
    _rollout(codex_home, "2026-12-15", "exec-1", "/work/batch", "codex_exec", now - 120)
    _rollout(codex_home, "2026-12-15", "old-1", "/work/old", "codex-tui", now - 7200)

    sessions = codex_accounts.recent_sessions(now - 3600)

    assert [s.session_id for s in sessions] == ["tui-1", "exec-1"]
    assert sessions[0].resume_command == "cd '/work/my app' && codex resume tui-1"
    assert sessions[1].resume_command == "cd /work/batch && codex exec resume exec-1"


def test_recent_sessions_crosses_midnight_and_skips_files_without_meta(codex_home):
    from datetime import datetime

    now = datetime(2026, 12, 16, 0, 10).timestamp()
    _rollout(codex_home, "2026-12-15", "late", "/w", "codex-tui", now - 900)
    broken = _rollout(codex_home, "2026-12-16", "broken", "/w", "codex-tui", now - 60)
    broken.write_text("not json\n")

    sessions = codex_accounts.recent_sessions(now - 3600)

    assert [s.session_id for s in sessions] == ["late"]


def test_cli_recent_prints_resume_commands(codex_home, monkeypatch, capsys):
    import time

    _rollout(codex_home, time.strftime("%Y-%m-%d"), "tui-9", "/w", "codex-tui", time.time())

    _run_cli(monkeypatch, "recent")

    assert "cd /w && codex resume tui-9" in capsys.readouterr().out


def _refresh_token(path: Path) -> str:
    return json.loads(path.read_bytes())["tokens"]["refresh_token"]


def _save_from(tmp_path: Path, raw: bytes) -> codex_accounts.CodexSlot:
    source = tmp_path / "incoming.json"
    source.write_bytes(raw)
    return codex_accounts.add(source)[0]


@pytest.mark.parametrize("damage", ["corrupt", pytest.param("unreadable", marks=posix_modes)])
@pytest.mark.parametrize("damaged_number, expected_number", [(1, 3), (2, 3)])
def test_add_never_reuses_the_number_of_a_slot_it_cannot_read(
    codex_home, tmp_path, damage, damaged_number, expected_number,
):
    _two_saved(codex_home, tmp_path)
    damaged = codex_accounts.store_dir() / f"{damaged_number}.json"
    if damage == "corrupt":
        damaged.write_bytes(damaged.read_bytes()[:-20])
    kept = damaged.read_bytes()
    if damage == "unreadable":
        damaged.chmod(0)

    slot = _save_from(tmp_path, _auth("third@example.com", "acct-third", "t1"))

    damaged.chmod(0o600)
    assert damaged.read_bytes() == kept
    assert slot.number == expected_number


def test_owner_of_a_corrupt_slot_can_save_again_under_a_new_number(codex_home, tmp_path):
    _two_saved(codex_home, tmp_path)
    (codex_accounts.store_dir() / "2.json").write_bytes(b"{")

    slot = _save_from(tmp_path, _auth(*WORK, "w2"))

    assert slot.number == 3
    assert codex_accounts.switch(WORK[0]).number == 3
    assert _refresh_token(codex_home / "auth.json") == "w2"


RIVAL_HEAD_START_SECONDS = 0.5


def _rival_runs_after(monkeypatch, name: str, rival) -> "threading.Thread":
    """Start ``rival`` in another thread right after the first call to ``name`` returns."""
    real = getattr(codex_accounts, name)
    thread = threading.Thread(target=rival)
    started = []

    def hooked(*args, **kwargs):
        result = real(*args, **kwargs)
        if not started:
            started.append(True)
            thread.start()
            thread.join(RIVAL_HEAD_START_SECONDS)
        return result

    monkeypatch.setattr(codex_accounts, name, hooked)
    return thread


def test_capture_saves_the_refreshed_live_login(codex_home, tmp_path):
    _two_saved(codex_home, tmp_path)
    _set_live(codex_home, _auth(*PERSONAL, "r2"))

    codex_accounts.capture_live()

    assert _refresh_token(codex_accounts.store_dir() / "1.json") == "r2"


@pytest.mark.parametrize("save", ["capture_live", "add"])
def test_saving_never_puts_an_old_copy_over_the_one_a_switch_just_saved(
    codex_home, tmp_path, monkeypatch, save,
):
    _two_saved(codex_home, tmp_path)

    def codex_refreshes_then_user_switches():
        _set_live(codex_home, _auth(*PERSONAL, "r2"))
        codex_accounts.switch("2")

    rival = _rival_runs_after(monkeypatch, "list_slots", codex_refreshes_then_user_switches)
    getattr(codex_accounts, save)()
    rival.join()

    assert _live(codex_home) == _auth(*WORK, "w1")
    assert _refresh_token(codex_accounts.store_dir() / "1.json") == "r2"


def test_two_logins_added_at_once_get_separate_slots(codex_home, tmp_path, monkeypatch):
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    first.write_bytes(_auth("a@example.com", "acct-a", "a1"))
    second.write_bytes(_auth("b@example.com", "acct-b", "b1"))

    rival = _rival_runs_after(monkeypatch, "_next_number", lambda: codex_accounts.add(second))
    codex_accounts.add(first)
    rival.join()

    assert {slot.identity.email for slot in codex_accounts.list_slots()} == {
        "a@example.com", "b@example.com"}


@pytest.fixture
def held_auth_lock(codex_home, monkeypatch):
    def no_waiting(_seconds):
        raise AssertionError("waited for the lock")

    monkeypatch.setattr(codex_accounts.time, "sleep", no_waiting)
    with FileLock(codex_home / "auth.json.lock"):
        yield


def test_menubar_rows_stay_and_do_not_wait_while_the_lock_is_held(codex_home, tmp_path, request):
    from claude_swap.menubar import codex_account_rows

    _two_saved(codex_home, tmp_path)
    rows = codex_account_rows()
    request.getfixturevalue("held_auth_lock")

    assert len(rows) == 2
    assert codex_account_rows() == rows
    assert set(codex_accounts.read_all_usage()) == {1, 2}


@posix_modes
def test_menubar_rows_stay_when_the_lock_file_cannot_be_created(codex_home, tmp_path):
    from claude_swap.menubar import codex_account_rows

    _two_saved(codex_home, tmp_path)
    (codex_home / "auth.json.lock").unlink()
    codex_home.chmod(0o500)
    try:
        assert len(codex_account_rows()) == 2
        with pytest.raises(codex_accounts.CodexAccountError, match="cannot lock"):
            codex_accounts.add()
    finally:
        codex_home.chmod(0o700)


@pytest.fixture
def no_flock(monkeypatch):
    """A home on a file system without file locks, such as some network mounts."""
    import errno

    def unsupported(_fd):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    def install():
        monkeypatch.setattr(codex_accounts, "_try_lock", unsupported)

    return install


def test_saved_logins_still_show_without_file_locks(
    codex_home, tmp_path, monkeypatch, capsys, no_flock,
):
    from claude_swap.menubar import codex_account_rows

    _two_saved(codex_home, tmp_path)
    monkeypatch.setattr(codex_accounts, "read_slot_usage", lambda _slot, **_k: _usage(10))
    no_flock()

    assert len(codex_account_rows()) == 2
    _run_cli(monkeypatch, "list")
    assert "2: me***@company.dev" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [("add",), ("remove", "2"), ("switch", "2")])
def test_changes_are_refused_in_one_line_without_file_locks(
    codex_home, tmp_path, monkeypatch, capsys, no_flock, argv,
):
    _two_saved(codex_home, tmp_path)
    monkeypatch.setattr(cli, "_running_codex_processes", lambda: [])
    no_flock()

    with pytest.raises(SystemExit) as exc:
        _run_cli(monkeypatch, *argv)

    assert exc.value.code == 1
    assert capsys.readouterr().err.startswith("Error: cannot lock ")
    assert len(codex_accounts.list_slots()) == 2


def _saved_twice(codex_home: Path, tmp_path: Path) -> None:
    """WORK is in slot 2 (w1) and, saved again while 2 was unreadable, in slot 3 (w2)."""
    _two_saved(codex_home, tmp_path)
    unreadable = codex_accounts.store_dir() / "2.json"
    kept, saved_at = unreadable.read_bytes(), unreadable.stat().st_mtime_ns
    unreadable.write_bytes(b"{")
    assert _save_from(tmp_path, _auth(*WORK, "w2")).number == 3
    unreadable.write_bytes(kept)
    os.utime(unreadable, ns=(saved_at, saved_at))


@pytest.mark.parametrize("number", ["2", "3"])
def test_a_login_saved_twice_installs_its_newest_copy(codex_home, tmp_path, number):
    _saved_twice(codex_home, tmp_path)

    codex_accounts.switch(number)

    assert _live(codex_home) == _auth(*WORK, "w2")


@pytest.mark.parametrize("number", ["2", "3"])
def test_a_login_saved_twice_keeps_refreshed_tokens_in_both_copies(
    codex_home, tmp_path, number,
):
    _saved_twice(codex_home, tmp_path)
    codex_accounts.switch(number)
    _set_live(codex_home, _auth(*WORK, "w3"))
    codex_accounts.switch("1")

    codex_accounts.switch(number)

    assert _live(codex_home) == _auth(*WORK, "w3")


def test_saving_a_login_that_is_saved_twice_updates_both_copies(codex_home, tmp_path):
    _saved_twice(codex_home, tmp_path)

    _save_from(tmp_path, _auth(*WORK, "w4"))

    store = codex_accounts.store_dir()
    assert [(store / f"{n}.json").read_bytes() for n in (2, 3)] == [_auth(*WORK, "w4")] * 2
    assert (store / "1.json").read_bytes() == _auth(*PERSONAL, "r1")


def test_capture_without_a_live_login_leaves_no_codex_home_behind(tmp_path, monkeypatch):
    missing = tmp_path / "no-codex"
    monkeypatch.setenv("CODEX_HOME", str(missing))

    assert codex_accounts.capture_live() is None
    assert not missing.exists()


def test_remove_keeps_the_login_a_switch_just_made_live(codex_home, tmp_path, monkeypatch):
    _two_saved(codex_home, tmp_path)
    switched = []

    def user_switches():
        try:
            switched.append(codex_accounts.switch("2"))
        except codex_accounts.CodexAccountError:
            pass

    rival = _rival_runs_after(monkeypatch, "live_identity", user_switches)
    codex_accounts.remove("2")
    rival.join()

    live = codex_accounts.live_identity()
    assert live is not None
    assert live.key in {slot.identity.key for slot in codex_accounts.list_slots()}


@pytest.mark.parametrize("torn_length", [0, 40])
def test_remove_refuses_while_the_live_file_is_half_written(codex_home, tmp_path, torn_length):
    _two_saved(codex_home, tmp_path)
    _set_live(codex_home, _live(codex_home)[:torn_length])

    with pytest.raises(codex_accounts.CodexAccountError, match="not valid JSON"):
        codex_accounts.remove("1")

    assert _refresh_token(codex_accounts.store_dir() / "1.json") == "r1"


@pytest.mark.parametrize("live", [None, b'{"auth_mode": "apikey", "OPENAI_API_KEY": "sk-x"}'])
def test_remove_works_when_no_chatgpt_login_is_live(codex_home, tmp_path, live):
    _two_saved(codex_home, tmp_path)
    (codex_home / "auth.json").unlink()
    if live is not None:
        _set_live(codex_home, live)

    codex_accounts.remove("1")

    assert [slot.number for slot in codex_accounts.list_slots()] == [2]


def _save_third_and_switch_to_it_midway(codex_home, tmp_path, monkeypatch) -> threading.Thread:
    _two_saved(codex_home, tmp_path)
    _save_from(tmp_path, _auth("third@example.com", "acct-third", "t1"))
    return _rival_runs_after(monkeypatch, "live_identity", lambda: codex_accounts.switch("3"))


FIRST_LOGIN_FULL = {1: {"status": "ok", "windows": [{"label": "5h", "usedPercent": 100}]},
                    2: {"status": "ok", "windows": [{"label": "5h", "usedPercent": 0}]},
                    3: {"status": "ok", "windows": [{"label": "5h", "usedPercent": 10}]}}


def test_auto_switch_leaves_a_login_the_user_just_picked(codex_home, tmp_path, monkeypatch):
    rival = _save_third_and_switch_to_it_midway(codex_home, tmp_path, monkeypatch)

    with contextlib.suppress(codex_accounts.CodexAccountError):
        codex_accounts.auto_switch(99, FIRST_LOGIN_FULL)
    rival.join()

    assert _refresh_token(codex_home / "auth.json") == "t1"


def test_cli_auto_leaves_a_login_the_user_just_picked(codex_home, tmp_path, monkeypatch):
    monkeypatch.setattr(codex_accounts, "read_all_usage", lambda: FIRST_LOGIN_FULL)
    rival = _save_third_and_switch_to_it_midway(codex_home, tmp_path, monkeypatch)

    with contextlib.suppress(SystemExit):
        _run_cli(monkeypatch, "auto")
    rival.join()

    assert _refresh_token(codex_home / "auth.json") == "t1"


def test_cli_auto_switches_when_nothing_changed(codex_home, tmp_path, monkeypatch, capsys):
    _two_saved(codex_home, tmp_path)
    monkeypatch.setattr(codex_accounts, "read_all_usage",
                        lambda: {1: _usage(100), 2: _usage(0)})

    _run_cli(monkeypatch, "auto")

    assert "Codex now uses login 2" in capsys.readouterr().out
    assert _live(codex_home) == _auth(*WORK, "w1")


def _auth_without_email(user_id: str, refresh: str) -> bytes:
    raw = json.loads(_auth("", "acct-shared", refresh))
    raw["tokens"]["id_token"] = _jwt({"https://api.openai.com/auth": {
        "chatgpt_account_id": "acct-shared", "chatgpt_user_id": user_id,
    }})
    return json.dumps(raw).encode()


def test_two_people_without_email_in_one_workspace_keep_separate_copies(codex_home):
    _set_live(codex_home, _auth_without_email("user-a", "a1"))
    codex_accounts.add()
    _set_live(codex_home, _auth_without_email("user-b", "b1"))

    slot, created = codex_accounts.add()

    assert (slot.number, created) == (2, True)
    saved = [s.path.read_bytes() for s in codex_accounts.list_slots()]
    assert saved == [_auth_without_email("user-a", "a1"), _auth_without_email("user-b", "b1")]


def test_one_person_without_email_still_gets_new_tokens_saved(codex_home):
    _set_live(codex_home, _auth_without_email("user-a", "a1"))
    codex_accounts.add()
    _set_live(codex_home, _auth_without_email("user-a", "a2"))

    codex_accounts.capture_live()

    slots = codex_accounts.list_slots()
    assert [s.path.read_bytes() for s in slots] == [_auth_without_email("user-a", "a2")]


def test_recent_sessions_finds_a_conversation_started_days_ago(codex_home):
    from datetime import datetime

    now = datetime(2026, 12, 16, 15, 0).timestamp()
    _rollout(codex_home, "2026-12-12", "long", "/w", "codex-tui", now - 60)
    _rollout(codex_home, "2026-12-12", "done", "/w", "codex-tui", now - 4 * 86400)

    assert [s.session_id for s in codex_accounts.recent_sessions(now - 3600)] == ["long"]


def test_recent_sessions_lists_each_day_once_and_opens_only_recent_files(
    codex_home, monkeypatch,
):
    from datetime import datetime

    now = datetime(2026, 12, 31, 15, 0).timestamp()
    for day in range(1, 31):
        _rollout(codex_home, f"2026-12-{day:02}", f"old-{day}", "/w", "codex-tui", now - 86400)
    _rollout(codex_home, "2026-12-01", "long", "/w", "codex-tui", now - 60)
    listed, opened = [], []
    real_glob, real_meta = Path.glob, codex_accounts._session_meta
    monkeypatch.setattr(Path, "glob",
                        lambda self, pattern: listed.append(self) or real_glob(self, pattern))
    monkeypatch.setattr(codex_accounts, "_session_meta",
                        lambda path: opened.append(path) or real_meta(path))

    sessions = codex_accounts.recent_sessions(now - 3600)

    assert [s.session_id for s in sessions] == ["long"]
    assert len(listed) == len(set(listed)) == 1 + 30
    assert len(opened) == 1


@pytest.mark.parametrize("action", ["switch", "remove"])
def test_an_empty_target_does_not_pick_the_login_without_email(
    codex_home, monkeypatch, capsys, action,
):
    _set_live(codex_home, _auth_without_email("user-a", "a1"))
    codex_accounts.add()
    _set_live(codex_home, _auth(*PERSONAL, "r1"))
    codex_accounts.add()
    monkeypatch.setattr(cli, "_running_codex_processes", lambda: [])

    with pytest.raises(SystemExit) as exc:
        _run_cli(monkeypatch, action, "")

    assert exc.value.code == 1
    assert len(codex_accounts.list_slots()) == 2
    assert _live(codex_home) == _auth(*PERSONAL, "r1")


def test_cli_add_from_a_folder_is_one_error_line(codex_home, tmp_path, monkeypatch, capsys):
    folder = tmp_path / "codex-new"
    folder.mkdir()

    with pytest.raises(SystemExit) as exc:
        _run_cli(monkeypatch, "add", "--from", str(folder))

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert err.startswith("Error: ") and folder.name in err
    assert codex_accounts.list_slots() == []


@posix_modes
@pytest.mark.parametrize("argv", [("list",), ("add",), ("auto",), ("remove", "2"), ("switch", "2")])
def test_cli_reports_an_unreadable_auth_file_in_one_line(
    codex_home, tmp_path, monkeypatch, capsys, argv,
):
    _two_saved(codex_home, tmp_path)
    monkeypatch.setattr(cli, "_running_codex_processes", lambda: [])
    monkeypatch.setattr(codex_accounts, "read_slot_usage", lambda _slot, **_k: _usage(10))
    (codex_home / "auth.json").chmod(0)

    with pytest.raises(SystemExit) as exc:
        _run_cli(monkeypatch, *argv)

    assert exc.value.code == 1
    assert capsys.readouterr().err.startswith("Error: ")
    assert len(codex_accounts.list_slots()) == 2


def test_adds_from_two_codex_homes_at_once_keep_both_logins(
    codex_home, tmp_path, monkeypatch,
):
    other_home = tmp_path / "other-codex-home"
    other_home.mkdir()
    sources = {}
    for name, who in (("first", PERSONAL), ("second", WORK)):
        sources[name] = tmp_path / f"{name}.json"
        sources[name].write_bytes(_auth(*who, "r1"))
    codex_accounts.store_dir().mkdir(parents=True)
    homes = {"rival": other_home}
    monkeypatch.setattr(codex_accounts.paths, "get_codex_home",
                        lambda: homes.get(threading.current_thread().name, codex_home))
    real_next, rivals = codex_accounts._next_number, []

    def next_number_then_rival():
        number = real_next()
        if not rivals:
            rivals.append(threading.Thread(
                target=codex_accounts.add, args=(sources["second"],), name="rival"))
            rivals[0].start()
            rivals[0].join(timeout=0.5)
        return number

    monkeypatch.setattr(codex_accounts, "_next_number", next_number_then_rival)
    codex_accounts.add(sources["first"])
    rivals[0].join(timeout=6)

    assert {s.identity.email for s in codex_accounts.list_slots()} == {PERSONAL[0], WORK[0]}


def test_a_refused_add_does_not_create_the_store(codex_home, tmp_path):
    source = tmp_path / "bad.json"
    source.write_bytes(b"{}")

    with pytest.raises(codex_accounts.CodexAccountError):
        codex_accounts.add(source)

    assert not codex_accounts.store_dir().exists()


def test_a_reading_is_not_used_for_the_account_that_took_over_its_number(
    codex_home, tmp_path, monkeypatch,
):
    from claude_swap.menubar import codex_account_rows

    _two_saved(codex_home, tmp_path)
    monkeypatch.setattr(codex_accounts, "read_slot_usage",
                        lambda slot, **_k: _usage(100 if slot.number == 1 else 7))
    usage = codex_accounts.read_all_usage()
    assert "7%" in codex_account_rows(usage)[1].label
    codex_accounts.remove("2")
    assert _save_from(tmp_path, _auth("third@example.com", "acct-third", "t1")).number == 2

    assert codex_accounts.auto_switch(99, usage) is None
    assert _live(codex_home) == _auth(*PERSONAL, "r1")
    assert "7%" not in codex_account_rows(usage)[1].label


def test_a_reading_still_counts_while_its_account_keeps_the_number(
    codex_home, tmp_path, monkeypatch,
):
    _two_saved(codex_home, tmp_path)
    monkeypatch.setattr(codex_accounts, "read_slot_usage",
                        lambda slot, **_k: _usage(100 if slot.number == 1 else 7))
    usage = codex_accounts.read_all_usage()

    assert codex_accounts.auto_switch(99, usage).number == 2


def _slot_usage_from(monkeypatch, primary, secondary) -> dict:
    import urllib.request

    window = {"limit_window_seconds": 18000, "reset_at": 1_000_000}
    limits = {
        key: None if percent == "absent" else {**window, "used_percent": percent}
        for key, percent in (("primary_window", primary), ("secondary_window", secondary))
    }
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda _request, timeout: _FakeResponse({"rate_limit": limits}))
    return codex_accounts.read_slot_usage(codex_accounts.resolve("2"))


@pytest.mark.parametrize("primary, secondary, target", [
    (5, None, None),  # the weekly limit exists, its value was not sent
    (None, 5, None),
    (5, "absent", 2),  # a plan with a single limit
    (5, 20, 2),
])
def test_auto_target_needs_every_limit_of_the_other_login(
    codex_home, tmp_path, monkeypatch, primary, secondary, target,
):
    _two_saved(codex_home, tmp_path)
    usage = {1: _usage(100), 2: _slot_usage_from(monkeypatch, primary, secondary)}

    assert codex_accounts.pick_auto_target(usage, live_number=1, threshold=99) == target


def test_a_live_login_at_the_line_moves_even_when_its_other_limit_is_unread(
    codex_home, tmp_path, monkeypatch,
):
    _two_saved(codex_home, tmp_path)
    usage = {1: _slot_usage_from(monkeypatch, 100, None), 2: _usage(5)}

    assert codex_accounts.pick_auto_target(usage, live_number=1, threshold=99) == 2


def _renewed(raw: bytes, stamp: str | None) -> bytes:
    return raw if stamp is None else json.dumps({**json.loads(raw), "last_refresh": stamp}).encode()


SAVED_STAMP = "2026-12-20T03:04:05.123456789Z"


@pytest.fixture
def saved_and_file(codex_home, tmp_path):
    _set_live(codex_home, _renewed(_auth(*PERSONAL, "saved"), SAVED_STAMP))
    slot, _ = codex_accounts.add()
    return slot, tmp_path / "copy.json"


def test_add_from_refuses_a_file_older_than_the_saved_login(saved_and_file):
    slot, copy = saved_and_file
    before = slot.path.read_bytes()
    copy.write_bytes(_renewed(_auth(*PERSONAL, "old"), "2026-12-10T03:04:05Z"))

    with pytest.raises(codex_accounts.CodexAccountError, match="older than saved login 1"):
        codex_accounts.add(copy)

    assert slot.path.read_bytes() == before


@pytest.mark.parametrize("stamp", [
    "2026-12-21T03:04:05Z", "2026-12-21T03:04:05", SAVED_STAMP, "not a date", None])
def test_add_from_takes_a_file_not_known_to_be_older(saved_and_file, stamp):
    slot, copy = saved_and_file
    copy.write_bytes(_renewed(_auth(*PERSONAL, "new"), stamp))

    again, created = codex_accounts.add(copy)

    assert (again.number, created) == (slot.number, False)
    assert json.loads(slot.path.read_bytes())["tokens"]["refresh_token"] == "new"


@pytest.mark.parametrize("usage, unread", [
    ({1: {"status": "unavailable", "reason": "HTTP 503"}, 2: {"status": "token_expired"}},
     ["login 1 (HTTP 503)"]),
    ({1: {"status": "token_expired"}, 2: {}}, ["login 1 (token expired)"]),
    ({1: _usage(100), 2: {"status": "token_expired"}}, ["login 2 (token expired)"]),
    ({1: _usage(40), 2: {"status": "token_expired"}}, []),
    ({1: _usage(100), 2: _usage(100)}, []),
])
@pytest.mark.parametrize("dry_run", [(), ("--dry-run",)])
def test_cli_auto_says_which_usage_it_could_not_read(
    codex_home, tmp_path, monkeypatch, capsys, usage, unread, dry_run,
):
    _two_saved(codex_home, tmp_path)
    monkeypatch.setattr(codex_accounts, "read_all_usage", lambda: usage)

    _run_cli(monkeypatch, "auto", *dry_run)

    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("Staying on login 1 (threshold ")
    assert lines[1:] == [f"Could not read the usage of {what}." for what in unread]


RENEWS_BY_RUNNING = "token expired — run codex to renew it"
RENEWS_BY_SWITCHING = "token expired — switch to it to renew"


def test_an_expired_live_login_is_told_what_renews_it(codex_home, tmp_path, monkeypatch, capsys):
    """Codex renews the login it is using; switching to that login changes nothing."""
    from claude_swap import menubar

    _two_saved(codex_home, tmp_path)
    expired = {1: {"status": "token_expired"}, 2: {"status": "token_expired"}}
    monkeypatch.setattr(codex_accounts, "read_all_usage", lambda: expired)

    _run_cli(monkeypatch, "list")

    live, other = capsys.readouterr().out.splitlines()[:2]
    assert live.startswith("*") and live.endswith(RENEWS_BY_RUNNING)
    assert other.endswith(RENEWS_BY_SWITCHING)
    labels = [row[0] for row in menubar.codex_account_rows(expired)]
    assert labels[0].endswith(RENEWS_BY_RUNNING)
    assert labels[1].endswith(RENEWS_BY_SWITCHING)


UNREADABLE_HINT = "Unreadable logins are kept until you delete them with `aswap codex remove NUM`."


def _make_unreadable(number: int, how: str) -> Path:
    path = codex_accounts.store_dir() / f"{number}.json"
    if how == "damaged file":
        path.write_bytes(path.read_bytes()[:-20])
    else:
        path.chmod(0)
    return path


@pytest.mark.parametrize("reason", [
    "damaged file", pytest.param("Permission denied", marks=posix_modes)])
def test_an_unreadable_saved_login_is_listed_and_removed_by_number(
    codex_home, tmp_path, monkeypatch, capsys, reason,
):
    _two_saved(codex_home, tmp_path)
    _save_from(tmp_path, _auth("third@example.com", "acct-third", "t1"))
    monkeypatch.setattr(codex_accounts, "read_slot_usage", lambda _slot, **_k: _usage(10))
    _run_cli(monkeypatch, "list")
    readable = capsys.readouterr().out.splitlines()
    path = _make_unreadable(2, reason)
    files = sorted(file.name for file in codex_accounts.store_dir().glob("*.json"))

    _run_cli(monkeypatch, "list")

    assert capsys.readouterr().out.splitlines() == [
        readable[0], f"  2: unreadable ({reason})", readable[2], UNREADABLE_HINT]
    assert sorted(file.name for file in codex_accounts.store_dir().glob("*.json")) == files

    _run_cli(monkeypatch, "remove", "2")

    assert capsys.readouterr().out == f"Removed Codex login 2: unreadable ({reason})\n"
    assert not path.exists()
    assert [slot.number for slot in codex_accounts.list_slots()] == [1, 3]
    assert _live(codex_home) == _auth(*PERSONAL, "r1")

    _run_cli(monkeypatch, "list")
    assert capsys.readouterr().out.splitlines() == [readable[0], readable[2]]


def test_a_store_with_only_an_unreadable_login_is_not_called_empty(
    codex_home, monkeypatch, capsys,
):
    _set_live(codex_home, _auth(*PERSONAL, "r1"))
    codex_accounts.add()
    _make_unreadable(1, "damaged file")

    _run_cli(monkeypatch, "list")

    assert capsys.readouterr().out.splitlines() == [
        "  1: unreadable (damaged file)",
        "  current login me***@gmail.com is not saved — run `aswap codex add`",
        UNREADABLE_HINT,
    ]


def test_switching_to_an_unreadable_login_says_so_and_changes_nothing(
    codex_home, tmp_path, monkeypatch, capsys,
):
    _two_saved(codex_home, tmp_path)
    kept = _make_unreadable(2, "damaged file").read_bytes()
    monkeypatch.setattr(cli, "_running_codex_processes", lambda: [])

    with pytest.raises(SystemExit) as exc:
        _run_cli(monkeypatch, "switch", "2")

    assert exc.value.code == 1
    assert capsys.readouterr().err == "Error: saved login 2 is unreadable (damaged file)\n"
    assert _live(codex_home) == _auth(*PERSONAL, "r1")
    assert (codex_accounts.store_dir() / "2.json").read_bytes() == kept


def test_nothing_but_remove_deletes_or_rewrites_an_unreadable_login(
    codex_home, tmp_path, monkeypatch,
):
    _two_saved(codex_home, tmp_path)
    _save_from(tmp_path, _auth("third@example.com", "acct-third", "t1"))
    path = _make_unreadable(2, "damaged file")
    kept = path.read_bytes()
    monkeypatch.setattr(cli, "_running_codex_processes", lambda: [])
    monkeypatch.setattr(codex_accounts, "read_slot_usage", lambda _slot, **_k: _usage(10))

    for argv in (("list",), ("add",), ("auto",), ("switch", "3"), ("remove", "1"), ("list",)):
        _run_cli(monkeypatch, *argv)

    assert path.read_bytes() == kept
    assert _live(codex_home) == _auth("third@example.com", "acct-third", "t1")


def test_an_unreadable_login_stays_while_the_live_file_is_half_written(codex_home, tmp_path):
    _two_saved(codex_home, tmp_path)
    path = _make_unreadable(2, "damaged file")
    _set_live(codex_home, _live(codex_home)[:40])

    with pytest.raises(codex_accounts.CodexAccountError, match="not removing any"):
        codex_accounts.remove("2")

    assert path.exists()
