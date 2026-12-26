"""Saved Codex CLI logins and switching between them.

Codex keeps one ChatGPT login in ``$CODEX_HOME/auth.json`` and refreshes its
tokens in place, so a saved copy goes stale from the moment it is taken. A
switch therefore always captures the live file into its own account's slot
first, then installs the target slot. The live account is identified from the
file itself (account id + email), never from a pointer of ours, so a login
made behind our back is never filed under the wrong account.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from claude_swap import paths
from claude_swap.fsutil import atomic_write_bytes

if sys.platform == "win32":
    import msvcrt

    _LOCK_HELD = PermissionError

    def _try_lock(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    _LOCK_HELD = BlockingIOError

    def _try_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)

AUTH_FILENAME = "auth.json"
AUTH_LOCK_FILENAME = "auth.json.lock"
STORE_LOCK_FILENAME = ".lock"
STORE_DIRNAME = "codex"
CHATGPT_AUTH_MODE = "chatgpt"
SLOT_FILE_PATTERN = re.compile(r"^(\d+)\.json$")
LOCK_ATTEMPTS = 50
LOCK_RETRY_SECONDS = 0.1


class CodexAccountError(Exception):
    pass


class CodexAuthLockError(CodexAccountError):
    pass


class CodexAuthUnreadableError(CodexAccountError):
    pass


@dataclass(frozen=True)
class CodexIdentity:
    account_id: str
    email: str
    plan: str | None
    user_id: str = ""

    @property
    def key(self) -> tuple[str, str]:
        """People in one workspace share its account id; the second part tells them apart."""
        return (self.account_id, self.email.lower() or self.user_id)


@dataclass(frozen=True)
class CodexSlot:
    number: int
    identity: CodexIdentity
    path: Path


@dataclass(frozen=True)
class UnreadableSlot:
    """A saved file that is there but gives no login; ``reason`` is for people."""

    number: int
    reason: str
    path: Path


def auth_path() -> Path:
    return paths.get_codex_home() / AUTH_FILENAME


def store_dir() -> Path:
    return paths.get_backup_root() / STORE_DIRNAME


def mask_email(email: str) -> str:
    if "@" not in email:
        return "(unknown)"
    user, domain = email.split("@", 1)
    return f"{user[:2]}***@{domain}"


def _jwt_claims(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


def identity_of(raw: bytes) -> CodexIdentity:
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise CodexAuthUnreadableError("auth.json is not valid JSON") from exc
    if not isinstance(data, dict):
        raise CodexAccountError("auth.json is not a JSON object")
    if data.get("auth_mode") != CHATGPT_AUTH_MODE:
        raise CodexAccountError(
            f"only ChatGPT logins can be saved (auth_mode={data.get('auth_mode')!r})"
        )
    tokens = data.get("tokens")
    if not isinstance(tokens, dict) or not tokens.get("refresh_token"):
        raise CodexAccountError("auth.json has no ChatGPT tokens")
    claims = _jwt_claims(str(tokens.get("id_token", "")))
    openai_auth = claims.get("https://api.openai.com/auth")
    openai_auth = openai_auth if isinstance(openai_auth, dict) else {}
    account_id = tokens.get("account_id") or openai_auth.get("chatgpt_account_id")
    if not account_id:
        raise CodexAccountError("auth.json has no account id")
    return CodexIdentity(
        account_id=str(account_id),
        email=str(claims.get("email") or ""),
        plan=openai_auth.get("chatgpt_plan_type"),
        user_id=str(openai_auth.get("chatgpt_user_id") or openai_auth.get("user_id") or ""),
    )


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _write_private(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write_bytes(path, raw, mode=0o600)


@contextmanager
def _file_lock(lock_path: Path, *, wait: bool) -> Iterator[None]:
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise CodexAuthLockError(f"cannot lock {lock_path}: {exc.strerror}") from exc
    try:
        attempts_left = LOCK_ATTEMPTS if wait else 1
        while True:
            try:
                _try_lock(fd)
                break
            except _LOCK_HELD:
                attempts_left -= 1
                if attempts_left <= 0:
                    raise CodexAuthLockError(
                        f"{lock_path} is held by another process; try again"
                    ) from None
                time.sleep(LOCK_RETRY_SECONDS)
            except OSError as exc:
                raise CodexAuthLockError(f"cannot lock {lock_path}: {exc.strerror}") from exc
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


@contextmanager
def _auth_lock(*, wait: bool = True) -> Iterator[None]:
    """Guards the live file, then the saved slots, which every CODEX_HOME shares.

    Not reentrant.
    """
    home = paths.get_codex_home()
    try:
        home.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CodexAuthLockError(f"cannot lock {home}: {exc.strerror}") from exc
    with _file_lock(home / AUTH_LOCK_FILENAME, wait=wait):
        if not store_dir().is_dir():
            yield
            return
        with _file_lock(store_dir() / STORE_LOCK_FILENAME, wait=wait):
            yield


def read_store() -> tuple[list[CodexSlot], list[UnreadableSlot]]:
    """The saved logins, and the saved files no login can be read from."""
    directory = store_dir()
    if not directory.is_dir():
        return [], []
    slots, unreadable = [], []
    for path in directory.iterdir():
        match = SLOT_FILE_PATTERN.match(path.name)
        if not match:
            continue
        number = int(match.group(1))
        try:
            slots.append(CodexSlot(number, identity_of(path.read_bytes()), path))
        except FileNotFoundError:
            continue
        except OSError as exc:
            unreadable.append(UnreadableSlot(number, exc.strerror or type(exc).__name__, path))
        except CodexAccountError:
            unreadable.append(UnreadableSlot(number, "damaged file", path))
    return (sorted(slots, key=lambda slot: slot.number),
            sorted(unreadable, key=lambda slot: slot.number))


def list_slots() -> list[CodexSlot]:
    return read_store()[0]


def _unreadable_slot(target: str) -> UnreadableSlot | None:
    if not target.isdigit():
        return None
    return next((slot for slot in read_store()[1] if slot.number == int(target)), None)


def live_identity(*, strict: bool = False) -> CodexIdentity | None:
    """The live login, or None. ``strict`` raises when the file is damaged."""
    raw = _read_bytes(auth_path())
    if raw is None:
        return None
    try:
        return identity_of(raw)
    except CodexAuthUnreadableError:
        if strict:
            raise
        return None
    except CodexAccountError:
        return None


def _slots_for(identity: CodexIdentity, slots: list[CodexSlot]) -> list[CodexSlot]:
    """Usually one. Two when a slot was unreadable while its login was saved again."""
    return [slot for slot in slots if slot.identity.key == identity.key]


def _slot_for(identity: CodexIdentity, slots: list[CodexSlot]) -> CodexSlot | None:
    return next(iter(_slots_for(identity, slots)), None)


def _next_number() -> int:
    """Counts file names, so a slot that cannot be read keeps its number."""
    directory = store_dir()
    if not directory.is_dir():
        return 1
    matches = (SLOT_FILE_PATTERN.match(path.name) for path in directory.iterdir())
    return max((int(match.group(1)) for match in matches if match), default=0) + 1


def _read_login(source: Path) -> tuple[bytes, CodexIdentity]:
    raw = _read_bytes(source)
    if raw is None:
        raise CodexAccountError(f"no Codex login at {source}")
    return raw, identity_of(raw)


def _renewed_at(raw: bytes) -> datetime | None:
    """When Codex last renewed this login, or None when the file does not say."""
    try:
        renewed = datetime.fromisoformat(json.loads(raw)["last_refresh"])
    except (KeyError, TypeError, ValueError):
        return None
    return renewed if renewed.tzinfo else renewed.replace(tzinfo=timezone.utc)


def _refuse_older_than_saved(raw: bytes, saved: list[CodexSlot]) -> None:
    renewed = _renewed_at(raw)
    if renewed is None:
        return
    for slot in saved:
        kept = _renewed_at(slot.path.read_bytes())
        if kept is not None and renewed < kept:
            raise CodexAccountError(
                f"that file is older than saved login {slot.number} (renewed "
                f"{renewed.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC, the saved one "
                f"{kept.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC); nothing was changed"
            )


def add(source: Path | None = None) -> tuple[CodexSlot, bool]:
    """Save a login into its account's slot. Returns ``(slot, created)``.

    A ``source`` file older than the login already saved is refused.
    """
    from_file = source is not None
    source = source or auth_path()
    _read_login(source)  # a refused login must not create the store
    store_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    with _auth_lock():
        raw, identity = _read_login(source)
        saved = _slots_for(identity, list_slots())
        if from_file:
            _refuse_older_than_saved(raw, saved)
        numbers = [slot.number for slot in saved] or [_next_number()]
        for number in numbers:
            _write_private(store_dir() / f"{number}.json", raw)
    path = store_dir() / f"{numbers[0]}.json"
    return CodexSlot(numbers[0], identity, path), not saved


def capture_live() -> CodexSlot | None:
    """Copy the live login into its slot when that account is already saved.

    Skips, without waiting, while the lock is unavailable: the menu bar calls
    this on its UI thread and the next call catches up.
    """
    if not auth_path().exists():
        return None
    try:
        with _auth_lock(wait=False):
            return _capture_live_locked()
    except CodexAuthLockError:
        return None


def _capture_live_locked() -> CodexSlot | None:
    raw = _read_bytes(auth_path())
    if raw is None:
        return None
    try:
        identity = identity_of(raw)
    except CodexAccountError:
        return None
    saved = _slots_for(identity, list_slots())
    for slot in saved:
        if _read_bytes(slot.path) != raw:
            _write_private(slot.path, raw)
    return saved[0] if saved else None


def resolve(target: str, slots: list[CodexSlot] | None = None) -> CodexSlot:
    if not target.strip():
        raise CodexAccountError("no login given; use its number or email")
    slots = list_slots() if slots is None else slots
    if target.isdigit():
        match = next((slot for slot in slots if slot.number == int(target)), None)
    else:
        wanted = target.strip().lower()
        matches = [slot for slot in slots if slot.identity.email.lower() == wanted]
        if len(matches) > 1:
            raise CodexAccountError(f"{target} matches several saved logins; use the number")
        match = matches[0] if matches else None
    if match is None:
        unreadable = _unreadable_slot(target)
        if unreadable is not None:
            raise CodexAccountError(
                f"saved login {unreadable.number} is unreadable ({unreadable.reason})")
        raise CodexAccountError(f"no saved Codex login matches {target!r}")
    return match


CAPTURE_ATTEMPTS = 3


def _capture_until_stable(live_raw: bytes) -> None:
    """Save the live file, re-reading in case Codex refreshed it meanwhile."""
    expected: bytes | None = live_raw
    for _ in range(CAPTURE_ATTEMPTS):
        slot = _capture_live_locked()
        if slot is None:
            raise CodexAccountError(
                "the current login changed to an unsaved account; run `aswap codex add` first"
            )
        current = _read_bytes(auth_path())
        if current == expected and _read_bytes(slot.path) == current:
            return
        expected = current
    raise CodexAccountError("auth.json kept changing while saving it; try again")


def switch(target: str, *, expected_key: tuple[str, str] | None = None) -> CodexSlot:
    """Make ``target`` the live Codex login, keeping the current one's newest tokens.

    ``expected_key`` refuses the switch when ``target`` now holds another login.
    """
    with _auth_lock():
        slot = resolve(target)
        if expected_key is not None and slot.identity.key != expected_key:
            raise CodexAccountError(
                f"saved login {slot.number} is now {mask_email(slot.identity.email)}; "
                "the list was out of date, nothing was changed"
            )
        return _switch_locked(slot)


def _switch_locked(destination: CodexSlot) -> CodexSlot:
    live_raw = _read_bytes(auth_path())
    if live_raw is not None:
        try:
            live = identity_of(live_raw)
        except CodexAccountError as exc:
            raise CodexAccountError(
                f"the current auth.json cannot be saved ({exc}); refusing to overwrite it"
            ) from exc
        if live.key == destination.identity.key:
            _capture_live_locked()
            return destination
        if _slot_for(live, list_slots()) is None:
            raise CodexAccountError(
                f"the current login ({mask_email(live.email)}) is not saved; "
                "run `aswap codex add` first so it is not lost"
            )
        _capture_until_stable(live_raw)
    copies = _slots_for(destination.identity, list_slots()) or [destination]
    newest = max(copies, key=lambda slot: slot.path.stat().st_mtime_ns)
    target_raw = newest.path.read_bytes()
    identity_of(target_raw)
    _write_private(auth_path(), target_raw)
    return destination


def remove(target: str) -> CodexSlot | UnreadableSlot:
    """Delete one saved login. An unreadable one can only be named by its number."""
    with _auth_lock():
        slot = _unreadable_slot(target) or resolve(target)
        try:
            live = live_identity(strict=True)
        except CodexAuthUnreadableError as exc:
            raise CodexAccountError(
                f"cannot tell which login is live ({exc}); not removing any"
            ) from exc
        if (isinstance(slot, CodexSlot)
                and live is not None and live.key == slot.identity.key):
            raise CodexAccountError("that login is the live one; switch away before removing it")
        slot.path.unlink()
    return slot


USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
USAGE_TIMEOUT_SECONDS = 10
MAX_USAGE_RESPONSE_BYTES = 512_000
SECONDS_PER_HOUR = 3600
SECONDS_PER_DAY = 86400
AUTH_REJECTED_STATUSES = (401, 403)
READING_OWNER = "accountKey"


def _window_label(seconds: object) -> str:
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return "?"
    if seconds % SECONDS_PER_DAY == 0:
        return f"{int(seconds // SECONDS_PER_DAY)}d"
    return f"{round(seconds / SECONDS_PER_HOUR)}h"


def _has_percent(window: dict) -> bool:
    return isinstance(window.get("used_percent"), (int, float))


def _has_unread_window(rate_limit: object) -> bool:
    """Whether a limit exists but came without its value; an absent one does not exist."""
    return isinstance(rate_limit, dict) and any(
        isinstance(window := rate_limit.get(key), dict) and not _has_percent(window)
        for key in ("primary_window", "secondary_window"))


def _usage_windows(rate_limit: object) -> list[dict]:
    if not isinstance(rate_limit, dict):
        return []
    windows = []
    for key in ("primary_window", "secondary_window"):
        window = rate_limit.get(key)
        if not isinstance(window, dict) or not _has_percent(window):
            continue
        windows.append({
            "label": _window_label(window.get("limit_window_seconds")),
            "usedPercent": window["used_percent"],
            "resetsAt": window.get("reset_at"),
        })
    return windows


def read_slot_usage(slot: CodexSlot, *, timeout: float = USAGE_TIMEOUT_SECONDS) -> dict:
    """Usage for a saved login, read with its access token only.

    Never refreshes: a refresh would rotate the saved refresh token out from
    under the copy Codex holds. An expired or rejected token reads as
    ``token_expired`` until that account is live again and Codex renews it.
    """
    import time
    import urllib.error
    import urllib.request

    try:
        tokens = json.loads(slot.path.read_bytes())["tokens"]
        access_token = str(tokens["access_token"])
    except (OSError, ValueError, KeyError, TypeError):
        return {"status": "unavailable", "reason": "unreadable saved login"}
    expires_at = _jwt_claims(access_token).get("exp")
    if isinstance(expires_at, (int, float)) and expires_at <= time.time():
        return {"status": "token_expired"}
    request = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {access_token}",
        "ChatGPT-Account-Id": slot.identity.account_id,
        "Accept": "application/json",
        "User-Agent": "agent-swap",
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read(MAX_USAGE_RESPONSE_BYTES))
    except urllib.error.HTTPError as exc:
        if exc.code in AUTH_REJECTED_STATUSES:
            return {"status": "token_expired"}
        return {"status": "unavailable", "reason": f"HTTP {exc.code}"}
    except (OSError, ValueError) as exc:
        return {"status": "unavailable", "reason": type(exc).__name__}
    if not isinstance(body, dict):
        return {"status": "unavailable", "reason": "malformed response"}
    return {
        "status": "ok",
        "plan": body.get("plan_type"),
        "windows": _usage_windows(body.get("rate_limit")),
        "partial": _has_unread_window(body.get("rate_limit")),
    }


def read_all_usage() -> dict[int, dict]:
    capture_live()
    return {slot.number: {**read_slot_usage(slot), READING_OWNER: slot.identity.key}
            for slot in list_slots()}


def readings_of(slots: list[CodexSlot], usage_by_number: dict[int, dict]) -> dict[int, dict]:
    """The readings whose number still holds the account they were read for."""
    return {
        slot.number: reading
        for slot in slots
        if (reading := usage_by_number.get(slot.number)) is not None
        and reading.get(READING_OWNER, slot.identity.key) == slot.identity.key
    }


def format_usage(usage: dict | None, now: float, *, live: bool = False) -> str:
    from claude_swap.agent_usage import _headline_window

    if not usage:
        return ""
    if usage.get("status") == "token_expired":
        return f"token expired — {'run codex to renew it' if live else 'switch to it to renew'}"
    if usage.get("status") != "ok":
        return "unavailable"
    parts = [
        _headline_window(f"{window['label']} {window['usedPercent']:g}%", window, now)
        for window in usage.get("windows") or []
    ]
    return " · ".join(parts)


def _peak_percent(usage: dict | None, threshold: float) -> float | None:
    """The busiest window; None when an unread one could still be busier than the line."""
    if not usage or usage.get("status") != "ok":
        return None
    percents = [window["usedPercent"] for window in usage.get("windows") or []]
    peak = max(percents) if percents else None
    if usage.get("partial") and (peak is None or peak < threshold):
        return None
    return peak


def unread_reason(usage: dict | None, threshold: float) -> str | None:
    """Why auto-switch could not use this reading, or None when it could."""
    if _peak_percent(usage, threshold) is not None:
        return None
    if not usage:
        return "not read"
    if usage.get("status") == "token_expired":
        return "token expired"
    if usage.get("partial"):
        return "one of its limits came without a value"
    return usage.get("reason") or "no limits reported"


def pick_auto_target(
    usage_by_number: dict[int, dict], live_number: int, threshold: float,
) -> int | None:
    """The saved login to move to once the live one reaches ``threshold``.

    Moves only when the live login's busiest window is at or past the line and
    another login reads below it on every window; picks the one with the most
    room. Unknown usage on either side means stay.
    """
    live_peak = _peak_percent(usage_by_number.get(live_number), threshold)
    if live_peak is None or live_peak < threshold:
        return None
    candidates = [
        (peak, number)
        for number, usage in usage_by_number.items()
        if number != live_number
        and (peak := _peak_percent(usage, threshold)) is not None
        and peak < threshold
    ]
    return min(candidates)[1] if candidates else None


def live_at_threshold(usage_by_number: dict[int, dict], threshold: float) -> bool | None:
    """Whether the live login is at the line; None when its usage was not read."""
    live = live_identity()
    if live is None:
        return None
    slots = list_slots()
    live_slot = _slot_for(live, slots)
    if live_slot is None:
        return False
    peak = _peak_percent(readings_of(slots, usage_by_number).get(live_slot.number), threshold)
    return None if peak is None else peak >= threshold


def _auto_choice(
    usage_by_number: dict[int, dict], threshold: float,
) -> tuple[tuple[str, str], CodexSlot] | None:
    """The live login's key and the saved login to move to, or None to stay."""
    live = live_identity()
    slots = list_slots()
    live_slot = _slot_for(live, slots) if live is not None else None
    if live_slot is None:
        return None
    readings = readings_of(slots, usage_by_number)
    number = pick_auto_target(readings, live_slot.number, threshold)
    target = next((slot for slot in slots if slot.number == number), None)
    return (live_slot.identity.key, target) if target is not None else None


