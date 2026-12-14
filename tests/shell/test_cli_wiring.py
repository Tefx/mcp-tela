"""Exercise argparse wiring and real subprocess dispatch against a local gateway."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from tela.cli import main
from tela.core.models import LockfileData, VerifiedGrant
from tela.shell.result import Result

ROOT = Path(__file__).resolve().parents[2]
CLI = [sys.executable, *(["-O"] if sys.flags.optimize else []), "-m", "tela"]
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "cli-test", "version": "1"},
    },
}


def _run(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*CLI, *args],
        cwd=home,
        env=_environment(home),
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


def _environment(home: Path) -> dict[str, str]:
    return {**os.environ, "HOME": str(home), "PYTHONPATH": str(ROOT / "src")}


@pytest.mark.parametrize(
    "args",
    [
        ["start"],
        ["serve", "--default-profile", "dev"],
        ["connect", "--default-profile", "dev"],
        ["serve", "--token", "retired"],
        ["connect", "--token", "retired"],
        ["serve", "--reaper-bridge-ttl", "3"],
        ["audit"],
        ["connections"],
        ["profiles", "--projection"],
        ["profiles", "--config", "local.yaml", "--projection"],
        ["profiles", "--server", "https://gateway.example.com"],
        ["profiles", "--limit", "0"],
        ["status", "--clients", "--probe"],
    ],
)
def test_parser_rejects_retired_or_ambiguous_flags(args, capsys):
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 2
    assert "error:" in capsys.readouterr().err


def test_connect_help_scopes_recovery_attempts_to_session_loss(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["connect", "--help"])
    assert exc.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "session recovery attempts after transport or session loss" in help_text
    assert "not initial warming admission" in help_text
    assert "--exit-on-session-loss" in help_text
    assert "single-session stdio hosts" in help_text


@pytest.mark.parametrize(
    ("handler", "args", "expected"),
    [
        (
            "serve_command",
            [
                "serve",
                "--config",
                "conf",
                "--port",
                "1234",
                "--host",
                "localhost",
                "--idle-timeout",
                "0",
                "--reaper-sweep-interval",
                "1.5",
                "--reaper-native-ttl",
                "3",
                "--grant-file",
                "grants",
                "--documentation-grant",
                "first",
                "--documentation-grant",
                "second",
            ],
            {
                "config_path": "conf",
                "port": 1234,
                "host": "localhost",
                "idle_timeout": 0,
                "reaper_sweep_interval": 1.5,
                "reaper_native_ttl": 3.0,
                "grant_file": Path("grants"),
                "documentation_grants": frozenset({"first", "second"}),
            },
        ),
        (
            "connect_command",
            [
                "connect",
                "--config",
                "conf",
                "--server",
                "https://gateway.example.com",
                "--credential-file",
                "data",
                "--allow-local-launch",
                "--grant-file",
                "grants",
                "--max-recovery-attempts",
                "0",
                "--exit-on-session-loss",
                "--client-kind",
                "test",
            ],
            {
                "config_path": "conf",
                "server": "https://gateway.example.com",
                "credential_file": Path("data"),
                "allow_local_launch": True,
                "grant_file": Path("grants"),
                "max_recovery_attempts": 0,
                "exit_on_session_loss": True,
                "client_kind": "test",
            },
        ),
        (
            "status_command",
            [
                "status",
                "--json",
                "--probe",
                "--probe-timeout",
                "1.5",
                "--credential-file",
                "operator",
                "--server",
                "https://gateway.example.com",
            ],
            {
                "json_output": True,
                "probe": True,
                "clients": False,
                "probe_timeout": 1.5,
                "credential_file": Path("operator"),
                "server": "https://gateway.example.com",
            },
        ),
        (
            "status_command",
            ["status", "--clients"],
            {
                "json_output": False,
                "probe": False,
                "clients": True,
                "probe_timeout": None,
                "credential_file": None,
                "server": None,
            },
        ),
        (
            "doctor_command",
            [
                "doctor",
                "--json",
                "--recover",
                "--probe-timeout",
                "1.5",
                "--recover-timeout",
                "3",
                "--credential-file",
                "operator",
                "--data-credential-file",
                "data",
                "--grant-file",
                "grants",
                "--config",
                "conf",
                "--server",
                "https://gateway.example.com",
            ],
            {
                "json_output": True,
                "recover": True,
                "probe_timeout": 1.5,
                "recover_timeout": 3.0,
                "credential_file": Path("operator"),
                "data_credential_file": Path("data"),
                "grant_file": Path("grants"),
                "config_path": "conf",
                "server": "https://gateway.example.com",
            },
        ),
        (
            "connections_command",
            [
                "connections",
                "--json",
                "--credential-file",
                "operator",
                "--server",
                "https://gateway.example.com",
            ],
            {
                "json_output": True,
                "credential_file": Path("operator"),
                "server": "https://gateway.example.com",
            },
        ),
        (
            "audit_command",
            [
                "audit",
                "--json",
                "--credential-file",
                "operator",
                "--cursor",
                "offset:3",
                "--server",
                "https://gateway.example.com",
                "--limit",
                "20",
                "--since",
                "2026-01-01T00:00:00Z",
            ],
            {
                "json_output": True,
                "credential_file": Path("operator"),
                "server": "https://gateway.example.com",
                "cursor": "offset:3",
                "limit": 20,
                "since": "2026-01-01T00:00:00Z",
            },
        ),
        (
            "projection_command",
            [
                "profiles",
                "--projection",
                "--json",
                "--credential-file",
                "operator",
                "--server",
                "https://gateway.example.com",
                "--group-by",
                "tool",
                "--profile-id",
                "dev",
                "--provider-id",
                "example",
                "--family",
                "storage",
                "--tool-name",
                "ping",
                "--cursor",
                "1",
                "--limit",
                "10",
            ],
            {
                "json_output": True,
                "credential_file": Path("operator"),
                "server": "https://gateway.example.com",
                "group_by": "tool",
                "profile_id": "dev",
                "provider_id": "example",
                "family": "storage",
                "tool_name": "ping",
                "cursor": "1",
                "limit": 10,
            },
        ),
        ("stop_command", ["stop"], {}),
    ],
)
def test_parser_forwards_flags(handler, args, expected):
    with patch(
        f"tela.cli.{handler}", autospec=True, return_value=Result(value=7)
    ) as command:
        assert main(args) == 7
        command.assert_called_once_with(**expected)


def test_connect_defaults_to_same_pipe_recovery():
    with patch(
        "tela.cli.connect_command", autospec=True, return_value=Result(value=0)
    ) as command:
        assert main(["connect", "--credential-file", "data"]) == 0
        assert command.call_args.kwargs["exit_on_session_loss"] is False
        assert command.call_args.kwargs["max_recovery_attempts"] == 3


@pytest.mark.parametrize("limit", ["0", "101"])
def test_audit_rejects_out_of_range_limit_before_query(limit, capsys):
    assert main(["audit", "--credential-file", "operator", "--limit", limit]) == 1
    assert (
        "AUDIT_QUERY_ERROR: --limit must be between 1 and 100"
        in capsys.readouterr().err
    )


def test_version_and_passive_local_profiles(tmp_path):
    config = tmp_path / "profiles.yaml"
    original = b'version: "0.3.0"\nprofiles:\n  alpha: {}\n  beta: {}\n'
    config.write_bytes(original)
    version = _run(tmp_path, "--version")
    short = _run(tmp_path, "-v")
    assert (version.returncode, short.returncode) == (0, 0)
    assert version.stdout == short.stdout == "tela 0.3.0\n"
    local = _run(tmp_path, "profiles", "--config", config.name)
    assert (local.returncode, local.stdout.split()) == (0, ["alpha", "beta"])
    local = _run(tmp_path, "profiles", "--config", config.name, "--json")
    assert local.returncode == 0, local.stderr
    assert list(json.loads(local.stdout)) == ["alpha", "beta"]
    assert config.read_bytes() == original
    assert list(tmp_path.iterdir()) == [config]


def _private(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o600)
    return path


def _discovery(home: Path, child: subprocess.Popen[str]) -> LockfileData:
    path = home / ".tela/gateway.lock"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and child.poll() is None:
        if path.exists():
            result = LockfileData.model_validate_json(path.read_bytes())
            assert result.pid == child.pid
            return result
        time.sleep(0.02)
    pytest.fail("serve did not publish discovery")


def test_real_cli_operator_reads_and_reload(tmp_path):
    provider = Path(__file__).parents[1] / "fixtures/fastmcp_stdio_server.py"
    config = tmp_path / "tela.yaml"
    # JSON is valid YAML. Add a Unicode description to the real SDK provider
    # so the projected byte count differs from the character count.
    provider_code = '''
import runpy
import sys
ns = runpy.run_path(sys.argv[1])
server = ns["server"]
@server.tool()
def unicode_tool(value: str) -> str:
    """Écho 工具."""
    return value
server.run(transport="stdio")
'''
    source = {
        "version": "0.3.0",
        "servers": {
            "example": {
                "command": sys.executable,
                "args": ["-c", provider_code, str(provider)],
                "family": "storage",
                "default_posture": "read_only",
            }
        },
        "profiles": {"dev": {"capabilities": {"storage": "read_only"}}},
    }
    config.write_text(json.dumps(source), encoding="utf-8")
    grant_deadline = datetime.now(UTC) + timedelta(minutes=2)
    credentials = {}
    grants = []
    for role, profile in [("operator", None), ("data", "dev")]:
        secret = f"opaque-test-{role}"
        credentials[role] = _private(tmp_path / role, secret + "\n")
        grants.append(
            VerifiedGrant(
                grant_id=role,
                grant_digest=sha256(secret.encode()).hexdigest(),
                subject="test",
                audience="gateway",
                role=role,
                profile_id=profile,
                expires_at=grant_deadline,
            ).model_dump(mode="json")
        )
    grant_file = _private(
        tmp_path / "grants.json", json.dumps({"audience": "gateway", "grants": grants})
    )
    operator = ("--credential-file", str(credentials["operator"]))

    def run_json(*args):
        result = _run(tmp_path, *args, "--json")
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    with (
        (tmp_path / "serve.log").open("w+") as log,
        subprocess.Popen(
            [
                *CLI,
                "serve",
                "--config",
                str(config),
                "--grant-file",
                str(grant_file),
                "--idle-timeout",
                "0",
                "--reaper-sweep-interval",
                "1",
                "--reaper-native-ttl",
                "12",
            ],
            cwd=tmp_path,
            env=_environment(tmp_path),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        ) as server,
    ):
        try:
            discovery = _discovery(tmp_path, server)
            with httpx.Client(
                base_url=f"http://127.0.0.1:{discovery.port}",
                trust_env=False,
                timeout=5,
            ) as client:
                assert client.get("/health").json() == {
                    "ok": True,
                    "pid": server.pid,
                    "version": "0.3.0",
                }
                assert run_json("connections", *operator) == []
                unauthorized = _run(
                    tmp_path,
                    "connections",
                    "--credential-file",
                    str(credentials["data"]),
                    "--json",
                )
                assert (unauthorized.returncode, unauthorized.stdout) == (1, "")
                assert "OPERATOR_UNAUTHORIZED" in unauthorized.stderr
                probe = run_json("status", "--probe", *operator)
                assert probe["observation"] == "available"
                assert probe["probe_performed"] is True

                headers = {
                    "Authorization": "Bearer opaque-test-data",
                    "Accept": "application/json, text/event-stream",
                }
                initialized = client.post("/mcp", json=INIT, headers=headers)
                assert initialized.status_code == 200, initialized.text
                headers["Mcp-Session-Id"] = initialized.headers["Mcp-Session-Id"]
                headers["MCP-Protocol-Version"] = INIT["params"]["protocolVersion"]
                assert (
                    client.post(
                        "/mcp",
                        headers=headers,
                        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    ).status_code
                    == 202
                )
                [session] = run_json("connections", *operator)
                assert session["profile_id"] == "dev"
                assert session["in_flight"] == session["tool_call_count"] == 0
                assert (
                    datetime.fromisoformat(session["grant_expires_at"])
                    == grant_deadline
                )

                listed = client.post(
                    "/mcp",
                    headers=headers,
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                )
                definitions = json.loads(
                    next(
                        line[6:]
                        for line in listed.text.splitlines()
                        if line.startswith("data: ")
                    )
                )["result"]["tools"]
                definition = next(
                    tool for tool in definitions if tool["name"] == "unicode_tool"
                )

                def utf8_size(value):
                    return len(
                        json.dumps(
                            value,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    )

                expected_size = {
                    "count": 1,
                    "total_bytes": utf8_size(definition),
                    "input_bytes": utf8_size(definition["inputSchema"]),
                    "output_bytes": utf8_size(definition["outputSchema"]),
                    "description_bytes": utf8_size(definition["description"]),
                }
                projection = ("profiles", "--projection", *operator)
                for group, key, value in [
                    ("profile", "profile_id", "dev"),
                    ("provider", "provider_id", "example"),
                    ("family", "family", "storage"),
                    ("tool", "tool_name", "unicode_tool"),
                ]:
                    view = run_json(
                        *projection,
                        "--group-by",
                        group,
                        "--profile-id",
                        "dev",
                        "--provider-id",
                        "example",
                        "--family",
                        "storage",
                        "--tool-name",
                        "unicode_tool",
                    )
                    assert view["unit"] == "UTF-8 bytes (not tokens)"
                    assert view["totals"] == view["entries"][0]["size"] == expected_size
                    assert view["entries"][0]["key"][key] == value
                human = _run(tmp_path, *projection, "--limit", "1")
                assert human.returncode == 0, human.stderr
                assert "UTF-8 bytes (not tokens)" in human.stdout
                first = run_json(*projection, "--group-by", "tool", "--limit", "1")
                second = run_json(
                    *projection,
                    "--group-by",
                    "tool",
                    "--limit",
                    "1",
                    "--cursor",
                    first["next_cursor"],
                )
                assert first["entries"] != second["entries"]
                assert first["totals"] == second["totals"]

                response = client.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "unicode_tool",
                            "arguments": {"value": "payload"},
                        },
                    },
                )
                assert response.status_code == 200 and "payload" in response.text
                [updated] = run_json("connections", *operator)
                assert updated["connection_id"] == session["connection_id"]
                assert updated["tool_call_count"] == 1
                human = _run(tmp_path, "connections", *operator)
                assert human.returncode == 0 and " calls=1 " in human.stdout
                audit = ("audit", *operator, "--limit", "1")
                first = run_json(*audit, "--cursor", "offset:0")
                assert first["has_more"] and first["next_cursor"] == "offset:1"
                assert first["entries"][0]["attempt"]["hop"] == "client_gateway"
                latest = run_json(*audit)
                assert latest["attempt"]["hop"] == "gateway_provider"
                future = ("--since", "2099-01-01T00:00:00Z")
                filtered = _run(tmp_path, *audit, *future, "--json")
                assert (filtered.returncode, filtered.stdout) == (0, "")
                assert run_json(*audit, *future, "--cursor", "offset:0") == {
                    "entries": [],
                    "next_cursor": None,
                    "has_more": False,
                }
                history = first["entries"][:]
                page = first
                for _ in range(8):
                    if not page["has_more"]:
                        break
                    page = run_json(*audit, "--cursor", page["next_cursor"])
                    history.extend(page["entries"])
                assert page["next_cursor"] is None and not page["has_more"]
                assert latest == history[-1]
                recent = _run(
                    tmp_path, *audit, "--json", "--since", history[-1]["timestamp"]
                )
                assert recent.returncode == 0, recent.stderr
                assert [
                    json.loads(line) for line in recent.stdout.splitlines()
                ] == history[-1:]
                all_rows = _run(tmp_path, "audit", *operator, "--json")
                assert [
                    json.loads(line) for line in all_rows.stdout.splitlines()
                ] == history
                assert all(
                    entry["call_id"] == history[0]["call_id"] for entry in history
                )
                assert any(
                    entry["attempt"] and entry["outcome"] == "returned_success"
                    for entry in history
                )
                assert any(
                    entry["outcome"] == "returned_success"
                    and entry["tool_name"] == "unicode_tool"
                    for entry in history
                )

                # Preserve the old watcher witness at the real serve boundary:
                # a changed file must publish even when its timestamp does not change.
                before = config.stat()
                source["profiles"]["dev"]["capabilities"] = {}
                config.write_text(json.dumps(source), encoding="utf-8")
                os.utime(config, ns=(before.st_atime_ns, before.st_mtime_ns))
                deadline = time.monotonic() + 5
                while True:
                    reloaded = run_json(*projection, "--profile-id", "dev")
                    if reloaded["state"] == "empty":
                        assert reloaded["totals"]["count"] == 0
                        break
                    assert time.monotonic() < deadline, reloaded
                assert client.delete("/mcp", headers=headers).status_code == 200
            stopped = _run(tmp_path, "stop")
            assert stopped.returncode == 0, stopped.stderr
            assert server.wait(timeout=5) == 0
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=5)
