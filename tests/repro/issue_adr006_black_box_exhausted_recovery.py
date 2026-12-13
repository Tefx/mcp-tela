"""Unavailable and exhausted recovery share a public error family."""

import asyncio

from tela.core.models import ServerConfig
from tela.shell import downstream


def test_black_box_exhausted_recovery_error_shape(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HOME", str(tmp_path))
    server = ServerConfig(name="local", command=str(tmp_path / "missing"))

    async def run():
        try:
            assert (await downstream.connect_all({"local": server})).is_ok
            snapshot = downstream.get_downstream_startup_snapshot()
            assert (
                snapshot.complete
                and snapshot.degraded_reason == "provider_initialize_failed:local"
            )
            assert downstream.get_all_tools() == {}
            result = await downstream.call_tool("local", "ping", {})
            assert result.error.code == "DOWNSTREAM_UNAVAILABLE"
            details = result.error.details
            assert details["server_name"] == "local" and details["underlying_error"]
            assert details["recovery_attempted"] is details["recovery_eligible"] is True
            assert details["recovery_stage"] == "reconnect_started"
            assert details["dispatch"] == "not_sent"
            assert "downstream_recovery_exhausted" in caplog.text
            assert downstream.get_all_tools() == {}
            removed = await downstream.call_tool("unknown", "ping", {})
            assert removed.error.code == result.error.code
            assert removed.error.details["config_missing"] is True
            assert removed.error.details["dispatch"] == "not_sent"
        finally:
            await downstream.disconnect_all()

    asyncio.run(run())
