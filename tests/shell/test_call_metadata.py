"""Request metadata forwarding and bridge host-context regressions."""

from __future__ import annotations

import asyncio
import io
import json
import os
from types import SimpleNamespace
from collections.abc import Mapping

import pytest
from mcp import types

from tela.shell.result import Result


@pytest.mark.parametrize(
    "session_id,session_file", [(None, None), ("", ""), ("pi-1", "/tmp/pi.jsonl")]
)
def test_build_caller_meta(monkeypatch, session_id, session_file):
    from tela.shell.upstream_utils import build_caller_meta

    for key, value in [
        ("PI_SESSION_ID", session_id),
        ("PI_SESSION_FILE", session_file),
    ]:
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    expected = {"tela_pid": os.getpid(), "parent_pid": os.getppid(), "cwd": os.getcwd()}
    if session_id:
        expected["pi_session_id"] = session_id
    if session_file:
        expected["pi_session_file"] = session_file
    assert build_caller_meta().value == expected


def test_build_forwarded_meta_copies_mapping_without_overwriting_caller():
    from types import MappingProxyType
    from tela.shell.upstream_utils import build_forwarded_meta

    caller = {"tela_pid": 123, "cwd": "/bridge"}
    original = {
        "x-tela-caller": caller,
        "progressToken": 7,
        "x-codex-turn-metadata": "opaque",
    }
    meta: Mapping[str, object] = MappingProxyType(original)
    result = build_forwarded_meta(meta)
    assert result.is_ok
    assert result.value == original
    assert result.value is not original
    assert result.value["x-tela-caller"] is caller
    result.value["added"] = True
    assert "added" not in original


def test_caller_meta_omits_cwd_when_unobservable_and_skips_when_present(monkeypatch):
    from tela.shell.upstream_utils import build_caller_meta, build_forwarded_meta
    from tela.commands.connect_transport import inject_bridge_caller_meta

    monkeypatch.setenv("PI_SESSION_ID", "bridge-pi")
    monkeypatch.setenv("PI_SESSION_FILE", "")
    cwd_attempts = 0

    def missing_cwd():
        nonlocal cwd_attempts
        cwd_attempts += 1
        raise OSError("working directory removed")

    with monkeypatch.context() as patch:
        patch.setattr(os, "getcwd", missing_cwd)
        caller = build_caller_meta()
        forwarded = build_forwarded_meta()
        bridge = inject_bridge_caller_meta(b'{"method":"tools/call","params":{}}')
        attempts_after_observation = cwd_attempts
        existing = build_forwarded_meta({"x-tela-caller": None})

    expected = {
        "tela_pid": os.getpid(),
        "parent_pid": os.getppid(),
        "pi_session_id": "bridge-pi",
    }
    assert caller.is_ok and caller.value == expected
    assert forwarded.is_ok and forwarded.value == {"x-tela-caller": expected}
    assert bridge.is_ok
    assert json.loads(bridge.value)["params"]["_meta"] == {"x-tela-caller": expected}
    assert existing.is_ok and existing.value == {"x-tela-caller": None}
    assert attempts_after_observation == cwd_attempts == 3


def test_gateway_preserves_bridge_metadata_without_cwd(monkeypatch):
    from tela.commands.connect_transport import inject_bridge_caller_meta
    from tela.shell.upstream_utils import build_forwarded_meta

    def missing_cwd():
        raise OSError("working directory removed")

    request = b'{"method":"tools/call","params":{"name":"echo","_meta":{"progressToken":0}}}'
    monkeypatch.setenv("PI_SESSION_FILE", "/bridge/session.jsonl")
    with monkeypatch.context() as patch:
        patch.setattr(os, "getcwd", missing_cwd)
        bridge = inject_bridge_caller_meta(request)
    assert bridge.is_ok
    meta = json.loads(bridge.value)["params"]["_meta"]

    monkeypatch.setenv("PI_SESSION_FILE", "/gateway/session.jsonl")
    with monkeypatch.context() as patch:
        patch.setattr(os, "getcwd", missing_cwd)
        forwarded = build_forwarded_meta(meta)
    assert forwarded.is_ok
    assert forwarded.value == meta and forwarded.value is not meta
    assert forwarded.value["progressToken"] == 0
    assert forwarded.value["x-tela-caller"]["pi_session_file"] == "/bridge/session.jsonl"
    assert "cwd" not in forwarded.value["x-tela-caller"]


