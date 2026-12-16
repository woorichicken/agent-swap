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
| 9 | Auto-continue conversations after a Codex switch | `aswap codex recent` prints resume commands; nothing closes or continues sessions. `Lampese/codex-switcher` closes Codex and runs `codex queue --thread <id> --message "Continue the previous task."` (`codex queue` exists in 0.177.3) | Reopening sessions by hand after auto-switches becomes a chore; needs a decision on closing running sessions (CLI Manager sessions included) |
| 10 | Show weekly quota that will reset unused (e.g. `≈40% unused at reset`) in `list` and the menu bar | Pace projections (`projectedExhaustionAt`, `willLastToReset`) are JSON-only by decision (issue #125: a linear burn rate looks falsely precise). Choosing `consume-first` / `priority-consume-first` already spends sooner-resetting quota first (README "Which strategy") | Quota keeps resetting unused under `best`, or #125 is revisited |
| 11 | Codex auto-switch ranks targets by soonest weekly reset under `weekly-first` / `consume-first` | `pick_auto_target` takes the lowest peak below the line and ignores resets; it switches only at the line because a switch breaks running Codex sessions | A second Codex login resets unused while the other is near its line |
| 12 | Plan size in the all-over-the-lines ranking | When every account is over its lines the engine ranks by raw headroom %, so 1% of a Max 20x and 1% of a Pro count the same (`autoswitch.py` all-above branch) | A switch to a small plan with less real quota left is noticed |
| 13 | Menu bar: say whether the keychain alert is about the menu bar running under launchd | The alert asks to relaunch with `cswap menubar` from a Terminal; whether it fires under the LaunchAgent was not checked (2026-12-16 review) | The alert appears while the menu bar runs as a service |
| 14 | Use the alias wherever an account is named (`status`, switch history, `switch` messages) | `list` and the auto-switch notification use the alias (2026-12-16); `cswap status`, `Switched to Account-3 (…)` and the menu's switch history (parsed from the `Switched from account X to Y` log line) still use numbers | Someone mixes up accounts by number |
| 15 | Menu bar "Add setup-token": email optional, and say usage needs `usage.headerProbe` | The CLI takes the email as optional; the menu bar dialog requires it and says nothing about why usage stays empty after adding | A setup-token added from the menu bar shows no usage |
| 16 | Plain words for the other agents' failure codes | BytePlus shows `unavailable (exit code 1)`, Antigravity `probe failed: OSError: …` and `Quota unavailable (…)` (agent_usage.py) — the cause behind each code was not checked (2026-12-16 review) | Someone has to look up what a code means |
| 17 | One app name in the menu bar | The menu header says claude-swap while Quit and alerts say agent-swap | Next menu bar layout change |
| 18 | After `cswap add`, one line on what to do next | Success prints the saved slot only; nothing says to `/login` the next account or try `aswap list` | First-run feedback |

Measured 2026-11-05: one Codex usage read takes ~1.0 s (app-server start), Muse local read ~0 s — refresh cost is not a concern.
Measured 2026-11-20: Antigravity PTY `/usage` probe takes ~6 s cold (cached 10 min -> ~0 s warm; local log/DB read ~0 s).
