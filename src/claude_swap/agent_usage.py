"""Read-only usage queries for the locally signed-in Codex, Muse, Antigravity, BytePlus, and Devin agents."""

from __future__ import annotations

import json
from pathlib import Path
from datetime import date, datetime, timezone
import math
import os
import re
import select
import selectors
import shutil
import signal
import sqlite3
import subprocess
import time
from contextlib import contextmanager, suppress
from concurrent.futures import ThreadPoolExecutor
from typing import Iterator

from claude_swap import paths
from claude_swap.cache import read_cache, write_cache

QUERY_TIMEOUT_SECONDS = 10.0
AGY_QUERY_TIMEOUT_SECONDS = 40.0
AGY_CACHE_TTL_SECONDS = 600.0
BYTEPLUS_CACHE_TTL_SECONDS = 300.0
MAX_RESPONSE_BYTES = 1024 * 1024


@contextmanager
def _agent_process(command: list[str]) -> Iterator[subprocess.Popen]:
    # A separate session lets us reap helpers too, including after a successful
    # response from a long-lived app-server. No login or account switching runs.
    process = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )
    try:
        yield process
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError as exc:
            # macOS may report EPERM for an exited, unreaped group leader.
            # Never hide a refusal to terminate a process that is still live.
            try:
                process.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                raise exc
        process.wait()
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                stream.close()


def _unavailable(reason: str) -> dict:
    return {"status": "unavailable", "reason": reason}


def _number(value: object) -> bool:
    return (
        isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _window(value: object) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("malformed usage window")
    percent = value.get("usedPercent")
    reset = value.get("resetsAt")
    if not _number(percent) or percent < 0:
        raise ValueError("malformed usedPercent")
    if reset is not None and (not _number(reset) or reset < 0):
        raise ValueError("malformed resetsAt")
    window = {"usedPercent": percent, "resetsAt": reset}
    minutes = value.get("windowDurationMins")
    if _number(minutes) and minutes > 0:
        window["windowMinutes"] = minutes
    return window


MINUTES_PER_HOUR = 60
MINUTES_PER_DAY = 24 * MINUTES_PER_HOUR


def _codex_window_label(window: dict, fallback: str) -> str:
    minutes = window.get("windowMinutes")
    if not _number(minutes):
        return fallback
    if minutes % MINUTES_PER_DAY == 0:
        return f"{int(minutes // MINUTES_PER_DAY)}d"
    return f"{round(minutes / MINUTES_PER_HOUR)}h"


def _codex_limits(result: object) -> dict:
    if not isinstance(result, dict) or not isinstance(result.get("rateLimits"), dict):
        raise ValueError("no rateLimits in response")
    limits = result["rateLimits"]
    primary = _window(limits.get("primary"))
    secondary = _window(limits.get("secondary"))
    if primary is None and secondary is None:
        raise ValueError("no usage windows")
    credits = limits.get("credits")
    if credits is None:
        credits = {}
    if not isinstance(credits, dict):
        raise ValueError("malformed credits")
    balance = credits.get("balance")
    has_credits = credits.get("hasCredits")
    plan = limits.get("planType")
    if balance is not None and not (isinstance(balance, str) or _number(balance)):
        raise ValueError("malformed credits.balance")
    if has_credits is not None and not isinstance(has_credits, bool):
        raise ValueError("malformed credits.hasCredits")
    if plan is not None and not isinstance(plan, str):
        raise ValueError("malformed planType")
    return {
        "status": "ok", "primary": primary, "secondary": secondary,
        "credits": {"balance": balance, "hasCredits": has_credits},
        "planType": plan,
    }


def read_codex_usage(*, timeout: float = QUERY_TIMEOUT_SECONDS) -> dict:
    binary = shutil.which(os.environ.get("ASWAP_CODEX_BIN", "codex"))
    if binary is None:
        return _unavailable("not installed")
    deadline = time.monotonic() + timeout
    try:
        with _agent_process([binary, "app-server"]) as process:
            def send(message: dict) -> None:
                process.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
                process.stdin.flush()

            send({"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "agent-swap", "version": "0.1.0"},
            }})
            initialized = False
            pending = b""
            received = 0
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        return _unavailable("timed out")
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        return _unavailable("exited without a response")
                    received += len(chunk)
                    if received > MAX_RESPONSE_BYTES:
                        return _unavailable("response too large")
                    pending += chunk
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        message = json.loads(line)
                        if not isinstance(message, dict):
                            raise ValueError("malformed JSON-RPC response")
                        if "method" in message:
                            continue
                        expected_id = 2 if initialized else 1
                        if message.get("id") != expected_id:
                            continue  # app-server also emits notifications.
                        if "error" in message:
                            raise ValueError(f"JSON-RPC error (request {expected_id})")
                        if initialized:
                            return _codex_limits(message.get("result"))
                        if not isinstance(message.get("result"), dict):
                            raise ValueError("malformed initialize response")
                        initialized = True
                        send({"method": "initialized"})
                        send({"id": 2, "method": "account/rateLimits/read"})
    except (OSError, ValueError, OverflowError) as exc:
        return _unavailable(f"query failed: {type(exc).__name__}: {exc}")


