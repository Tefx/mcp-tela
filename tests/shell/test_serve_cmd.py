"""Serve admission, watcher overrides and ownership-checked rollback."""

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import anyio
import httpx
from mcp import ClientSession, types
from mcp.shared.message import SessionMessage
import pytest

from tela.commands import serve_cmd
from tela.core.models import CredentialRole, LockfileData, VerifiedGrant
from tela.shell import lockfile, serve_runtime
from tela.shell.downstream_clients import transport_log_boundary
from tela.shell.gateway_runtime import is_runtime_running
from tela.shell.lockfile import read_lockfile
from tela.shell.result import Result
from tela.shell.serve_runtime import idle_shutdown_watch


@pytest.fixture
def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", tmp_path / "state" / "gateway.lock")
    config = tmp_path / "tela.yaml"
    config.write_text(f"version: 0.3.0\naudit:\n  output: {tmp_path / 'audit.jsonl'}\n")
    grants = tmp_path / "grants.json"
    grants.write_text('{"audience":"gateway","grants":[]}')
    grants.chmod(0o600)
    return config, grants


@pytest.mark.parametrize("suffix", ["/", "/.", "/../tela.yaml"])
def test_native_config_lookup_rejects_invalid_spelling(files, suffix) -> None:
    config, grants = files
    result = serve_cmd.serve_command(f"{config}{suffix}", grant_file=grants)
    assert result.error and result.error.startswith("CONFIG_PATH_RESOLVE_ERROR:")
    assert not lockfile.LOCKFILE_PATH.parent.exists()


@pytest.mark.parametrize("source", ["absent", "insecure", "duplicate", "symlink"])
def test_invalid_grant_source_fails_before_publication(files, source) -> None:
    config, grants = files
    if source == "absent":
        grants = None
    elif source == "insecure":
        grants.chmod(0o644)
    elif source == "duplicate":
        grants.write_text('{"audience":"gateway","grants":[],"grants":[]}')
    else:
        link = grants.with_name("link")
        link.symlink_to(grants)
        grants = link
    result = serve_cmd.serve_command(str(config), grant_file=grants)
    assert result.error == (
        "GRANT_SOURCE_REQUIRED: specify a private grant file"
        if source == "absent"
        else "GRANT_SOURCE_INVALID: cannot read a valid private grant file"
    )
    assert not lockfile.LOCKFILE_PATH.parent.exists()


def test_serve_logs_operational_events_without_vendor_payloads(
    files, monkeypatch, caplog
):
    config, grants = files

    async def observe_logging():
        for name in (
            "mcp",
            "mcp.server.streamable_http",
            "mcp.client.streamable_http",
            "mcp.client.sse",
            "httpx",
            "httpcore.http11",
        ):
            logging.getLogger(name).error(
                "Validation failed at https://id.example.com/?token=query-secret: %s",
                '{"error":"private-json"}',
            )
        logging.getLogger("tela.gateway").warning("provider unavailable")
        return Result(error="stop after observing logging")

    monkeypatch.setattr(serve_cmd, "gateway_converge_startup", observe_logging)
    assert (
        serve_cmd.serve_command(str(config), grant_file=grants).error
        == "stop after observing logging"
    )
    assert "provider unavailable" in caplog.text
    assert "query-secret" not in caplog.text and "private-json" not in caplog.text


