# agent-swap — agent guide

## Adding support for another agent: copy the Claude way first

Before proposing a new mechanism for another agent (Codex, BytePlus, ...), read how the Claude side already does the same job and start from it.

- Account switching: Claude swaps the credential file and keeps one backup per account under the backup root. Codex does the same (`codex_accounts.py`, store `<backup root>/codex/<n>.json`).
- Menu bar: "like Claude" means the same place and shape, not only the same function. Codex logins are top-level rows with a check on the live one, like Claude accounts, not a submenu.
- 2026-12-14: a separate `CODEX_HOME` folder per account was proposed first. The person had to point out that agent-swap already swaps login files for Claude, and the plan changed to a swap.

## Codex logins

- Usage per saved login (`read_slot_usage`) uses the stored access token only and never refreshes. Codex rotates refresh tokens, so a refresh from agent-swap would invalidate the saved copy. An expired token shows "token expired — switch to it to renew".
- `codex login` fails when `CODEX_HOME` points to a folder that does not exist. Create it first: `mkdir -m 700 ~/.codex-login-new`.

## Tests

- `tests/conftest.py` guards the real stores with an audit hook. To reach the real home inside a test, use `conftest._HOME_AT_FREEZE_TIME`; `_REAL_PATH_HOME()` in `tests/test_real_store_guard.py` resolves to the isolated test home.
- Run only the tests for the changed scope, e.g. `uv run pytest tests/test_codex_accounts.py tests/test_menubar.py`.

## Installed copy

`uv tool install --force --reinstall "agent-swap[menubar] @ file://<path>"` makes the menu bar (`com.cswap.menubar`) run from `<path>`. Before removing a worktree that was installed this way, reinstall from the main checkout, then `launchctl kickstart -k gui/$(id -u)/com.cswap.menubar`.
