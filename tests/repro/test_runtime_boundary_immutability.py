"""Mutate real ingress and egress objects instead of checking import spelling."""

from __future__ import annotations

import pytest

from tela.core.models import (
    ConnectionContext,
    Posture,
    ProfileConfig,
    ServerConfig,
    TelaConfig,
)
from tela.shell import gateway_runtime as runtime


@pytest.fixture(autouse=True)
def reset():
    try:
        yield
    finally:
        runtime.fence_runtime_admission()
        runtime.set_runtime_config(None)
        runtime.clear_runtime_connections()
        runtime.set_runtime_total_tool_calls(0)


def test_nested_config_and_sensitive_fields_detached_at_both_boundaries():
    config = TelaConfig(
        profiles={
            "dev": ProfileConfig(
                name="dev", capabilities={"storage": Posture.READ_ONLY}
            )
        },
        servers={
            "remote": ServerConfig(
                name="remote", url="https://example.com", headers={"X-Key": "private"}
            )
        },
    )
    runtime.set_runtime_config(config)
    config.profiles.clear()
    config.servers["remote"].headers.clear()
    one = runtime.get_runtime_config()
    status = runtime.get_runtime_status_snapshot()
    assert one is not config and status.config == one and status.config is not one
    one.profiles["dev"].capabilities.clear()
    one.servers["remote"].headers["X-Key"] = "changed"
    assert status.config.profiles["dev"].capabilities == {"storage": Posture.READ_ONLY}
    assert status.config.servers["remote"].headers == {"X-Key": "private"}
    status.config.profiles.clear()
    status.config.servers.clear()
    live = runtime.get_runtime_config()
    assert live.profiles["dev"].capabilities == {"storage": Posture.READ_ONLY}
    assert live.servers["remote"].headers == {"X-Key": "private"}
    runtime.set_runtime_config(None)
    assert (
        runtime.get_runtime_config() is None
        and runtime.get_runtime_status_snapshot().config is None
    )


def test_status_and_connections_have_detached_members_and_containers():
    context = ConnectionContext(
        connection_id="one", profile_id="dev", connected_at="now", tool_call_count=5
    )
    runtime.add_runtime_connection(context)
    with pytest.raises(ValueError):
        runtime.add_runtime_connection(context)
    context.profile_id = "other"
    runtime.publish_runtime_startup(TelaConfig(), started_at=1.0)
    runtime.finish_runtime_startup()
    with pytest.raises(PermissionError):
        runtime.increment_tool_calls("absent")
    runtime.increment_tool_calls("one")
    assert context.tool_call_count == 5
    snapshot = runtime.get_runtime_status_snapshot()
    assert (
        runtime.is_runtime_running()
        and snapshot.running
        and snapshot.total_tool_calls == 1
    )
    assert isinstance(snapshot.connections, tuple)
    (first,) = snapshot.connections
    assert first.profile_id == "dev" and first is not context
    detached = runtime.get_runtime_connections_snapshot()
    assert detached[0] is not first
    detached[0].tool_call_count = 999
    detached.clear()
    assert first.tool_call_count == 6
    first.tool_call_count = 444
    assert runtime.touch_connection_activity("one", "later")
    assert not runtime.touch_connection_activity("absent", "later")
    (current,) = runtime.get_runtime_connections_snapshot()
    assert current.tool_call_count == 6 and current.last_activity == "later"
    assert first.last_activity == ""
    assert runtime.remove_runtime_connection("one")
    assert not runtime.remove_runtime_connection("one")
    runtime.add_runtime_connection(context)
    runtime.clear_runtime_connections()
    runtime.fence_runtime_admission()
    assert (
        not runtime.is_runtime_running()
        and not runtime.get_runtime_connections_snapshot()
    )
    assert snapshot.running and len(snapshot.connections) == 1