def test_transport_boundary_filters_sdk_root_warnings_only_during_use(caplog):
    async def invalid_request():
        peer, incoming = anyio.create_memory_object_stream()
        outgoing, replies = anyio.create_memory_object_stream()
        async with asyncio.timeout(2), peer, replies, ClientSession(incoming, outgoing):
            request = types.JSONRPCRequest(jsonrpc="2.0", id=1, method="private-method")
            await peer.send(SessionMessage(types.JSONRPCMessage(request)))
            assert (
                await replies.receive()
            ).message.root.error.code == types.INVALID_PARAMS

    with transport_log_boundary():
        asyncio.run(invalid_request())
        logging.warning("Gateway unavailable")
    assert "Gateway unavailable" in caplog.messages
    assert "private-method" not in caplog.text
    asyncio.run(invalid_request())
    assert any(
        record.name == "root" and "private-method" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize("replace_owner", [False, True])
def test_convergence_failure_removes_only_own_publication(
    files, monkeypatch, replace_owner
) -> None:
    config, grants = files
    observed = []

    async def refuse_convergence() -> Result[None, str]:
        data = read_lockfile().value
        assert data is not None
        observed.append(data)
        if replace_owner:
            # Simulate publication by a new owner at the filesystem seam.
            lockfile.LOCKFILE_PATH.write_text(
                data.model_copy(update={"pid": os.getppid()}).model_dump_json()
            )
        return Result(error="STARTUP_CONVERGENCE_FAILED: injected failure")

    monkeypatch.setattr(serve_cmd, "gateway_converge_startup", refuse_convergence)
    result = serve_cmd.serve_command(str(config), grant_file=grants)
    assert result.error == "STARTUP_CONVERGENCE_FAILED: injected failure"
    assert len(observed) == 1
    assert observed[0].port > 0
    assert observed[0].config_path == str(config.resolve())
    assert not is_runtime_running()
    if replace_owner:
        assert (
            LockfileData.model_validate_json(lockfile.LOCKFILE_PATH.read_bytes()).pid
            == os.getppid()
        )
    else:
        assert not lockfile.LOCKFILE_PATH.exists()


def test_reaper_overrides_apply_to_accepted_config(files, monkeypatch) -> None:
    config, grants = files
    config.write_text(
        config.read_text()
        + "reaper:\n  sweep_interval_seconds: 10\n  native_idle_ttl_seconds: 20\n"
    )
    from tela.shell.gateway_runtime import get_runtime_config

    async def observe_config() -> Result[None, str]:
        effective = get_runtime_config()
        assert effective is not None
        assert effective.reaper.sweep_interval_seconds == 60
        assert effective.reaper.native_idle_ttl_seconds == 0
        return Result(error="stop after observing startup")

    monkeypatch.setattr(serve_cmd, "gateway_converge_startup", observe_config)
    assert (
        serve_cmd.serve_command(
            str(config),
            grant_file=grants,
            reaper_sweep_interval=60,
            reaper_native_ttl=0,
        ).error
        == "stop after observing startup"
    )


@pytest.mark.parametrize(
    ("terminal", "expected_error"),
    [
        ("lockfile", "injected startup failure"),
        ("convergence", "injected startup failure"),
        ("convergence_exception", None),
        ("grants_exit", "STARTUP_FAILED: gateway service exited during convergence"),
        (
            "watcher_exit",
            "GATEWAY_BACKGROUND_FAILED: gateway watcher exited unexpectedly",
        ),
        ("stop", None),
        ("cancel_launch", None),
    ],
)
def test_serve_fences_mcp_before_stopping_http(
    files, monkeypatch, terminal, expected_error
) -> None:
    config, grants = files
    config.write_text(config.read_text() + "profiles: {work: {}}\n")
    token = "sample"
    grant = VerifiedGrant(
        grant_id="data",
        grant_digest=sha256(token.encode()).hexdigest(),
        subject="alice",
        audience="gateway",
        role=CredentialRole.DATA,
        profile_id="work",
        expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    grants.write_text(
        json.dumps({"audience": "gateway", "grants": [grant.model_dump(mode="json")]})
    )
    failure = Result(error="injected startup failure")
    if terminal == "lockfile":
        monkeypatch.setattr(serve_cmd, "write_lockfile", lambda _: failure)
    elif terminal in {"convergence", "convergence_exception"}:

        async def refuse_convergence():
            if terminal == "convergence_exception":
                raise ValueError("injected convergence exception")
            return failure

        monkeypatch.setattr(serve_cmd, "gateway_converge_startup", refuse_convergence)
    elif terminal in {"grants_exit", "watcher_exit"}:

        async def finish(*args, **kwargs):
            return None

        if terminal == "grants_exit":
            monkeypatch.setattr(serve_cmd._GrantSource, "watch", finish)
        else:
            monkeypatch.setattr(serve_cmd, "watch_config_changes", finish)
    elif terminal == "cancel_launch":
        run_serve = serve_cmd._run_serve_gateway
        startup = serve_runtime.uvicorn.Server.startup
        owner = None

        async def capture_owner(**kwargs):
            nonlocal owner
            owner = asyncio.current_task()
            return await run_serve(**kwargs)

        async def cancel_on_listen(server, sockets=None):
            await startup(server, sockets)
            assert server.started and owner is not None
            owner.cancel()

        monkeypatch.setattr(serve_cmd, "_run_serve_gateway", capture_owner)
        monkeypatch.setattr(serve_runtime.uvicorn.Server, "startup", cancel_on_listen)
    else:
        monkeypatch.setattr(
            serve_cmd, "install_signal_handlers", lambda stop: stop.set()
        )

    stop_http_server = serve_cmd.stop_http_server
    observed = []

    async def observe_stop(server):
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{server.bound_port}",
                headers={"Accept": "application/json, text/event-stream"},
            ) as client:
                denied = await client.post("/mcp")
                response = await client.post(
                    "/mcp",
                    headers={"Authorization": f"Bearer {token}"},
                    json={
                        "jsonrpc": "2.0",
                        "method": "initialize",
                        "id": 1,
                        "params": {
                            "protocolVersion": types.LATEST_PROTOCOL_VERSION,
                            "capabilities": {},
                            "clientInfo": {"name": "client", "version": "1"},
                        },
                    },
                )
                observed.append((denied, response))
        finally:
            await stop_http_server(server)

    monkeypatch.setattr(serve_cmd, "stop_http_server", observe_stop)
    monkeypatch.setattr(serve_runtime, "stop_http_server", observe_stop)
    if terminal == "cancel_launch":
        with pytest.raises(asyncio.CancelledError):
            serve_cmd.serve_command(str(config), grant_file=grants)
    elif terminal == "convergence_exception":
        with pytest.raises(ValueError, match="injected convergence exception"):
            serve_cmd.serve_command(str(config), grant_file=grants)
    else:
        assert (
            serve_cmd.serve_command(str(config), grant_file=grants).error
            == expected_error
        )
    [(denied, response)] = observed
    assert denied.status_code == 401
    assert response.status_code == 503, response.text
    assert response.json()["error"].startswith("GATEWAY_NOT_STARTED:"), response.text
    assert "Mcp-Session-Id" not in response.headers


@pytest.mark.parametrize("timeout", [0, 0.02])
def test_idle_watch_respects_disabled_timeout(timeout) -> None:
    async def run() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(
            idle_shutdown_watch(idle_timeout_seconds=timeout, stop_event=stop)
        )
        try:
            if timeout:
                await asyncio.wait_for(stop.wait(), 1)
                assert stop.is_set()
            else:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(stop.wait(), 0.05)
                assert not stop.is_set()
        finally:
            stop.set()
            await task

    asyncio.run(run())
