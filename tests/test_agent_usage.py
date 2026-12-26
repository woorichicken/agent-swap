"""Exercise actual subprocesses and CLI output without touching real accounts."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import agent_usage
from claude_swap.agent_usage import read_other_agents
from claude_swap.cli import main
from claude_swap.switcher import ClaudeAccountSwitcher


# The fake agents below are shebang scripts and the reader relies on POSIX
# process groups (start_new_session). Neither exists on Windows, and the
# Codex/Muse readers are only wired into the macOS menu bar.
pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX-only: shebang fake agents and process groups"
)


LIMITS = {
    "primary": {"usedPercent": 0, "resetsAt": 1793770000},
    "secondary": {"usedPercent": 67.5, "resetsAt": 1794000000},
    "credits": {"balance": "12.50", "hasCredits": True},
    "planType": "plus",
}


@pytest.fixture(autouse=True)
def missing_agents(monkeypatch, tmp_path):
    for name in ("CODEX", "MUSE", "AGY", "ARKCLI"):
        monkeypatch.setenv(f"ASWAP_{name}_BIN", str(tmp_path / f"missing-{name}"))


@pytest.fixture
def executable(tmp_path, monkeypatch):
    def create(agent: str, script: str) -> Path:
        binary = tmp_path / f"fake {agent}"
        binary.write_text(f"#!{sys.executable}\n" + textwrap.dedent(script))
        binary.chmod(0o755)
        monkeypatch.setenv(f"ASWAP_{agent.upper()}_BIN", str(binary))
        return binary
    return create


def codex_script(limits=LIMITS, *, before="", after="") -> str:
    # Assert the real wire order and IDs, rather than mocking subprocess I/O.
    return f"""
