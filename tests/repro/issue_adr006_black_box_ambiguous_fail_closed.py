"""Response loss does not authorize a second dispatch, regardless of prose or code."""

import asyncio
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, McpError, types

from tela.core.models import ServerConfig
from tela.shell import downstream, downstream_clients


@pytest.mark.parametrize(
    "failure,reconnect",
    [
        (TimeoutError("timed out"), False),
        (BrokenPipeError("broken pipe"), True),
        (ConnectionResetError("connection reset"), True),
        (RuntimeError("Server session was closed unexpectedly"), False),
        (
            RuntimeError(
                "Client is not connected. Use the 'async with client:' context manager first."
            ),
            False,
        ),
        (McpError(types.ErrorData(code=404, message="not found")), False),
        (McpError(types.ErrorData(code=32600, message="Session terminated")), True),
    ],
)
def test_black_box_ambiguous_failure_fails_closed(
    tmp_path, monkeypatch, failure, reconnect
):
    monkeypatch.setenv("HOME", str(tmp_path))
    fixture = (
        Path(__file__).resolve().parents[1] / "fixtures" / "fastmcp_stdio_server.py"
    )
    effects = tmp_path / "effects"
    server = ServerConfig(
        name="local",
        command=sys.executable,
        args=[str(fixture)],
        env={"TELA_TEST_EFFECT_FILE": str(effects)},
    )

    class LostReplySession(ClientSession):
        async def send_request(self, request, *args, **kwargs):
            result = await super().send_request(request, *args, **kwargs)
            if isinstance(request.root, types.CallToolRequest):
                raise failure
            return result

    monkeypatch.setattr(downstream_clients, "ClientSession", LostReplySession)

    async def run():
        try:
            assert (await downstream.connect_all({"local": server})).is_ok
            result = await downstream.call_tool(
                "local", "effect", {"value": "committed"}
            )
            assert result.error.code == "DOWNSTREAM_UNAVAILABLE"
            details = result.error.details
            assert details["dispatch"] == "unknown"
            assert (
                details["recovery_attempted"]
                is details["recovery_eligible"]
                is reconnect
            )
            assert details["recovery_stage"] == (
                "reconnect_succeeded" if reconnect else "not_attempted"
            )
            assert effects.read_text().splitlines() == ["committed"]
        finally:
            await downstream.disconnect_all()

    asyncio.run(run())
