"""macOS menu bar app for claude-swap (``cswap menubar``).

A thin GUI shell over ``ClaudeAccountSwitcher`` and the core auto-switch engine
(``claude_swap.autoswitch``) — it never re-implements account, usage, or
auto-switch logic. Usage for display comes from ``switcher.accounts_snapshot()``
(backed by the shared usage store); auto-switching, when enabled, runs the same
``AutoSwitchEngine`` the CLI's ``cswap auto`` drives, sharing
``autoswitch_state.json`` and the ``autoswitch.*`` settings. The menu bar keeps
only its own display preferences.

Built on ``rumps`` (an optional extra, macOS only). The pure helpers below
(settings, formatting, log parsing) are import-safe without rumps so they can be
unit-tested in CI; ``rumps`` is imported lazily inside the app glue.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import plistlib
import re
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from claude_swap import pace, paths
from claude_swap.exceptions import ClaudeSwitchError, CredentialReadError
from claude_swap.printer import warning
from claude_swap.switcher import SENTINEL_NOTES
from claude_swap.update_check import FORK_INSTALL_URL

MENUBAR_PACKAGE = f"agent-swap[menubar] @ {FORK_INSTALL_URL}"

ICON = "⇄"
REFRESH_CHOICES: tuple[int, ...] = (30, 60, 300)
AUTO_THRESHOLD_CHOICES: tuple[int, ...] = (80, 90, 95, 98, 99)

STRATEGY_LABELS: dict[str, str] = {
    "best": "Most room left (best)",
    "weekly-first": "At the line, onto the soonest reset (weekly-first)",
    "consume-first": "Soonest weekly reset first (consume-first)",
    "priority-consume-first": "Your tiers, then soonest reset (priority-consume-first)",
}


# A stuck switch must not make the app impossible to quit.
QUIT_WAIT_LIMIT_S = 60.0
# An idle auto-switch engine ends within a moment; that wait needs no notice.
QUIT_NOTICE_AFTER_S = 1.0


def threshold_choices(current: float | None) -> list[float]:
    """The menu's switch-at lines, with the configured one always among them."""
    choices = set(AUTO_THRESHOLD_CHOICES)
    if current:
        choices.add(int(current) if float(current).is_integer() else float(current))
    return sorted(choices)
TITLE_PCT_CHOICES: tuple[str, ...] = ("off", "5h", "7d", "both")
SWITCH_HISTORY_LIMIT = 10
UNEXPLAINED_ERROR = "unexplained"
UNEXPLAINED_ERRORS_TO_TELL = 3
NOTIFICATION_BUNDLE_ID = "com.claude-swap.menubar"




# Logos come from apps already installed on this Mac (never bundled, never downloaded):
# Claude accounts -> Claude.app, Codex -> ChatGPT.app, Antigravity -> Antigravity.app.
# Missing app = no icon.
AGENT_ICON_APPS = {
    "claude": "/Applications/Claude.app",
    "codex": "/Applications/ChatGPT.app",
    "antigravity": "/Applications/Antigravity.app",
}
# Clicking an agent line opens where that agent's usage/billing is shown.
# Agents without a desktop app here: the maker's site icon, fetched once into the cache
# (dev.meta.ai allows it in robots.txt — checked 2026-11-04; byteplus.com/favicon.ico is an
# empty 204, so BytePlus uses the favicon its homepage links from its CDN — checked 2026-12-01).
AGENT_ICON_URLS = {
    "muse": "https://dev.meta.ai/favicon.ico",
    "byteplus": "https://sf-bpcms.bytepluscdn.com/obj/byteplus-public-aiso/portal/assets/favicon.png",
    "devin": "https://devin.ai/favicon.ico",
}
AGENT_USAGE_URLS = {
    "claude": "https://claude.ai/settings/usage",
    "codex": "https://chatgpt.com/codex/settings/usage",
    "muse": "https://dev.meta.ai/",
    "antigravity": "https://antigravity.google/docs/cli/commands/usage",
    "byteplus": "https://console.byteplus.com/ark/region:ark+ap-southeast-1/subscription/coding-plan",
    "devin": "https://app.devin.ai/settings/usage",
}


def agent_icon_path(name: str, cache_dir: Path | None = None) -> str | None:
    """PNG of an installed app's icon for menu items, cached; None when unavailable."""
    cache_dir = cache_dir or (paths.get_backup_root() / "cache" / "icons")
    out = cache_dir / f"{name}.png"
    if out.exists():
        return str(out)
    app = AGENT_ICON_APPS.get(name)
    if not app or not Path(app).is_dir():
        return _download_icon(name, out)
    try:
        info = plistlib.loads((Path(app) / "Contents" / "Info.plist").read_bytes())
        icon = info.get("CFBundleIconFile") or "AppIcon"
        icns = Path(app) / "Contents" / "Resources" / (icon if icon.endswith(".icns") else icon + ".icns")
        if not icns.exists():
            return None
        cache_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["/usr/bin/sips", "-s", "format", "png", "-Z", "32", str(icns), "--out", str(out)],
                       check=True, capture_output=True, timeout=10)
        return str(out) if out.exists() else None
    except Exception:
        return None


def _download_icon(name: str, out: Path) -> str | None:
    url = AGENT_ICON_URLS.get(name)
    if not url:
        return None
    try:
        import urllib.request
        request = urllib.request.Request(url, headers={"User-Agent": "agent-swap"})
        with urllib.request.urlopen(request, timeout=5) as response:
            data = response.read(512_000)
        out.parent.mkdir(parents=True, exist_ok=True)
        raw = out.with_suffix(".ico")
        raw.write_bytes(data)
        subprocess.run(["/usr/bin/sips", "-s", "format", "png", "-Z", "32", str(raw), "--out", str(out)],
                       check=True, capture_output=True, timeout=10)
        raw.unlink(missing_ok=True)
        return str(out) if out.exists() else None
    except Exception:
        return None


# Terminal commands per agent. Codex and Muse keep one login each, so "sign in"
# replaces that agent's current login; agent-swap only reads their usage.
# Antigravity is read-only here (no non-interactive login/switch command).
AGENT_LOGIN_COMMANDS = {"codex": "codex login", "muse": "muse login"}
AGENT_STATUS_COMMANDS = {
    "codex": ("Login status", "codex login status"),
    "muse": ("Usage details", "muse usage"),
    "antigravity": ("List models", "agy models"),
    "byteplus": ("Usage details", "arkcli usage plan"),
    "devin": ("Open Devin", "devin"),
}


class CodexAccountRow(NamedTuple):
    label: str
    is_live: bool
    target: str
    account_key: tuple[str, str]


def codex_account_rows(
    usage_by_number: dict[int, dict] | None = None, now: float | None = None,
) -> list[CodexAccountRow]:
    """Saved Codex logins, shown like Claude's rows."""
    from claude_swap import codex_accounts
    try:
        codex_accounts.capture_live()
        live = codex_accounts.live_identity()
        slots = codex_accounts.list_slots()
    except (OSError, codex_accounts.CodexAccountError):
        return []
    readings = codex_accounts.readings_of(slots, usage_by_number or {})
    rows = []
    for slot in slots:
        is_live = live is not None and live.key == slot.identity.key
        plan = slot.identity.plan or "unknown plan"
        label = f"{slot.number}  {slot.identity.email}  ({plan})"
        usage_text = codex_accounts.format_usage(
            readings.get(slot.number), time.time() if now is None else now, live=is_live)
        if usage_text:
            label = f"{label}  {usage_text}"
        rows.append(CodexAccountRow(label, is_live, str(slot.number), slot.identity.key))
    return rows


def open_in_terminal(command: str) -> None:
    """Run a fixed agent command in a new Terminal window (login needs a browser/TTY)."""
    script = f'tell application "Terminal"\nactivate\ndo script "{command}"\nend tell'
    subprocess.Popen(["/usr/bin/osascript", "-e", script])


def open_url(url: str) -> None:
    subprocess.Popen(["/usr/bin/open", url])


def agent_of_line(line: str) -> str | None:
    if line.startswith(("Codex", "ChatGPT Codex")):
        return "codex"
    if line.startswith("Muse"):
        return "muse"
    if line.startswith("Antigravity"):
        return "antigravity"
    if line.startswith("BytePlus"):
        return "byteplus"
    if line.startswith("Devin"):
        return "devin"
    return None

# Codex/Muse/Antigravity/BytePlus usage refresh cadence for the menu bar (seconds).
OTHER_AGENTS_INTERVAL = 300
# Antigravity spawns `agy` in a PTY to read `/usage` — refresh at most every 10 minutes.
ANTIGRAVITY_INTERVAL = 600