def auto_switch(threshold: float, usage_by_number: dict[int, dict] | None = None) -> CodexSlot | None:
    """Switch away from the live login when it hit ``threshold``. Returns the new slot.

    Raises without switching when the logins changed after the choice was made.
    """
    usage_by_number = read_all_usage() if usage_by_number is None else usage_by_number
    choice = _auto_choice(usage_by_number, threshold)
    if choice is None:
        return None
    with _auth_lock():
        if _auto_choice(usage_by_number, threshold) != choice:
            raise CodexAccountError("the Codex login changed meanwhile; left it as it is")
        return _switch_locked(choice[1])


SESSIONS_DIRNAME = "sessions"
SESSION_DAY_FOLDERS = "[0-9]*/[0-9]*/[0-9]*"
SESSION_META_MAX_BYTES = 2_000_000
EXEC_ORIGINATOR = "codex_exec"


@dataclass(frozen=True)
class RecentSession:
    session_id: str
    cwd: str
    originator: str
    modified_at: float

    @property
    def resume_command(self) -> str:
        import shlex

        resume = "codex exec resume" if self.originator == EXEC_ORIGINATOR else "codex resume"
        return f"cd {shlex.quote(self.cwd)} && {resume} {self.session_id}"


def _session_meta(path: Path) -> dict | None:
    try:
        with path.open("rb") as handle:
            first = json.loads(handle.readline(SESSION_META_MAX_BYTES))
    except (OSError, ValueError):
        return None
    if not isinstance(first, dict) or first.get("type") != "session_meta":
        return None
    payload = first.get("payload")
    return payload if isinstance(payload, dict) and payload.get("id") else None


def recent_sessions(since: float) -> list[RecentSession]:
    """Codex conversations written to since ``since``, newest first.

    A running Codex keeps the login it started with, so after a switch these
    are the conversations to reopen with ``codex resume`` on the new login.
    A conversation stays in the folder of the day it started, so every day
    folder is listed once; only files written since ``since`` are opened.
    """
    root = paths.get_codex_home() / SESSIONS_DIRNAME
    found = []
    for folder in root.glob(SESSION_DAY_FOLDERS):
        for path in folder.glob("rollout-*.jsonl"):
            try:
                modified_at = path.stat().st_mtime
            except OSError:
                continue
            if modified_at < since:
                continue
            meta = _session_meta(path)
            if meta is None:
                continue
            found.append(RecentSession(
                session_id=str(meta["id"]),
                cwd=str(meta.get("cwd") or Path.home()),
                originator=str(meta.get("originator") or ""),
                modified_at=modified_at,
            ))
    return sorted(found, key=lambda session: session.modified_at, reverse=True)
