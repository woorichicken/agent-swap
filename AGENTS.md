# agent-swap — agent guide

## Adding support for another agent: copy the Claude way first

Before proposing a new mechanism for another agent (Codex, BytePlus, ...), read how the Claude side already does the same job and start from it.

- Account switching: Claude swaps the credential file and keeps one backup per account under the backup root. Codex does the same (`codex_accounts.py`, store `<backup root>/codex/<n>.json`).
- Menu bar: "like Claude" means the same place and shape, not only the same function. Codex logins are top-level rows with a check on the live one, like Claude accounts, not a submenu.
- 2026-12-14: a separate `CODEX_HOME` folder per account was proposed first. The person had to point out that agent-swap already swaps login files for Claude, and the plan changed to a swap.

## Codex logins

- Usage per saved login (`read_slot_usage`) uses the stored access token only and never refreshes. Codex rotates refresh tokens, so a refresh from agent-swap would invalidate the saved copy. An expired token shows "token expired — switch to it to renew" ("run codex to renew it" for the login in use).
- `codex login` fails when `CODEX_HOME` points to a folder that does not exist. Create it first: `mkdir -m 700 ~/.codex-login-new`.

## Running Codex sessions do not follow a switch (checked 2026-12-15)

- openai/codex `codex-rs/login/src/auth/manager.rs` `reload_if_account_id_matches`: a running Codex re-reads `auth.json` only when the file holds the account it started with; a different account is skipped and the session fails with "signed in to another account". Its own token refresh writes only if the file still has its refresh token (`persist_rotation`), so it does not overwrite a switch.
- So the way to move a conversation is close it and `codex resume <id>`; `aswap codex recent` lists the commands. Resuming a conversation started on another login was not tried yet (the other login was at its 5h limit).
- Other tools, checked 2026-12-15: `Loongphy/codex-auth`, `shx2005/codex-account-switcher` swap the file and ask for a restart (same as here). `Lampese/codex-switcher` closes Codex, switches, then `codex queue --thread <id> --message "Continue the previous task."` and opens `codex://threads/<id>` (`src-tauri/src/commands/session_recovery.rs`). Switching without a restart needs a local proxy that swaps the auth header per request (`isxlan0/Codex_AccountSwitch`) or a Codex fork (`Loongphy/codext`).

## Devin usage

- `devin_usage.py` never makes a caller wait: `read_devin_usage` returns the state file and starts `python -m claude_swap.devin_usage` when a read is due. Keep it that way, because a macOS dialog can hold `devin` with no output at all.
- `devin` is started through `/bin/sh`: `subprocess.Popen` returns only after `exec` succeeds, so starting it directly could block with no timeout.
- `devin` 3000.18.2 sends the names and descriptions in `~/.agents/skills` to its server even with every import setting off (measured 2026-12-24). Always open it with the separate home from `_prepare_home`.
- Type only after devin's own prompt is on the screen. Enter on a login or update question would answer it.

## Antigravity usage

- The menu bar opens `agy` every 10 minutes to read `/usage`. Type and press Enter only while the input line between the two rules is on the screen: Enter on the login menu picks "Continue with Google" and opens the browser. A signed-in Mac can get that menu too, when it wakes without a network.
- `agy` 1.6.4 leaves "You are currently not signed in" on the screen after it signs in, so that text does not mean a login is needed.

## Keychain timeouts

- `securityd` keeps a request after its `security` client is killed, and it has 100 threads. Unanswered reads therefore wait longer each time (`KEYCHAIN_RECHECK_COOLDOWN_MAX_S`). A fixed one-minute retry is the likely cause of a hang on 2026-12-25 that stopped every other Keychain user on that Mac.

## Tests

- `tests/conftest.py` guards the real stores with an audit hook. To reach the real home inside a test, use `conftest._HOME_AT_FREEZE_TIME`; `_REAL_PATH_HOME()` in `tests/test_real_store_guard.py` resolves to the isolated test home.
- Run only the tests for the changed scope, e.g. `uv run pytest tests/test_codex_accounts.py tests/test_menubar.py`.
- `tests/conftest.py` points `ASWAP_DEVIN_BIN` at a missing file, so no test opens the real `devin`.

## Installed copy

`uv tool install --force --reinstall "agent-swap[menubar] @ file://<path>"` makes the menu bar (`com.cswap.menubar`) run from `<path>`. Before removing a worktree that was installed this way, reinstall from the main checkout, then `launchctl kickstart -k gui/$(id -u)/com.cswap.menubar`.

Before you say which version is installed, and again right before you install, compare the installed code with an up-to-date `main` checkout. Another session may have installed one since you last looked. No output means they are the same:

`diff -rq -x __pycache__ src/claude_swap "$(uv tool dir)"/agent-swap/lib/python*/site-packages/claude_swap`

## CLI Manager usage plugin

- CLI Manager 1.65+ reads `usage.read` from `climanager-usage.mjs`. Keep the root manifest and server standalone. Use the installed `aswap list --json` through the login shell, with the usual per-account polling policy. Read the list from descriptor 3, not stdout: shell startup files may print text or leave a background process holding the pipe. The server shares one read and waits 60 seconds after it finishes before starting another. Codex and Muse run on each uncached list call.
- Keep accounts with a non-ok status in the list even when they have no windows. Cap usage at 100% and omit negative or nonnumeric readings.
- After 12 seconds, reply while the read continues for up to 45 seconds total. At that deadline or after a failure, reuse the last success with its original `readAt` for up to 30 minutes after it finished. Check its age on every request, including during the 60-second wait. A worker owns the login shell and handles a lost server connection. On shutdown or timeout it checks PID, parent PID and start time twice before stopping descendants, including those in separate sessions. It sends `aswap` SIGINT first and waits up to 12 seconds before SIGKILL, because a renewed login that is not saved yet would be lost.
- Run `node --test tests/climanager-usage.test.mjs` with Node 22. The tests supply a temporary home, login shell and fake `aswap`.