def ensure_notification_identity(
    executable: Path | None = None,
    *,
    platform: str = sys.platform,
) -> Path | None:
    """Ensure rumps can resolve a bundle identifier for notifications.

    Fallback for runs outside the wrapper bundle (``claude_swap.app_bundle``),
    whose Info.plist already carries the identifier: a bare command-line
    interpreter has no app bundle, so rumps looks for an ``Info.plist`` beside
    it. uv/pipx reinstalls can recreate that environment; repair the tiny
    plist on every launch when needed.
    """
    if platform != "darwin":
        return None
    path = (executable or Path(sys.executable)).parent / "Info.plist"
    data: dict = {}
    try:
        if path.exists():
            try:
                loaded = plistlib.loads(path.read_bytes())
            except Exception:
                loaded = None  # unreadable/corrupt — rebuild from scratch
            if isinstance(loaded, dict):
                data = loaded
        changed = False
        if not data.get("CFBundleIdentifier"):
            data["CFBundleIdentifier"] = NOTIFICATION_BUNDLE_ID
            changed = True
        if not data.get("CFBundleName"):
            data["CFBundleName"] = "claude-swap"
            changed = True
        if changed or not path.exists():
            # atomic: an interrupted write must not leave a half-written plist
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(plistlib.dumps(data))
            os.replace(tmp, path)
    except (OSError, plistlib.InvalidFileException, ValueError) as exc:
        logging.getLogger("claude-swap").warning(
            "Could not prepare menu-bar notification identity: %s", exc
        )
        return None
    return path


@dataclass
class MenuBarSettings:
    """User-configurable menu bar display behavior, persisted as JSON.

    Only display preferences and the auto-switch on/off toggle live here.
    Auto-switch *policy* (threshold, cooldown, hysteresis, …) is core config,
    read/written through ``claude_swap.settings`` (the ``autoswitch.*`` keys),
    so the CLI and the menu bar share one source of truth.
    """

    show_account_name: bool = True
    title_pct: str = "both"  # one of TITLE_PCT_CHOICES
    title_scoped: bool = False  # append per-model weekly limits (e.g. Fable) to the title
    refresh_interval: int = 60
    auto_switch_enabled: bool = False
    codex_auto_switch_enabled: bool = False
    show_codex: bool = True  # Codex usage row in the menu
    show_muse: bool = True  # Muse usage row in the menu
    show_antigravity: bool = True  # Antigravity status row in the menu; off also stops opening agy
    show_byteplus: bool = True  # BytePlus Coding Plan usage row in the menu
    show_devin: bool = True  # Devin usage row in the menu; off also stops opening devin

    @classmethod
    def load(cls, path: Path) -> "MenuBarSettings":
        """Load settings, falling back to defaults on any problem.

        Unknown keys are ignored; a value whose type doesn't match the field
        default is dropped (that field keeps its default). A missing or
        unparseable file yields all-defaults.
        """
        defaults = cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return defaults
        if not isinstance(raw, dict):
            return defaults
        kwargs = {}
        for f in fields(cls):
            if f.name in raw and isinstance(raw[f.name], type(getattr(defaults, f.name))):
                kwargs[f.name] = raw[f.name]
        return cls(**kwargs)

    def save(self, path: Path) -> None:
        """Write settings as pretty JSON, creating parent directories."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")


# ---- pure display helpers (operate on the usage-window dict shape produced by
# ---- oauth.build_usage_result / stored in UsageEntry.last_good) --------------

def tightest_pct(usage: dict | str | None) -> float | None:
    """Highest 5h/7d utilization percentage, or None if unknown.

    Surfaces the binding window's utilization for display. Spend is excluded —
    it isn't a rate-limit window.
    """
    if not isinstance(usage, dict):
        return None
    pcts = [
        window["pct"]
        for window in (usage.get("five_hour"), usage.get("seven_day"))
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float))
    ]
    return max(pcts) if pcts else None


def _window_pct(usage: dict | str | None, key: str) -> float | None:
    """Utilization pct for a usage window (``five_hour``/``seven_day``), or None."""
    if isinstance(usage, dict):
        window = usage.get(key)
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)):
            return float(window["pct"])
    return None


def _resets_at_ts(window: dict | str | None) -> float:
    """POSIX timestamp of a usage window's ``resets_at``; inf if missing/bad."""
    if isinstance(window, dict):
        ra = window.get("resets_at")
        if isinstance(ra, str):
            try:
                return datetime.fromisoformat(ra).timestamp()
            except ValueError:
                pass
    return float("inf")


def _live_countdown(window: dict | str | None, now: float) -> str | None:
    """Time until a usage window resets, computed live from ``resets_at``.

    The cached usage dict's ``countdown`` string is frozen at fetch time, so a
    stale (e.g. last-known-good) entry would show a wrong remaining time. Deriving
    it from the absolute ``resets_at`` keeps it correct between/without refetches.
    Returns ``None`` when there's no ``resets_at`` or it has already passed.
    """
    ts = _resets_at_ts(window)
    if ts == float("inf"):
        return None
    remaining = int(ts - now)
    if remaining <= 0:
        return None
    days, rem = divmod(remaining, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


_WEEKLY_PERIOD_S = 7 * 86400  # weekly limits reset on a fixed 7-day cadence


def _rolled_weekly_window(window: dict | None, now: float) -> dict | None:
    """A weekly window with a passed reset advanced to its next 7-day boundary.

    Weekly limits reset on a fixed weekly cadence, so once the stored
    ``resets_at`` is in the past we know the window rolled over — the stored pct
    belongs to a window that no longer exists. Return a copy reflecting the reset
    state (``pct`` 0, ``resets_at`` advanced to the next future boundary) so the
    menu bar shows the reset from the static schedule alone, without waiting to
    spend tokens on a fresh fetch. Missing/future/unparseable windows are
    returned unchanged.
    """
    if not isinstance(window, dict):
        return window
    ts = _resets_at_ts(window)
    if ts == float("inf") or ts > now:
        return window
    missed = int((now - ts) // _WEEKLY_PERIOD_S) + 1
    new_ts = ts + missed * _WEEKLY_PERIOD_S
    rolled = dict(window)
    rolled["pct"] = 0.0
    rolled["resets_at"] = datetime.fromtimestamp(new_ts, tz=timezone.utc).isoformat()
    rolled.pop("countdown", None)  # recomputed live from the rolled resets_at
    rolled.pop("clock", None)
    return rolled


def usage_summary(
    usage: dict | str | None, now: float | None = None, fetched_at: float | None = None
) -> str:
    """One-line usage summary for an account row (reset countdown computed live).

    ``fetched_at`` is the underlying measurement's fetch time (may be older
    than ``now`` when serving last-good data) — used only to flag a weekly
    window that's meaningfully ahead of pace (issue #125), never the 5h one.
    """
    if isinstance(usage, str):
        return usage
    if usage is None:
        return "usage unavailable"
    if now is None:
        now = time.time()
    parts: list[str] = []
    rejected = usage.get("rejected")
    if isinstance(rejected, dict):
        # A refused setup-token probe leads the row: the account is at its
        # limit until the refusal ends, however low the windows below read.
        seg = "at limit (!)"
        countdown = _live_countdown(rejected, now)
        if countdown:
            seg += f" ({countdown})"
        parts.append(seg)
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        window = usage.get(key)
        pace_result = None
        if key == "seven_day":
            window = _rolled_weekly_window(window, now)  # reflect a passed weekly reset
            # Pace against the rolled window, not the raw one: a stale window
            # rolled to 0% has no current-cycle data to compare against, so
            # its (correctly zeroed) pct naturally never reads as "ahead" —
            # computing pace pre-roll would otherwise pair last cycle's high
            # pct with this cycle's freshly-reset 0% display.
            pace_result = pace.compute_pace(window, fetched_at=fetched_at)
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)):
            seg = f"{label} {window['pct']:.0f}%"
            if key == "seven_day" and pace_result and pace_result.ahead:
                seg += " (ahead)"
            countdown = _live_countdown(window, now)
            if countdown:
                seg += f" ({countdown})"  # time until this window resets
            parts.append(seg)
    # Per-model weekly limits (e.g. Fable), from the usage API's ``limits`` array.
    for window in usage.get("scoped") or []:
        window = _rolled_weekly_window(window, now)  # weekly cadence, same roll-forward
        pace_result = pace.compute_pace(window, fetched_at=fetched_at)  # against the rolled window, see above
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)) and window.get("name"):
            seg = f"{window['name']} {window['pct']:.0f}%"
            if window["pct"] >= 100:
                seg += " (!)"  # maxed model — the usual reason to switch
            elif pace_result and pace_result.ahead:
                seg += " (ahead)"
            countdown = _live_countdown(window, now)
            if countdown:
                seg += f" ({countdown})"
            parts.append(seg)
    spend = usage.get("spend")
    if isinstance(spend, dict) and isinstance(spend.get("pct"), (int, float)):
        parts.append(f"$ {spend['pct']:.0f}%")
    return " · ".join(parts) if parts else "usage unavailable"


