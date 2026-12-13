"""ADR-006: a healthy tool call never sends a preflight or a duplicate."""

import asyncio
import sys
from pathlib import Path

from mcp import ClientSession

from tela.core.models import ServerConfig
from tela.shell import downstream, downstream_clients


def test_black_box_healthy_path_probe_free(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    fixture = (
        Path(__file__).resolve().parents[1] / "fixtures" / "fastmcp_stdio_server.py"
    )
    server = ServerConfig(name="local", command=sys.executable, args=[str(fixture)])
    requests = []

    class RecordingSession(ClientSession):
        async def send_request(self, request, *args, **kwargs):
            requests.append(request.root.method)
            return await super().send_request(request, *args, **kwargs)

    monkeypatch.setattr(downstream_clients, "ClientSession", RecordingSession)

    async def run():
        try:
            assert (await downstream.connect_all({"local": server})).is_ok
            result = await downstream.call_tool("local", "ping", {})
            assert result.value["content"][0]["text"] == "pong"
            assert requests == ["initialize", "tools/list", "tools/call"]
        finally:
            await downstream.disconnect_all()

    asyncio.run(run())