def test_upstream_metadata_failure_returns_internal_error_without_false_enforcement_denial(monkeypatch):
    from tela.core.models import (
        ConnectionContext,
        Posture,
        ProfileConfig,
        ResolvedTool,
        ServerConfig,
        TelaConfig,
    )
    from tela.shell import upstream
    from tela.shell.audit import clear_audit_entries, get_audit_entries

    config = TelaConfig(
        servers={
            "srv": ServerConfig(
                name="srv", command="cmd", default_posture=Posture.READ_ONLY
            )
        },
        profiles={
            "dev": ProfileConfig(name="dev", capabilities={"srv": Posture.READ_ONLY})
        },
    )
    tool = ResolvedTool(
        name="echo", server_name="srv", family="srv", posture=Posture.READ_ONLY
    )
    monkeypatch.setattr(upstream, "get_runtime_config", lambda: Result(value=config))
    monkeypatch.setattr(
        upstream, "get_registry", lambda: SimpleNamespace(get_tool=lambda name: tool)
    )
    monkeypatch.setattr(
        upstream,
        "build_forwarded_meta",
        lambda meta: Result(error="working directory removed"),
    )

    async def unexpected_call(*args, **kwargs):
        raise AssertionError("Metadata observation failure must not invoke downstream")

    monkeypatch.setattr(upstream, "call_tool", unexpected_call)
    connection = ConnectionContext(
        connection_id="meta-failure",
        profile_id="dev",
        connected_at="2026-01-01T00:00:00Z",
    )
    clear_audit_entries()
    try:
        result = asyncio.run(
            upstream.handle_tools_call(connection, "echo", {"value": "hello"})
        )
        assert result.is_err
        assert result.error.code == "INTERNAL_ERROR"
        assert get_audit_entries().value == []
    finally:
        clear_audit_entries()


@pytest.mark.parametrize(
    "payload",
    [
        b"invalid",
        b"\xff",
        b"[]",
        b"null",
        b'{"method":"tools/list","params":{}}',
        b'{"method":"initialize","params":{}}',
        b'{"method":"tools/call"}',
        b'{"method":"tools/call","params":null}',
        b'{"method":"tools/call","params":{"name":"echo","_meta":"invalid"}}',
        b'{"method":"tools/call","params":{"name":"echo","_meta":123}}',
        b'{"method":"tools/call","params":{"name":"echo","_meta":[]}}',
        b'{"method":"tools/call","params":{"name":"echo","_meta":false}}',
    ],
)
def test_bridge_caller_meta_passthrough(payload):
    from tela.commands.connect_transport import inject_bridge_caller_meta

    result = inject_bridge_caller_meta(payload)
    assert result.is_ok
    assert result.value is payload


@pytest.mark.parametrize(
    "existing_meta",
    [
        None,
        {"progressToken": 0, "x-codex-turn-metadata": "opaque"},
        {"x-tela-caller": {"tela_pid": 321}},
    ],
)
def test_bridge_caller_meta_enrichment(monkeypatch, existing_meta):
    from tela.commands.connect_transport import inject_bridge_caller_meta

    monkeypatch.setenv("PI_SESSION_ID", "bridge-pi")
    monkeypatch.setenv("PI_SESSION_FILE", "/bridge/session.jsonl")
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "echo",
            "arguments": {"value": "hello"},
            "_meta": existing_meta,
        },
    }
    result = inject_bridge_caller_meta(json.dumps(request).encode())
    assert result.is_ok
    forwarded = json.loads(result.value)
    meta = forwarded["params"].pop("_meta")
    assert forwarded["params"] == {"name": "echo", "arguments": {"value": "hello"}}
    if isinstance(existing_meta, dict):
        assert all(meta[key] == value for key, value in existing_meta.items())
    if not isinstance(existing_meta, dict) or "x-tela-caller" not in existing_meta:
        assert meta["x-tela-caller"] == {
            "tela_pid": os.getpid(),
            "parent_pid": os.getppid(),
            "cwd": os.getcwd(),
            "pi_session_id": "bridge-pi",
            "pi_session_file": "/bridge/session.jsonl",
        }