def format_account_label(
    num,
    email: str,
    usage: dict | str | None,
    now: float | None = None,
    alias: str | None = None,
    disabled: bool = False,
    fetched_at: float | None = None,
) -> str:
    """Build one account row's menu label."""
    label = f"{alias}  ({email})" if alias else email
    marker = "  (disabled)" if disabled else ""
    return f"{num}  {label}{marker}  {usage_summary(usage, now, fetched_at)}"


def _local_part(email: str, limit: int = 12) -> str:
    """Email text before '@', truncated with a trailing '*' marker."""
    local = email.split("@", 1)[0]
    if len(local) > limit:
        return local[: limit - 1] + "*"
    return local


def format_title(
    active_email: str | None,
    active_usage: dict | str | None,
    settings: MenuBarSettings,
    now: float | None = None,
    alias: str | None = None,
) -> str:
    """Build the menu-bar title from the active account and settings."""
    if active_email is None:
        return ICON
    if now is None:
        now = time.time()
    segments: list[str] = []
    if settings.show_account_name:
        segments.append(alias if alias else _local_part(active_email))
    if isinstance(active_usage, dict) and isinstance(active_usage.get("rejected"), dict):
        segments.append("at limit")
    if settings.title_pct in ("5h", "both"):
        p = _window_pct(active_usage, "five_hour")
        if p is not None:
            segments.append(f"{p:.0f}%")
    if settings.title_pct in ("7d", "both"):
        seven = active_usage.get("seven_day") if isinstance(active_usage, dict) else None
        seven = _rolled_weekly_window(seven, now)  # reflect a passed weekly reset
        p = seven["pct"] if isinstance(seven, dict) and isinstance(seven.get("pct"), (int, float)) else None
        if p is not None:
            segments.append(f"{p:.0f}%")
    if settings.title_scoped and isinstance(active_usage, dict):
        # Per-model weekly limits (e.g. Fable), same shape/roll-forward as the
        # dropdown rows; named so multiple scoped models stay distinguishable.
        for window in active_usage.get("scoped") or []:
            window = _rolled_weekly_window(window, now)
            if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)) and window.get("name"):
                segments.append(f"{window['name']} {window['pct']:.0f}%")
    if not segments:
        return ICON
    return f"{ICON} " + " · ".join(segments)


SWITCH_REASONS = {
    "proactive": "the last one reached its switch line",
    "at-limit": "the last one hit its limit",
    "failover": "the last one's usage could not be read",
    "consume-first": "its weekly quota resets sooner",
    "priority": "it is in a higher priority tier",
}


def switch_notification(trigger: str, to_ref: dict | None, aliases: dict[str, str]) -> str:
    """Body of the auto-switch notification: where it went and why, in words."""
    reason = SWITCH_REASONS.get(trigger, trigger)
    if not to_ref:
        return f"Switched — {reason}."
    num = str(to_ref.get("number"))
    name = aliases.get(num) or to_ref.get("email") or "?"
    return f"Now on {num} {name} — {reason}."


def format_usage_log(email: str, usage: dict | str | None) -> str | None:
    """A log line of an account's session (5h) and weekly (7d) limits.

    Uses each window's absolute reset ``clock`` rather than a live countdown,
    since log lines are already timestamped. Returns ``None`` when no numeric
    window is available (sentinels, ``None``, or spend-only) so callers can skip
    logging nothing.
    """
    parts: list[str] = []
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        pct = _window_pct(usage, key)
        if pct is None:
            continue
        window = usage.get(key)  # a dict — _window_pct found a numeric pct in it
        clock = window.get("clock") if isinstance(window, dict) else None
        seg = f"{label} {pct:.0f}%"
        if clock:
            seg += f" (resets {clock})"
        parts.append(seg)
    if not parts:
        return None
    return f"usage {email}: " + " · ".join(parts)


def _usage_log_key(usage: dict | str | None) -> tuple[float | None, float | None]:
    """De-dupe key for usage logging: the (5h, 7d) percentages only.

    Reset clocks change every refresh; keying on the percentages means an idle
    account isn't re-logged every cycle.
    """
    return (_window_pct(usage, "five_hour"), _window_pct(usage, "seven_day"))


_SWITCH_LOG_RE = re.compile(r"Switched from account (\d+) to (\d+)")


def parse_switch_history(log_text: str, limit: int = SWITCH_HISTORY_LIMIT) -> list[str]:
    """Recent account switches from the log, most-recent first.

    Reads the ``Switched from account X to Y`` lines the switcher logs and pairs
    each with its timestamp (trimmed to the minute). Returns at most ``limit``
    entries like ``"3 → 1   2026-06-27 02:06"``. Any unparseable line is skipped.
    """
    out: list[str] = []
    for line in log_text.splitlines():
        m = _SWITCH_LOG_RE.search(line)
        if not m:
            continue
        stamp = line.split(" - ", 1)[0].strip()[:16]  # "YYYY-MM-DD HH:MM"
        out.append(f"{m.group(1)} → {m.group(2)}   {stamp}")
    return out[-limit:][::-1]


def _account_display_usage(entry) -> dict | str | None:
    """Menu-display usage for a ``UsageEntry``.

    A human-readable note for a sentinel state (token expired / API key /
    keychain unavailable), otherwise the last-good measurement dict, otherwise
    ``None``.
    """
    if entry.sentinel:
        return SENTINEL_NOTES.get(entry.sentinel, entry.sentinel)
    return entry.last_good


EMPTY_SNAPSHOT: dict = {
    "accounts": [],
    "active_email": None,
    "active_usage": None,
    "active_alias": None,
    "org_uuids": {},
}


def _adapt_snapshot(snap) -> dict:
    """Adapt an ``AccountsSnapshot`` to the menu bar's render dict.

    Shape: ``{"accounts": [(num, email, is_active, display_usage, last_good, alias, disabled, fetched_at), ...],
    "active_email": str | None, "active_usage": dict | str | None,
    "active_alias": str | None, "org_uuids": {num: org_uuid}}``. The snapshot itself is produced by
    ``SnapshotSource`` (the paced read path), so this is a pure transform — no
    fetching, no I/O. Per-account ``fetched_at`` is the underlying
    measurement's fetch time, used only for the pace marker (issue #125).
    """
    accounts = []
    active_email = None
    active_usage = None
    active_alias = None
    for acc in snap.accounts:
        display = _account_display_usage(acc.usage)
        accounts.append(
            (
                acc.number, acc.email, acc.is_active, display, acc.usage.last_good,
                acc.alias, acc.disabled, acc.usage.fetched_at,
            )
        )
        if acc.is_active:
            active_email, active_usage, active_alias = acc.email, display, acc.alias
    return {
        "accounts": accounts,
        "active_email": active_email,
        "active_usage": active_usage,
        "active_alias": active_alias,
        "org_uuids": {acc.number: acc.org_uuid for acc in snap.accounts},
    }


# macOS 26 stopped drawing status items for processes launched through an
# exec trampoline, and a CPython *framework* build is exactly that: its
# ``bin/python3.x`` is a stub that posix_spawns into ``Python.app``
# (Mac/Tools/pythonw.c). Homebrew and python.org ship framework builds;
# uv-managed and most other interpreters do not.
#
# Measured on macOS 26.6.2 with rumps 0.4.0, same bare rumps app throughout:
#
#   Homebrew 3.14.6   sys._framework 'Python'   no status item
#   Homebrew 3.10.21  sys._framework 'Python'   no status item
#   uv 3.14.7         sys._framework ''         status item drawn
#   uv 3.13.15        sys._framework ''         status item drawn
#
# The interpreter version is not the variable; the build is.


MIN_AFFECTED_MACOS = 26


def _macos_major(mac_ver: str | None = None) -> int | None:
    """Major version of the running macOS, or None if it cannot be read."""
    raw = platform.mac_ver()[0] if mac_ver is None else mac_ver
    head = raw.split(".")[0]
    return int(head) if head.isdigit() else None


