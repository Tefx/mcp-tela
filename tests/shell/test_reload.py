"""Startup versus replacement, with real stdio calls across rejected edits."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from tela.core.models import (
    Posture,
    ProfileConfig,
    ProfileToolOverrides,
    ServerConfig,
    TelaConfig,
)
from tela.shell import downstream as pool, gateway_runtime as runtime
from tela.shell.audit import audit_close, clear_audit_entries, get_audit_entries
from tela.shell.reload import ConfigWatcher, on_config_changed


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    clear_audit_entries()
    yield
    asyncio.run(audit_close())
    clear_audit_entries()
    runtime.set_runtime_config(None)
    pool.set_change_callback(None)


def provider(name):
    fixture = Path(__file__).parents[1] / "fixtures/fastmcp_stdio_server.py"
    return ServerConfig(
        name=name,
        command=sys.executable,
        args=[str(fixture)],
        tool_prefix=f"{name}_",
        default_posture=Posture.READ_ONLY,
        env={"TELA_TEST_INSTRUCTIONS": f"{name} docs"},
    )


def test_failed_replacement_rejects_entire_config_and_keeps_real_calls(tmp_path):
    """0.2 accepted a dead new provider and lost even proposed removals."""
    config = TelaConfig(
        servers={name: provider(name) for name in ("left", "right")},
        profiles={
            "dev": ProfileConfig(
                name="dev",
                capabilities={"left": Posture.READ_ONLY, "right": Posture.READ_ONLY},
            )
        },
    )
    config.servers["right"].exclude_tools = ["echo"]
    missing = str(tmp_path / "missing")

    async def run():
        try:
            assert (await on_config_changed(config)).is_ok
            original = runtime.get_authorized_view("dev", documentation=True)
            assert original.resources == {"left": "left docs", "right": "right docs"}
            assert "right_echo" not in original.tools
            assert (await on_config_changed(config)).is_ok
            assert runtime.get_authorized_view("dev", documentation=True) == original
            for rejected in (
                TelaConfig(servers={"new": ServerConfig(name="new", command=missing)}),
                TelaConfig(
                    servers={"left": ServerConfig(name="left", command=missing)}
                ),
                TelaConfig(
                    servers={
                        "left": config.servers["left"],
                        "right": provider("right").model_copy(
                            update={"tool_prefix": "left_"}
                        ),
                    }
                ),
            ):
                outcome = await on_config_changed(rejected)
                assert outcome.is_err
                assert runtime.get_runtime_config() == config
                assert (
                    runtime.get_authorized_view("dev", documentation=True) == original
                )
                assert pool.get_connected_server_names() == {"left", "right"}
                assert pool.get_downstream_startup_snapshot().degraded_reason is None
                for name in ("left", "right"):
                    fact = original.tools[f"{name}_ping"]
                    assert pool.get_tool_server(fact.name) == name
                    reply = await pool.call_tool(
                        name, fact.raw_name, {}, discovered=fact
                    )
                    assert reply.value["content"][0]["text"] == "pong"
            assert "TOOL_CONFLICT" in outcome.error
            assert [entry.error_code for entry in get_audit_entries().value] == [
                "TOOL_CONFLICT"
            ]
            assert (await on_config_changed(TelaConfig())).is_ok
            assert runtime.get_runtime_config() == TelaConfig()
            assert not pool.get_all_tools() and not pool.get_server_instructions()
            assert pool.get_tool_server("left_ping") is None
            assert not pool.get_connected_server_names()
        finally:
            await pool.disconnect_all()

    asyncio.run(run())


def test_startup_invalid_profile_reference_and_conflict_publish_nothing():
    config = TelaConfig(servers={"a": provider("a"), "b": provider("b")})
    config.servers["b"].tool_prefix = "a_"
    config.profiles["dev"] = ProfileConfig(
        name="dev", tool_overrides={"missing": ProfileToolOverrides()}
    )

    async def run():
        try:
            assert "CONFIG_UNKNOWN_PROVIDER" in (await on_config_changed(config)).error
            assert (
                runtime.get_runtime_config() is None
                and not pool.get_attempted_servers()
            )
            config.profiles.clear()
            conflict = await on_config_changed(config)
            assert "TOOL_CONFLICT" in conflict.error and "a_ping" in conflict.error
            assert runtime.get_runtime_config() is None
            assert not pool.get_all_tools() and not pool.get_connected_server_names()
            assert not pool.get_server_instructions()
            # A rejected startup must not turn the next attempt into a reload.
            assert (
                await on_config_changed(
                    TelaConfig(
                        servers={
                            "down": ServerConfig(
                                name="down", command="/nonexistent/provider"
                            )
                        }
                    )
                )
            ).is_ok
            assert (
                pool.get_downstream_startup_snapshot().degraded_reason
                == "provider_initialize_failed:down"
            )
        finally:
            await pool.disconnect_all()

    asyncio.run(run())


def test_unavailable_unchanged_provider_does_not_block_unrelated_change(tmp_path):
    config = TelaConfig(
        servers={"down": ServerConfig(name="down", command=str(tmp_path / "absent"))}
    )

    async def run():
        try:
            assert (await on_config_changed(config)).is_ok
            degraded = pool.get_downstream_startup_snapshot()
            assert degraded.successful_servers == ()
            assert degraded.degraded_reason == "provider_initialize_failed:down"
            config.servers["up"] = provider("up")
            config.profiles["reader"] = ProfileConfig(
                name="reader", capabilities={"up": Posture.READ_ONLY}
            )
            assert (await on_config_changed(config)).is_ok
            snapshot = pool.get_downstream_startup_snapshot()
            assert snapshot.failed_servers == degraded.failed_servers
            assert snapshot.successful_servers == ("up",)
            assert runtime.get_runtime_config() == config
            assert (await pool.call_tool("up", "ping", {})).is_ok
        finally:
            await pool.disconnect_all()

    asyncio.run(run())


def test_watcher_admits_exact_bytes_even_with_equal_size_and_equal_or_older_mtime(
    tmp_path,
):
    path = tmp_path / "config.yaml"
    prepared = []

    def prepare(config):
        prepared.append(tuple(config.profiles))
        config.reaper.sweep_interval_seconds = 12.0
        config.reaper.native_idle_ttl_seconds = 19.0
        return config

    watcher = ConfigWatcher(path, prepare=prepare)
    when = 1_750_000_000_000_000_000

    def write(profile, timestamp):
        path.write_text(f'version: "0.3.0"\nprofiles:\n  {profile}: {{}}\n')
        os.utime(path, ns=(timestamp, timestamp))

    async def run():
        try:
            for profile, mtime in (
                ("alice", when),
                ("carol", when),
                ("david", when - 10**9),
            ):
                write(profile, mtime)
                assert (await watcher.poll()).is_ok
                assert list(runtime.get_runtime_config().profiles) == [profile]
            assert (await watcher.poll()).is_ok
            assert prepared == [("alice",), ("carol",), ("david",)]
            previous = runtime.get_runtime_config()
            assert previous.reaper.sweep_interval_seconds == 12.0
            assert previous.reaper.native_idle_ttl_seconds == 19.0
            for contents in (
                b"\xff",
                b"version: 0.3.0\nversion: 0.3.0\n",
                b"version: 0.2.0",
                b"profiles: [",
                b"version: 0.3.0\nreaper: {bridge_idle_ttl_seconds: 0}",
                b"version: 0.3.0\nreaper: {bridge_idle_ttl_seconds: 900}",
                b"version: 0.3.0\nreaper: {unknown_ttl: 1}",
            ):
                path.write_bytes(contents)
                assert (await watcher.poll()).is_err
                assert runtime.get_runtime_config() == previous
            path.unlink()
            assert (await watcher.poll()).is_err
            write("alice", when)
            assert (await watcher.poll()).is_ok
            assert list(runtime.get_runtime_config().profiles) == ["alice"]
        finally:
            await pool.disconnect_all()

    asyncio.run(run())