import json, sys
assert sys.argv[1:] == ['app-server']
{before}
request = json.loads(sys.stdin.readline())
assert request == {{'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {{'clientInfo': {{'name': 'agent-swap', 'version': '0.1.0'}}}}}}
print(json.dumps({{'method': 'notification', 'params': {{}}}}), flush=True)
print(json.dumps({{'id': 1, 'result': {{'userAgent': 'fake'}}}}), flush=True)
assert json.loads(sys.stdin.readline()) == {{'jsonrpc': '2.0', 'method': 'initialized'}}
assert json.loads(sys.stdin.readline()) == {{'jsonrpc': '2.0', 'id': 2, 'method': 'account/rateLimits/read'}}
print(json.dumps({{'id': 2, 'result': {{'rateLimits': {limits!r}}}}}), flush=True)
{after}
"""


def test_codex_handshake_and_complete_reading(executable):
    executable("codex", codex_script(after="import time; time.sleep(60)"))
    result = agent_usage.read_codex_usage()
    assert result == {"status": "ok", **LIMITS}
    assert agent_usage.format_other_agents({"codex": result}) == [
        "Codex · 5h 0% · weekly 67.5% · Credits 12",
    ]


def test_missing_codex_is_unavailable_and_missing_muse_is_omitted():
    result = read_other_agents()
    assert result == {"codex": {"status": "unavailable", "reason": "not installed"}}
    assert "unavailable (not installed)" in agent_usage.format_other_agents(result)[0]
    assert "0%" not in agent_usage.format_other_agents(result)[0]


def test_readers_run_concurrently_and_isolate_unexpected_errors(monkeypatch):
    barrier = threading.Barrier(2)

    def codex():
        barrier.wait(timeout=2)
        raise RecursionError("nested response")

    def muse():
        barrier.wait(timeout=2)
        return {"status": "ok", "allowance": None, "reason": "no_allowance"}

    monkeypatch.setattr(agent_usage, "read_codex_usage", codex)
    monkeypatch.setattr(agent_usage, "read_muse_usage", muse)
    result = read_other_agents()
    assert result["codex"]["status"] == "unavailable"
    assert "RecursionError" in result["codex"]["reason"]
    assert result["muse"]["status"] == "ok"


def test_codex_over_limit_percentage_is_still_readable(executable):
    executable("codex", codex_script({**LIMITS, "primary": {"usedPercent": 101, "resetsAt": None}}))
    result = agent_usage.read_codex_usage()
    assert result["status"] == "ok"
    assert "5h 101%" in agent_usage.format_other_agents({"codex": result})[0]


def test_muse_terminal_control_characters_are_removed():
    lines = agent_usage.format_other_agents({"muse": {
        "status": "ok", "allowance": {"quota": "\u009b31m\u202etext"},
    }})
    assert all(character.isprintable() for character in lines[0])


@pytest.mark.parametrize("script,reason", [
    ("print('not json', flush=True)", "JSONDecodeError"),
    ("print('[]', flush=True)", "malformed JSON-RPC response"),
    ("print('{\"id\":1,\"error\":{\"code\":-1}}', flush=True)", "JSON-RPC error"),
    ("print('{\"id\":1,\"result\":null}', flush=True)", "malformed initialize response"),
    ("pass", "exited without a response"),
    ("import sys; sys.stdout.buffer.write(b'\\xff\\n')", "UnicodeDecodeError"),
])
def test_codex_malformed_or_failed_response(executable, script, reason):
    executable("codex", script)
    result = agent_usage.read_codex_usage()
    assert result["status"] == "unavailable"
    assert reason in result["reason"]


@pytest.mark.parametrize("limits", [
    None, {}, {"primary": []}, {"primary": {"usedPercent": True}},
    {"primary": {"usedPercent": "0"}},
    {"primary": {"usedPercent": float("nan")}},
    {"primary": {"usedPercent": 20, "resetsAt": "tomorrow"}},
    {**LIMITS, "credits": []}, {**LIMITS, "planType": []},
])
def test_codex_rejects_invalid_limits(executable, limits):
    # repr(nan) is not Python source, so use JSON to round-trip these fixtures.
    script = codex_script().replace(repr(LIMITS), f"json.loads({json.dumps(limits)!r})")
    executable("codex", script)
    assert agent_usage.read_codex_usage()["status"] == "unavailable"


def test_codex_partial_limit_and_unknown_credits(executable):
    executable("codex", codex_script({"secondary": LIMITS["secondary"]}))
    result = agent_usage.read_codex_usage()
    assert result["primary"] is None
    assert result["credits"] == {"balance": None, "hasCredits": None}
    line = agent_usage.format_other_agents({"codex": result})[0]
    assert "5h n/a" in line
    assert "Credits n/a" in line


def test_codex_stderr_cannot_block_protocol(executable):
    executable("codex", codex_script(before="sys.stderr.write('x' * 200000)"))
    assert agent_usage.read_codex_usage()["status"] == "ok"


def test_codex_partial_line_times_out(executable):
    executable("codex", "import sys, time; sys.stdout.write('{'); sys.stdout.flush(); time.sleep(60)")
    started = time.monotonic()
    assert agent_usage.read_codex_usage(timeout=0.2) == {
        "status": "unavailable", "reason": "timed out",
    }
    assert time.monotonic() - started < 3


def test_codex_oversized_response(executable, monkeypatch):
    monkeypatch.setattr(agent_usage, "MAX_RESPONSE_BYTES", 100)
    executable("codex", "print('x' * 101, flush=True)")
    assert agent_usage.read_codex_usage()["reason"] == "response too large"


@pytest.mark.parametrize("allowance,reason,expected", [
    (None, "no_allowance", "Muse · no plan allowance"),
    ({"used": 12, "limit": 100}, None, "Muse · used:12 · limit:100"),
    ({"nested": {"remaining": 0}, "name": "구독"}, None,
     'Muse · nested:{"remaining": 0} · name:"구독"'),
    ({}, None, "Muse · allowance details empty"),
])
def test_muse_allowance(executable, allowance, reason, expected):
    response = {"schemaVersion": 1, "allowance": allowance, "reason": reason}
    executable("muse", f"""
        import sys
        assert sys.argv[1:] == ['usage', '--json']
        print({json.dumps(response)!r})
    """)
    result = agent_usage.read_muse_usage()
    assert result == {"status": "ok", "allowance": allowance, "reason": reason, "today": None}
    assert agent_usage.format_other_agents({"muse": result}) == [expected]


@pytest.mark.parametrize("response", ["bad", "[]", "{}", '{"schemaVersion":1,"allowance":7}'])
def test_muse_invalid_json_or_shape(executable, response):
    executable("muse", f"print({response!r})")
    assert agent_usage.read_muse_usage()["status"] == "unavailable"


def test_muse_failed_command(executable):
    executable("muse", "raise SystemExit(7)")
    assert agent_usage.read_muse_usage() == {"status": "unavailable", "reason": "exit code 7"}


@pytest.mark.parametrize("agent", ["codex", "muse"])
@pytest.mark.parametrize("succeeds", [False, True])
def test_process_group_cleanup(executable, tmp_path, agent, succeeds):
    pid_file = tmp_path / "descendant.pid"
    spawn = (
        "import subprocess, pathlib, time\n"
        f"child = subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
    )
    if succeeds and agent == "codex":
        script = codex_script(before=spawn, after="time.sleep(60)")
    elif succeeds:
        script = spawn + "print('{\"schemaVersion\":1,\"allowance\":null}', flush=True)"
    else:
        script = spawn + "time.sleep(60)"
    executable(agent, script)
    reader = getattr(agent_usage, f"read_{agent}_usage")
    result = reader(timeout=5)
    assert result["status"] == ("ok" if succeeds else "unavailable"), result
    if not succeeds:
        assert result["reason"] == "timed out"
    child_pid = int(pid_file.read_text())
    # Some CI init processes briefly retain killed children as zombies.
    deadline = time.monotonic() + 2
    while True:
        probe = subprocess.run(["ps", "-p", str(child_pid), "-o", "stat="], capture_output=True, text=True)
        if probe.returncode != 0 or "Z" in probe.stdout:
            break
        assert time.monotonic() < deadline, f"agent helper {child_pid} survived cleanup"
        time.sleep(0.02)


@pytest.mark.parametrize("agent", ["codex", "muse"])
def test_unlaunchable_executable_is_unavailable(executable, agent):
    binary = executable(agent, "pass")
    binary.write_text("not an executable format")
    result = getattr(agent_usage, f"read_{agent}_usage")()
    assert result["status"] == "unavailable"
    assert "OSError" in result["reason"]


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("has_accounts", [False, True])
def test_list_appends_other_agents(executable, monkeypatch, temp_home, capsys, json_output, has_accounts):
    executable("codex", codex_script())
    executable("muse", "print('{\"schemaVersion\":1,\"allowance\":null,\"reason\":\"no_allowance\"}')")
    monkeypatch.setattr(agent_usage, "read_other_agents", read_other_agents)
    switcher = ClaudeAccountSwitcher()
    if has_accounts:
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, {"accounts": {}, "sequence": []})
    with patch.object(switcher, "_first_run_setup"), \
         patch("claude_swap.switcher.get_running_instances", return_value=([], [])), \
         patch.object(switcher, "_build_accounts_info", return_value=[]), \
         patch.object(switcher, "_collect_usage_entries", return_value={}), \
         patch.object(switcher, "_plans_for_pass", return_value={}):
        result = switcher.list_accounts(json_output=json_output)
    output = capsys.readouterr().out
    if json_output:
        assert output == ""
        assert result["otherAgents"]["codex"]["primary"] == LIMITS["primary"]
        assert result["otherAgents"]["muse"]["allowance"] is None
    else:
        assert result is None
        assert output.endswith(
            "Other agents:\n"
            "  Codex · 5h 0% · weekly 67.5% · Credits 12\n"
            "  Muse · no plan allowance\n"
        )


@pytest.mark.parametrize("command", ["aswap", "cswap", "agent-swap", "claude-swap"])
def test_cli_json_has_other_agents(executable, monkeypatch, temp_home, capsys, command):
    executable("codex", codex_script())
    monkeypatch.setattr(agent_usage, "read_other_agents", read_other_agents)
    monkeypatch.setattr(sys, "argv", [command, "list", "--json"])
    main()
    result = json.loads(capsys.readouterr().out)
    assert result["accounts"] == []
    assert result["otherAgents"] == {"codex": {"status": "ok", **LIMITS}}


def _muse_home(tmp_path, monkeypatch):
    home = tmp_path / "muse"
    (home / "model-catalog").mkdir(parents=True)
    (home / "model-catalog" / "c.json").write_text(json.dumps({"rows": [
        {"model_id": "muse-spark-1.3-contributor", "cost": {"input": "0.10", "output": "0.20", "cached": "0.002", "currency": "USD"}},
        {"model_id": "muse-image-1.0", "cost": None},
    ]}), encoding="utf-8")
    monkeypatch.setenv("ASWAP_MUSE_HOME", str(home))
    return home


def test_muse_local_usage_sums_today_and_prices_from_catalog(tmp_path, monkeypatch):
    from datetime import date
    home = _muse_home(tmp_path, monkeypatch)
    day = date(2026, 11, 4)
    log = home / "sessions" / "2026" / "11" / "04" / "s1" / "session.jsonl"
    log.parent.mkdir(parents=True)
    events = [
        {"payload": {"event": {"model": "muse-spark-1.3-contributor", "usage": {"input_tokens": 1_000_000, "cache_read_tokens": 400_000, "output_tokens": 100_000}}}},
        {"payload": {"event": {"model": None, "usage": {"input_tokens": 2_000, "output_tokens": 10}}}},  # counted with the same session's model
        {"payload": {"other": "no usage"}},
    ]
    log.write_text("\n".join(json.dumps(e) for e in events) + "\nnot json\n", encoding="utf-8")
    t = agent_usage.read_muse_local_usage(day)
    assert t["requests"] == 2 and t["input"] == 1_002_000 and t["cached"] == 400_000 and t["output"] == 100_010
    expected = (600_000 * 0.10 + 400_000 * 0.002 + 100_000 * 0.20 + 2_000 * 0.10 + 10 * 0.20) / 1e6
    assert abs(t["cost"] - expected) < 1e-9 and t["priced"] is True
    line = agent_usage.format_other_agents({"muse": {"status": "ok", "allowance": None, "reason": "no_allowance", "today": t}})[0]
    assert line.startswith("Muse · today 2 req · ~$0.08 · Input 1.0M (cached 400K) · output 100K")


def test_muse_local_usage_none_without_todays_folder(tmp_path, monkeypatch):
    from datetime import date
    _muse_home(tmp_path, monkeypatch)
    assert agent_usage.read_muse_local_usage(date(2026, 11, 4)) is None


def test_agent_menu_rows_split_headline_and_details():
    codex = {"status": "ok", "primary": {"usedPercent": 1, "resetsAt": None},
             "secondary": {"usedPercent": 35, "resetsAt": None},
             "credits": {"balance": "60217.6", "hasCredits": True}, "planType": "plus"}
    assert agent_usage.agent_menu_rows("codex", codex) == (
        "5h 1% · weekly 35%", ["5h 1%", "weekly 35%", "Credits 60,218", "Plan plus"])
    muse = {"status": "ok", "allowance": None, "reason": "no_allowance",
            "today": {"requests": 3, "input": 2_000_000, "cached": 1_500_000,
                      "output": 4_000, "cost": 0.123, "priced": True}}
    headline, details = agent_usage.agent_menu_rows("muse", muse)
    assert headline == "today 3 req · ~$0.12"
    assert details[0] == "Input 2.0M (cached 1.5M) · output 4K"
    assert details[-1] == "No plan allowance"
    assert agent_usage.agent_menu_rows("muse", {"status": "unavailable", "reason": "timed out"}) == (
        "unavailable (timed out)", [])
    agy_no_quota = {
        "status": "ok",
        "loggedIn": True,
        "account": "ali***",
        "plan": None,
        "conversations": {"recent7d": 4, "total": 23},
        "quota": None,
        "reason": "pyte not installed",
    }
    headline, details = agent_usage.agent_menu_rows("antigravity", agy_no_quota)
    assert headline == "ali*** · signed in · 4 recent (7d)"
    assert details == [
        "Conversations 4 in 7d · 23 total",
        "Quota unavailable (pyte not installed)",
    ]


_AGY_SAMPLE_SCREEN = """\
  ▄▀▀      ▀▀▄
────────────────────────────────────────────────────────────────────────────────
>
────────────────────────────────────────────────────────────────────────────────
└ Models & Quota

  Account: alice@example.com (Google AI Pro)

GEMINI MODELS
  Models within this group: Gemini 4 Neon, Gemini 4 Hydrogen, Orchestrator (Neon), Gemini 3.8 Flash

  Weekly Limit Remaining
    [█████████████████████████████████████████████████░] 98.32%
    Refreshes in 165h 46m

  Five Hour Limit Remaining
    [██████████████████████████████████████████████░░░░] 94.12%
    Refreshes in 2h 46m


CLAUDE AND GPT MODELS
  Models within this group: Claude Opus 5.5, Claude Sonnet 5.5, GPT-OSS 120B

  Weekly Limit Remaining
    [██████████████████████████████████████████████████] 100.00%
    Quota available

  Five Hour Limit Remaining
    [██████████████████████████████████████████████████] 100.00%
    Quota available


GEMINI 4 ARGON
  For paid Pro plans, Argon quota is separate.

  Gemini 4 Argon Weekly Limit
    [██████████████████████████████████████████████████] 100.00%
    Quota available

  │Within each group, models share a weekly limit and a 5-hour limit.
  (1–37 of 38 lines)
"""


def _agy_home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "agy-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ASWAP_AGY_HOME", str(home))
    return home


def test_missing_agy_is_omitted():
    assert agent_usage.read_antigravity_usage() is None
    assert "antigravity" not in read_other_agents()


def test_parse_antigravity_usage_screen_masks_email_and_extracts_groups():
    from datetime import datetime, timezone

    now_dt = datetime(2026, 11, 20, 4, 0, tzinfo=timezone.utc)
    now = now_dt.timestamp()
    parsed = agent_usage.parse_antigravity_usage_screen(_AGY_SAMPLE_SCREEN, now=now)
    assert parsed is not None
    assert parsed["account"] == "ali***"
    assert parsed["plan"] == "Google AI Pro"
    assert "alice" not in json.dumps(parsed)
    assert "example.com" not in json.dumps(parsed)

    by_id = {g["id"]: g for g in parsed["groups"]}
    assert list(by_id) == ["gemini", "claude_gpt", "argon"]

    assert by_id["gemini"]["weekly"] == {
        "remainingPercent": 98.32,
        "usedPercent": 1.68,
        "resetsIn": "165h 46m",
        "resetsInSeconds": 165 * 3600 + 46 * 60,
        "resetsAt": round(now + 165 * 3600 + 46 * 60),
    }
    assert by_id["gemini"]["fiveHour"] == {
        "remainingPercent": 94.12,
        "usedPercent": 5.88,
        "resetsIn": "2h 46m",
        "resetsInSeconds": 2 * 3600 + 46 * 60,
        "resetsAt": round(now + 2 * 3600 + 46 * 60),
    }
    assert by_id["claude_gpt"]["fiveHour"]["usedPercent"] == 0.0
    assert by_id["claude_gpt"]["weekly"]["usedPercent"] == 0.0
    assert by_id["claude_gpt"]["weekly"]["resetsIn"] is None
    assert by_id["argon"]["fiveHour"] is None
    assert by_id["argon"]["weekly"]["usedPercent"] == 0.0

    reading = {
        "status": "ok",
        "loggedIn": True,
        "account": parsed["account"],
        "plan": parsed["plan"],
        "conversations": {"recent7d": 4, "total": 23},
        "quota": {"fetchedAt": now, "plan": parsed["plan"], "groups": parsed["groups"]},
        "reason": None,
    }
    headline, details = agent_usage.agent_menu_rows(
        "antigravity", reading, now=now, tz=timezone.utc
    )
    assert headline == "Pro · Gemini 5h 6% · 7d 2% · Claude/GPT 5h 0% · 7d 0%"
    assert details == [
        "Gemini · 5h 6% (94% left · resets 2h 46m, 06:46) · 7d 2% (98% left · resets 6d 21h, Nov 27 01:46)",
        "Claude/GPT · 5h 0% (100% left) · 7d 0% (100% left)",
        "Argon · 7d 0% (100% left)",
        "Account ali*** · Google AI Pro · 4 recent (7d) · 23 total",
    ]
    assert agent_usage.format_other_agents({"antigravity": reading}) == [
        "Antigravity · Pro · Gemini 5h 6% · 7d 2% · Claude/GPT 5h 0% · 7d 0%"
    ]


def test_parse_antigravity_usage_screen_without_plan_and_empty_screen():
    no_plan = _AGY_SAMPLE_SCREEN.replace(" (Google AI Pro)", "")
    parsed = agent_usage.parse_antigravity_usage_screen(no_plan)
    assert parsed is not None
    assert parsed["account"] == "ali***"
    assert parsed["plan"] is None
    assert agent_usage.parse_antigravity_usage_screen("just a prompt >") is None


def test_agy_reads_masked_auth_and_conversations_from_sqlite(executable, tmp_path, monkeypatch):
    import sqlite3
    from datetime import datetime, timedelta, timezone

    executable("agy", "pass")
    home = _agy_home(tmp_path, monkeypatch)
    log_dir = home / "log"
    log_dir.mkdir()
    log_file = log_dir / "cli-20261120_110000.log"
    log_file.write_text(
        "\n".join([
            "I1120 11:00:00.100000 100 quota_manager.go:36] doRefreshQuota: skipped (not logged in)",
            "I1120 11:00:00.200000 100 server_oauth.go:221] applyAuthResult: email=alice@example.com, authMethod=consumer, quotaProject=",
            "I1120 11:00:00.200010 100 server_oauth.go:226] OAuth: authenticated successfully as alice@example.com",
            'I1120 11:00:05.000000 100 input_loop.go:104] HandleUserInput called with text: "check authenticated successfully as …"',
        ]) + "\n",
        encoding="utf-8",
    )
    (home / "cli.log").symlink_to(log_file)

    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    recent_ts = (now - timedelta(days=2)).isoformat(sep=" ")
    old_ts = (now - timedelta(days=30)).isoformat(sep=" ")
    con = sqlite3.connect(home / "conversation_summaries.db")
    con.execute(
        "CREATE TABLE conversation_summaries "
        "(conversation_id TEXT, last_modified_time TEXT, app_data_dir TEXT)"
    )
    con.executemany(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
        [
            ("c1", recent_ts, "antigravity-cli"),
            ("c2", recent_ts, "antigravity-cli"),
            ("c3", old_ts, "antigravity-cli"),
            ("ide1", recent_ts, "antigravity"),  # IDE entry, not CLI
        ],
    )
    con.commit()
    con.close()

    monkeypatch.setitem(sys.modules, "pyte", None)
    reading = agent_usage.read_antigravity_usage(now=now.timestamp())
    assert reading == {
        "status": "ok",
        "loggedIn": True,
        "account": "ali***",
        "plan": None,
        "conversations": {"recent7d": 2, "total": 3},
        "quota": None,
        "reason": "pyte not installed",
    }
    serialized = json.dumps(reading)
    assert "alice" not in serialized and "example.com" not in serialized
    line = agent_usage.format_other_agents({"antigravity": reading})[0]
    assert line == (
        "Antigravity · ali*** · signed in · 2 recent (7d) · "
        "Quota unavailable (pyte not installed)"
    )


def test_agy_logout_and_short_email_masking(executable, tmp_path, monkeypatch):
    executable("agy", "pass")
    home = _agy_home(tmp_path, monkeypatch)
    (home / "cli.log").write_text(
        "I1120 11:00:00.000000 1 server_oauth.go:226] OAuth: authenticated successfully as ab@example.com\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(sys.modules, "pyte", None)
    signed_in = agent_usage.read_antigravity_usage()
    assert signed_in["loggedIn"] is True
    assert signed_in["account"] == "a***"

    (home / "cli.log").write_text(
        "I1120 11:00:00.000000 1 server_oauth.go:226] OAuth: authenticated successfully as ab@example.com\n"
        "I1120 11:05:00.000000 1 server_oauth.go:192] Logging out current user\n",
        encoding="utf-8",
    )
    logged_out = agent_usage.read_antigravity_usage()
    assert logged_out["loggedIn"] is False
    assert logged_out["account"] is None
    assert logged_out["reason"] == "not signed in"
    assert agent_usage.format_other_agents({"antigravity": logged_out}) == [
        "Antigravity · not signed in · 0 recent (7d) · Quota unavailable (not signed in)"
    ]


def test_agy_falls_back_to_conversations_dir_when_summaries_db_missing(executable, tmp_path, monkeypatch):
    import os

    executable("agy", "pass")
    home = _agy_home(tmp_path, monkeypatch)
    conv_dir = home / "conversations"
    conv_dir.mkdir()
    now = 1_795_140_000.0
    recent = conv_dir / "recent.db"
    old = conv_dir / "old.db"
    recent.write_bytes(b"")
    old.write_bytes(b"")
    os.utime(recent, (now - 3600, now - 3600))
    os.utime(old, (now - 10 * 86400, now - 10 * 86400))

    reading = agent_usage.read_antigravity_usage(now=now)
    assert reading["loggedIn"] is False
    assert reading["conversations"] == {"recent7d": 1, "total": 2}


def test_agy_pty_probe_caches_masks_and_reaps_process_group(executable, tmp_path, monkeypatch):
    pytest.importorskip("pyte")
    pid_file = tmp_path / "agy-child.pid"
    cache_path = tmp_path / "agy-cache.json"
    monkeypatch.setenv("ASWAP_AGY_CACHE", str(cache_path))
    home = _agy_home(tmp_path, monkeypatch)
    (home / "cli.log").write_text(
        "I1120 11:00:00.000000 1 server_oauth.go:226] OAuth: authenticated successfully as alice@example.com\n",
        encoding="utf-8",
    )
    script = f"""
import pathlib, subprocess, sys, time
child = subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(60)'],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))
sys.stdout.write('\\x1b[2J\\x1b[H────────────────────────────────\\r\\n> \\r\\n────────────────────────────────\\r\\n')
sys.stdout.flush()
buf = ''
while '/usage' not in buf:
    ch = sys.stdin.read(1)
    if not ch:
        break
    buf += ch
screen = {_AGY_SAMPLE_SCREEN!r}.replace('\\n', '\\r\\n')
sys.stdout.write('\\x1b[2J\\x1b[H' + screen)
sys.stdout.flush()
time.sleep(60)
"""
    executable("agy", script)
    now = 1_795_140_000.0
    reading = agent_usage.read_antigravity_usage(now=now)
    assert reading is not None
    assert reading["reason"] is None
    assert reading["plan"] == "Google AI Pro"
    assert reading["account"] == "ali***"
    assert reading["quota"]["groups"][0]["fiveHour"]["usedPercent"] == 5.88
    assert reading["quota"]["groups"][0]["weekly"]["usedPercent"] == 1.68

    # Raw email must never appear in the reading or cache file.
    cache_text = cache_path.read_text(encoding="utf-8")
    assert "alice" not in cache_text and "example.com" not in cache_text

    # Spawned descendant must be reaped cleanly when probe finishes.
    child_pid = int(pid_file.read_text())
    deadline = time.monotonic() + 2
    while True:
        probe = subprocess.run(["ps", "-p", str(child_pid), "-o", "stat="], capture_output=True, text=True)
        if probe.returncode != 0 or "Z" in probe.stdout:
            break
        assert time.monotonic() < deadline, f"agy descendant {child_pid} survived cleanup"
        time.sleep(0.02)

    # Second read within TTL must hit cache without spawning agy again.
    def fail_probe(*_a, **_kw):
        raise AssertionError("should have used cache")

    monkeypatch.setattr(agent_usage, "_probe_antigravity_quota", fail_probe)
    cached_reading = agent_usage.read_antigravity_usage(now=now + 300)
    assert cached_reading["quota"]["groups"][0]["fiveHour"]["usedPercent"] == 5.88


_AGY_RULE = "─" * 32
_AGY_PROMPT = (
    "Welcome to the Antigravity CLI. You are currently not signed in.\n"
    f"{_AGY_RULE}\n>\n{_AGY_RULE}\n? for shortcuts\n"
)
_AGY_LOGIN_MENU = (
    "Welcome to the Antigravity CLI. You are currently not signed in.\n"
    "Select login method:\n> 1. Continue with Google\n  2. Use enterprise SSO\n"
    "↑/↓ Navigate · enter Select\n"
)
_AGY_TRUST_MENU = (
    "Do you trust the contents of this project?\n"
    "> Yes, I trust this folder\n  No, exit\n↑/↓ Navigate · enter Confirm\n"
)


def _agy_key_logger(keys_file: Path, first: str, after_slash: str | None = None) -> str:
    """A fake agy that shows ``first`` and records every key it is sent."""
    return f"""
import pathlib, sys, tty
tty.setraw(0)
def show(text):
    sys.stdout.write('\\x1b[2J\\x1b[H' + text.replace('\\n', '\\r\\n'))
    sys.stdout.flush()
show({first!r})
keys = ''
while True:
    ch = sys.stdin.read(1)
    if not ch:
        break
    keys += ch
    pathlib.Path({str(keys_file)!r}).write_text(repr(keys))
    if ch == '\\r':
        break
    if ch == '/' and {after_slash!r}:
        show({after_slash!r})
"""


@pytest.mark.parametrize("menu, reason", [
    (_AGY_LOGIN_MENU, "not signed in"),
    (_AGY_TRUST_MENU, "no prompt"),
])
def test_agy_probe_types_nothing_into_a_question(executable, tmp_path, menu, reason):
    pytest.importorskip("pyte")
    keys_file = tmp_path / "keys"
    binary = executable("agy", _agy_key_logger(keys_file, menu))
    assert agent_usage._probe_antigravity_quota(str(binary), timeout=20.0) == (None, reason)
    assert not keys_file.exists()


def test_agy_probe_does_not_press_enter_once_a_login_menu_replaced_the_prompt(executable, tmp_path):
    pytest.importorskip("pyte")
    keys_file = tmp_path / "keys"
    binary = executable("agy", _agy_key_logger(keys_file, _AGY_PROMPT, after_slash=_AGY_LOGIN_MENU))
    assert agent_usage._probe_antigravity_quota(str(binary), timeout=20.0) == (None, "not signed in")
    assert "/usage" in keys_file.read_text()
    assert "\\r" not in keys_file.read_text()


def test_agy_probe_presses_enter_at_a_prompt_that_still_shows_the_welcome_line(executable, tmp_path):
    pytest.importorskip("pyte")
    keys_file = tmp_path / "keys"
    binary = executable("agy", _agy_key_logger(keys_file, _AGY_PROMPT))
    agent_usage._probe_antigravity_quota(str(binary), timeout=20.0)
    assert keys_file.read_text().endswith("/usage\\r'")


def test_hidden_antigravity_is_not_opened(executable, tmp_path, monkeypatch):
    opened = tmp_path / "opened"
    executable("agy", f"import pathlib; pathlib.Path({str(opened)!r}).touch()")
    home = _agy_home(tmp_path, monkeypatch)
    (home / "cli.log").write_text("authenticated successfully as alice@example.com\n", encoding="utf-8")
    monkeypatch.setenv("ASWAP_AGY_CACHE", str(tmp_path / "agy-cache.json"))
    assert "antigravity" not in read_other_agents(include_antigravity=False)
    assert not opened.exists()


def test_agy_cache_invalidates_on_ttl_and_account_change(executable, tmp_path, monkeypatch):
    executable("agy", "pass")
    home = _agy_home(tmp_path, monkeypatch)
    cache_path = tmp_path / "agy-cache.json"
    monkeypatch.setenv("ASWAP_AGY_CACHE", str(cache_path))
    now = 1_795_140_000.0
    parsed = agent_usage.parse_antigravity_usage_screen(_AGY_SAMPLE_SCREEN, now=now)
    parsed["fetchedAt"] = now
    agent_usage._write_agy_cache(parsed)

    (home / "cli.log").write_text(
        "I1120 11:00:00.000000 1 server_oauth.go:226] OAuth: authenticated successfully as alice@example.com\n",
        encoding="utf-8",
    )
    # Expired beyond 600s -> does not use cache; allow_probe=False reports cache expired.
    expired = agent_usage.read_antigravity_usage(now=now + 601, max_age=600, allow_probe=False)
    assert expired["quota"] is None and expired["reason"] == "cache expired"

    # Different signed-in account -> invalidates cache immediately.
    (home / "cli.log").write_text(
        "I1120 11:05:00.000000 1 server_oauth.go:226] OAuth: authenticated successfully as bob@example.com\n",
        encoding="utf-8",
    )
    switched = agent_usage.read_antigravity_usage(now=now + 10, max_age=600, allow_probe=False)
    assert switched["account"] == "b***"
    assert switched["quota"] is None and switched["reason"] == "cache expired"


def test_list_and_json_include_antigravity(executable, tmp_path, monkeypatch, temp_home, capsys):
    executable("codex", codex_script())
    executable("agy", "pass")
    home = _agy_home(tmp_path, monkeypatch)
    (home / "cli.log").write_text(
        "I1120 11:00:00.000000 1 server_oauth.go:226] OAuth: authenticated successfully as alice@example.com\n",
        encoding="utf-8",
    )
    now = time.time()
    parsed = agent_usage.parse_antigravity_usage_screen(_AGY_SAMPLE_SCREEN, now=now)
    parsed["fetchedAt"] = now
    agent_usage._write_agy_cache(parsed)

    monkeypatch.setattr(agent_usage, "read_other_agents", read_other_agents)
    monkeypatch.setattr(sys, "argv", ["aswap", "list", "--json"])
    main()
    payload = json.loads(capsys.readouterr().out)
    agy = payload["otherAgents"]["antigravity"]
    assert agy["status"] == "ok"
    assert agy["loggedIn"] is True
    assert agy["account"] == "ali***"
    assert agy["plan"] == "Google AI Pro"
    assert agy["quota"]["groups"][0]["fiveHour"]["usedPercent"] == 5.88
    assert "alice" not in json.dumps(payload)


# ---- BytePlus Coding Plan (arkcli usage plan) --------------------------------

_BYTEPLUS_SAMPLE = {
    "viewer": {"user_name": "example-user", "profile": "coding-plan_ap-southeast-1_personal"},
    "items": [
        {
            "product": "coding-plan",
            "edition": "personal",
            "subscribed": True,
            "periods": [
                {"label": "session", "percent": 42.43216567164179,
                 "reset_at": "2026-12-01T17:07:28+08:00"},
                {"label": "weekly", "percent": 7.107387749999999,
                 "reset_at": "2026-12-07T00:00:00+08:00"},
                {"label": "monthly", "percent": 3.5536938749999996,
                 "reset_at": "2027-01-01T23:59:59+08:00"},
            ],
            "updated_at": 1796102306,
        },
        {"product": "platform", "subscribed": False},
    ],
}


def test_codex_rows_show_time_until_each_reset():
    now = datetime.fromisoformat("2026-12-06T14:00:00+09:00").timestamp()
    kst = timezone(timedelta(hours=9))
    codex = {"status": "ok",
             "primary": {"usedPercent": 96, "resetsAt": now + 78 * 60},
             "secondary": {"usedPercent": 94, "resetsAt": now + 5 * 86400 + 17 * 3600},
             "credits": {"balance": "0", "hasCredits": False}, "planType": "plus"}
    headline, details = agent_usage.agent_menu_rows("codex", codex, now=now, tz=kst)
    assert headline == "5h 96% (1h 18m) · weekly 94% (5d 17h)"
    assert details[:2] == ["5h 96% (resets 1h 18m, 15:18)", "weekly 94% (resets 5d 17h, Dec 12 07:00)"]


def test_codex_row_without_reset_time_has_no_countdown():
    codex = {"status": "ok", "primary": {"usedPercent": 5, "resetsAt": None}, "secondary": None,
             "credits": {"balance": None, "hasCredits": None}}
    headline, _ = agent_usage.agent_menu_rows("codex", codex)
    assert headline == "5h 5% · weekly n/a"


def _arkcli_script(body: str) -> str:
    return textwrap.dedent(body)


def test_byteplus_reads_three_periods_with_tz_aware_resets(executable):
    executable("arkcli", _arkcli_script(f"""
        import json
        print(json.dumps({_BYTEPLUS_SAMPLE!r}), flush=True)
    """))
    reading = agent_usage.read_byteplus_usage()
    assert reading["status"] == "ok"
    assert reading["subscribed"] is True
    assert reading["primary"]["usedPercent"] == 42.43216567164179
    assert reading["primary"]["resetsAt"] == datetime.fromisoformat("2026-12-01T17:07:28+08:00").timestamp()
    assert reading["secondary"]["usedPercent"] == 7.107387749999999
    assert reading["monthly"]["resetsAt"] == datetime.fromisoformat("2027-01-01T23:59:59+08:00").timestamp()


def test_byteplus_line_uses_existing_style(executable, monkeypatch):
    executable("arkcli", _arkcli_script(f"""
        import json
        print(json.dumps({_BYTEPLUS_SAMPLE!r}), flush=True)
    """))
    reading = agent_usage.read_byteplus_usage()
    now = datetime.fromisoformat("2026-12-01T15:00:00+09:00").timestamp()
    kst = timezone(timedelta(hours=9))
    headline, details = agent_usage.agent_menu_rows("byteplus", reading, now=now, tz=kst)
    assert headline == "5h 42% (3h 7m) · weekly 7% (5d 10h) · monthly 4% (31d 9h)"
    assert details[0].startswith("5h 42% (resets ")
    monkeypatch.setattr(agent_usage.time, "time", lambda: now)
    lines = agent_usage.format_other_agents({"byteplus": reading})
    assert len(lines) == 1
    assert lines[0].startswith("BytePlus · 5h 42%")
    assert "· weekly 7% (" in lines[0] and "· monthly 4% (" in lines[0]


def test_missing_arkcli_is_omitted():
    assert agent_usage.read_byteplus_usage() is None
    assert "byteplus" not in read_other_agents()


def test_byteplus_not_signed_in(executable):
    executable("arkcli", _arkcli_script("""
        import json, sys
        if sys.argv[1] == "auth":
            print(json.dumps({"logged_in": False}), flush=True)
            sys.exit(0)
        sys.exit(1)
    """))
    assert agent_usage.read_byteplus_usage() == {
        "status": "unavailable", "reason": "not signed in",
    }


def test_byteplus_expired_sso_says_sign_in_expired(executable):
    executable("arkcli", _arkcli_script("""
        import json, sys
        print(json.dumps({"ok": False, "error": {"type": "error", "message": (
            "auto-discover subscriptions: trade.list_subscribe: ark: "
            "ListSubscribeTrade requires BytePlus Ark SSO STS, please run "
            "`arkcli auth login`: identity byteplus-1 STS refresh failed: "
            "Token exchange failed: invalid_request - The request parameter "
            "refresh_token is invalid. "
        )}}), flush=True)
        sys.exit(1)
    """))
    assert agent_usage.read_byteplus_usage() == {
        "status": "unavailable", "reason": "sign-in expired — run arkcli auth login",
    }
    lines = agent_usage.format_other_agents(
        {"byteplus": agent_usage.read_byteplus_usage()}
    )
    assert lines == ["BytePlus · unavailable (sign-in expired — run arkcli auth login)"]


def test_byteplus_other_failure_keeps_exit_code(executable):
    executable("arkcli", _arkcli_script("""
        import json, sys
        print(json.dumps({"ok": False, "error": {"message": "server busy"}}), flush=True)
        sys.exit(1)
    """))
    assert agent_usage.read_byteplus_usage() == {
        "status": "unavailable", "reason": "exit code 1",
    }


def test_byteplus_timeout(executable):
    executable("arkcli", "import time\ntime.sleep(60)\n")
    assert agent_usage.read_byteplus_usage(timeout=0.2) == {
        "status": "unavailable", "reason": "timed out",
    }


def test_byteplus_broken_json(executable):
    executable("arkcli", "print('not json', flush=True)\n")
    reading = agent_usage.read_byteplus_usage()
    assert reading["status"] == "unavailable"
    assert "JSONDecodeError" in reading["reason"]


def test_byteplus_uses_cache_and_skips_repeated_arkcli_calls(executable, tmp_path):
    counter = tmp_path / "arkcli-calls"
    executable("arkcli", _arkcli_script(f"""
        import json
        from pathlib import Path
        path = Path({str(counter)!r})
        path.write_text(str(int(path.read_text() or 0) + 1) if path.exists() else "1")
        print(json.dumps({_BYTEPLUS_SAMPLE!r}), flush=True)
    """))
    first = agent_usage.read_byteplus_usage()
    second = agent_usage.read_byteplus_usage()
    assert first == second
    assert counter.read_text() == "1"

    # Age the cache past the TTL: the next read must call arkcli again.
    cache_path = agent_usage._byteplus_cache_path()
    stored = json.loads(cache_path.read_text(encoding="utf-8"))
    stored["timestamp"] -= 1000
    cache_path.write_text(json.dumps(stored), encoding="utf-8")
    agent_usage.read_byteplus_usage()
    assert counter.read_text() == "2"


def test_byteplus_shows_a_reading_it_could_not_cache(executable, tmp_path, monkeypatch):
    executable("arkcli", _arkcli_script(f"""
        import json
        print(json.dumps({_BYTEPLUS_SAMPLE!r}), flush=True)
    """))
    not_a_folder = tmp_path / "not-a-folder"
    not_a_folder.write_text("a file where the cache folder should be")
    monkeypatch.setenv("ASWAP_BYTEPLUS_CACHE", str(not_a_folder / "byteplus-cache.json"))

    byteplus = read_other_agents()["byteplus"]

    assert byteplus["status"] == "ok"
    assert byteplus["primary"]["usedPercent"] == 42.43216567164179


def test_read_other_agents_includes_byteplus(executable):
    executable("arkcli", _arkcli_script(f"""
        import json
        print(json.dumps({_BYTEPLUS_SAMPLE!r}), flush=True)
    """))
    agents = read_other_agents()
    assert agents["byteplus"]["status"] == "ok"
    assert agents["byteplus"]["primary"]["usedPercent"] == 42.43216567164179


def test_codex_limits_keep_the_window_length():
    limits = agent_usage._codex_limits({"rateLimits": {
        "primary": {"usedPercent": 3, "windowDurationMins": 10080, "resetsAt": 1797917784},
        "secondary": None, "credits": {"balance": "0", "hasCredits": False}, "planType": "pro"}})
    assert limits["primary"] == {"usedPercent": 3, "resetsAt": 1797917784, "windowMinutes": 10080}


def test_codex_row_names_a_seven_day_primary_by_its_length():
    now = datetime.fromisoformat("2026-12-16T10:00:00+09:00").timestamp()
    codex = {"status": "ok",
             "primary": {"usedPercent": 3, "resetsAt": now + 6 * 86400 + 4 * 3600, "windowMinutes": 10080},
             "secondary": None,
             "credits": {"balance": "0", "hasCredits": False}, "planType": "pro"}
    headline, details = agent_usage.agent_menu_rows("codex", codex, now=now)
    assert headline == "7d 3% (6d 4h)"
    assert details[0].startswith("7d 3% (resets 6d 4h")


def test_codex_row_names_both_windows_by_their_length():
    now = datetime.fromisoformat("2026-12-16T10:00:00+09:00").timestamp()
    codex = {"status": "ok",
             "primary": {"usedPercent": 10, "resetsAt": now + 3600, "windowMinutes": 300},
             "secondary": {"usedPercent": 44, "resetsAt": now + 3 * 86400, "windowMinutes": 10080},
             "credits": {"balance": "0", "hasCredits": False}, "planType": "plus"}
    headline, _ = agent_usage.agent_menu_rows("codex", codex, now=now)
    assert headline == "5h 10% (1h 0m) · 7d 44% (3d 0h)"


def test_muse_allowance_keeps_a_reason_that_adds_something():
    reading = {"status": "ok", "allowance": None, "reason": "plan expired"}
    headline, _ = agent_usage.agent_menu_rows("muse", reading)
    assert headline == "no plan allowance (plan expired)"


SIGNED_IN = ("I1120 11:00:00.000000 1 server_oauth.go:226] "
             "OAuth: authenticated successfully as alice@example.com\n")
SIGNED_OUT = "I1120 11:05:00.000000 1 server_oauth.go:192] Logging out current user\n"


@pytest.mark.parametrize("log, signed_in", [
    (SIGNED_IN, True),
    (SIGNED_IN + SIGNED_OUT, False),
    ("", True),  # the logs do not say: the cache still knows
])
def test_agy_sign_out_beats_a_fresh_cache(executable, tmp_path, monkeypatch, log, signed_in):
    executable("agy", "pass")
    home = _agy_home(tmp_path, monkeypatch)
    monkeypatch.setenv("ASWAP_AGY_CACHE", str(tmp_path / "agy-cache.json"))
    now = 1_795_140_000.0
    parsed = agent_usage.parse_antigravity_usage_screen(_AGY_SAMPLE_SCREEN, now=now)
    agent_usage._write_agy_cache({**parsed, "fetchedAt": now})
    (home / "cli.log").write_text(log, encoding="utf-8")

    reading = agent_usage.read_antigravity_usage(now=now + 60, allow_probe=False)

    assert reading["loggedIn"] is signed_in
    assert reading["account"] == ("ali***" if signed_in else None)
    assert (reading["quota"] is not None) is signed_in