def test_forward_stdio_http_injects_bridge_context_and_gateway_preserves_it(
    monkeypatch,
):
    from tela.commands import connect_bridge
    from tela.shell.upstream_utils import build_forwarded_meta

    monkeypatch.setenv("PI_SESSION_ID", "bridge-pi")
    monkeypatch.setenv("PI_SESSION_FILE", "/bridge/session.jsonl")
    captured = []

    def post(**kwargs):
        captured.append(json.loads(kwargs["payload"]))
        return Result(
            value=(
                "application/json",
                b'{"jsonrpc":"2.0","id":1,"result":{"content":[]}}',
                "session-1",
            )
        )

    monkeypatch.setattr(connect_bridge, "post_mcp_message", post)
    payload = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"echo","arguments":{},"_meta":{"x-codex-turn-metadata":"opaque"}}}'
    result = connect_bridge.forward_stdio_http(
        mcp_url="http://localhost/mcp",
        bearer_token="test",
        bridge_connection_id="bridge-1",
        should_stop=lambda: False,
        stdin_buffer=io.BytesIO(payload + b"\n"),
        stdout_buffer=io.BytesIO(),
    )
    assert result.is_ok, result.error
    meta = captured[0]["params"]["_meta"]
    caller = meta["x-tela-caller"]
    assert caller == {
        "tela_pid": os.getpid(),
        "parent_pid": os.getppid(),
        "cwd": os.getcwd(),
        "pi_session_id": "bridge-pi",
        "pi_session_file": "/bridge/session.jsonl",
    }
    monkeypatch.setenv("PI_SESSION_ID", "daemon-pi")
    monkeypatch.setattr(os, "getpid", lambda: 987)
    assert build_forwarded_meta(meta).value == meta


@pytest.mark.parametrize(
    "meta",
    [
        None,
        {},
        {
            "x-codex-turn-metadata": "opaque",
            "progressToken": 9,
            "x-tela-caller": {"tela_pid": 123},
        },
    ],
)
def test_downstream_retry_preserves_optional_meta(monkeypatch, meta):
    from tela.shell import downstream, _downstream_recovery

    calls = []

    async def initial(tool_name, *, arguments, **kwargs):
        calls.append(("initial", tool_name, arguments, kwargs))
        raise RuntimeError("Server session was closed unexpectedly")

    async def retry(tool_name, *, arguments, **kwargs):
        calls.append(("retry", tool_name, arguments, kwargs))
        return types.CallToolResult(content=[])

    clients = {"srv": SimpleNamespace(session=SimpleNamespace(call_tool=initial))}
    monkeypatch.setattr(downstream, "_clients", clients)

    async def recover(server_name, *, deadline_monotonic):
        clients[server_name] = SimpleNamespace(session=SimpleNamespace(call_tool=retry))
        return Result(value=None)

    monkeypatch.setattr(_downstream_recovery, "_recover_server_client", recover)
    result = asyncio.run(
        downstream.call_tool("srv", "echo", {"value": "hello"}, meta=meta)
    )
    assert result.is_ok, result.error
    expected_kwargs = {} if meta is None else {"meta": meta}
    assert calls == [
        ("initial", "echo", {"value": "hello"}, expected_kwargs),
        ("retry", "echo", {"value": "hello"}, expected_kwargs),
    ]
    if meta is not None:
        assert calls[0][3]["meta"] is meta
        assert calls[1][3]["meta"] is meta
