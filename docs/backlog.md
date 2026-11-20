# Backlog

Ideas parked for later. Each item says what is true today and what would trigger the work.

| # | Idea | Today | Trigger |
|---|---|---|---|
| 1 | Notify when Codex 5h / weekly usage crosses a threshold (e.g. 80%) | Menu shows the number only (`weekly 35%`); Claude has auto-switch, Codex has nothing | Running out of Codex weekly quota without noticing |
| 2 | Show reading age on agent rows (`· 3m ago`) and mark stale values | A failed read keeps the previous lines silently | A stale number is mistaken for a live one |
| 3 | Menu bar title source: Claude / Codex / highest % | Title shows Claude usage only | Codex becomes the main daily agent |
| 4 | Muse: 7-day estimated cost next to today | Today's estimate only | Weekly cost review |
| 5 | Codex multi-account save & switch (`~/.codex/auth.json` per account) | One Codex login; "Sign in" replaces it | Needs a decision: refresh-token rotation may log the saved copy out |
| 6 | Antigravity (`agy`) remaining quota & reset times | `agy` v1.5.13 exposes `/usage` and `/credits` only in its interactive TUI (no non-interactive CLI quota command or local quota file), so `agent-swap` shows masked account, login state, and 7-day recent conversations only | `agy` adds a non-interactive usage/quota CLI command (e.g. `agy usage --json`) or writes quota snapshots locally |

Measured 2026-11-05: one Codex usage read takes ~1.0 s (app-server start), Muse local read ~0 s — refresh cost is not a concern.
Measured 2026-11-20: Antigravity local read (`cli.log` + `conversation_summaries.db`) takes ~0 s — no subprocess spawned.
