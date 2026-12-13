"""A reconnect is transparent to future calls, not a replay of the lost call."""

import asyncio
import sys
from pathlib import Path

from tela.core.catalog import verify_tool_binding
from tela.core.models import ServerConfig
from tela.shell import downstream


def test_black_box_recovery_transparency_no_new_api_step(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    effects = tmp_path / "effects"
    fixture = (
        Path(__file__).resolve().parents[1] / "fixtures" / "fastmcp_stdio_server.py"
    )
    config = ServerConfig(
        name="local",
        command=sys.executable,
        args=[str(fixture)],
        env={"TELA_TEST_EFFECT_FILE": str(effects)},
    )

    async def run():
        try:
            assert (await downstream.connect_all({"local": config})).is_ok
            original = downstream.get_registry().get_tool("effect")
            async with asyncio.timeout(6):
                lost = await downstream.call_tool(
                    "local", "effect", {"value": "lost"}, discovered=original
                )
            assert lost.error.code == "DOWNSTREAM_UNAVAILABLE"
            assert lost.error.details["dispatch"] == "unknown"
            assert lost.error.details["recovery_stage"] == "reconnect_succeeded"
            current = downstream.get_registry().get_tool("effect")
            assert not verify_tool_binding(original, current)
            stale = await downstream.call_tool(
                "local", "effect", {"value": "stale"}, discovered=original
            )
            assert stale.error.details["dispatch"] == "not_sent"
            response = await downstream.call_tool(
                "local", "effect", {"value": "fresh"}, discovered=current
            )
            assert response.value["structuredContent"] == {"result": "fresh"}
            assert not {"recovery_attempted", "recovery_stage"}.intersection(
                response.value
            )
            assert effects.read_text().splitlines() == ["lost", "fresh"]
        finally:
            await downstream.disconnect_all()

    asyncio.run(run())
