# Backlog

Ideas parked for later. Each item says what is true today and what would trigger the work.

| # | Idea | Today | Trigger |
|---|---|---|---|
| 1 | Notify when Codex 5h / weekly usage crosses a threshold (e.g. 80%) | Codex auto-switch moves to another saved login at the Claude threshold (2026-12-15); with one login, or none with room, the menu bar notifies once at the line, not earlier | Running out of Codex weekly quota without noticing |
| 2 | Show reading age on agent rows (`· 3m ago`) and mark stale values | A failed read keeps the previous lines silently | A stale number is mistaken for a live one |
| 3 | Menu bar title source: Claude / Codex / highest % | Title shows Claude usage only | Codex becomes the main daily agent |
| 4 | Muse: 7-day estimated cost next to today | Today's estimate only | Weekly cost review |
| 5 | Codex menu "Sign in" saves the live login first | Menu bar lists saved Codex logins with a check on the live one and switches on click (2026-12-14); "Sign in" still runs a plain `codex login` that replaces the live login. | Someone loses a Codex login by signing in from the menu |
| 6 | Antigravity (`agy`) native non-interactive quota CLI | Currently reads `/usage` via a PTY + `pyte` (cached 10 min, 40s timeout) because `agy` v1.5.13 has no non-interactive quota subcommand | `agy` adds a lightweight `agy usage --json` (or local quota cache) so we can drop the PTY probe |
| 7 | Fix `tests/test_agent_usage.py::test_byteplus_line_uses_existing_style` | Fails on origin/main `49a2abc` too (checked 2026-12-14), so it is not caused by the Codex accounts branch | Next change to the BytePlus row |
| 8 | Codex row labels the primary window by its length, not always `5h` | `agent_usage.py` names `primary` "5h"; on a Pro login whose primary window is 7 days, `aswap list` shows `Codex · 5h 0% (6d 23h)` (seen 2026-12-15 after the auto-switch) | Next change to the Codex row |
| 9 | Auto-continue conversations after a Codex switch | `aswap codex recent` prints resume commands; nothing closes or continues sessions. `Lampese/codex-switcher` closes Codex and runs `codex queue --thread <id> --message "Continue the previous task."` (`codex queue` exists in 0.177.3) | Reopening sessions by hand after auto-switches becomes a chore; needs a decision on closing running sessions (CLI Manager sessions included) |

Measured 2026-11-05: one Codex usage read takes ~1.0 s (app-server start), Muse local read ~0 s — refresh cost is not a concern.
Measured 2026-11-20: Antigravity PTY `/usage` probe takes ~6 s cold (cached 10 min -> ~0 s warm; local log/DB read ~0 s).