def framework_build_warning(
    framework=None, install_method=None, mac_ver: str | None = None
) -> str | None:
    """Text to show when this interpreter cannot draw a status item.

    Returns None wherever the menu bar is known to work. Both halves of the
    condition matter: the evidence is a framework build *on macOS 26*, and
    framework builds draw fine on earlier releases — gating on the build alone
    would nag every Homebrew user on macOS 14 or 15, on every launch and in
    the service log on every restart.

    Nothing here can fix the incompatibility. The point is that it fails
    silently, with a healthy process and empty logs, so it is worth one line.
    """
    fw = getattr(sys, "_framework", "") if framework is None else framework
    if not fw:
        return None

    major = _macos_major(mac_ver)
    if major is None or major < MIN_AFFECTED_MACOS:
        return None

    if install_method is None:
        from claude_swap.update_check import _detect_install_method

        install_method = _detect_install_method()

    if install_method == "uv":
        remedy = (
            f"  uv tool install --managed-python --force '{MENUBAR_PACKAGE}'"
        )
    elif install_method == "pipx":
        remedy = (
            "  Reinstall against a non-framework interpreter, e.g. one from "
            "`uv python install 3.13`:\n"
            f"  pipx install --force --python <that python> '{MENUBAR_PACKAGE}'"
        )
    else:
        remedy = (
            "  Reinstall against a non-framework interpreter "
            "(uv-managed ones are; Homebrew and python.org are not)."
        )

    return (
        "This is a framework build of Python, which on macOS 26 has been "
        "observed not to draw the menu bar icon: the process runs and logs "
        "nothing, but no status item appears.\n" + remedy
    )


def load_gui():
    """The optional GUI modules ``(rumps, AppKit)``, or an install hint."""
    try:
        import rumps  # lazy: optional dependency, imported only when launching
        import AppKit  # ships with rumps (pyobjc-framework-Cocoa), never fails alone
    except ImportError as e:
        # This module is import-safe without rumps by design, so the CLI's
        # guard around ``from claude_swap.menubar import run`` can never see a
        # missing extra — the failure lands here at call time. Raise the
        # error type the CLI already renders cleanly instead of a traceback.
        raise ClaudeSwitchError(
            "Menu bar mode requires 'rumps'. "
            f"Install with: uv tool install '{MENUBAR_PACKAGE}'"
        ) from e
    return rumps, AppKit


