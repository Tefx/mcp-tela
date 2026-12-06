"""End-to-end integration tests for CLI -> gateway startup wiring.

Tests verify the full path: CLI entrypoint -> start_command -> bind_gateway_startup
-> GatewayStartupConfig with the resolved default profile from shared authority.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import EmbeddedResource, TextResourceContents

from tela.commands.start import start_command
from tela.core.models import AuthMode, EnforcementVerdict, GatewayTransport, LockfileData
from tela.shell.config_loader import load_config
from tela.shell.gateway import bind_gateway_startup, gateway_shutdown, gateway_start
from tela.shell.upstream import handle_initialize, handle_tools_call, handle_tools_list


def _write_open_mode_config(
    profiles: dict[str, bool] | None = None,
    cli_default: str | None = None,
) -> tuple[str, str | None]:
    """Write a temporary open-mode config and return (path, cli_default)."""
    if profiles is None:
        profiles = {"dev": True}

    profile_lines = []
    for name, is_default in profiles.items():
        profile_lines.append(f"    {name}:")
        profile_lines.append(f"      name: {name}")
        if is_default:
            profile_lines.append("      default: true")

    content = "profiles:\n" + "\n".join(profile_lines) + "\nauth:\n  mode: open\n"
    d = tempfile.mkdtemp()
    p = os.path.join(d, "tela.yaml")
    with open(p, "w") as f:
        f.write(content)
    return p, cli_default


def test_full_path_cli_to_gateway_with_config_default() -> None:
    """Config default:true flows through to gateway startup config."""
    config_path, _ = _write_open_mode_config({"production": True})

    runtime_result = start_command(config_path=config_path)
    assert runtime_result.is_ok
    assert runtime_result.value is not None
    assert runtime_result.value.cli_default_profile == "production"

    gateway_result = bind_gateway_startup(runtime_result.value)
    assert gateway_result.is_ok
    assert gateway_result.value is not None
    assert gateway_result.value.default_profile == "production"
    assert gateway_result.value.transport == GatewayTransport.STDIO
    assert gateway_result.value.auth_mode == AuthMode.OPEN


def test_full_path_cli_to_gateway_with_cli_override() -> None:
    """CLI --default-profile overrides config default:true."""
    config_path, _ = _write_open_mode_config({"staging": True, "production": False})

    runtime_result = start_command(
        config_path=config_path, default_profile="production"
    )
    assert runtime_result.is_ok
    assert runtime_result.value is not None
    assert runtime_result.value.cli_default_profile == "production"

    gateway_result = bind_gateway_startup(runtime_result.value)
    assert gateway_result.is_ok
    assert gateway_result.value is not None
    assert gateway_result.value.default_profile == "production"


def test_full_path_cli_to_gateway_with_port_defaults_to_http() -> None:
    """--port without --transport defaults to Streamable HTTP."""
    config_path, _ = _write_open_mode_config({"dev": True})

    runtime_result = start_command(config_path=config_path, port=8080)
    assert runtime_result.is_ok
    assert runtime_result.value is not None
    assert runtime_result.value.transport == GatewayTransport.HTTP
    assert runtime_result.value.port == 8080

    gateway_result = bind_gateway_startup(runtime_result.value)
    assert gateway_result.is_ok
    assert gateway_result.value is not None
    assert gateway_result.value.transport == GatewayTransport.HTTP
    assert gateway_result.value.port == 8080


def test_full_path_cli_to_gateway_with_sse_transport() -> None:
    """--port --transport sse selects legacy SSE."""
    config_path, _ = _write_open_mode_config({"dev": True})

    runtime_result = start_command(config_path=config_path, port=8080, transport="sse")
    assert runtime_result.is_ok
    assert runtime_result.value is not None
    assert runtime_result.value.transport == GatewayTransport.SSE
    assert runtime_result.value.port == 8080


def test_full_path_rejects_missing_default() -> None:
    """Missing default profile is rejected at start_command level."""
    config_path, _ = _write_open_mode_config({"dev": False, "staging": False})

    runtime_result = start_command(config_path=config_path)
    assert runtime_result.is_err
    assert "OPEN_MODE_DEFAULT_PROFILE_MISSING" in (runtime_result.error or "")


def test_full_path_rejects_ambiguous_defaults() -> None:
    """Multiple default:true profiles are rejected at start_command level."""
    config_path, _ = _write_open_mode_config({"dev": True, "staging": True})

    runtime_result = start_command(config_path=config_path)
    assert runtime_result.is_err
    assert "OPEN_MODE_DEFAULT_PROFILE_AMBIGUOUS" in (runtime_result.error or "")


def test_full_path_rejects_unknown_cli_profile() -> None:
    """Unknown CLI --default-profile is rejected at start_command level."""
    config_path, _ = _write_open_mode_config({"dev": True})

    runtime_result = start_command(
        config_path=config_path, default_profile="nonexistent"
    )
    assert runtime_result.is_err
    assert "PROFILE_NOT_FOUND" in (runtime_result.error or "")


def test_gateway_binds_same_profile_as_cli_authority() -> None:
    """Gateway startup config must carry the same profile as CLI authority.

    This is the integration proof that no sibling path re-derives profile
    selection independently.
    """
    config_path, _ = _write_open_mode_config({"myprofile": True})

    runtime_result = start_command(config_path=config_path)
    assert runtime_result.is_ok and runtime_result.value is not None

    gateway_result = bind_gateway_startup(runtime_result.value)
    assert gateway_result.is_ok and gateway_result.value is not None

    # The profile in gateway config must be identical to what CLI resolved
    assert (
        gateway_result.value.default_profile == runtime_result.value.cli_default_profile
    )


# --- Runtime readiness integration tests ---


def test_runtime_readiness_open_mode_stdio() -> None:
    """Full path from CLI to GatewayStartupConfig proves runtime readiness.

    This exercises: CLI args -> start_command -> bind_gateway_startup
    -> GatewayStartupConfig with resolved profile and transport.
    """
    config_path, _ = _write_open_mode_config({"production": True})

    # Step 1: CLI -> start_command
    runtime_result = start_command(config_path=config_path)
    assert runtime_result.is_ok and runtime_result.value is not None

    # Step 2: start_command -> bind_gateway_startup
    gateway_result = bind_gateway_startup(runtime_result.value)
    assert gateway_result.is_ok and gateway_result.value is not None

    # Runtime readiness assertions
    gw = gateway_result.value
    assert gw.transport == GatewayTransport.STDIO
    assert gw.port is None
    assert gw.auth_mode == AuthMode.OPEN
    assert gw.default_profile == "production"


def test_runtime_readiness_open_mode_http() -> None:
    """HTTP transport runtime readiness with explicit port (default remote)."""
    config_path, _ = _write_open_mode_config({"dev": True})

    runtime_result = start_command(config_path=config_path, port=3000)
    assert runtime_result.is_ok and runtime_result.value is not None

    gateway_result = bind_gateway_startup(runtime_result.value)
    assert gateway_result.is_ok and gateway_result.value is not None

    gw = gateway_result.value
    assert gw.transport == GatewayTransport.HTTP
    assert gw.port == 3000
    assert gw.default_profile == "dev"


def test_runtime_readiness_open_mode_sse_explicit() -> None:
    """SSE transport runtime readiness with explicit --transport sse."""
    config_path, _ = _write_open_mode_config({"dev": True})

    runtime_result = start_command(config_path=config_path, port=3000, transport="sse")
    assert runtime_result.is_ok and runtime_result.value is not None

    gateway_result = bind_gateway_startup(runtime_result.value)
    assert gateway_result.is_ok and gateway_result.value is not None

    gw = gateway_result.value
    assert gw.transport == GatewayTransport.SSE
    assert gw.port == 3000
    assert gw.default_profile == "dev"


def test_runtime_readiness_cli_profile_override() -> None:
    """CLI --default-profile overrides config default in runtime readiness."""
    config_path, _ = _write_open_mode_config({"staging": True, "production": False})

    runtime_result = start_command(
        config_path=config_path, default_profile="production"
    )
    assert runtime_result.is_ok and runtime_result.value is not None

    gateway_result = bind_gateway_startup(runtime_result.value)
    assert gateway_result.is_ok and gateway_result.value is not None

    assert gateway_result.value.default_profile == "production"


def test_runtime_readiness_fail_fast_chain() -> None:
    """Config errors propagate through the full CLI -> gateway chain.

    When start_command fails, bind_gateway_startup is never reached.
    This is the fail-fast behavior specified in DESIGN.md 8.1.
    """
    config_path, _ = _write_open_mode_config({"dev": False, "staging": False})

    # start_command fails — no default profile
    runtime_result = start_command(config_path=config_path)
    assert runtime_result.is_err

    # Gateway is never reached — this is fail-fast at startup
    # (We cannot call bind_gateway_startup because runtime_result has no value)
    assert runtime_result.value is None


def test_end_to_end_real_stdio_server_enumerate_and_call() -> None:
    """Start real FastMCP downstream process and verify tela forwards tools/call."""
    server_script = (
        Path(__file__).resolve().parents[1] / "fixtures" / "fastmcp_stdio_server.py"
    )

    config_content = "\n".join(
        [
            "servers:",
            "  local_stdio:",
            "    name: local_stdio",
            f"    command: {sys.executable}",
            "    args:",
            f"      - {server_script}",
            "    default_posture: read_only",
            "profiles:",
            "  dev:",
            "    name: dev",
            "    default: true",
            "    capabilities:",
            "      local_stdio: read_only",
            "auth:",
            "  mode: open",
        ]
    )

    config_dir = tempfile.mkdtemp()
    config_path = os.path.join(config_dir, "tela.yaml")
    with open(config_path, "w") as config_file:
        config_file.write(config_content)

    runtime_result = start_command(config_path=config_path)
    assert runtime_result.is_ok
    assert runtime_result.value is not None

    loaded_config_result = load_config(
        Path(config_path),
        default_profile=runtime_result.value.cli_default_profile,
    )
    assert loaded_config_result.is_ok
    assert loaded_config_result.value is not None

    startup_result = bind_gateway_startup(
        runtime_result.value,
        config=loaded_config_result.value,
    )
    assert startup_result.is_ok
    assert startup_result.value is not None

    async def _run() -> None:
        assert startup_result.value is not None
        assert loaded_config_result.value is not None
        start_result = await gateway_start(
            startup_result.value,
            tela_config=loaded_config_result.value,
        )
        assert start_result.is_ok

        try:
            initialize_result = await handle_initialize({})
            assert initialize_result.is_ok
            assert initialize_result.value is not None

            tools_result = await handle_tools_list(initialize_result.value)
            assert tools_result.is_ok
            assert tools_result.value is not None
            tool_names = sorted(tool["name"] for tool in tools_result.value)
            assert "echo" in tool_names
            assert "ping" in tool_names

            call_result = await handle_tools_call(
                initialize_result.value,
                "echo",
                {"value": "forwarded through tela"},
            )
            assert call_result.is_ok
            assert call_result.value is not None
            payload = call_result.value
            assert payload["content"][0]["type"] == "text"
            assert payload["content"][0]["text"] == "forwarded through tela"
        finally:
            shutdown_result = await gateway_shutdown()
            assert shutdown_result.is_ok

    asyncio.run(_run())


def _cli_env(home: Path, runtime: Path) -> dict[str, str]:
    return {
        "PATH": os.defpath, "HOME": str(home), "TMPDIR": str(runtime),
        "XDG_RUNTIME_DIR": str(runtime), "XDG_STATE_HOME": str(runtime / "state"),
        "XDG_CONFIG_HOME": str(runtime / "config"), "NO_PROXY": "127.0.0.1,localhost",
    }


async def _stop_autostarted_daemon(config: Path, pid: int | None = None) -> None:
    # Autostart detaches before publication; also find a child on startup failure.
    processes = subprocess.check_output(
        ["ps", "-axww", "-o", "pid=,pgid=,command="], text=True, timeout=5,
    )
    groups = {pid} if pid is not None else set()
    suffix = f"-m tela serve --config {config} --idle-timeout 300"
    for row in processes.splitlines():
        process, group, command = row.split(maxsplit=2)
        if process == group and command.endswith(suffix):
            groups.add(int(group))
    for group in groups:
        with suppress(ProcessLookupError):
            os.kill(group, signal.SIGTERM)
    try:
        async with asyncio.timeout(5):
            while groups:
                for group in groups.copy():
                    try:
                        os.killpg(group, 0)
                    except ProcessLookupError:
                        groups.discard(group)
                if groups:
                    await asyncio.sleep(0.05)
    finally:
        for group in groups:
            with suppress(ProcessLookupError):
                os.killpg(group, signal.SIGKILL)


_DIRECTORY_CONFIG_SPELLINGS = ("tela.yaml/.", "tela.yaml/", "missing.yaml/", "missing.yaml/.")


def test_connect_does_not_recast_a_running_daemons_config_owner(tmp_path: Path) -> None:
    asyncio.run(_exercise_config_owner_replacement(tmp_path))


async def _exercise_config_owner_replacement(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    home, work, cfg = (root / name for name in ("home", "work", "config"))
    for directory in (home, work, cfg, cfg / "child"):
        directory.mkdir()
    env = _cli_env(home, root)
    a, b = cfg / "a.yaml", cfg / "b.yaml"
    for path, profile in ((a, "alpha"), (b, "bravo")):
        path.write_text(json.dumps({
            "profiles": {profile: {"name": profile, "default": True}},
            "auth": {"mode": "open"},
        }), encoding="utf-8")
    # Keep a distinct watcher's input stable: replacing A with this symlink
    # must not trigger a reload that obscures which process served the call.
    os.utime(b, (1, 1))
    (home / "hop").symlink_to(cfg / "child", target_is_directory=True)
    (work / "hop").symlink_to(cfg / "child", target_is_directory=True)
    (work / "link.yaml").symlink_to(a)
    lock_path = home / ".tela" / "gateway.lock"

    async def list_profiles(config: str) -> list[dict[str, object]]:
        server = StdioServerParameters(
            command=sys.executable, args=["-m", "tela", "connect", "--config", config],
            cwd=work, env=env,
        )
        async with asyncio.timeout(20):
            async with stdio_client(server) as streams, ClientSession(*streams) as client:
                await client.initialize()
                result = await client.call_tool("tela_list_profiles", {})
        assert not result.isError, result
        (content,) = result.content
        assert isinstance(content, EmbeddedResource)
        assert isinstance(content.resource, TextResourceContents)
        return json.loads(content.resource.text)

    access_log = root / "serve.stdout"
    with (root / "serve.stderr").open("w") as stderr, access_log.open("w") as stdout:
        daemon = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "tela", "serve", "--config", "~/hop/../a.yaml",
            cwd=work, env=env, stderr=stderr, stdout=stdout,
        )
        try:
            async with asyncio.timeout(10):
                while not lock_path.exists():
                    assert daemon.returncode is None, (root / "serve.stderr").read_text()
                    await asyncio.sleep(0.05)
            published = LockfileData.model_validate_json(lock_path.read_bytes())
            assert published.pid == daemon.pid and published.config_path == str(a)
            alpha = [{"profile_id": "alpha", "capabilities": {}, "default": True}]
            bravo = [{"profile_id": "bravo", "capabilities": {}, "default": True}]
            for spelling in ("link.yaml", "hop/../a.yaml", "~/hop/../a.yaml", "tela.yaml"):
                assert await list_profiles(spelling) == alpha
                assert LockfileData.model_validate_json(lock_path.read_bytes()) == published

            (work / "tela.yaml").symlink_to(a)
            connect_requests = access_log.read_text().count('"POST /connect ')
            assert connect_requests > 0  # Positive control: valid bridges attached.
            for spelling in _DIRECTORY_CONFIG_SPELLINGS:
                rejected = await asyncio.to_thread(
                    subprocess.run,
                    [sys.executable, "-m", "tela", "connect", "--config", spelling],
                    cwd=work, env=env, stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, timeout=10,
                )
                assert rejected.returncode != 0, rejected.stderr
                assert "CONFIG_PATH_RESOLVE_ERROR:" in rejected.stderr
                assert not rejected.stdout
                assert LockfileData.model_validate_json(lock_path.read_bytes()) == published
                assert not list(lock_path.parent.glob("startup.*.lock"))
            assert access_log.read_text().count('"POST /connect ') == connect_requests

            replacement = cfg / "replacement"
            replacement.symlink_to(b.name)
            replacement.replace(a)
            assert await list_profiles(str(b)) == bravo
            new_publication = LockfileData.model_validate_json(lock_path.read_bytes())
            assert new_publication.pid != daemon.pid
            assert new_publication.config_path == str(b)
            assert daemon.returncode is None
        finally:
            if daemon.returncode is None:
                with suppress(ProcessLookupError):
                    daemon.terminate()
                try:
                    await asyncio.wait_for(daemon.wait(), timeout=5)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        daemon.kill()
                    await daemon.wait()
            await _stop_autostarted_daemon(b)


@pytest.mark.parametrize("command", ["serve", "connect"])
@pytest.mark.parametrize("prefix", ["not-a-directory", "missing_dir"])
def test_remote_cli_rejects_invalid_parent_traversal(
    tmp_path: Path, command: str, prefix: str
) -> None:
    root = tmp_path.resolve()
    home = root / "home"
    home.mkdir()
    (root / "not-a-directory").touch()
    # A lexical rewrite must not reach even the parser for the sibling file.
    (root / "tela.yaml").write_text("[", encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, "-m", "tela", command, "--config", str(root / prefix / ".." / "tela.yaml")],
        cwd=root, env=_cli_env(home, root), stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=10,
    )
    assert completed.returncode != 0
    assert "CONFIG_PATH_RESOLVE_ERROR:" in completed.stderr
    assert not (home / ".tela" / "gateway.lock").exists()


@pytest.mark.parametrize("spelling", _DIRECTORY_CONFIG_SPELLINGS)
def test_serve_cli_rejects_directory_config_spelling(tmp_path: Path, spelling: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / "tela.yaml").write_text(
        "profiles:\n  dev:\n    name: dev\n    default: true\nauth:\n  mode: open\n",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, "-m", "tela", "serve", "--config", spelling, "--idle-timeout", "1"],
        cwd=tmp_path, env=_cli_env(home, tmp_path), stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=10,
    )
    assert completed.returncode != 0, completed.stderr
    assert "CONFIG_PATH_RESOLVE_ERROR:" in completed.stderr
    # The lockfile writer creates this directory before publishing.
    assert not (home / ".tela").exists()


def test_connect_survives_unlinked_worktree_and_bridge_cwd(tmp_path: Path) -> None:
    """Cold autostart survives both worktree deletion and loss of the live bridge cwd."""
    asyncio.run(_exercise_unlinked_cwd(tmp_path))


async def _exercise_unlinked_cwd(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    home, runtime, worktree, project, live_cwd = (
        root / name for name in ("home", "runtime", "worktree", "project", "live-bridge")
    )
    for directory in (home, runtime, worktree, project, live_cwd):
        directory.mkdir(mode=0o700)
    config = root / "tela.yaml"
    audit = runtime / "audit.jsonl"
    lock_path = home / ".tela" / "gateway.lock"
    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "fastmcp_stdio_server.py"
    # JSON is valid YAML and quotes absolute fixture paths without shell interpolation.
    config.write_text(json.dumps({
        "servers": {"local_stdio": {
            "name": "local_stdio", "command": sys.executable, "args": [str(fixture)],
            "env": {"TELA_TEST_EXPECT_CWD": str(home)}, "default_posture": "read_only",
        }},
        "profiles": {"dev": {"name": "dev", "default": True,
                             "capabilities": {"local_stdio": "read_only"}}},
        "auth": {"mode": "open"},
        "audit": {"output": str(audit)},
    }), encoding="utf-8")
    env = _cli_env(home, runtime)
    daemon_pid: int | None = None

    async def send(bridge: asyncio.subprocess.Process, message: dict[str, object]) -> None:
        assert bridge.stdin is not None
        bridge.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        await bridge.stdin.drain()

    async def request(bridge: asyncio.subprocess.Process, request_id: int, method: str,
                      params: dict[str, object]) -> dict:
        assert bridge.stdout is not None
        async with asyncio.timeout(20):
            await send(bridge, {"id": request_id, "method": method, "params": params})
            while line := await bridge.stdout.readline():
                response = json.loads(line)
                if response.get("id") == request_id:
                    assert "error" not in response, response
                    return response["result"]
        pytest.fail(f"Bridge closed before responding to {method}")

    async def inspect_caller(bridge: asyncio.subprocess.Process, request_id: int) -> dict:
        result = await request(bridge, request_id, "tools/call", {
            "name": "inspect_meta", "arguments": {},
        })
        assert result["isError"] is False, result
        caller = json.loads(result["content"][0]["text"])["x-tela-caller"]
        assert caller["tela_pid"] == bridge.pid
        assert caller["parent_pid"] == os.getpid()
        assert bridge.returncode is None
        return caller

    async def run_bridge(cwd: Path, *, inspect: bool = False, unlink: bool = False) -> None:
        nonlocal daemon_pid
        with (runtime / f"{cwd.name}.stderr").open("wb") as stderr:
            bridge = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "tela", "connect", "--config", str(config),
                cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
            )
            try:
                init = await request(bridge, 1, "initialize", {
                    "protocolVersion": "2025-03-26", "capabilities": {},
                    "clientInfo": {"name": "cwd-smoke", "version": "1"},
                })
                assert "serverInfo" in init
                await send(bridge, {"method": "notifications/initialized"})
                current = LockfileData.model_validate_json(lock_path.read_bytes())
                if daemon_pid is None:
                    daemon_pid = current.pid
                assert current.pid == daemon_pid
                if inspect:
                    caller = await inspect_caller(bridge, 2)
                    assert caller["cwd"] == str(cwd)
                if unlink:
                    shutil.rmtree(cwd)
                    caller = await inspect_caller(bridge, 3)
                    assert "cwd" not in caller
            finally:
                assert bridge.stdin is not None
                bridge.stdin.close()
                try:
                    await asyncio.wait_for(bridge.wait(), timeout=5)
                except TimeoutError:
                    bridge.kill()
                    await bridge.wait()
            assert bridge.returncode == 0, (runtime / f"{cwd.name}.stderr").read_text()

    try:
        assert not lock_path.exists()
        await run_bridge(worktree)
        shutil.rmtree(worktree)
        await run_bridge(project, inspect=True)
        await run_bridge(live_cwd, inspect=True, unlink=True)
        calls = [json.loads(line) for line in audit.read_text().splitlines()]
        verdicts = [entry["verdict"] for entry in calls if entry["tool_name"] == "inspect_meta"]
        assert verdicts == [EnforcementVerdict.ALLOW.value] * 3
        assert LockfileData.model_validate_json(lock_path.read_bytes()).pid == daemon_pid
    finally:
        await _stop_autostarted_daemon(config, daemon_pid)