def read_muse_usage(*, timeout: float = QUERY_TIMEOUT_SECONDS) -> dict | None:
    binary = shutil.which(os.environ.get("ASWAP_MUSE_BIN", "muse"))
    if binary is None:
        return None
    try:
        with _agent_process([binary, "usage", "--json"]) as process:
            output, _ = process.communicate(timeout=timeout)
            if process.returncode:
                return _unavailable(f"exit code {process.returncode}")
            if len(output) > MAX_RESPONSE_BYTES:
                return _unavailable("response too large")
            result = json.loads(output)
            if (
                not isinstance(result, dict) or result.get("schemaVersion") != 1
                or "allowance" not in result
                or (result["allowance"] is not None and not isinstance(result["allowance"], dict))
            ):
                raise ValueError("malformed Muse usage response")
            return {
                "status": "ok", "allowance": result["allowance"],
                "reason": result.get("reason"),
                "today": read_muse_local_usage(),
            }
    except subprocess.TimeoutExpired:
        return _unavailable("timed out")
    except (OSError, ValueError) as exc:
        return _unavailable(f"query failed: {type(exc).__name__}: {exc}")


def _muse_home() -> Path:
    return Path(os.environ.get("ASWAP_MUSE_HOME", Path.home() / ".local/share/muse"))


def _muse_prices(home: Path) -> dict:
    """model_id -> (input, output, cached) USD per million tokens, from Muse's local model catalog."""
    prices = {}
    for path in sorted((home / "model-catalog").glob("*.json")):
        try:
            rows = json.loads(path.read_text(encoding="utf-8")).get("rows") or []
        except (OSError, ValueError):
            continue
        for row in rows:
            cost = row.get("cost") if isinstance(row, dict) else None
            if isinstance(cost, dict) and row.get("model_id"):
                try:
                    prices[row["model_id"]] = tuple(float(cost[k]) for k in ("input", "output", "cached"))
                except (KeyError, TypeError, ValueError):
                    pass
    return prices