def run(switcher) -> int:
    """Entry point for ``cswap menubar``. Blocks until the user quits."""
    rumps, AppKit = load_gui()

    from claude_swap import app_bundle

    # Hop into the wrapper .app before anything AppKit-side is set up, so the
    # status item's owner has a bundle identifier that menu bar managers can
    # key on. Returns only when staying in this interpreter (already bundled,
    # opted out, framework build, or the bundle could not be built).
    app_bundle.maybe_reexec(switcher.backup_dir)
    if not app_bundle.in_bundle():
        ensure_notification_identity()
    _warn = framework_build_warning()
    if _warn:
        # stderr, not stdout: launchd sends stdout to the .log file where it
        # would sit in a block buffer for the life of the process, and the
        # install output points the user at the .err file anyway. stderr stays
        # line-buffered even when redirected, so it lands immediately.
        warning(_warn, file=sys.stderr)

    # rumps never sets an activation policy, so under a framework Python the
    # process launches as a regular app and parks a "Python" icon in the Dock
    # for as long as the menu bar runs. Accessory keeps the status item and
    # dialog windows but stays out of the Dock and the Cmd-Tab switcher.
    AppKit.NSApplication.sharedApplication().setActivationPolicy_(
        AppKit.NSApplicationActivationPolicyAccessory
    )

    from claude_swap.autoswitch import AutoSwitchEngine
    from claude_swap.settings import (
        load_settings,
        parse_model_names,
        set_setting,
        settings_readable,
    )
    from claude_swap.settings import settings_path as core_settings_path_for
    from claude_swap.snapshot_source import (
        SnapshotSource,
        require_shown_account,
        warnings_to_show,
    )

    settings_path = switcher.backup_dir / "menubar_settings.json"
    core_settings_path = core_settings_path_for(switcher.backup_dir)
    log_path = switcher.backup_dir / "claude-swap.log"

    class MenuBarApp(rumps.App):
        def __init__(self):
            super().__init__(ICON, quit_button=None)
            self.switcher = switcher
            self.settings = MenuBarSettings.load(settings_path)
            # The supported paced read path: per refresh it fetches only the
            # active account plus (at most once per freshness window) one stale
            # alternate, so an open menu costs O(1) requests per window instead
            # of a full pass per tick — which kept every token at its per-account
            # rate-limit edge. Reused across refreshes to hold its pacing state.
            self._snapshot_source = SnapshotSource(switcher)
            self.snapshot = dict(EMPTY_SNAPSHOT)
            self._dirty = False
            self._snapshot_at = 0.0
            self._refreshing = False
            self._refresh_lock = threading.Lock()
            # A refresh asked for while one runs: None, or its ``full`` flag.
            self._queued_refresh: bool | None = None
            self._config_path = switcher._get_claude_config_path()
            self._config_mtime = 0.0
            self._last_usage_log: dict = {}  # account num -> last-logged (5h, 7d) key
            # Auto-switch engine (the same one `cswap auto` runs), hosted in a
            # background thread while enabled.
            self._engine = None
            self._engines_running = 0  # a stopped one still finishes its tick
            self._told_engine_errors: set[str] = set()
            self._unexplained_errors = 0
            self._core_settings_mtime: int | None = None
            self._engine_events: list = []
            self._codex_notes: list[str] = []
            self._switching = False
            self._switch_reports: list = []  # callables for the UI thread
            self._quit_asked_at: float | None = None
            self._quit_wait_told = False
            self._event_lock = threading.Lock()
            self.rebuild_menu()
            # Background display refresh on the user's interval, plus a fast
            # UI-sync tick that applies snapshots + engine events on the main thread.
            self.refresh_timer = rumps.Timer(self.on_refresh_tick, self.settings.refresh_interval)
            self.refresh_timer.start()
            self.sync_timer = rumps.Timer(self.on_sync_tick, 1)
            self.sync_timer.start()
            self.refresh_async()  # first display fetch
            if self.settings.auto_switch_enabled:
                self._start_engine()

        # ---- display refresh plumbing ----------------------------------------
        def refresh_async(self, full=False):
            """Refresh in the background; asked again meanwhile, run once more after.

            One worker at a time: SnapshotSource pacing state is only touched
            by it.
            """
            with self._refresh_lock:
                if self._refreshing:
                    self._queued_refresh = full or bool(self._queued_refresh)
                    return
                self._refreshing = True
            threading.Thread(target=self._worker, args=(full,), daemon=True).start()

        def _worker(self, full):
            while True:
                try:
                    self._refresh_once(full)
                except Exception:
                    self.switcher._logger.warning("menubar refresh failed", exc_info=True)
                with self._refresh_lock:
                    if self._queued_refresh is None:
                        self._refreshing = False
                        return
                    full, self._queued_refresh = self._queued_refresh, None

        def _refresh_once(self, full):
            # Lock-free handoff: worker only rebinds plain attributes (atomic in
            # CPython); the main-thread sync tick reads them. While the engine
            # runs it already paces all fetching, so the display reads store-only.
            try:
                raw = self._snapshot_source.take(
                    full=full, store_only=self._engine is not None
                )
            except Exception:
                # Keep the last good snapshot rather than blanking the menu.
                self.switcher._logger.debug("menubar snapshot failed", exc_info=True)
                return
            snap = _adapt_snapshot(raw)
            self._log_usage(snap)
            self.snapshot = snap
            self._snapshot_at = time.time()
            self._dirty = True  # publish Claude immediately; don't block on PTY probe
            if self._refresh_other_agents(full):
                self._dirty = True

        def _refresh_other_agents(self, full) -> bool:
            """Read Codex/Muse/BytePlus every 5m and Antigravity at most every 10m.

            ``codex app-server`` takes ~1s and Antigravity spawns ``agy`` in a PTY,
            so they do not run on every refresh tick. Failures keep the last lines
            rather than blanking.
            """
            now = time.time()
            if not full and now - getattr(self, "_other_agents_at", 0) < OTHER_AGENTS_INTERVAL:
                return self._refresh_devin()
            allow_agy_probe = (now - getattr(self, "_agy_probe_at", 0)) >= ANTIGRAVITY_INTERVAL
            try:
                from claude_swap.agent_usage import read_other_agents
                updated = read_other_agents(
                    agy_max_age=ANTIGRAVITY_INTERVAL,
                    allow_agy_probe=allow_agy_probe,
                    include_antigravity=self.settings.show_antigravity,
                    include_devin=self.settings.show_devin,
                    force_devin=self._take_force_devin(),
                )
                prev = getattr(self, "_other_agents", None) or {}
                # If Antigravity probe was skipped (within 10m cooldown) and cache missed,
                # preserve the previous Antigravity reading rather than replacing with cache-expired.
                if (
                    not allow_agy_probe
                    and "antigravity" in updated
                    and updated["antigravity"].get("quota") is None
                    and updated["antigravity"].get("reason") == "cache expired"
                    and isinstance(prev.get("antigravity"), dict)
                    and prev["antigravity"].get("quota")
                    and prev["antigravity"].get("account") == updated["antigravity"].get("account")
                ):
                    updated["antigravity"] = prev["antigravity"]
                self._other_agents = updated
                self._other_agents_at = now
                if "codex" in updated:
                    self._refresh_codex_account_usage()
                if allow_agy_probe and "antigravity" in updated:
                    self._agy_probe_at = now
                return True
            except Exception:
                self.switcher._logger.debug("menubar other-agents read failed", exc_info=True)
                return False

        def _take_force_devin(self) -> bool:
            force = getattr(self, "_force_devin", False)
            self._force_devin = False
            return force

        def _refresh_devin(self) -> bool:
            """Pick up a finished background Devin read without waiting for the 5m refresh."""
            if not self.settings.show_devin:
                return False
            try:
                from claude_swap.devin_usage import read_devin_usage
                reading = read_devin_usage()
            except Exception:
                self.switcher._logger.debug("menubar devin read failed", exc_info=True)
                return False
            agents = getattr(self, "_other_agents", None) or {}
            if reading is None or reading == agents.get("devin"):
                return False
            self._other_agents = {**agents, "devin": reading}
            return True

        def _refresh_codex_account_usage(self):
            try:
                from claude_swap import codex_accounts
                self._codex_account_usage = codex_accounts.read_all_usage()
            except Exception:
                self.switcher._logger.debug("menubar codex account usage failed", exc_info=True)
                return
            if self.settings.codex_auto_switch_enabled:
                self._codex_auto_switch()

        def _codex_auto_switch(self):
            """Move Codex to another saved login once the live one hits the Claude threshold."""
            from claude_swap import codex_accounts
            threshold = self._threshold()
            if threshold <= 0:
                return
            try:
                slot = codex_accounts.auto_switch(threshold, self._codex_account_usage)
            except (OSError, codex_accounts.CodexAccountError) as e:
                self.switcher._logger.warning("codex auto-switch failed: %s", e)
                return
            if slot is None:
                self._note_codex_stuck(codex_accounts.live_at_threshold(
                    self._codex_account_usage, threshold))
                return
            self._codex_stuck_noted = False
            message = (f"Now {codex_accounts.mask_email(slot.identity.email)}. "
                       "Reopen Codex sessions (aswap codex recent).")
            self.switcher._logger.info("codex auto-switched to login %s", slot.number)
            with self._event_lock:
                self._codex_notes.append(message)
            self._other_agents = {**self._other_agents, "codex": self._read_codex_headline()}
            self._codex_account_usage = codex_accounts.read_all_usage()

        def _read_codex_headline(self):
            from claude_swap.agent_usage import read_codex_usage
            try:
                return read_codex_usage()
            except Exception as e:
                return {"status": "unavailable", "reason": type(e).__name__}

        def _note_codex_stuck(self, at_threshold):
            """Say once per stretch that Codex is at the line with nowhere to go.

            An unread usage (None) neither starts nor ends a stretch.
            """
            if at_threshold is None:
                return
            if not at_threshold:
                self._codex_stuck_noted = False
                return
            if getattr(self, "_codex_stuck_noted", False):
                return
            self._codex_stuck_noted = True
            self.switcher._logger.warning("codex auto-switch: live login at threshold, no saved login has room")
            with self._event_lock:
                self._codex_notes.append(
                    "Codex is at its limit and no saved login has room "
                    "(a login unused for 10+ days shows token expired until switched to).")

        def _log_usage(self, snap):
            """Log each account's session/weekly limits when they change.

            Runs on every refresh (background thread; the logger is thread-safe)
            but de-dupes per account on the (5h, 7d) percentages so an idle
            machine doesn't churn the rotating log with identical lines.
            """
            for num, email, _is_active, _display, last_good, _alias, _disabled, _fetched_at in snap["accounts"]:
                key = _usage_log_key(last_good)
                if key == (None, None) or self._last_usage_log.get(num) == key:
                    continue
                line = format_usage_log(email, last_good)
                if line:
                    self.switcher._logger.info(line)
                    self._last_usage_log[num] = key

        def on_refresh_tick(self, _timer):
            if not self._refreshing:
                self.refresh_async()

        def on_sync_tick(self, _timer):
            if self._quit_asked_at is not None:
                self._quit_when_idle()
                return
            self._follow_core_settings()
            if self._dirty:
                self._dirty = False
                self.rebuild_menu()
            self._detect_active_change()
            self._drain_engine_events()
            self._drain_switch_reports()

        def _detect_active_change(self):
            # Reflect account switches from any source (menu, CLI, auto engine)
            # within ~1s. Detecting *which* account is active is a cheap local
            # read of ~/.claude.json -- no Keychain or usage API -- so we can do
            # it on every tick. We gate the read on the file's mtime (a cheap
            # stat) so a large config isn't parsed each second, and only kick a
            # refresh when the active email actually changed (Claude Code rewrites
            # this file often for unrelated reasons).
            if self._refreshing:
                return  # a worker is already in-flight; it refreshes the marker
            try:
                mtime = self._config_path.stat().st_mtime
            except OSError:
                return
            if mtime == self._config_mtime:
                return
            self._config_mtime = mtime
            current = self.switcher._get_current_account()
            email = current[0] if current else None
            if email and email != self.snapshot.get("active_email"):
                self.refresh_async()

        # ---- auto-switch engine ----------------------------------------------
        def _start_engine(self):
            """Run the core AutoSwitchEngine (live) in a background thread."""
            if self._engine is not None or self._quit_asked_at is not None:
                return
            try:
                engine = AutoSwitchEngine(
                    self.switcher,
                    load_settings(self.switcher.backup_dir),
                    self._on_engine_event,
                    dry_run=False,
                )
            except Exception as e:  # never let a bad start crash the menu bar
                self.switcher._logger.warning("auto-switch engine failed to start: %s", e)
                rumps.notification("agent-swap", "Auto-switch failed to start", str(e))
                return
            self._engine = engine
            self.switcher._logger.info(
                "Auto-switch: engine started (threshold %g%%, strategy %s)",
                engine.settings.threshold, engine.settings.strategy,
            )
            with self._event_lock:
                self._engines_running += 1
            threading.Thread(target=self._run_engine, args=(engine,), daemon=True).start()

        def _run_engine(self, engine):
            try:
                engine.run_loop()
            except Exception:
                self.switcher._logger.warning("auto-switch engine crashed", exc_info=True)
            finally:
                with self._event_lock:
                    self._engines_running -= 1

        def _stop_engine(self):
            if self._engine is not None:
                self._engine.stop()
                self._engine = None

        def _restart_engine(self):
            """Apply changed core settings by restarting the running engine."""
            if self._engine is not None:
                self._stop_engine()
                self._start_engine()

        def _follow_core_settings(self):
            """Restart the engine when ``cswap config`` changed its settings."""
            if self._engine is None:
                return
            try:
                mtime = core_settings_path.stat().st_mtime_ns
            except OSError:
                mtime = None
            if mtime == self._core_settings_mtime:
                return
            if not settings_readable(self.switcher.backup_dir):
                return  # keep the running settings; look again next tick
            self._core_settings_mtime = mtime
            if load_settings(self.switcher.backup_dir) != self._engine.settings:
                self._restart_engine()
                self._dirty = True

        def _on_engine_event(self, event):
            # Runs on the engine thread; must not raise. Queue for the main
            # thread, which surfaces notifications and reacts on the sync tick.
            with self._event_lock:
                self._engine_events.append(event)

        def _is_new_engine_problem(self, ev) -> bool:
            """Whether to tell the user: once per cause only they can clear,
            and once for errors of unknown cause that keep coming (their text
            may carry a PID or a path, so it cannot tell causes apart)."""
            if ev.needs_person is False:
                return False
            cause = ev.message if ev.needs_person else UNEXPLAINED_ERROR
            if not ev.needs_person:
                self._unexplained_errors += 1
                if self._unexplained_errors < UNEXPLAINED_ERRORS_TO_TELL:
                    return False
            if cause in self._told_engine_errors:
                return False
            self._told_engine_errors.add(cause)
            return True

        def _drain_engine_events(self):
            with self._event_lock:
                events, self._engine_events = self._engine_events, []
                codex_notes, self._codex_notes = self._codex_notes, []
            for note in codex_notes:
                rumps.notification("agent-swap", "Codex auto-switch", note)
            for ev in events:
                if ev.kind == "switch" and not getattr(ev, "dry_run", False):
                    aliases = {num: alias for num, alias, _ in self.switcher.list_aliases()}
                    rumps.notification(
                        "agent-swap", "Auto-switched account",
                        " ".join([
                            switch_notification(ev.trigger, ev.to_ref, aliases),
                            *warnings_to_show(ev.warnings)]))
                    self._told_engine_errors.clear()
                    self._unexplained_errors = 0
                    self.refresh_async()  # reflect the switch promptly
                elif ev.kind == "error":
                    if self._is_new_engine_problem(ev):
                        rumps.notification("agent-swap", "Auto-switch problem", ev.message)
                elif ev.kind == "no-switch":
                    self._unexplained_errors = 0
                elif ev.kind == "account-quarantined":
                    rumps.notification("agent-swap", "Account quarantined", ev.human())
                elif ev.kind == "all-exhausted":
                    self._unexplained_errors = 0
                    rumps.notification("agent-swap", "All accounts exhausted", ev.human())
                elif ev.kind == "config-warning":
                    # e.g. an autoswitch.model name no account reports — the
                    # engine emits it once per run; dropping it would leave a
                    # menu-bar user with a silently inert filter.
                    rumps.notification("agent-swap", "Configuration warning", ev.human())

        def _drain_switch_reports(self):
            with self._event_lock:
                reports, self._switch_reports = self._switch_reports, []
            for report in reports:
                try:
                    report()
                except Exception:
                    self.switcher._logger.warning("menubar switch report failed", exc_info=True)

        def _threshold(self) -> float:
            """Current auto-switch threshold from core settings (for the menu)."""
            try:
                return float(load_settings(self.switcher.backup_dir).threshold)
            except Exception:
                return 0.0

        def _strategy(self) -> str:
            try:
                return load_settings(self.switcher.backup_dir).strategy
            except Exception:
                return ""

        # ---- menu construction -----------------------------------------------
        def rebuild_menu(self):
            self.title = format_title(
                self.snapshot["active_email"],
                self.snapshot["active_usage"],
                self.settings,
                alias=self.snapshot.get("active_alias"),
            )
            # Stop a rumps memory leak: rumps registers each menu item's callback
            # in the process-global NSApp._ns_to_py_and_callback, but Menu.clear()
            # never removes them, so rebuilding the whole menu on every refresh
            # leaks every item forever (~1GB after days on a busy machine). Purge
            # this menu's entries before we tear it down. We walk the *native*
            # NSMenu tree (itemArray, recursing into submenus) rather than the
            # rumps Python dict: that dict is keyed by title and silently drops
            # same-title items, which would leave leaked entries behind.
            # Guard the private rumps attribute: if a future rumps release renames
            # it, degrade to "leaks again" rather than crashing on every rebuild.
            _reg = getattr(rumps.rumps.NSApp, "_ns_to_py_and_callback", None)
            if _reg is not None:
                def _purge(nsmenu):
                    for _it in nsmenu.itemArray():
                        _reg.pop(_it, None)
                        _sub = _it.submenu()
                        if _sub is not None:
                            _purge(_sub)
                _purge(self.menu._menu)
            self.menu.clear()
            items = [rumps.MenuItem(
                "Claude", callback=lambda _s: open_url(AGENT_USAGE_URLS["claude"]),
                icon=agent_icon_path("claude"), dimensions=[16, 16], template=False,
            )]
            snap = self.snapshot
            org_uuids = snap["org_uuids"]
            for num, email, is_active, display, _last_good, alias, disabled, fetched_at in snap["accounts"]:
                item = rumps.MenuItem(
                    "    " + format_account_label(
                        num, email, display, alias=alias, disabled=disabled, fetched_at=fetched_at
                    ),
                    callback=self._make_switch_to(num, email, org_uuids[num]),
                )
                item.state = 1 if is_active else 0
                items.append(item)
            if len(items) == 1:
                items.append(rumps.MenuItem("    No Claude accounts — Add account ▸ Claude",
                                            callback=self.on_add_login))
            # Other agents are read only (never switched); each row opens a submenu.
            for agent in self._shown_agents():
                items.append(self._agent_menu(rumps, agent, self._other_agents[agent]))
                if agent == "codex":
                    items.extend(self._codex_account_items(rumps))

            self.menu = [
                *items,
                None,
                self._switch_menu(rumps),
                self._add_menu(rumps),
                self._manage_menu(rumps),
                None,
                self._settings_menu(rumps),
                rumps.MenuItem("Refresh now", callback=self.on_refresh_now),
                rumps.MenuItem("Quit agent-swap", callback=self.on_quit),
            ]

        def _shown_agents(self) -> list[str]:
            readings = getattr(self, "_other_agents", None) or {}
            shown = {
                "codex": self.settings.show_codex,
                "muse": self.settings.show_muse,
                "antigravity": self.settings.show_antigravity,
                "byteplus": self.settings.show_byteplus,
                "devin": self.settings.show_devin,
            }
            return [a for a in readings if shown.get(a, True)]

        def _agent_menu(self, rumps, agent, reading):
            from claude_swap.agent_usage import AGENT_LABELS, agent_menu_rows
            headline, details = agent_menu_rows(agent, reading)
            label = AGENT_LABELS.get(agent, agent)
            url = AGENT_USAGE_URLS.get(agent)
            menu = rumps.MenuItem(f"{label} · {headline}", icon=agent_icon_path(agent),
                                  dimensions=[16, 16], template=False)
            open_usage = (lambda _s, u=url: open_url(u)) if url else None
            for line in details:
                # A callback keeps the row readable (macOS greys out items without one).
                menu.add(rumps.MenuItem(line, callback=open_usage))
            if details:
                menu.add(None)
            if url:
                menu.add(rumps.MenuItem("Open usage page", callback=open_usage))
            if agent in AGENT_LOGIN_COMMANDS:
                menu.add(rumps.MenuItem(
                    "Sign in / change account (Terminal)…",
                    callback=lambda _s, c=AGENT_LOGIN_COMMANDS[agent]: open_in_terminal(c)))
            if agent in AGENT_STATUS_COMMANDS:
                title, command = AGENT_STATUS_COMMANDS[agent]
                menu.add(rumps.MenuItem(f"{title} (Terminal)",
                                        callback=lambda _s, c=command: open_in_terminal(c)))
            menu.add(rumps.MenuItem(f"Hide {label} from menu",
                                    callback=self._make_toggle_agent(agent)))
            return menu

        def _codex_account_items(self, rumps):
            rows = codex_account_rows(getattr(self, "_codex_account_usage", None))
            items = []
            for row in rows:
                item = rumps.MenuItem(
                    "    " + row.label,
                    callback=(lambda _s: None) if row.is_live
                    else self._make_codex_switch(row.target, row.account_key))
                item.state = 1 if row.is_live else 0
                items.append(item)
            if rows and not any(row.is_live for row in rows):
                items.append(rumps.MenuItem("    Save current Codex login",
                                            callback=self.on_codex_add))
            return items

        def _make_codex_switch(self, target, account_key):
            def handler(_sender):
                import rumps
                from claude_swap import codex_accounts
                try:
                    slot = codex_accounts.switch(target, expected_key=account_key)
                except (OSError, codex_accounts.CodexAccountError) as e:
                    rumps.notification("agent-swap", "Codex switch failed", str(e))
                    self.refresh_async()
                    return
                rumps.notification(
                    "agent-swap", "Codex account switched",
                    f"Now {codex_accounts.mask_email(slot.identity.email)}. "
                    "Reopen Codex sessions (aswap codex recent).")
                self.on_refresh_now(None)
            return handler

        def on_codex_add(self, _sender):
            import rumps
            from claude_swap import codex_accounts
            try:
                slot, _created = codex_accounts.add()
            except (OSError, codex_accounts.CodexAccountError) as e:
                rumps.notification("agent-swap", "Could not save Codex login", str(e))
                return
            rumps.notification("agent-swap", "Codex login saved",
                               f"{slot.number}: {codex_accounts.mask_email(slot.identity.email)}")
            self.on_refresh_now(None)

        def _switch_menu(self, rumps):
            menu = rumps.MenuItem("Switch Claude account")
            menu.add(rumps.MenuItem("Rotate to next", callback=self._switch(None)))
            menu.add(rumps.MenuItem("Switch to best", callback=self._switch("best")))
            menu.add(rumps.MenuItem("Next available", callback=self._switch("next-available")))
            return menu

        def _manage_menu(self, rumps):
            menu = rumps.MenuItem("Manage Claude accounts")
            menu.add(self._disable_menu(rumps))
            menu.add(self._remove_menu(rumps))
            menu.add(rumps.MenuItem("Refresh current credentials", callback=self.on_refresh_creds))
            menu.add(self._history_menu(rumps))
            return menu

        def _add_menu(self, rumps):
            menu = rumps.MenuItem("Add account")
            claude_icon = dict(icon=agent_icon_path("claude"), dimensions=[16, 16], template=False)
            menu.add(rumps.MenuItem("Claude — from current login", callback=self.on_add_login,
                                    **claude_icon))
            if hasattr(self.switcher, "add_account_from_token"):
                menu.add(rumps.MenuItem("Claude — from setup-token…", callback=self.on_add_token,
                                        **claude_icon))
            menu.add(rumps.MenuItem("Codex — save current login", callback=self.on_codex_add,
                                    icon=agent_icon_path("codex"), dimensions=[16, 16],
                                    template=False))
            menu.add(None)
            for agent, command in AGENT_LOGIN_COMMANDS.items():
                label = {"codex": "Codex", "muse": "Muse"}[agent]
                menu.add(rumps.MenuItem(
                    f"{label} — sign in (Terminal, replaces current login)…",
                    callback=lambda _s, c=command: open_in_terminal(c),
                    icon=agent_icon_path(agent), dimensions=[16, 16], template=False))
            return menu

        def _remove_menu(self, rumps):
            menu = rumps.MenuItem("Remove")
            snap = self.snapshot
            accounts, org_uuids = snap["accounts"], snap["org_uuids"]
            if not accounts:
                menu.add(rumps.MenuItem("No managed accounts", callback=None))
            for num, email, _is_active, _display, _last_good, alias, _disabled, _fetched_at in accounts:
                label = f"{num}  {alias}  ({email})" if alias else f"{num}  {email}"
                menu.add(rumps.MenuItem(
                    label,
                    callback=self._make_remove(num, email, org_uuids[num], label.strip())))
            return menu

        def _disable_menu(self, rumps):
            menu = rumps.MenuItem("Disable / enable")
            snap = self.snapshot
            accounts, org_uuids = snap["accounts"], snap["org_uuids"]
            if not accounts:
                menu.add(rumps.MenuItem("No managed accounts", callback=None))
            for num, email, _is_active, _display, _last_good, alias, disabled, _fetched_at in accounts:
                name = f"{alias}  ({email})" if alias else email
                item = rumps.MenuItem(
                    f"{num}  {name}",
                    callback=self._make_toggle_disabled(
                        num, email, org_uuids[num], disabled),
                )
                # A check-mark reads as "held out of rotation" — same glyph the
                # active row uses, but here it means disabled, not selected.
                item.state = 1 if disabled else 0
                menu.add(item)
            return menu

        def _history_menu(self, rumps):
            menu = rumps.MenuItem("Switch history")
            try:
                text = log_path.read_text(encoding="utf-8")
            except OSError:
                text = ""
            entries = parse_switch_history(text)
            if entries:
                for line in entries:
                    menu.add(rumps.MenuItem(line, callback=None))
            else:
                menu.add(rumps.MenuItem("No switches logged yet", callback=None))
            menu.add(None)
            menu.add(rumps.MenuItem("Open full log…", callback=self.on_open_log))
            return menu

        def _settings_menu(self, rumps):
            menu = rumps.MenuItem("Settings")

            title = rumps.MenuItem("Menu bar title")
            name_item = rumps.MenuItem("Show Claude account name", callback=self.on_toggle_name)
            name_item.state = 1 if self.settings.show_account_name else 0
            title.add(name_item)
            tp_labels = {"off": "No usage %", "5h": "Session (5h) %",
                         "7d": "Weekly (7d) %", "both": "Both (5h · 7d) %"}
            title.add(None)
            for mode in TITLE_PCT_CHOICES:
                ch = rumps.MenuItem(tp_labels[mode], callback=self._make_title_pct(mode))
                ch.state = 1 if self.settings.title_pct == mode else 0
                title.add(ch)
            title.add(None)
            scoped_item = rumps.MenuItem(
                "Show per-model limits", callback=self.on_toggle_scoped
            )
            scoped_item.state = 1 if self.settings.title_scoped else 0
            title.add(scoped_item)
            menu.add(title)

            agents = rumps.MenuItem("Agents in menu")
            for agent, label in (
                ("codex", "Codex"),
                ("muse", "Muse"),
                ("antigravity", "Antigravity"),
                ("byteplus", "BytePlus"),
                ("devin", "Devin"),
            ):
                ch = rumps.MenuItem(label, callback=self._make_toggle_agent(agent),
                                    icon=agent_icon_path(agent), dimensions=[16, 16], template=False)
                ch.state = 1 if getattr(self.settings, f"show_{agent}") else 0
                agents.add(ch)
            menu.add(agents)

            interval = rumps.MenuItem("Refresh interval")
            labels = {30: "30 seconds", 60: "60 seconds", 300: "5 minutes"}
            for secs in REFRESH_CHOICES:
                choice = rumps.MenuItem(labels[secs], callback=self._make_interval(secs))
                choice.state = 1 if self.settings.refresh_interval == secs else 0
                interval.add(choice)
            menu.add(interval)

            auto = rumps.MenuItem("Claude auto-switch")
            auto_item = rumps.MenuItem("Enabled", callback=self.on_toggle_autoswitch)
            auto_item.state = 1 if self.settings.auto_switch_enabled else 0
            auto.add(auto_item)
            auto.add(None)
            current = self._threshold()
            for pct in threshold_choices(current):
                ch = rumps.MenuItem(f"Switch at {pct:g}%", callback=self._make_threshold(pct))
                ch.state = 1 if current == pct else 0
                auto.add(ch)
            auto.add(None)
            strategy_menu = rumps.MenuItem("Strategy")
            strategy = self._strategy()
            for name, label in STRATEGY_LABELS.items():
                ch = rumps.MenuItem(label, callback=self._make_strategy(name))
                ch.state = 1 if strategy == name else 0
                strategy_menu.add(ch)
            auto.add(strategy_menu)
            menu.add(auto)

            codex_auto = rumps.MenuItem(
                f"Codex auto-switch (at {current:g}%)", callback=self.on_toggle_codex_autoswitch)
            codex_auto.state = 1 if self.settings.codex_auto_switch_enabled else 0
            menu.add(codex_auto)

            return menu

        # ---- callbacks --------------------------------------------------------
        def _save_and_rebuild(self):
            self.settings.save(settings_path)
            self.rebuild_menu()

        def _guard(self, fn):
            """Run a switcher action, surfacing ClaudeSwitchError via an alert."""
            try:
                fn()
                return True
            except ClaudeSwitchError as e:
                rumps.alert(title="agent-swap", message=str(e))
                return False

        def _for_shown_account(self, num, email, org_uuid, fn):
            """``fn`` as a guarded action that runs only while ``num`` is still ``email``."""

            def action():
                require_shown_account(self.switcher, str(num), email, org_uuid)
                fn()

            def guarded():
                done = self._guard(action)
                if not done:
                    self.refresh_async()
                return done

            return guarded

        def _notify_switched(self, warnings):
            rumps.notification(
                "agent-swap",
                "Claude account switched",
                " ".join([
                    *warnings,
                    "Switch takes effect within ~30s — restart Claude Code to apply immediately.",
                ]),
            )

        def _switch_async(self, switch):
            """Run ``switch`` off the UI thread, since it can wait for a lock;
            its outcome is shown on the next sync tick."""
            if self._quit_asked_at is not None:
                return
            with self._event_lock:
                already, self._switching = self._switching, True
            if already:
                rumps.notification(
                    "agent-swap", "Claude account not switched",
                    "Another switch is still running.")
                return
            threading.Thread(target=self._switch_worker, args=(switch,), daemon=True).start()

        def _refused_while_switching(self) -> bool:
            """A change to the accounts would wait for the switch's lock and
            freeze the menu, so it is turned down instead."""
            with self._event_lock:
                switching = self._switching
            if switching:
                rumps.notification(
                    "agent-swap", "Accounts not changed",
                    "A switch is still running. Try again when it has finished.")
            return switching

        def _switch_worker(self, switch):
            try:
                result = switch()
                if result["reason"] == "unmanaged-account":
                    self.switcher.add_account()
                report = lambda: self._report_switch(result)
            except Exception as e:
                message = str(e) or type(e).__name__
                if not isinstance(e, ClaudeSwitchError):
                    self.switcher._logger.warning("menubar switch failed", exc_info=True)
                report = lambda: self._report_switch_failure(message)
            with self._event_lock:
                self._switch_reports.append(report)
                self._switching = False

        def _report_switch_failure(self, message):
            self.refresh_async()
            rumps.notification("agent-swap", "Claude account not switched", message)

        def _report_switch(self, result):
            """Say what a switch did: it can end without changing the account."""
            if result["reason"] == "unmanaged-account":
                rumps.notification(
                    "agent-swap",
                    "Claude account not switched",
                    "The current login was not saved yet, so it was saved first. "
                    "Choose the switch again.",
                )
            elif result["switched"]:
                self._notify_switched(warnings_to_show(result["warnings"]))
            else:
                rumps.notification(
                    "agent-swap", "Claude account not switched", result["message"])
            self.refresh_async()

        def _make_switch_to(self, num, email, org_uuid):
            def switch():
                require_shown_account(self.switcher, str(num), email, org_uuid)
                return self.switcher.switch_to(str(num), json_output=True)

            return lambda _sender: self._switch_async(switch)

        def _switch(self, strategy):
            def switch():
                models = parse_model_names(load_settings(self.switcher.backup_dir).model)
                return self.switcher.switch(
                    strategy=strategy, json_output=True, models=models)

            return lambda _sender: self._switch_async(switch)

        def _make_remove(self, num, email, org_uuid, label):
            remove = self._for_shown_account(
                num, email, org_uuid,
                lambda: self.switcher.remove_account(str(num), assume_yes=True))

            def cb(_sender):
                if self._refused_while_switching():
                    return
                if rumps.alert(
                    title="Remove account",
                    message=f"Remove account {label}?",
                    ok="Remove",
                    cancel="Cancel",
                ) == 1:  # 1 == OK
                    if remove():
                        self.refresh_async()
            return cb

        def _make_toggle_disabled(self, num, email, org_uuid, disabled):
            # `disabled` is this row's current state; selecting it flips it.
            toggle = self._for_shown_account(
                num, email, org_uuid,
                lambda: self.switcher.set_account_disabled(str(num), not disabled))

            def cb(_sender):
                if self._refused_while_switching():
                    return
                if toggle():
                    self.refresh_async()
            return cb

        def on_add_login(self, _sender):
            if self._refused_while_switching():
                return
            if self._guard(self.switcher.add_account):
                self.refresh_async()

        def on_add_token(self, _sender):
            if self._refused_while_switching():
                return
            # A menu-bar (accessory) app isn't the active app, so a modal
            # rumps.Window can render black/blank until we bring the app
            # forward. Activate before showing the input dialogs.
            import AppKit
            AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            email_win = rumps.Window(
                title="Add account from setup-token",
                message="Email for this token:",
                ok="Next", cancel="Cancel", dimensions=(320, 24),
            )
            email_resp = email_win.run()
            if email_resp.clicked != 1 or not email_resp.text.strip():
                return
            token_win = rumps.Window(
                title="Add account from setup-token",
                message="Setup token (sk-ant-oat01-…):",
                ok="Add", cancel="Cancel", dimensions=(320, 24),
            )
            token_resp = token_win.run()
            if token_resp.clicked != 1 or not token_resp.text.strip():
                return
            if self._guard(lambda: self.switcher.add_account_from_token(
                token=token_resp.text.strip(), email=email_resp.text.strip(), slot=None,
            )):
                self.refresh_async()

        def on_open_log(self, _sender):
            import subprocess
            # Reveal the log in Finder (-R); if it doesn't exist yet, open the dir.
            target = log_path if log_path.exists() else log_path.parent
            subprocess.run(["open", "-R", str(target)], check=False)

        def on_refresh_creds(self, _sender):
            if self._refused_while_switching():
                return
            if self.switcher._get_current_account() is None:
                rumps.alert(title="agent-swap",
                            message="No active Claude Code login detected. Log in first.")
                return
            try:
                self.switcher.add_account(slot=None)
            except CredentialReadError:
                # Almost always a launchd/login-agent Keychain block: the active
                # credential lives in the macOS Keychain, which a background agent
                # can't read (the security call times out). Point at the fix.
                rumps.alert(
                    title="agent-swap",
                    message="Couldn't read the active credential. If the menu bar is running "
                            "as a background/login agent, macOS blocks its Keychain access — "
                            "quit and relaunch it from a Terminal with: cswap menubar",
                )
                return
            except ClaudeSwitchError as e:
                rumps.alert(title="agent-swap", message=str(e))
                return
            self.refresh_async()

        def on_refresh_now(self, sender):
            # Codex actions call this with None; only the menu click may skip Devin's wait.
            self._force_devin = sender is not None
            self.refresh_async(full=True)  # explicit user refresh → full pass

        def on_quit(self, _sender):
            self._stop_engine()
            if self._quit_asked_at is None:
                self._quit_asked_at = time.monotonic()
            self._quit_when_idle()

        def _quit_when_idle(self):
            """Quit, or leave it to a later sync tick while a switch may be half
            done: quitting kills its thread."""
            waited = time.monotonic() - self._quit_asked_at
            if self._may_be_switching() and waited < QUIT_WAIT_LIMIT_S:
                if self._is_switching():
                    self._tell_quit_waits("A switch")
                elif waited >= QUIT_NOTICE_AFTER_S:
                    self._tell_quit_waits("An auto-switch check")
                return
            self._drain_switch_reports()
            rumps.quit_application()

        def _tell_quit_waits(self, running):
            if self._quit_wait_told:
                return
            self._quit_wait_told = True
            rumps.notification(
                "agent-swap", "Quitting soon",
                f"{running} is still running. The app quits when it has finished.")

        def _is_switching(self) -> bool:
            with self._event_lock:
                return self._switching

        def _may_be_switching(self) -> bool:
            with self._event_lock:
                return self._switching or self._engines_running > 0

        def _make_toggle_agent(self, agent):
            def cb(_sender):
                key = f"show_{agent}"
                setattr(self.settings, key, not getattr(self.settings, key))
                self._save_and_rebuild()
            return cb

        def on_toggle_name(self, _sender):
            self.settings.show_account_name = not self.settings.show_account_name
            self._save_and_rebuild()

        def on_toggle_scoped(self, _sender):
            self.settings.title_scoped = not self.settings.title_scoped
            self._save_and_rebuild()

        def _make_title_pct(self, mode):
            def cb(_sender):
                self.settings.title_pct = mode
                self._save_and_rebuild()
            return cb

        def _make_interval(self, secs):
            def cb(_sender):
                self.settings.refresh_interval = secs
                # rumps 0.4.0's Timer.interval setter is a no-op while running
                # unless a full interval has elapsed; stop/start forces the new
                # cadence to take effect immediately.
                self.refresh_timer.stop()
                self.refresh_timer.interval = secs
                self.refresh_timer.start()
                self._save_and_rebuild()
            return cb

        def on_toggle_autoswitch(self, _sender):
            self.settings.auto_switch_enabled = not self.settings.auto_switch_enabled
            self.settings.save(settings_path)
            if self.settings.auto_switch_enabled:
                self._start_engine()
            else:
                self._stop_engine()
            self.rebuild_menu()

        def on_toggle_codex_autoswitch(self, _sender):
            self.settings.codex_auto_switch_enabled = not self.settings.codex_auto_switch_enabled
            self._save_and_rebuild()
            if self.settings.codex_auto_switch_enabled:
                self.refresh_async(full=True)

        def _make_strategy(self, name):
            def cb(_sender):
                try:
                    set_setting(self.switcher.backup_dir, "autoswitch.strategy", name)
                except Exception as e:
                    rumps.alert(title="agent-swap", message=f"Couldn't set strategy: {e}")
                    return
                self._restart_engine()
                self.rebuild_menu()
            return cb

        def _make_threshold(self, pct):
            def cb(_sender):
                try:
                    set_setting(self.switcher.backup_dir, "autoswitch.threshold", str(pct))
                except Exception as e:
                    rumps.alert(title="agent-swap", message=f"Couldn't set threshold: {e}")
                    return
                self._restart_engine()  # apply immediately if running
                self.rebuild_menu()
            return cb

    MenuBarApp().run()
    return 0