def read_muse_local_usage(day: date | None = None) -> dict | None:
    """Sum today's Muse request usage from local session logs (no network).

    Each model response is one ``payload.event`` carrying ``usage`` and ``model``
    in ``sessions/YYYY/MM/DD/<id>/session.jsonl``. Cost is an estimate:
    tokens x the prices in Muse's own model catalog; cached reads are
    billed at the cached rate and the rest of the input at the input rate.
    """
    home = _muse_home()
    day = day or date.today()
    folder = home / "sessions" / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"
    if not folder.is_dir():
        return None
    prices = _muse_prices(home)
    total = {"requests": 0, "input": 0, "cached": 0, "output": 0, "cost": 0.0, "priced": True}
    for log in folder.glob("*/session.jsonl"):
        try:
            handle = log.open(encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            last_model = None  # some usage events omit the model; they belong to the session's model
            for line in handle:
                if '"usage"' not in line:
                    continue
                try:
                    event = json.loads(line).get("payload", {}).get("event", {})
                except ValueError:
                    continue
                usage = event.get("usage") if isinstance(event, dict) else None
                if not isinstance(usage, dict):
                    continue
                model = event.get("model")
                if isinstance(model, dict):
                    model = model.get("model_id")
                if isinstance(model, str):
                    last_model = model
                else:
                    model = last_model
                inp = int(usage.get("input_tokens") or 0)
                cached = int(usage.get("cache_read_tokens") or usage.get("cached_tokens") or 0)
                out = int(usage.get("output_tokens") or 0)
                total["requests"] += 1
                total["input"] += inp
                total["cached"] += cached
                total["output"] += out
                price = prices.get(model) if isinstance(model, str) else None
                if price is None:
                    total["priced"] = False
                    continue
                total["cost"] += (max(inp - cached, 0) * price[0] + cached * price[2] + out * price[1]) / 1e6
    return total if total["requests"] else None


_AGY_AUTH_RE = re.compile(
    r"(?:^|\]\s+)"
    r"(?:(?:OAuth|consumerOAuth):\s+authenticated successfully as\s+"
    r"|authenticated successfully as\s+"
    r"|applyAuthResult:\s+email=)"
    r"([^\s,@`'\"]+@[^\s,@`'\"]+)"
)
_AGY_LOGOUT_RE = re.compile(r"(?:^|\]\s+)Logging out current user\b")
_AGY_RECENT_WINDOW_SECONDS = 7 * 86400
_AGY_MAX_LOGS = 10
_AGY_PTY_COLS = 160
_AGY_PTY_ROWS = 50
_AGY_GROUP_ALIASES = {
    "GEMINI MODELS": ("gemini", "Gemini"),
    "CLAUDE AND GPT MODELS": ("claude_gpt", "Claude/GPT"),
    "GEMINI 4 ARGON": ("argon", "Argon"),
}
_AGY_GROUP_HEADER_RE = re.compile(r"^[A-Z][A-Z0-9 /&-]{2,}$")
_AGY_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_AGY_REFRESH_RE = re.compile(r"Refreshes\s+in\s+(.+)", re.IGNORECASE)
_AGY_DURATION_PART_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
_AGY_ACCOUNT_LINE_RE = re.compile(r"^\s*Account:\s*(.+?)\s*$")
_AGY_PLAN_SUFFIX_RE = re.compile(r"\(([^()]+)\)\s*$")
_AGY_CACHE_VERSION = 1


def _find_agy_binary() -> str | None:
    configured = os.environ.get("ASWAP_AGY_BIN")
    if configured is not None:
        return shutil.which(configured)
    found = shutil.which("agy")
    if found is not None:
        return found
    local_bin = Path.home() / ".local" / "bin" / "agy"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    return None


def _agy_home() -> Path:
    return Path(os.environ.get("ASWAP_AGY_HOME", Path.home() / ".gemini/antigravity-cli"))


def _agy_cache_path() -> Path:
    configured = os.environ.get("ASWAP_AGY_CACHE")
    if configured:
        return Path(configured)
    return paths.get_backup_root() / "cache" / "antigravity_usage.json"


def _mask_email(email: str) -> str:
    """Mask an email to a non-identifying prefix (e.g. ``alice@example.com`` -> ``ali***``)."""
    text = email.strip()
    if not text:
        return ""
    if text.endswith("***") and "@" not in text:
        return text
    local = text.split("@", 1)[0]
    if not local:
        return "***"
    visible = local[:3] if len(local) > 3 else local[:1]
    return f"{visible}***"


def _parse_duration_seconds(text: str | None) -> int | None:
    if not text:
        return None
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    total = 0
    matched = False
    for amount, unit in _AGY_DURATION_PART_RE.findall(text):
        total += int(amount) * units[unit.lower()]
        matched = True
    return total if matched else None


def _short_plan_name(plan: str | None) -> str | None:
    if not plan:
        return None
    cleaned = _single_line(plan).strip()
    if not cleaned:
        return None
    for prefix in ("Google AI ", "Google One AI ", "Antigravity "):
        if cleaned.lower().startswith(prefix.lower()) and len(cleaned) > len(prefix):
            return cleaned[len(prefix):].strip()
    return cleaned


def _format_reset_countdown(seconds: int | None) -> str | None:
    if seconds is None or seconds <= 0:
        return None
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{max(minutes, 1)}m"


def _format_reset_clock(resets_at: float | None, now: float, tz=None) -> str | None:
    if resets_at is None or not _number(resets_at):
        return None
    remaining = int(resets_at - now)
    if remaining <= 0:
        return None
    dt = datetime.fromtimestamp(resets_at, tz=tz) if tz is not None else datetime.fromtimestamp(resets_at).astimezone()
    if remaining < 86400:
        return dt.strftime("%H:%M")
    return f"{dt.strftime('%b')} {dt.day} {dt.strftime('%H:%M')}"


def parse_antigravity_usage_screen(screen_text: str, *, now: float | None = None) -> dict | None:
    """Parse Antigravity's ``/usage`` (Models & Quota) TUI screen into structured quota data.

    Raw emails are masked immediately and never returned. Both ``remainingPercent``
    (as shown by ``agy``) and ``usedPercent`` (``100 - remainingPercent``, matching
    Claude/Codex direction) are recorded for every parsed window.
    """
    lines = screen_text.splitlines()
    account: str | None = None
    plan: str | None = None
    groups: list[dict] = []
    current_group: dict | None = None
    current_window: str | None = None

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith(("│", "↑/↓", "└ ", "─", "(")):
            if stripped.startswith("│"):
                current_window = None
            continue

        acct_match = _AGY_ACCOUNT_LINE_RE.match(raw_line)
        if acct_match:
            rest = acct_match.group(1).strip()
            plan_match = _AGY_PLAN_SUFFIX_RE.search(rest)
            if plan_match:
                plan = _single_line(plan_match.group(1)).strip() or None
                rest = rest[: plan_match.start()].strip()
            if rest:
                account = _mask_email(rest) or None
            continue

        upper = stripped.upper()
        if upper in _AGY_GROUP_ALIASES or (
            raw_line == raw_line.lstrip()
            and _AGY_GROUP_HEADER_RE.match(stripped)
            and any(ch.isalpha() for ch in stripped)
        ):
            gid, glabel = _AGY_GROUP_ALIASES.get(
                upper,
                (re.sub(r"[^a-z0-9]+", "_", stripped.lower()).strip("_"), stripped.title()),
            )
            current_group = {"id": gid, "label": glabel, "fiveHour": None, "weekly": None}
            groups.append(current_group)
            current_window = None
            continue

        if current_group is None:
            continue

        lower = stripped.lower()
        if "weekly limit" in lower:
            current_window = "weekly"
            continue
        if "five hour limit" in lower or "5-hour limit" in lower or "5 hour limit" in lower:
            current_window = "fiveHour"
            continue

        if current_window is None:
            continue

        pct_match = _AGY_PERCENT_RE.search(stripped)
        if pct_match and current_group[current_window] is None:
            remaining = float(pct_match.group(1))
            if not math.isfinite(remaining) or remaining < 0 or remaining > 100:
                continue
            used = round(max(0.0, min(100.0, 100.0 - remaining)), 2)
            current_group[current_window] = {
                "remainingPercent": round(remaining, 2),
                "usedPercent": used,
                "resetsIn": None,
                "resetsInSeconds": None,
                "resetsAt": None,
            }
            continue

        window_entry = current_group[current_window]
        if window_entry is not None:
            refresh_match = _AGY_REFRESH_RE.search(stripped)
            if refresh_match:
                raw_in = _single_line(refresh_match.group(1)).strip()
                secs = _parse_duration_seconds(raw_in)
                window_entry["resetsIn"] = raw_in
                window_entry["resetsInSeconds"] = secs
                if secs is not None and now is not None:
                    window_entry["resetsAt"] = round(now + secs)
                current_window = None
            elif "quota available" in lower or "quota exhausted" in lower or "limit reached" in lower:
                current_window = None

    populated = [g for g in groups if g["fiveHour"] is not None or g["weekly"] is not None]
    if not populated:
        return None
    return {
        "account": account,
        "plan": plan,
        "groups": populated,
    }


def _read_agy_cache(
    expected_account: str | None,
    *,
    now: float,
    max_age: float,
) -> dict | None:
    path = _agy_cache_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schemaVersion") != _AGY_CACHE_VERSION:
        return None
    fetched_at = data.get("fetchedAt")
    if not _number(fetched_at) or (now - float(fetched_at)) > max_age or fetched_at > now + 60:
        return None
    cached_account = data.get("account")
    if expected_account and cached_account and cached_account != expected_account:
        return None
    groups = data.get("groups")
    if not isinstance(groups, list) or not groups:
        return None
    return {
        "fetchedAt": float(fetched_at),
        "account": _mask_email(cached_account) if isinstance(cached_account, str) and cached_account else None,
        "plan": data.get("plan") if isinstance(data.get("plan"), str) else None,
        "groups": groups,
    }


def _write_agy_cache(quota: dict) -> None:
    path = _agy_cache_path()
    payload = {
        "schemaVersion": _AGY_CACHE_VERSION,
        "fetchedAt": quota["fetchedAt"],
        "account": _mask_email(quota["account"]) if quota.get("account") else None,
        "plan": quota.get("plan"),
        "groups": quota["groups"],
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _terminate_process_group(process: subprocess.Popen) -> None:
    """Terminate a child process and its process group by exact PID, then reap."""
    pid = process.pid
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            break
        except PermissionError:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                break
        if sig == signal.SIGTERM:
            try:
                process.wait(timeout=0.5)
                return
            except subprocess.TimeoutExpired:
                pass
    try:
        process.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def _probe_antigravity_quota(
    binary: str,
    *,
    timeout: float = AGY_QUERY_TIMEOUT_SECONDS,
    now: float | None = None,
) -> tuple[dict | None, str | None]:
    """Launch ``agy`` in a PTY, open ``/usage``, render via ``pyte``, and reap by exact PID."""
    try:
        import pyte
    except ImportError:
        return None, "pyte not installed"

    try:
        import fcntl
        import pty
        import struct
        import termios
    except ImportError:
        return None, "pty unavailable on this platform"

    deadline = time.monotonic() + timeout
    master_fd, slave_fd = pty.openpty()
    process: subprocess.Popen | None = None
    try:
        fcntl.ioctl(
            slave_fd,
            termios.TIOCSWINSZ,
            struct.pack("HHHH", _AGY_PTY_ROWS, _AGY_PTY_COLS, 0, 0),
        )
        env = dict(os.environ, TERM="xterm-256color")
        process = subprocess.Popen(
            [binary],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
        os.close(slave_fd)
        slave_fd = -1

        screen = pyte.Screen(_AGY_PTY_COLS, _AGY_PTY_ROWS)
        stream = pyte.ByteStream(screen)

        def display_text() -> str:
            return "\n".join(line.rstrip() for line in screen.display)

        def pump(max_seconds: float, stop_when=None) -> tuple[bool, bool]:
            """Read PTY output until ``stop_when`` holds, timeout expires, or child exits.

            Returns ``(matched, eof)``.
            """
            phase_end = min(deadline, time.monotonic() + max_seconds)
            while True:
                if stop_when is not None and stop_when():
                    return True, False
                remaining = phase_end - time.monotonic()
                if remaining <= 0:
                    return bool(stop_when and stop_when()), False
                ready, _, _ = select.select([master_fd], [], [], min(0.15, remaining))
                if not ready:
                    if process.poll() is not None:
                        return bool(stop_when and stop_when()), True
                    continue
                try:
                    chunk = os.read(master_fd, 65536)
                except OSError:
                    return bool(stop_when and stop_when()), True
                if not chunk:
                    return bool(stop_when and stop_when()), True
                stream.feed(chunk)

        def at_prompt() -> bool:
            lines = display_text().splitlines()
            return any(
                above.startswith("────────") and line.lstrip().startswith(">")
                for above, line in zip(lines, lines[1:])
            )

        def has_prompt() -> bool:
            return at_prompt() or "Models & Quota" in display_text()

        def needs_login() -> bool:
            # agy 1.6.4 keeps "You are currently not signed in" on the screen after
            # it signs in, so that line does not tell the login menu apart.
            low = display_text().lower()
            return any(
                marker in low
                for marker in ("select login method", "sign in to", "authentication required")
            )

        ready, eof = pump(min(12.0, max(0.2, timeout * 0.3)), lambda: has_prompt() or needs_login())
        if needs_login():
            return None, "not signed in"
        if eof and "Models & Quota" not in display_text():
            return None, "exited before prompt"
        if time.monotonic() >= deadline:
            return None, "timed out"
        if not ready:
            return None, "no prompt"

        if "Models & Quota" not in display_text():
            pump(min(0.8, max(0.05, timeout * 0.05)))
            os.write(master_fd, b"\x1b")
            pump(min(0.8, max(0.05, timeout * 0.05)))
            for ch in "/usage":
                if time.monotonic() >= deadline:
                    return None, "timed out"
                os.write(master_fd, ch.encode("ascii"))
                pump(min(0.1, max(0.01, timeout * 0.01)))
            pump(min(0.8, max(0.05, timeout * 0.05)))
            # Enter on agy's login menu starts a Google sign-in in the browser.
            if needs_login():
                return None, "not signed in"
            if not at_prompt():
                return None, "no prompt"
            os.write(master_fd, b"\r")

        def quota_visible() -> bool:
            txt = display_text()
            return "Models & Quota" in txt and "%" in txt

        matched, eof = pump(max(0.0, deadline - time.monotonic()), quota_visible)
        if not matched:
            if time.monotonic() >= deadline:
                return None, "timed out"
            return None, "exited without quota screen" if eof else "no quota data"

        # Brief settle window so secondary sections (Claude/GPT, Argon, plan) finish drawing.
        settle_limit = min(2.0, max(0.0, deadline - time.monotonic()))
        if settle_limit > 0:
            pump(settle_limit)

        captured_at = time.time() if now is None else now
        parsed = parse_antigravity_usage_screen(display_text(), now=captured_at)
        if parsed is None:
            return None, "could not parse quota screen"
        parsed["fetchedAt"] = captured_at
        return parsed, None
    except OSError as exc:
        return None, f"probe failed: {type(exc).__name__}: {exc}"
    finally:
        if slave_fd >= 0:
            try:
                os.close(slave_fd)
            except OSError:
                pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        if process is not None:
            _terminate_process_group(process)


def _agy_log_candidates(home: Path) -> list[Path]:
    raw: list[Path] = []
    cli_log = home / "cli.log"
    if cli_log.exists():
        raw.append(cli_log)
    log_dir = home / "log"
    if log_dir.is_dir():
        raw.extend(log_dir.glob("cli-*.log"))
    seen: set[Path] = set()
    sized: list[tuple[float, str, Path]] = []
    for path in raw:
        try:
            resolved = path.resolve()
            if resolved in seen:
                continue
            stat = resolved.stat()
        except OSError:
            continue
        if not resolved.is_file():
            continue
        seen.add(resolved)
        sized.append((stat.st_mtime, resolved.name, resolved))
    sized.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in sized[:_AGY_MAX_LOGS]]


def _read_agy_auth(home: Path) -> tuple[bool | None, str | None]:
    """Read the latest Antigravity auth state from local CLI logs (no login/keyring access).

    None means the logs do not say.
    """
    for log_path in _agy_log_candidates(home):
        last_event: tuple[bool, str | None] | None = None
        try:
            handle = log_path.open(encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                if _AGY_LOGOUT_RE.search(line):
                    last_event = (False, None)
                    continue
                match = _AGY_AUTH_RE.search(line)
                if match:
                    masked = _mask_email(match.group(1))
                    if masked:
                        last_event = (True, masked)
        if last_event is not None:
            return last_event
    return None, None


def _parse_iso_timestamp(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _read_agy_conversations(home: Path, *, now: float | None = None) -> dict[str, int]:
    """Count Antigravity CLI conversations (last 7 days and total) from local SQLite/files."""
    cutoff = (time.time() if now is None else now) - _AGY_RECENT_WINDOW_SECONDS
    db_path = home / "conversation_summaries.db"
    if db_path.is_file():
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=1.0)
            cols = {row[1] for row in con.execute("PRAGMA table_info(conversation_summaries)")}
            if "last_modified_time" in cols:
                if "app_data_dir" in cols:
                    rows = con.execute(
                        "SELECT last_modified_time FROM conversation_summaries "
                        "WHERE app_data_dir = 'antigravity-cli' OR app_data_dir = '' OR app_data_dir IS NULL"
                    ).fetchall()
                else:
                    rows = con.execute(
                        "SELECT last_modified_time FROM conversation_summaries"
                    ).fetchall()
                total = len(rows)
                recent = 0
                for (ts_raw,) in rows:
                    ts = _parse_iso_timestamp(ts_raw)
                    if ts is not None and ts >= cutoff:
                        recent += 1
                return {"recent7d": recent, "total": total}
        except (OSError, sqlite3.Error):
            pass
        finally:
            if con is not None:
                con.close()

    conv_dir = home / "conversations"
    if not conv_dir.is_dir():
        return {"recent7d": 0, "total": 0}
    total = 0
    recent = 0
    for path in conv_dir.glob("*.db"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        total += 1
        if mtime >= cutoff:
            recent += 1
    return {"recent7d": recent, "total": total}


def read_antigravity_usage(
    *,
    timeout: float = AGY_QUERY_TIMEOUT_SECONDS,
    max_age: float = AGY_CACHE_TTL_SECONDS,
    allow_probe: bool = True,
    now: float | None = None,
) -> dict | None:
    """Read Antigravity CLI account, recent conversations, and cached/PTY ``/usage`` quota.

    When ``agy`` is installed and signed in, reads quota from a local cache (TTL
    10 minutes by default) or opens ``agy`` in a PTY to read its ``/usage`` panel
    via ``pyte``. If ``pyte`` is not installed or the probe fails, falls back
    cleanly to local account/conversation info with ``quota: None``.
    """
    binary = _find_agy_binary()
    if binary is None:
        return None
    current_now = time.time() if now is None else now
    home = _agy_home()
    logged_in, account = _read_agy_auth(home)
    conversations = _read_agy_conversations(home, now=current_now)

    quota: dict | None = None
    reason: str | None = None
    signed_out = logged_in is False
    logged_in = bool(logged_in)
    cached = None if signed_out else _read_agy_cache(account, now=current_now, max_age=max_age)
    if cached is not None:
        quota = {
            "fetchedAt": cached["fetchedAt"],
            "plan": cached.get("plan"),
            "groups": cached["groups"],
        }
        if not account and cached.get("account"):
            account = cached["account"]
            logged_in = True
    elif not logged_in:
        reason = "not signed in"
    elif not allow_probe:
        reason = "cache expired"
    else:
        probed, probe_err = _probe_antigravity_quota(binary, timeout=timeout, now=current_now)
        if probed is not None:
            if not probed.get("account") and account:
                probed["account"] = account
            elif probed.get("account"):
                account = probed["account"]
            _write_agy_cache(probed)
            quota = {
                "fetchedAt": probed["fetchedAt"],
                "plan": probed.get("plan"),
                "groups": probed["groups"],
            }
        else:
            reason = probe_err or "probe failed"

    return {
        "status": "ok",
        "loggedIn": logged_in,
        "account": account,
        "plan": quota.get("plan") if quota else None,
        "conversations": conversations,
        "quota": quota,
        "reason": reason,
    }


# BytePlus Coding Plan labels in ``arkcli`` output -> the Codex-style window keys
# the display helpers already understand (session = 5h, weekly = 7d).
_BYTEPLUS_PERIOD_KEYS = (("session", "primary"), ("weekly", "secondary"), ("monthly", "monthly"))


def _byteplus_cache_path() -> Path:
    configured = os.environ.get("ASWAP_BYTEPLUS_CACHE")
    if configured:
        return Path(configured)
    return paths.get_backup_root() / "cache" / "byteplus_usage.json"


def _arkcli_output(binary: str, args: list[str], timeout: float) -> tuple[int, bytes]:
    """Run one read-only ``arkcli`` command and return ``(returncode, stdout)``."""
    with _agent_process([binary, *args]) as process:
        output, _ = process.communicate(timeout=timeout)
        returncode = process.returncode
    if len(output) > MAX_RESPONSE_BYTES:
        raise ValueError("response too large")
    return returncode, output


def _byteplus_logged_out(binary: str, timeout: float) -> bool:
    """Whether ``arkcli auth status`` reports ``logged_in: false`` (best effort)."""
    try:
        returncode, output = _arkcli_output(binary, ["auth", "status", "--format", "json"], timeout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    if returncode:
        return False
    try:
        status = json.loads(output)
    except ValueError:
        return False
    return isinstance(status, dict) and status.get("logged_in") is False


BYTEPLUS_LOGIN_HINT = "arkcli auth login"
BYTEPLUS_SIGN_IN_EXPIRED = f"sign-in expired — run {BYTEPLUS_LOGIN_HINT}"


def _byteplus_needs_login(output: bytes) -> bool:
    """Whether a failed ``arkcli`` call says its SSO session must be renewed.

    arkcli 1.0.73 exits 1 with ``{"ok": false, "error": {"message": "... STS
    refresh failed ... please run `arkcli auth login` ..."}}`` once the SSO
    refresh token is invalid, and ``auth status`` fails the same way instead
    of reporting ``logged_in: false``.
    """
    try:
        payload = json.loads(output)
    except ValueError:
        return False
    error = payload.get("error") if isinstance(payload, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    return isinstance(message, str) and BYTEPLUS_LOGIN_HINT in message


def _byteplus_window(period: dict) -> dict:
    """One ``periods[]`` entry as a codex-shaped window; reset_at stays tz-aware."""
    if not isinstance(period, dict):
        raise ValueError("malformed period")
    resets_at = None
    reset_raw = period.get("reset_at")
    if reset_raw is not None:
        resets_at = _parse_iso_timestamp(reset_raw)
        if resets_at is None:
            raise ValueError("malformed reset_at")
    return _window({"usedPercent": period.get("percent"), "resetsAt": resets_at})


def _byteplus_reading(payload: object) -> dict:
    """Pick the coding-plan item out of ``arkcli usage plan --format json``."""
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ValueError("no items in response")
    plan = next(
        (item for item in payload["items"]
         if isinstance(item, dict) and item.get("product") == "coding-plan"),
        None,
    )
    if plan is None:
        raise ValueError("no coding-plan subscription")
    if plan.get("subscribed") is False:
        return _unavailable("not subscribed")
    reading: dict = {"status": "ok", "subscribed": True}
    for label, key in _BYTEPLUS_PERIOD_KEYS:
        period = next(
            (entry for entry in plan.get("periods") or []
             if isinstance(entry, dict) and entry.get("label") == label),
            None,
        )
        if period is not None:
            reading[key] = _byteplus_window(period)
    if reading.get("primary") is None and reading.get("secondary") is None:
        raise ValueError("no usage windows")
    return reading


def read_byteplus_usage(
    *,
    timeout: float = QUERY_TIMEOUT_SECONDS,
    max_age: float = BYTEPLUS_CACHE_TTL_SECONDS,
) -> dict | None:
    """Read BytePlus Coding Plan usage via ``arkcli`` (read-only, cached ~5 min).

    Returns ``None`` when ``arkcli`` is not installed so the row is omitted.
    A missing login, a timeout, and a malformed response read as
    ``unavailable``; only successful readings are cached, so signing in again
    is reflected on the next poll instead of after the TTL.
    """
    binary = shutil.which(os.environ.get("ASWAP_ARKCLI_BIN", "arkcli"))
    if binary is None:
        return None
    cached = read_cache(_byteplus_cache_path(), max_age, default=None)
    if isinstance(cached, dict) and cached.get("status") == "ok":
        return cached
    try:
        returncode, output = _arkcli_output(binary, ["usage", "plan", "--format", "json"], timeout)
        if returncode:
            if _byteplus_needs_login(output):
                return _unavailable(BYTEPLUS_SIGN_IN_EXPIRED)
            if _byteplus_logged_out(binary, timeout):
                return _unavailable("not signed in")
            return _unavailable(f"exit code {returncode}")
        reading = _byteplus_reading(json.loads(output))
    except subprocess.TimeoutExpired:
        return _unavailable("timed out")
    except (OSError, ValueError) as exc:
        return _unavailable(f"query failed: {type(exc).__name__}: {exc}")
    if reading.get("status") == "ok":
        with suppress(OSError):
            write_cache(_byteplus_cache_path(), reading)
    return reading


def read_other_agents(
    *,
    agy_max_age: float = AGY_CACHE_TTL_SECONDS,
    allow_agy_probe: bool = True,
    include_antigravity: bool = True,
    include_devin: bool = True,
    force_devin: bool = False,
) -> dict:
    def safely_read(reader):
        try:
            return reader()
        except Exception as exc:
            # Optional usage must never prevent listing the Claude accounts.
            return _unavailable(f"query failed: {type(exc).__name__}")

    # All deadlines start together.
    with ThreadPoolExecutor(max_workers=4) as executor:
        codex_query = executor.submit(safely_read, read_codex_usage)
        muse_query = executor.submit(safely_read, read_muse_usage)
        agy_query = executor.submit(
            safely_read,
            lambda: read_antigravity_usage(max_age=agy_max_age, allow_probe=allow_agy_probe),
        ) if include_antigravity else None
        byteplus_query = executor.submit(safely_read, read_byteplus_usage)
        agents = {"codex": codex_query.result()}
        muse = muse_query.result()
        antigravity = agy_query.result() if agy_query is not None else None
        byteplus = byteplus_query.result()
    if muse is not None:
        agents["muse"] = muse
    if antigravity is not None:
        agents["antigravity"] = antigravity
    if byteplus is not None:
        agents["byteplus"] = byteplus
    if include_devin:
        from claude_swap.devin_usage import read_devin_usage
        devin = safely_read(lambda: read_devin_usage(force=force_devin))
        if devin is not None:
            agents["devin"] = devin
    return agents


def _single_line(value: object) -> str:
    # Avoid control characters from external programs affecting terminal output.
    return "".join(c if c.isprintable() else " " for c in str(value))


def _tokens(n: int) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1_000_000 else f"{n / 1e3:.0f}K" if n >= 1_000 else str(n)


def _credits_text(balance: object) -> str:
    """Round a credit balance for display (``60217.6045`` -> ``60,218``); keep odd values as-is."""
    try:
        return f"{round(float(balance)):,}"
    except (TypeError, ValueError):
        return _single_line(balance)


AGENT_LABELS = {
    "codex": "Codex", "muse": "Muse", "antigravity": "Antigravity", "byteplus": "BytePlus",
    "devin": "Devin",
}


def _agy_window_used_pct(window: dict | None) -> float | None:
    if not isinstance(window, dict):
        return None
    if _number(window.get("usedPercent")):
        return float(window["usedPercent"])
    if _number(window.get("remainingPercent")):
        return max(0.0, min(100.0, 100.0 - float(window["remainingPercent"])))
    return None


def _agy_window_detail(label: str, window: dict, now: float, tz=None) -> str:
    used = _agy_window_used_pct(window)
    used_text = f"{used:.0f}%" if used is not None else "n/a"
    rem = window.get("remainingPercent")
    extra_parts: list[str] = []
    if _number(rem):
        extra_parts.append(f"{float(rem):.0f}% left")
    resets_at = window.get("resetsAt")
    countdown = None
    clock = None
    if _number(resets_at):
        remaining_s = int(float(resets_at) - now)
        countdown = _format_reset_countdown(remaining_s)
        clock = _format_reset_clock(float(resets_at), now, tz=tz)
    elif _number(window.get("resetsInSeconds")):
        countdown = _format_reset_countdown(int(window["resetsInSeconds"]))
    elif isinstance(window.get("resetsIn"), str) and window["resetsIn"].strip():
        countdown = _single_line(window["resetsIn"]).strip()
    if countdown and clock:
        extra_parts.append(f"resets {countdown}, {clock}")
    elif countdown:
        extra_parts.append(f"resets {countdown}")
    if extra_parts:
        return f"{label} {used_text} ({' · '.join(extra_parts)})"
    return f"{label} {used_text}"


def _headline_window(segment: str, window: dict, now: float) -> str:
    """``segment`` plus the time left until ``window`` resets, as Claude rows show it."""
    resets_at = window.get("resetsAt")
    if not _number(resets_at):
        return segment
    countdown = _format_reset_countdown(int(float(resets_at) - now))
    return f"{segment} ({countdown})" if countdown else segment


def agent_menu_rows(
    name: str,
    reading: dict,
    *,
    now: float | None = None,
    tz=None,
) -> tuple[str, list[str]]:
    """Short headline for one agent plus detail lines (menu bar submenu / CLI)."""
    if reading["status"] != "ok":
        return f"unavailable ({_single_line(reading['reason'])})", []
    if name == "codex":
        current_now = time.time() if now is None else now
        headline_parts = []
        window_details = []
        knows_lengths = any(
            isinstance(reading[key], dict) and "windowMinutes" in reading[key]
            for key in ("primary", "secondary")
        )
        for key, fallback in (("primary", "5h"), ("secondary", "weekly")):
            window = reading[key]
            if window is None:
                if not knows_lengths:
                    headline_parts.append(f"{fallback} n/a")
                continue
            label = _codex_window_label(window, fallback)
            headline_parts.append(_headline_window(f"{label} {window['usedPercent']:g}%", window, current_now))
            window_details.append(_agy_window_detail(label, window, current_now, tz=tz))

        credits = reading["credits"]
        balance = credits["balance"]
        if balance is None:
            balance = "none" if credits["hasCredits"] is False else "n/a"
        details = [*window_details, f"Credits {_credits_text(balance)}"]
        if reading.get("planType"):
            details.append(f"Plan {_single_line(reading['planType'])}")
        return " · ".join(headline_parts), details
    if name in ("byteplus", "devin"):
        current_now = time.time() if now is None else now
        headline_parts: list[str] = []
        details: list[str] = []
        windows = (
            (("daily", "daily"), ("weekly", "weekly")) if name == "devin"
            else (("primary", "5h"), ("secondary", "weekly"), ("monthly", "monthly"))
        )
        for key, label in windows:
            window = reading.get(key)
            used = _agy_window_used_pct(window)
            if used is None:
                continue
            headline_parts.append(_headline_window(f"{label} {used:.0f}%", window, current_now))
            if isinstance(window, dict):
                details.append(_agy_window_detail(label, window, current_now, tz=tz))
        if not headline_parts:
            return "no usage windows", []
        return " · ".join(headline_parts), details
    if name == "antigravity":
        current_now = time.time() if now is None else now
        convs = reading.get("conversations") or {}
        recent = int(convs.get("recent7d") or 0)
        total = int(convs.get("total") or 0)
        quota = reading.get("quota")
        if isinstance(quota, dict) and quota.get("groups"):
            plan = reading.get("plan") or quota.get("plan")
            short_plan = _short_plan_name(plan)
            headline_parts: list[str] = []
            if short_plan:
                headline_parts.append(short_plan)
            details: list[str] = []
            for group in quota["groups"]:
                if not isinstance(group, dict):
                    continue
                glabel = _single_line(group.get("label") or group.get("id") or "Models")
                five = group.get("fiveHour")
                week = group.get("weekly")
                five_used = _agy_window_used_pct(five)
                week_used = _agy_window_used_pct(week)
                g_headline: list[str] = []
                if five_used is not None:
                    g_headline.append(f"5h {five_used:.0f}%")
                if week_used is not None:
                    g_headline.append(f"7d {week_used:.0f}%")
                # Show primary groups (Gemini, Claude/GPT) in headline; include Argon when used or sole group.
                gid = group.get("id")
                include_in_headline = gid != "argon" or (week_used is not None and week_used >= 0.5) or len(quota["groups"]) == 1
                if g_headline and include_in_headline:
                    headline_parts.append(f"{glabel} {' · '.join(g_headline)}")
                g_details: list[str] = []
                if isinstance(five, dict):
                    g_details.append(_agy_window_detail("5h", five, current_now, tz=tz))
                if isinstance(week, dict):
                    g_details.append(_agy_window_detail("7d", week, current_now, tz=tz))
                if g_details:
                    details.append(f"{glabel} · {' · '.join(g_details)}")
            meta_parts: list[str] = []
            if reading.get("account"):
                meta_parts.append(f"Account {_single_line(reading['account'])}")
            if plan:
                meta_parts.append(_single_line(plan))
            meta_parts.append(f"{recent} recent (7d) · {total} total")
            details.append(" · ".join(meta_parts))
            return " · ".join(headline_parts), details

        parts = []
        if reading.get("loggedIn"):
            if reading.get("account"):
                parts.append(_single_line(reading["account"]))
            parts.append("signed in")
        else:
            parts.append("not signed in")
        parts.append(f"{recent} recent (7d)")
        reason = _single_line(reading.get("reason") or "unavailable")
        details = [
            f"Conversations {recent} in 7d · {total} total",
            f"Quota unavailable ({reason})",
        ]
        return " · ".join(parts), details
    if reading["allowance"] is None:
        reason = _single_line(reading.get("reason") or "")
        restated = reason.replace("_", " ").lower() in ("", "no allowance", "unknown", "none")
        allowance = "no plan allowance" if restated else f"no plan allowance ({reason})"
        today = reading.get("today")
        if not today:
            return allowance, []
        cost = f"~${today['cost']:.2f}" + ("" if today["priced"] else "+")
        return f"today {today['requests']} req · {cost}", [
            f"Input {_tokens(today['input'])} (cached {_tokens(today['cached'])}) · output {_tokens(today['output'])}",
            "Cost is estimated from local session logs and catalog prices",
            allowance[0].upper() + allowance[1:],
        ]
    summary = " · ".join(
        f"{_single_line(key)}:{_single_line(json.dumps(value, ensure_ascii=False))}"
        for key, value in reading["allowance"].items()
    ) or "allowance details empty"
    return summary, []


def format_other_agents(agents: dict) -> list[str]:
    """One line per agent: ``Label · headline · details``."""
    lines = []
    for name, reading in agents.items():
        headline, details = agent_menu_rows(name, reading)
        if name == "codex":
            details = [d for d in details if d.startswith("Credits")]
        elif name == "muse":
            details = [d for d in details if not d.startswith("Cost is")]
        elif name == "antigravity":
            if isinstance(reading.get("quota"), dict) and reading["quota"].get("groups"):
                details = []
            else:
                details = [d for d in details if not d.startswith("Conversations ")]
        elif name in ("byteplus", "devin"):
            details = []  # the headline already carries each window and its reset
        lines.append(" · ".join([AGENT_LABELS.get(name, name), headline, *details]))
    return lines
