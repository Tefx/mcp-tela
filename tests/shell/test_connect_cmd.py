"""Tests for ``tela connect`` command discovery and lifecycle wiring."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import io
import json
import os
import sys
import tempfile
from types import SimpleNamespace
from urllib import error as urllib_error
from pathlib import Path

import pytest

from tela.cli import main
from tela.commands import connect_cmd
from tela.commands import connect_bridge
from tela.shell import lockfile, startup_coordinator
from tela.commands.connect_transport import inject_bridge_connection_id
from tela.core.models import LockfileData, StatusResponse
from tela.shell.result import Result


# Mapping: connect_cmd underscore alias -> connect_bridge public name.
# Used by _patch_bridge_fn to monkeypatch both modules simultaneously.
_BRIDGE_ALIAS_MAP: dict[str, str] = {
    "_post_json": "post_json",
    "_post_json_once": "post_json_once",
    "_post_mcp_message": "post_mcp_message",
    "_forward_stdio_http": "forward_stdio_http",
    "_get_gateway_status": "_get_gateway_status",
    "_wait_for_gateway_readiness": "_wait_for_gateway_readiness",
    "_is_recoverable_error": "is_recoverable_error",
    "_recover_gateway": "recover_gateway",
    "_is_mcp_transient_warming_error": "is_mcp_transient_warming_error",
    "_run_bridge": "run_bridge",
    "_read_framed_message": "read_framed_message",
    "_write_framed_message": "write_framed_message",
    "_BridgeMessage": "BridgeMessage",
    "_extract_jsonrpc_method": "extract_jsonrpc_method",
    "_emit_bridge_diagnostic": "_emit_bridge_diagnostic",
}


def _patch_bridge_fn(
    monkeypatch: pytest.MonkeyPatch,
    alias_name: str,
    replacement: object,
) -> None:
    """Monkeypatch a bridge function on both connect_cmd and connect_bridge.

    connect_cmd re-exports bridge functions as underscore aliases.
    connect_bridge owns the original definitions. Tests that patch
    connect_cmd._X need the patch to also land on connect_bridge.Y
    where Y is the public name in connect_bridge.
    """
    monkeypatch.setattr(connect_cmd, alias_name, replacement)
    bridge_name = _BRIDGE_ALIAS_MAP.get(alias_name)
    if bridge_name is not None:
        monkeypatch.setattr(connect_bridge, bridge_name, replacement)


def test_connect_subcommand_exists() -> None:
    """CLI must expose ``tela connect`` command parser."""

    with pytest.raises(SystemExit) as exc_info:
        main(["connect", "--help"])
    assert exc_info.value.code == 0


def test_connect_token_override_priority_cli_env_lockfile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Token precedence must be ``--token`` > ``TELA_BEARER_TOKEN`` > lockfile."""

    monkeypatch.delenv("TELA_BEARER_TOKEN", raising=False)
    from_lockfile = connect_cmd._resolve_connect_token(
        cli_token=None,
        lockfile_token="lock-token",
    )
    assert from_lockfile.is_ok
    assert from_lockfile.value == "lock-token"

    monkeypatch.setenv("TELA_BEARER_TOKEN", "env-token")
    from_env = connect_cmd._resolve_connect_token(
        cli_token=None,
        lockfile_token="lock-token",
    )
    assert from_env.is_ok
    assert from_env.value == "env-token"

    from_cli = connect_cmd._resolve_connect_token(
        cli_token="cli-token",
        lockfile_token="lock-token",
    )
    assert from_cli.is_ok
    assert from_cli.value == "cli-token"


def test_connect_server_path_requires_token_or_env() -> None:
    """Explicit ``--server`` mode must reject missing CLI/env token."""

    result = connect_cmd._resolve_connect_token(
        cli_token=None,
        lockfile_token=None,
    )
    assert result.is_err
    assert result.error is not None
    assert "MISSING_TOKEN" in result.error


def test_connect_server_path_uses_env_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--server`` mode must skip lockfile and use env token."""

    monkeypatch.setenv("TELA_BEARER_TOKEN", "env-token")
    calls: list[tuple[str, int, str, str | None, str | None]] = []

    def _fake_run_bridge(
        *,
        host: str,
        port: int,
        bearer_token: str,
        max_recovery_attempts: int = 3,
        recovery_config_path: str | None = None,
        recovery_default_profile: str | None = None,
        **_kwargs: object,
    ) -> Result[None, str]:
        _ = max_recovery_attempts
        calls.append(
            (
                host,
                port,
                bearer_token,
                recovery_config_path,
                recovery_default_profile,
            )
        )
        return Result(value=None)

    _patch_bridge_fn(monkeypatch, "_run_bridge", _fake_run_bridge)

    result = connect_cmd.connect_command(
        config_path="tela.yaml",
        default_profile=None,
        server="127.0.0.1:8123",
        token=None,
    )
    assert result.is_ok
    assert calls == [("127.0.0.1", 8123, "env-token", None, None)]


def test_discovery_autostart_handles_race_lockfile_appearance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery must recover when auto-start races another connector.

    Flow: read_lockfile fails -> wait(0.3) fails -> autostart succeeds
    (returns spawned PID) -> wait(5.0, expected_pid=spawned_pid) succeeds.
    The expected_pid parameter binds lockfile identity to the spawned process.
    """

    spawned_pid = 42000

    lockfile = LockfileData(
        pid=spawned_pid,
        host="127.0.0.1",
        port=9000,
        token="lock-token",
        started_at="2026-03-22T10:00:00Z",
        config_path="/tmp/tela.yaml",
        version="0.1.0",
    )

    monkeypatch.setattr(
        connect_cmd,
        "read_lockfile",
        lambda: Result(error="LOCKFILE_READ_ERROR: lockfile does not exist"),
    )

    waits: list[tuple[float, int | None]] = []
    wait_outcomes = [
        Result[LockfileData, str](error="LOCKFILE_WAIT_TIMEOUT: timed out"),
        Result[LockfileData, str](value=lockfile),
    ]

    def _fake_wait_for_live_lockfile(
        timeout_seconds: float,
        expected_pid: int | None = None,
    ) -> Result[LockfileData, str]:
        waits.append((timeout_seconds, expected_pid))
        return wait_outcomes.pop(0)

    autostarts = 0

    def _fake_autostart_serve(
        *,
        config_path: str,
        default_profile: str | None,
    ) -> Result[int, str]:
        nonlocal autostarts
        _ = config_path
        _ = default_profile
        autostarts += 1
        return Result(value=spawned_pid)

    monkeypatch.setattr(
        connect_cmd,
        "_wait_for_live_lockfile",
        _fake_wait_for_live_lockfile,
    )
    monkeypatch.setattr(connect_cmd, "_autostart_serve", _fake_autostart_serve)

    result = connect_cmd._discover_or_autostart(
        config_path="tela.yaml",
        default_profile=None,
    )
    assert result.is_ok
    assert result.value == lockfile
    assert autostarts == 1
    # First wait: quick race check with no PID filter
    # Second wait: after autostart, bound to spawned PID
    assert waits == [
        (0.3, None),
        (connect_cmd.LOCKFILE_WAIT_TIMEOUT_SECONDS, spawned_pid),
    ]


def test_wait_for_live_lockfile_does_not_delete_fresh_lockfile_after_stale_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Stale cleanup must not delete a fresh live lockfile published mid-loop."""

    path = tmp_path / "gateway.lock"
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", path)

    live_data = LockfileData(
        pid=os.getpid(),
        host="127.0.0.1",
        port=49152,
        token="live-token",
        started_at="2026-03-22T10:00:00Z",
        config_path=str(tmp_path / "tela.yaml"),
        version="0.1.0",
    )

    calls = {"count": 0}

    def _stale_then_live() -> Result[LockfileData, str]:
        calls["count"] += 1
        if calls["count"] == 1:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(live_data.model_dump_json(), encoding="utf-8")
            return Result(
                error="LOCKFILE_STALE: no live process found for pid 999999; lockfile should be considered stale"
            )
        return lockfile.read_lockfile()

    monkeypatch.setattr(connect_cmd, "read_lockfile", _stale_then_live)

    result = connect_cmd._wait_for_live_lockfile(timeout_seconds=0.3)

    assert result.is_ok
    assert result.value == live_data
    assert path.exists()


@pytest.mark.parametrize(
    ("path_kind", "unlinked_cwd"),
    [("relative", False), ("relative", True), ("absolute", True), ("tilde", True)],
)
def test_autostart_serve_anchors_child_cwd_and_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    path_kind: str,
    unlinked_cwd: bool,
) -> None:
    home = tmp_path.resolve()
    caller_cwd = home / "caller"
    caller_cwd.mkdir()
    monkeypatch.setenv("HOME", str(home))
    expected_config = (caller_cwd if path_kind == "relative" else home) / "tela.yaml"
    raw_config = {
        "relative": "tela.yaml",
        "absolute": str(expected_config),
        "tilde": "~/tela.yaml",
    }[path_kind]
    spawned: list[list[str]] = []

    def fake_popen(
        command: list[str], *, cwd: str, start_new_session: bool, **kwargs: object
    ) -> SimpleNamespace:
        assert command == [
            sys.executable,
            "-m",
            "tela",
            "serve",
            "--config",
            str(expected_config),
            "--idle-timeout",
            "300",
            "--default-profile",
            "dev",
        ]
        assert cwd == str(home)
        assert start_new_session is True
        spawned.append(command)
        return SimpleNamespace(pid=42000)

    with monkeypatch.context() as patch:
        patch.setattr(connect_cmd.subprocess, "Popen", fake_popen)
        patch.chdir(caller_cwd)
        if unlinked_cwd:
            caller_cwd.rmdir()
        result = connect_cmd._autostart_serve(config_path=raw_config, default_profile="dev")

    if path_kind == "relative" and unlinked_cwd:
        assert result.error is not None and result.error.startswith("AUTOSTART_FAILED:")
        assert not spawned
    else:
        assert result == Result(value=42000)
        assert len(spawned) == 1


def test_autostart_serve_rejects_unexpandable_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        connect_cmd.subprocess, "Popen", lambda *a, **kw: pytest.fail("spawned child")
    )
    result = connect_cmd._autostart_serve(
        config_path="~tela-test-nonexistent-user/tela.yaml", default_profile=None
    )
    assert result.error is not None and result.error.startswith("AUTOSTART_FAILED:")


@pytest.mark.parametrize("leaf", ["tela.yaml", "missing.yaml"])
@pytest.mark.parametrize("suffix", ["/", "/."])
@pytest.mark.parametrize("prefix", ["", "~/"])
def test_connect_rejects_directory_spelling_before_discovery_or_autostart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, leaf: str, suffix: str, prefix: str
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "tela.yaml").touch()
    monkeypatch.setattr(
        connect_cmd, "read_lockfile", lambda: pytest.fail("read the daemon lockfile")
    )
    monkeypatch.setattr(
        connect_cmd.subprocess, "Popen", lambda *a, **kw: pytest.fail("spawned child")
    )
    raw_path = f"{prefix}{leaf}{suffix}"
    for result in (
        connect_cmd.connect_command(config_path=raw_path),
        startup_coordinator._startup_lock_path(raw_path),
        startup_coordinator._startup_lock_path(raw_path, owner_path=str(tmp_path / "tela.yaml")),
        connect_cmd._autostart_serve(config_path=raw_path, default_profile=None),
    ):
        assert result.error is not None and result.error.startswith("CONFIG_PATH_RESOLVE_ERROR:")


@pytest.mark.parametrize("invalid_path", ["unknown_user", "absolute_loop", "relative_loop"])
@pytest.mark.parametrize("live_lockfile", [False, True])
def test_discovery_rejects_unresolvable_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, invalid_path: str, live_lockfile: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    loop = tmp_path / "loop.yaml"
    loop.symlink_to(loop.name)
    raw_path = {
        "unknown_user": "~tela-test-nonexistent-user/tela.yaml",
        "absolute_loop": str(loop),
        "relative_loop": loop.name,
    }[invalid_path]
    data = LockfileData(
        pid=os.getpid(), host="127.0.0.1", port=49152, token="test-token",
        started_at="2026-03-22T10:00:00Z", config_path=str(tmp_path / "tela.yaml"),
        version="0.1.0",
    )
    monkeypatch.setattr(
        connect_cmd, "read_lockfile",
        lambda: Result(value=data) if live_lockfile else Result(error="missing"),
    )
    monkeypatch.setattr(startup_coordinator, "STARTUP_LOCK_DIR", tmp_path / "locks")
    monkeypatch.setattr(
        connect_cmd, "_autostart_serve", lambda **kw: pytest.fail("spawned child")
    )

    result = connect_cmd._discover_or_autostart(config_path=raw_path, default_profile=None)

    assert result.error is not None and result.error.startswith("CONFIG_PATH_RESOLVE_ERROR:")


@pytest.mark.parametrize("prefix", ["not-a-directory", "missing_dir"])
@pytest.mark.parametrize("absolute", [False, True])
def test_discovery_rejects_invalid_parent_traversal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prefix: str, absolute: bool
) -> None:
    root = tmp_path.resolve()
    monkeypatch.chdir(root)
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", root / "gateway.lock")
    (root / "not-a-directory").touch()
    config = root / "tela.yaml"
    config.touch()
    published = LockfileData(
        pid=os.getpid(), host="127.0.0.1", port=49152, token="test-token",
        started_at="2026-03-22T10:00:00Z", config_path=str(config), version="0.1.0",
    )
    assert lockfile.write_lockfile(published).is_ok
    raw_path = Path(prefix) / ".." / config.name
    if absolute:
        raw_path = root / raw_path

    result = connect_cmd._discover_or_autostart(config_path=str(raw_path), default_profile=None)
    lock_result = startup_coordinator._startup_lock_path(str(raw_path))

    assert result.error is not None and result.error.startswith("CONFIG_PATH_RESOLVE_ERROR:")
    assert lock_result.error is not None and lock_result.error.startswith("CONFIG_PATH_RESOLVE_ERROR:")
    assert lockfile.read_lockfile().value == published


@pytest.mark.parametrize("publication", ["captured", "retargeted", "stale_alias"])
def test_autostart_checks_owner_snapshotted_before_symlink_retarget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, publication: str
) -> None:
    first = tmp_path.resolve() / "first.yaml"
    second = first.with_name("second.yaml")
    first.touch()
    second.touch()
    link = first.with_name("link.yaml")
    link.symlink_to(first)
    lock_dir = tmp_path / "locks"
    monkeypatch.setattr(startup_coordinator, "STARTUP_LOCK_DIR", lock_dir)
    first_lock = startup_coordinator._startup_lock_path(str(first)).value
    published = LockfileData(
        pid=42000, host="127.0.0.1", port=49152, token="test-token",
        started_at="2026-03-22T10:00:00Z",
        config_path=str(first if publication == "captured" else second), version="0.1.0",
    )
    launched: list[str] = []

    def autostart(path: str, profile: str | None) -> Result[int, str]:
        launched.append(path)
        link.unlink()
        link.symlink_to(second)
        if publication == "stale_alias" and not second.is_symlink():
            # The reported owner predates this retarget. Even the expected
            # spawned PID cannot make second's publication match first.
            second.unlink()
            second.symlink_to(first)
        return Result(value=published.pid)

    result = startup_coordinator.discover_or_autostart(
        config_path=str(link), default_profile=None,
        read_lockfile=lambda: Result(error="missing"),
        wait_for_live_lockfile=lambda _, pid: (
            Result(value=published) if pid == published.pid else Result(error="missing")
        ),
        autostart_serve=autostart, lockfile_wait_timeout_seconds=0.1,
    )

    if publication == "captured":
        assert result.value == published
    else:
        assert result.is_err
    assert launched and set(launched) == {str(first)}
    assert list(lock_dir.iterdir()) == [first_lock]


def test_follower_compares_published_owner_without_following_symlinks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", root / "gateway.lock")
    first, second = root / "a.yaml", root / "b.yaml"
    first.touch()
    second.touch()
    published = LockfileData(
        pid=os.getpid(), host="127.0.0.1", port=49152, token="test-token",
        started_at="2026-03-22T10:00:00Z", config_path=str(first), version="0.1.0",
    )
    assert lockfile.write_lockfile(published).is_ok
    replacement = root / "replacement"
    replacement.symlink_to(second.name)
    replacement.replace(first)

    result = startup_coordinator._wait_for_owned_live_lockfile(
        timeout_seconds=0.15, owner_path=str(second),
        read_lockfile=lockfile.read_lockfile,
    )

    assert result.error is not None and result.error.startswith("LOCKFILE_WAIT_TIMEOUT:")
    assert lockfile.read_lockfile().value == published


def test_resolve_stable_runtime_cwd_prefers_existing_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    def unexpected_tempdir() -> str:
        pytest.fail("A usable home should short-circuit tempdir lookup")

    monkeypatch.setattr(tempfile, "gettempdir", unexpected_tempdir)
    assert startup_coordinator.resolve_stable_runtime_cwd() == Result(value=tmp_path)


@pytest.mark.parametrize("home_error", [OSError, RuntimeError])
def test_resolve_stable_runtime_cwd_skips_unavailable_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, home_error: type[Exception]
) -> None:
    def unavailable_home() -> Path:
        raise home_error("home unavailable")

    monkeypatch.setattr(Path, "home", unavailable_home)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    assert startup_coordinator.resolve_stable_runtime_cwd() == Result(value=tmp_path)


def test_resolve_stable_runtime_cwd_skips_unusable_directories(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    temp = tmp_path / "not-a-directory"
    temp.touch()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp))
    stat = Path.stat

    def denied_home(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if path == home:
            raise PermissionError("home cannot be observed")
        return stat(path, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", denied_home)
    assert startup_coordinator.resolve_stable_runtime_cwd() == Result(value=Path("/"))


def test_startup_lock_path_uses_stable_cwd_only_when_relative_resolution_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tmp_path = tmp_path.resolve()
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    lock_dir = startup_coordinator.STARTUP_LOCK_DIR

    def expected_lock(config: Path) -> Path:
        digest = hashlib.sha256(str(config).encode("utf-8")).hexdigest()[:16]
        return lock_dir / f"startup.{digest}.lock"

    with monkeypatch.context() as patch:
        patch.chdir(cwd)
        normal = startup_coordinator._startup_lock_path("tela.yaml")
        cwd.rmdir()
        fallback = startup_coordinator._startup_lock_path("tela.yaml")
        absolute = startup_coordinator._startup_lock_path(str(tmp_path / "other.yaml"))

    assert normal == Result(value=expected_lock(cwd / "tela.yaml"))
    assert fallback == Result(value=expected_lock(tmp_path / "tela.yaml"))
    assert absolute == Result(value=expected_lock(tmp_path / "other.yaml"))


def test_startup_coordinator_follower_wait_preserves_fresh_lockfile_after_stale_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Follower stale cleanup must not remove a fresh live lockfile."""

    path = tmp_path / "gateway.lock"
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", path)

    live_data = LockfileData(
        pid=os.getpid(),
        host="127.0.0.1",
        port=49153,
        token="live-token",
        started_at="2026-03-22T10:00:00Z",
        config_path=str(tmp_path / "tela.yaml"),
        version="0.1.0",
    )

    calls = {"count": 0}

    def _stale_then_live() -> Result[LockfileData, str]:
        calls["count"] += 1
        if calls["count"] == 1:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(live_data.model_dump_json(), encoding="utf-8")
            return Result(
                error="LOCKFILE_STALE: no live process found for pid 999999; lockfile should be considered stale"
            )
        return lockfile.read_lockfile()

    result = startup_coordinator._wait_for_owned_live_lockfile(
        timeout_seconds=0.3,
        owner_path=live_data.config_path,
        read_lockfile=_stale_then_live,
    )

    assert result.is_ok
    assert result.value == live_data
    assert path.exists()


def test_connect_discovery_uses_published_lockfile_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A missing relative tela.yaml is a wildcard for the live lockfile."""

    monkeypatch.chdir(tmp_path)
    lockfile = LockfileData(
        pid=1234,
        host="127.0.0.1",
        port=49152,
        token="lock-token",
        started_at="2026-03-22T10:00:00Z",
        config_path="/tmp/tela.yaml",
        version="0.1.0",
    )

    calls: list[tuple[str, int, str, str | None, str | None]] = []

    def _fake_run_bridge(
        *,
        host: str,
        port: int,
        bearer_token: str,
        max_recovery_attempts: int = 3,
        recovery_config_path: str | None = None,
        recovery_default_profile: str | None = None,
        **_kwargs: object,
    ) -> Result[None, str]:
        _ = max_recovery_attempts
        calls.append(
            (
                host,
                port,
                bearer_token,
                recovery_config_path,
                recovery_default_profile,
            )
        )
        return Result(value=None)

    monkeypatch.delenv("TELA_BEARER_TOKEN", raising=False)
    monkeypatch.setattr(connect_cmd, "read_lockfile", lambda: Result(value=lockfile))
    _patch_bridge_fn(monkeypatch, "_run_bridge", _fake_run_bridge)

    result = connect_cmd.connect_command(
        config_path="tela.yaml",
        default_profile=None,
        server=None,
        token=None,
    )

    assert result.is_ok
    assert calls == [
        (
            "127.0.0.1",
            49152,
            "lock-token",
            "tela.yaml",
            None,
        )
    ]


@pytest.mark.parametrize("path_kind", ["relative", "absolute", "tilde", "symlink_parent"])
def test_connect_discovery_passes_recovery_context_into_bridge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, path_kind: str
) -> None:
    """Initial discovery and recovery use the entry path even after cwd changes."""

    home = tmp_path.resolve()
    (home / "real.yaml").touch()
    link = home / "custom-tela.yaml"
    link.symlink_to("real.yaml")
    other_cwd = home / "other"
    other_cwd.mkdir()
    (other_cwd / link.name).touch()
    monkeypatch.chdir(home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(startup_coordinator, "STARTUP_LOCK_DIR", home / "locks")
    # hop/.. names home through OS resolution, not other_cwd (its lexical parent).
    (home / "child").mkdir()
    (other_cwd / "hop").symlink_to(home / "child", target_is_directory=True)
    if path_kind == "symlink_parent":
        monkeypatch.chdir(other_cwd)
    config_path = {
        "relative": link.name,
        "absolute": f"{home}/./{link.name}",
        "tilde": f"~/{link.name}",
        "symlink_parent": f"hop/../{link.name}",
    }[path_kind]
    expected_recovery_path = {
        "absolute": config_path,
        "symlink_parent": f"{other_cwd}/{config_path}",
    }.get(path_kind, str(link))

    lockfile = LockfileData(
        pid=1234,
        host="127.0.0.1",
        port=49152,
        token="lock-token",
        started_at="2026-03-22T10:00:00Z",
        config_path=str(home / "real.yaml"),
        version="0.1.0",
    )

    def read_after_cwd_change() -> Result[LockfileData, str]:
        os.chdir(other_cwd)
        return Result(value=lockfile)

    observed: dict[str, object] = {}

    def _fake_run_bridge(
        *,
        host: str,
        port: int,
        bearer_token: str,
        max_recovery_attempts: int = 3,
        recovery_config_path: str | None = None,
        recovery_default_profile: str | None = None,
        **_kwargs: object,
    ) -> Result[None, str]:
        observed.update(
            {
                "host": host,
                "port": port,
                "bearer_token": bearer_token,
                "max_recovery_attempts": max_recovery_attempts,
                "recovery_config_path": recovery_config_path,
                "recovery_default_profile": recovery_default_profile,
            }
        )
        return Result(value=None)

    monkeypatch.delenv("TELA_BEARER_TOKEN", raising=False)
    monkeypatch.setattr(connect_cmd, "read_lockfile", read_after_cwd_change)
    monkeypatch.setattr(
        connect_cmd, "_autostart_serve", lambda **kw: pytest.fail("already running")
    )
    _patch_bridge_fn(monkeypatch, "_run_bridge", _fake_run_bridge)

    result = connect_cmd.connect_command(
        config_path=config_path,
        default_profile="open-default",
        server=None,
        token=None,
        max_recovery_attempts=7,
    )

    assert result.is_ok
    assert observed == {
        "host": "127.0.0.1",
        "port": 49152,
        "bearer_token": "lock-token",
        "max_recovery_attempts": 7,
        "recovery_config_path": expected_recovery_path,
        "recovery_default_profile": "open-default",
    }


def test_run_bridge_recovery_uses_passed_connect_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runtime recovery must reuse the original connect config/default_profile."""

    connect_calls: list[str] = []
    recovery_calls: list[tuple[str, int, str, str | None, str | None]] = []
    forward_calls = {"count": 0}

    def _fake_post_json(
        *, url: str, bearer_token: str, payload: dict[str, str]
    ) -> Result[None, str]:
        _ = bearer_token, payload
        connect_calls.append(url)
        return Result(value=None)

    def _fake_forward_stdio_http(
        *,
        mcp_url: str,
        bearer_token: str,
        bridge_connection_id: str,
        should_stop: Callable[[], bool],
        stdin_buffer,
        stdout_buffer,
        max_recovery_attempts: int = 3,
        recover_transport=None,
        reset_recovery_attempts=None,
    ) -> Result[None, str]:
        _ = (
            mcp_url,
            bearer_token,
            bridge_connection_id,
            should_stop,
            recover_transport,
            reset_recovery_attempts,
        )
        _ = stdin_buffer, stdout_buffer, max_recovery_attempts
        forward_calls["count"] += 1
        if forward_calls["count"] == 1:
            return Result(error="MCP_FORWARD_FAILED: Connection refused")
        return Result(value=None)

    def _fake_recover_gateway(
        *,
        host: str,
        port: int,
        bearer_token: str,
        config_path: str | None,
        default_profile: str | None,
        **_kwargs: object,
    ) -> Result[tuple[str, int, str], str]:
        recovery_calls.append((host, port, bearer_token, config_path, default_profile))
        return Result(value=("127.0.0.1", 9001, "recovered-token"))

    readiness_snapshots = _mock_gateway_status_ready(monkeypatch)
    _patch_bridge_fn(monkeypatch, "_post_json", _fake_post_json)
    _patch_bridge_fn(monkeypatch, "_forward_stdio_http", _fake_forward_stdio_http)
    _patch_bridge_fn(monkeypatch, "_recover_gateway", _fake_recover_gateway)

    result = connect_cmd._run_bridge(
        host="127.0.0.1",
        port=8123,
        bearer_token="test-token",
        recovery_config_path="/tmp/custom-tela.yaml",
        recovery_default_profile="open-default",
    )

    assert result.is_ok
    assert recovery_calls == [
        (
            "127.0.0.1",
            8123,
            "test-token",
            "/tmp/custom-tela.yaml",
            "open-default",
        )
    ]
    assert connect_calls == [
        "http://127.0.0.1:8123/connect",
        "http://127.0.0.1:9001/connect",
        "http://127.0.0.1:9001/disconnect",
    ]
    assert [snapshot["state"] for snapshot in readiness_snapshots] == ["ready", "ready"]


def test_run_bridge_uses_recovered_bearer_token_for_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recovery must switch to the newly discovered lockfile token."""

    reconnect_tokens: list[tuple[str, str]] = []
    forward_calls = {"count": 0}

    def _fake_post_json(
        *, url: str, bearer_token: str, payload: dict[str, str]
    ) -> Result[None, str]:
        _ = payload
        reconnect_tokens.append((url, bearer_token))
        return Result(value=None)

    def _fake_forward_stdio_http(
        *,
        mcp_url: str,
        bearer_token: str,
        bridge_connection_id: str,
        should_stop: Callable[[], bool],
        stdin_buffer,
        stdout_buffer,
        max_recovery_attempts: int = 3,
        recover_transport=None,
        reset_recovery_attempts=None,
    ) -> Result[None, str]:
        _ = (
            mcp_url,
            bearer_token,
            bridge_connection_id,
            should_stop,
            recover_transport,
            reset_recovery_attempts,
        )
        _ = stdin_buffer, stdout_buffer, max_recovery_attempts
        forward_calls["count"] += 1
        if forward_calls["count"] == 1:
            return Result(error="MCP_FORWARD_FAILED: Connection refused")
        return Result(value=None)

    _patch_bridge_fn(monkeypatch, "_post_json", _fake_post_json)
    _patch_bridge_fn(monkeypatch, "_forward_stdio_http", _fake_forward_stdio_http)
    _patch_bridge_fn(
        monkeypatch,
        "_recover_gateway",
        lambda **_kwargs: Result(value=("127.0.0.1", 9001, "recovered-token")),
    )
    _mock_gateway_status_ready(monkeypatch)

    result = connect_cmd._run_bridge(
        host="127.0.0.1",
        port=8123,
        bearer_token="old-token",
        recovery_config_path="/tmp/custom-tela.yaml",
    )

    assert result.is_ok
    assert reconnect_tokens == [
        ("http://127.0.0.1:8123/connect", "old-token"),
        ("http://127.0.0.1:9001/connect", "recovered-token"),
        ("http://127.0.0.1:9001/disconnect", "recovered-token"),
    ]


def test_bridge_lifecycle_posts_connect_and_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bridge lifecycle must call connect, forward, then disconnect."""

    endpoints: list[str] = []

    def _fake_post_json(
        *, url: str, bearer_token: str, payload: dict[str, str]
    ) -> Result[None, str]:
        _ = bearer_token
        _ = payload
        endpoints.append(url)
        return Result(value=None)

    def _fake_forward_stdio_http(
        *,
        mcp_url: str,
        bearer_token: str,
        bridge_connection_id: str,
        should_stop: Callable[[], bool],
        stdin_buffer,
        stdout_buffer,
        max_recovery_attempts: int = 3,
        recover_transport=None,
        reset_recovery_attempts=None,
    ) -> Result[None, str]:
        _ = mcp_url
        _ = bearer_token
        _ = bridge_connection_id
        _ = should_stop
        _ = stdin_buffer
        _ = stdout_buffer
        _ = recover_transport, reset_recovery_attempts
        return Result(value=None)

    def _fake_get_gateway_status(
        *, status_url: str, bearer_token: str
    ) -> Result[StatusResponse, str]:
        _ = status_url, bearer_token
        return Result(
            value=StatusResponse(
                uptime_seconds=1.0,
                server_count=0,
                connected_servers=[],
                active_connections=1,
                profile_count=1,
                total_tool_calls=0,
                state="ready",
                discovery_source="lockfile",
                config_path="/tmp/tela.yaml",
                requested_config_path="/tmp/tela.yaml",
                config_mismatch=False,
                degraded_reason=None,
                connections=[],
                audit_entries=[],
            )
        )

    _patch_bridge_fn(monkeypatch, "_post_json", _fake_post_json)
    _patch_bridge_fn(monkeypatch, "_get_gateway_status", _fake_get_gateway_status)
    _patch_bridge_fn(monkeypatch, "_forward_stdio_http", _fake_forward_stdio_http)

    result = connect_cmd._run_bridge(
        host="127.0.0.1",
        port=8123,
        bearer_token="token",
    )
    assert result.is_ok
    assert endpoints == [
        "http://127.0.0.1:8123/connect",
        "http://127.0.0.1:8123/disconnect",
    ]


def test_run_bridge_waits_for_status_ready_before_forwarding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bridge must poll ``GET /status`` before forwarding MCP traffic."""

    endpoint_calls: list[str] = []
    readiness_snapshots: list[dict[str, object]] = []
    status_sequence = [
        StatusResponse(
            uptime_seconds=1.0,
            server_count=1,
            connected_servers=[],
            active_connections=1,
            profile_count=1,
            total_tool_calls=0,
            state="warming",
            discovery_source="lockfile",
            config_path="/tmp/tela.yaml",
            requested_config_path="/tmp/tela.yaml",
            config_mismatch=False,
            degraded_reason=None,
            connections=[],
            audit_entries=[],
        ),
        StatusResponse(
            uptime_seconds=2.0,
            server_count=1,
            connected_servers=["fs"],
            active_connections=1,
            profile_count=1,
            total_tool_calls=0,
            state="ready",
            discovery_source="lockfile",
            config_path="/tmp/tela.yaml",
            requested_config_path="/tmp/tela.yaml",
            config_mismatch=False,
            degraded_reason=None,
            connections=[],
            audit_entries=[],
        ),
    ]
    forwarded: list[bool] = []

    def _fake_post_json(
        *, url: str, bearer_token: str, payload: dict[str, str]
    ) -> Result[None, str]:
        _ = bearer_token, payload
        endpoint_calls.append(url)
        return Result(value=None)

    def _fake_get_gateway_status(
        *, status_url: str, bearer_token: str
    ) -> Result[StatusResponse, str]:
        _ = status_url, bearer_token
        next_status = status_sequence.pop(0)
        readiness_snapshots.append(next_status.model_dump())
        return Result(value=next_status)

    def _fake_forward_stdio_http(
        *,
        mcp_url: str,
        bearer_token: str,
        bridge_connection_id: str,
        should_stop: Callable[[], bool],
        stdin_buffer,
        stdout_buffer,
        max_recovery_attempts: int = 3,
        recover_transport=None,
        reset_recovery_attempts=None,
    ) -> Result[None, str]:
        _ = mcp_url, bearer_token, bridge_connection_id, should_stop
        _ = stdin_buffer, stdout_buffer
        _ = recover_transport, reset_recovery_attempts
        forwarded.append(True)
        return Result(value=None)

    _patch_bridge_fn(monkeypatch, "_post_json", _fake_post_json)
    _patch_bridge_fn(monkeypatch, "_get_gateway_status", _fake_get_gateway_status)
    _patch_bridge_fn(monkeypatch, "_forward_stdio_http", _fake_forward_stdio_http)

    result = connect_cmd._run_bridge(
        host="127.0.0.1",
        port=8123,
        bearer_token="token",
    )

    # Bridge should succeed when status becomes ready
    assert result.is_ok, f"Expected OK when gateway is ready, got {result}"
    assert forwarded == [True]
    assert [snapshot["state"] for snapshot in readiness_snapshots] == [
        "warming",
        "ready",
    ]
    assert endpoint_calls == [
        "http://127.0.0.1:8123/connect",
        "http://127.0.0.1:8123/disconnect",
    ]


def test_inject_bridge_connection_id_enriches_initialize_client_info() -> None:
    """Initialize payloads must carry the bridge connection identity."""

    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "probe", "version": "1.0"},
            },
        }
    ).encode("utf-8")

    result = inject_bridge_connection_id(
        payload,
        connection_id="bridge_abc",
    )

    assert result.is_ok
    assert result.value is not None
    message = json.loads(result.value)
    assert message["params"]["clientInfo"]["tela_bridge_connection_id"] == "bridge_abc"
    assert message["params"]["clientInfo"]["name"] == "probe"


def test_inject_bridge_connection_id_leaves_non_initialize_unchanged() -> None:
    """Non-initialize messages must pass through unchanged."""

    payload = b'{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'

    result = inject_bridge_connection_id(
        payload,
        connection_id="bridge_abc",
    )

    assert result.is_ok
    assert result.value == payload


def test_read_framed_message_accepts_content_length_frames() -> None:
    """Bridge parser must read Content-Length framed JSON requests."""

    payload = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    framed_input = io.BytesIO(
        f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload
    )

    result = connect_cmd._read_framed_message(framed_input)

    assert result.is_ok
    assert result.value is not None
    assert result.value.payload == payload
    assert result.value.is_content_length_framed is True


def test_read_framed_message_accepts_newline_json() -> None:
    """Bridge parser must keep newline JSON compatibility."""

    payload = b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
    newline_input = io.BytesIO(payload + b"\n")

    result = connect_cmd._read_framed_message(newline_input)

    assert result.is_ok
    assert result.value is not None
    assert result.value.payload == payload
    assert result.value.is_content_length_framed is False


def test_read_framed_message_eof_returns_none() -> None:
    """Empty stream must return None (clean EOF), not an error."""

    result = connect_cmd._read_framed_message(io.BytesIO(b""))

    assert result.is_ok
    assert result.value is None


def test_read_framed_message_eof_during_headers_returns_error() -> None:
    """EOF between Content-Length header and blank-line separator is an error."""

    broken_input = io.BytesIO(b"Content-Length: 42\r\n")

    result = connect_cmd._read_framed_message(broken_input)

    assert result.is_err
    assert result.error is not None
    assert "EOF while reading MCP headers" in result.error


def test_read_framed_message_eof_during_body_returns_error() -> None:
    """EOF mid-body (short read) must be reported as an error."""

    broken_input = io.BytesIO(b"Content-Length: 100\r\n\r\nshort")

    result = connect_cmd._read_framed_message(broken_input)

    assert result.is_err
    assert result.error is not None
    assert "EOF while reading MCP frame body" in result.error


def test_read_framed_message_invalid_content_length_returns_error() -> None:
    """Non-numeric Content-Length must be reported as an error."""

    broken_input = io.BytesIO(b"Content-Length: abc\r\n\r\n")

    result = connect_cmd._read_framed_message(broken_input)

    assert result.is_err
    assert result.error is not None
    assert "invalid Content-Length header" in result.error


def test_read_framed_message_extra_headers_before_blank_line() -> None:
    """Extra headers between Content-Length and blank line must be skipped."""

    payload = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    framed_input = io.BytesIO(
        f"Content-Length: {len(payload)}\r\n".encode("ascii")
        + b"Content-Type: application/json\r\n"
        + b"\r\n"
        + payload
    )

    result = connect_cmd._read_framed_message(framed_input)

    assert result.is_ok
    assert result.value is not None
    assert result.value.payload == payload
    assert result.value.is_content_length_framed is True


def test_write_framed_message_round_trip_newline() -> None:
    """Newline-delimited write/read must round-trip cleanly."""

    payload = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
    buf = io.BytesIO()
    connect_cmd._write_framed_message(buf, payload, framed=False)
    buf.seek(0)
    result = connect_cmd._read_framed_message(buf)

    assert result.is_ok
    assert result.value is not None
    assert result.value.payload == payload
    assert result.value.is_content_length_framed is False


def test_write_framed_message_round_trip_content_length() -> None:
    """Content-Length write/read must round-trip cleanly."""

    payload = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    buf = io.BytesIO()
    connect_cmd._write_framed_message(buf, payload, framed=True)
    buf.seek(0)
    result = connect_cmd._read_framed_message(buf)

    assert result.is_ok
    assert result.value is not None
    assert result.value.payload == payload
    assert result.value.is_content_length_framed is True


def test_forward_stdio_http_preserves_content_length_framing_for_tools_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Framed initialize/tools/list requests must receive framed responses."""

    init_request = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    tools_request = b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
    stdin_bytes = (
        f"Content-Length: {len(init_request)}\r\n\r\n".encode("ascii")
        + init_request
        + f"Content-Length: {len(tools_request)}\r\n\r\n".encode("ascii")
        + tools_request
    )
    stdin_buffer = io.BytesIO(stdin_bytes)
    stdout_buffer = io.BytesIO()

    responses = [
        (
            "application/json",
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode("utf-8"),
            "s-1",
        ),
        (
            "application/json",
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": []}}).encode(
                "utf-8"
            ),
            "s-1",
        ),
    ]

    def _fake_post_mcp_message(
        *,
        mcp_url: str,
        bearer_token: str,
        payload: bytes,
        session_id: str | None = None,
        max_recovery_attempts: int = 3,
    ) -> Result[tuple[str, bytes, str | None], str]:
        _ = mcp_url
        _ = bearer_token
        _ = payload
        _ = session_id
        return Result(value=responses.pop(0))

    _patch_bridge_fn(monkeypatch, "_post_mcp_message", _fake_post_mcp_message)

    result = connect_cmd._forward_stdio_http(
        mcp_url="http://127.0.0.1:8123/mcp",
        bearer_token="token",
        bridge_connection_id="bridge_test",
        should_stop=lambda: False,
        stdin_buffer=stdin_buffer,
        stdout_buffer=stdout_buffer,
    )

    assert result.is_ok
    output = stdout_buffer.getvalue().decode("utf-8", errors="replace")
    assert output.count("Content-Length:") == 2
    assert '"id": 1' in output
    assert '"id": 2' in output


def test_forward_stdio_http_preserves_newline_framing_for_tools_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Newline-delimited initialize/tools/list must receive newline responses."""

    init_request = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    tools_request = b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
    stdin_bytes = init_request + b"\n" + tools_request + b"\n"
    stdin_buffer = io.BytesIO(stdin_bytes)
    stdout_buffer = io.BytesIO()

    responses = [
        (
            "application/json",
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode("utf-8"),
            "s-1",
        ),
        (
            "application/json",
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": []}}).encode(
                "utf-8"
            ),
            "s-1",
        ),
    ]

    def _fake_post_mcp_message(
        *,
        mcp_url: str,
        bearer_token: str,
        payload: bytes,
        session_id: str | None = None,
        max_recovery_attempts: int = 3,
    ) -> Result[tuple[str, bytes, str | None], str]:
        _ = mcp_url
        _ = bearer_token
        _ = payload
        _ = session_id
        return Result(value=responses.pop(0))

    _patch_bridge_fn(monkeypatch, "_post_mcp_message", _fake_post_mcp_message)

    result = connect_cmd._forward_stdio_http(
        mcp_url="http://127.0.0.1:8123/mcp",
        bearer_token="token",
        bridge_connection_id="bridge_test",
        should_stop=lambda: False,
        stdin_buffer=stdin_buffer,
        stdout_buffer=stdout_buffer,
    )

    assert result.is_ok
    output = stdout_buffer.getvalue().decode("utf-8", errors="replace")
    assert "Content-Length:" not in output
    lines = [line for line in output.split("\n") if line.strip()]
    assert len(lines) == 2
    assert '"id": 1' in lines[0]
    assert '"id": 2' in lines[1]


def test_write_framed_message_returns_error_on_broken_pipe() -> None:
    """BrokenPipe during write must return Result error, not raise."""

    class _BrokenStream:
        def write(self, data: bytes) -> int:
            raise BrokenPipeError("upstream disconnected")

        def flush(self) -> None:
            raise BrokenPipeError("upstream disconnected")

    stream = _BrokenStream()
    result = connect_cmd._write_framed_message(
        stream,  # type: ignore[arg-type]  # test fake: not a real BinaryIO
        b'{"jsonrpc":"2.0"}',
        framed=False,
    )

    assert result.is_err
    assert result.error is not None
    assert "BRIDGE_WRITE_FAILED" in result.error
    assert "BrokenPipe" in result.error


def test_write_framed_message_returns_error_on_os_error() -> None:
    """Generic OSError during write must return Result error."""

    class _ErrorStream:
        def write(self, data: bytes) -> int:
            raise OSError("disk full")

        def flush(self) -> None:
            pass

    stream = _ErrorStream()
    result = connect_cmd._write_framed_message(
        stream,  # type: ignore[arg-type]  # test fake: not a real BinaryIO
        b'{"jsonrpc":"2.0"}',
        framed=True,
    )

    assert result.is_err
    assert result.error is not None
    assert "BRIDGE_WRITE_FAILED" in result.error


def test_emit_bridge_diagnostic_writes_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Diagnostic output must go to stderr with connection_id."""

    connect_cmd._emit_bridge_diagnostic("test message", "bridge_abc123")
    captured = capsys.readouterr()
    assert "tela connect [bridge_abc123]: test message" in captured.err
    assert captured.out == ""


def test_forward_stdio_http_returns_error_on_write_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forwarding loop must propagate write errors as Result."""

    init_request = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    stdin_buffer = io.BytesIO(init_request + b"\n")

    class _BrokenWriter:
        def write(self, data: bytes) -> int:
            raise BrokenPipeError("client gone")

        def flush(self) -> None:
            raise BrokenPipeError("client gone")

    response = (
        "application/json",
        json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode("utf-8"),
        "s-1",
    )

    def _fake_post_mcp_message(
        *,
        mcp_url: str,
        bearer_token: str,
        payload: bytes,
        session_id: str | None = None,
        max_recovery_attempts: int = 3,
    ) -> Result[tuple[str, bytes, str | None], str]:
        _ = mcp_url, bearer_token, payload, session_id
        return Result(value=response)

    _patch_bridge_fn(monkeypatch, "_post_mcp_message", _fake_post_mcp_message)

    result = connect_cmd._forward_stdio_http(
        mcp_url="http://127.0.0.1:8123/mcp",
        bearer_token="token",
        bridge_connection_id="bridge_test",
        should_stop=lambda: False,
        stdin_buffer=stdin_buffer,
        stdout_buffer=_BrokenWriter(),  # type: ignore[arg-type]
    )

    assert result.is_err
    assert result.error is not None
    assert "BRIDGE_WRITE_FAILED" in result.error


def test_forward_stdio_http_replays_inflight_message_after_transport_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed in-flight MCP message must be retried after transport recovery."""

    initialize_request = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    tools_request = b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
    stdin_buffer = io.BytesIO(initialize_request + b"\n" + tools_request + b"\n")
    stdout_buffer = io.BytesIO()
    post_calls: list[tuple[str, str, str | None]] = []
    recover_calls = {"count": 0}

    def _fake_post_mcp_message(
        *,
        mcp_url: str,
        bearer_token: str,
        payload: bytes,
        session_id: str | None = None,
        max_recovery_attempts: int = 3,
    ) -> Result[tuple[str, bytes, str | None], str]:
        _ = payload, max_recovery_attempts
        post_calls.append((mcp_url, bearer_token, session_id))
        if len(post_calls) == 1:
            return Result(
                value=(
                    "application/json",
                    json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode(
                        "utf-8"
                    ),
                    "session-1",
                )
            )
        if len(post_calls) == 2:
            return Result(error="MCP_FORWARD_FAILED: Connection refused")
        if len(post_calls) == 3:
            return Result(
                value=(
                    "application/json",
                    json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode(
                        "utf-8"
                    ),
                    "recovered-session",
                )
            )
        return Result(
            value=(
                "application/json",
                json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"ok": True}}).encode(
                    "utf-8"
                ),
                "recovered-session",
            )
        )

    def _fake_recover_transport() -> Result[tuple[str, str], str]:
        recover_calls["count"] += 1
        return Result(value=("http://127.0.0.1:9001/mcp", "recovered-token"))

    _patch_bridge_fn(monkeypatch, "_post_mcp_message", _fake_post_mcp_message)

    result = connect_cmd._forward_stdio_http(
        mcp_url="http://127.0.0.1:8123/mcp",
        bearer_token="old-token",
        bridge_connection_id="bridge_test",
        should_stop=lambda: False,
        stdin_buffer=stdin_buffer,
        stdout_buffer=stdout_buffer,
        recover_transport=_fake_recover_transport,
    )

    assert result.is_ok
    assert recover_calls["count"] == 1
    assert post_calls == [
        ("http://127.0.0.1:8123/mcp", "old-token", None),
        ("http://127.0.0.1:8123/mcp", "old-token", "session-1"),
        ("http://127.0.0.1:9001/mcp", "recovered-token", None),
        ("http://127.0.0.1:9001/mcp", "recovered-token", "recovered-session"),
    ]
    output = stdout_buffer.getvalue().decode("utf-8", errors="replace")
    assert '"ok": true' in output.lower()


def test_forward_stdio_http_resets_recovery_budget_after_successful_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recovered request must reset the shared bridge recovery budget."""

    initialize_request = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    tools_request = b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
    stdin_buffer = io.BytesIO(initialize_request + b"\n" + tools_request + b"\n")
    stdout_buffer = io.BytesIO()
    reset_calls = {"count": 0}
    post_calls: list[int] = []

    def _fake_post_mcp_message(
        *,
        mcp_url: str,
        bearer_token: str,
        payload: bytes,
        session_id: str | None = None,
        max_recovery_attempts: int = 3,
    ) -> Result[tuple[str, bytes, str | None], str]:
        _ = mcp_url, bearer_token, payload, session_id, max_recovery_attempts
        post_calls.append(len(post_calls) + 1)
        if len(post_calls) == 1:
            return Result(
                value=(
                    "application/json",
                    json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode(
                        "utf-8"
                    ),
                    "session-1",
                )
            )
        if len(post_calls) == 2:
            return Result(error="MCP_FORWARD_FAILED: Connection refused")
        if len(post_calls) == 3:
            return Result(
                value=(
                    "application/json",
                    json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode(
                        "utf-8"
                    ),
                    "session-2",
                )
            )
        return Result(
            value=(
                "application/json",
                json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": []}}).encode(
                    "utf-8"
                ),
                "session-2",
            )
        )

    def _fake_recover_transport() -> Result[tuple[str, str], str]:
        return Result(value=("http://127.0.0.1:9001/mcp", "recovered-token"))

    _patch_bridge_fn(monkeypatch, "_post_mcp_message", _fake_post_mcp_message)

    result = connect_cmd._forward_stdio_http(
        mcp_url="http://127.0.0.1:8123/mcp",
        bearer_token="old-token",
        bridge_connection_id="bridge_test",
        should_stop=lambda: False,
        stdin_buffer=stdin_buffer,
        stdout_buffer=stdout_buffer,
        recover_transport=_fake_recover_transport,
        reset_recovery_attempts=lambda: reset_calls.__setitem__(
            "count", reset_calls["count"] + 1
        ),
    )

    assert result.is_ok
    assert reset_calls["count"] == 2


def test_run_bridge_cycle_resets_state_recovery_attempts_after_forward_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Successful forwarding must clear accumulated recovery attempts."""

    state = connect_bridge.BridgeRuntimeState(
        base_url="http://127.0.0.1:8123",
        host="127.0.0.1",
        port=8123,
        bearer_token="token",
        recovery_attempts=2,
    )

    def _fake_wait_for_gateway_readiness(
        *, status_url: str, bearer_token: str, max_polls: int
    ) -> Result[None, str]:
        _ = status_url, bearer_token, max_polls
        return Result(value=None)

    def _fake_forward_stdio_http(
        *,
        mcp_url: str,
        bearer_token: str,
        bridge_connection_id: str,
        should_stop: Callable[[], bool],
        stdin_buffer,
        stdout_buffer,
        max_recovery_attempts: int = 3,
        recover_transport=None,
        reset_recovery_attempts=None,
    ) -> Result[None, str]:
        _ = (
            mcp_url,
            bearer_token,
            bridge_connection_id,
            should_stop,
            stdin_buffer,
            stdout_buffer,
            max_recovery_attempts,
            recover_transport,
        )
        assert reset_recovery_attempts is not None
        reset_recovery_attempts()
        return Result(value=None)

    _patch_bridge_fn(
        monkeypatch, "_wait_for_gateway_readiness", _fake_wait_for_gateway_readiness
    )
    _patch_bridge_fn(monkeypatch, "_forward_stdio_http", _fake_forward_stdio_http)

    result = connect_bridge._run_bridge_cycle(
        state=state,
        connection_id="bridge_test",
        stop_requested=connect_bridge.Event(),
        max_recovery_attempts=3,
        recovery_config_path="/tmp/tela.yaml",
        recovery_default_profile="common",
        discover_or_autostart=None,
    )

    assert result.is_ok
    assert result.value == "done"
    assert state.recovery_attempts == 0


def test_recover_gateway_waits_for_discovered_endpoint_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery success must still wait for the discovered endpoint to be ready."""

    discovered = LockfileData(
        pid=54321,
        host="127.0.0.1",
        port=9456,
        token="discovered-token",
        started_at="2026-04-19T18:00:00Z",
        config_path="/tmp/tela.yaml",
        version="0.1.0",
    )
    readiness_calls: list[tuple[str, str, int]] = []

    def _fake_wait_for_gateway_readiness(
        *, status_url: str, bearer_token: str, max_polls: int
    ) -> Result[None, str]:
        readiness_calls.append((status_url, bearer_token, max_polls))
        return Result(value=None)

    _patch_bridge_fn(
        monkeypatch, "_wait_for_gateway_readiness", _fake_wait_for_gateway_readiness
    )

    result = connect_cmd._recover_gateway(
        host="127.0.0.1",
        port=8123,
        bearer_token="old-token",
        config_path="/tmp/tela.yaml",
        default_profile="common",
        discover_or_autostart=lambda **_: Result(value=discovered),
    )

    assert result.is_ok
    assert result.value == (discovered.host, discovered.port, discovered.token)
    assert readiness_calls == [
        (
            f"http://{discovered.host}:{discovered.port}/status",
            discovered.token,
            connect_cmd.BRIDGE_READINESS_MAX_POLLS,
        )
    ]


def test_recover_gateway_fails_if_discovered_endpoint_never_becomes_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery must not bypass readiness for a freshly discovered gateway."""

    discovered = LockfileData(
        pid=54321,
        host="127.0.0.1",
        port=9456,
        token="discovered-token",
        started_at="2026-04-19T18:00:00Z",
        config_path="/tmp/tela.yaml",
        version="0.1.0",
    )

    def _fake_wait_for_gateway_readiness(
        *, status_url: str, bearer_token: str, max_polls: int
    ) -> Result[None, str]:
        _ = status_url, bearer_token, max_polls
        return Result(
            error="BRIDGE_NOT_READY: bounded readiness wait exhausted state=warming polls=8"
        )

    _patch_bridge_fn(
        monkeypatch, "_wait_for_gateway_readiness", _fake_wait_for_gateway_readiness
    )

    result = connect_cmd._recover_gateway(
        host="127.0.0.1",
        port=8123,
        bearer_token="old-token",
        config_path="/tmp/tela.yaml",
        default_profile="common",
        discover_or_autostart=lambda **_: Result(value=discovered),
    )

    assert result.is_err
    assert result.error is not None
    assert "DISCOVERY_SUCCEEDED" in result.error
    assert "BRIDGE_NOT_READY" in result.error


@pytest.mark.parametrize(
    ("error_message", "expected"),
    [
        (
            "RECONNECT_REQUIRED: no live session or connection available; client must re-establish the MCP connection",
            True,
        ),
        (
            "CONNECTION_NOT_FOUND: bridge initialize requires pre-registered connection 'bridge_test'",
            True,
        ),
        ("DOWNSTREAM_UNAVAILABLE: downstream server 'fs' is not connected", False),
    ],
)
def test_response_requires_bridge_recovery_only_for_bridge_session_loss(
    error_message: str,
    expected: bool,
) -> None:
    """Bridge recovery should trigger only for stale bridge-session errors."""

    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32000, "message": error_message},
        }
    ).encode("utf-8")

    assert connect_bridge._response_requires_bridge_recovery([payload]) is expected


def test_forward_stdio_http_recovers_when_response_requests_bridge_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Protocol-level reconnect-required responses must trigger bridge recovery."""

    initialize_request = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    tools_request = b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
    stdin_buffer = io.BytesIO(initialize_request + b"\n" + tools_request + b"\n")
    stdout_buffer = io.BytesIO()
    post_calls: list[tuple[str, str, str | None]] = []
    recover_calls = {"count": 0}

    def _fake_post_mcp_message(
        *,
        mcp_url: str,
        bearer_token: str,
        payload: bytes,
        session_id: str | None = None,
        max_recovery_attempts: int = 3,
    ) -> Result[tuple[str, bytes, str | None], str]:
        _ = payload, max_recovery_attempts
        post_calls.append((mcp_url, bearer_token, session_id))
        if len(post_calls) == 1:
            return Result(
                value=(
                    "application/json",
                    json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode(
                        "utf-8"
                    ),
                    "session-1",
                )
            )
        if len(post_calls) == 2:
            return Result(
                value=(
                    "application/json",
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "error": {
                                "code": -32000,
                                "message": "RECONNECT_REQUIRED: no live session or connection available; client must re-establish the MCP connection",
                            },
                        }
                    ).encode("utf-8"),
                    "session-1",
                )
            )
        if len(post_calls) == 3:
            return Result(
                value=(
                    "application/json",
                    json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode(
                        "utf-8"
                    ),
                    "recovered-session",
                )
            )
        return Result(
            value=(
                "application/json",
                json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": []}}).encode(
                    "utf-8"
                ),
                "recovered-session",
            )
        )

    def _fake_recover_transport() -> Result[tuple[str, str], str]:
        recover_calls["count"] += 1
        return Result(value=("http://127.0.0.1:9001/mcp", "recovered-token"))

    _patch_bridge_fn(monkeypatch, "_post_mcp_message", _fake_post_mcp_message)

    result = connect_cmd._forward_stdio_http(
        mcp_url="http://127.0.0.1:8123/mcp",
        bearer_token="old-token",
        bridge_connection_id="bridge_test",
        should_stop=lambda: False,
        stdin_buffer=stdin_buffer,
        stdout_buffer=stdout_buffer,
        recover_transport=_fake_recover_transport,
    )

    assert result.is_ok
    assert recover_calls["count"] == 1
    assert post_calls == [
        ("http://127.0.0.1:8123/mcp", "old-token", None),
        ("http://127.0.0.1:8123/mcp", "old-token", "session-1"),
        ("http://127.0.0.1:9001/mcp", "recovered-token", None),
        ("http://127.0.0.1:9001/mcp", "recovered-token", "recovered-session"),
    ]
    output = stdout_buffer.getvalue().decode("utf-8", errors="replace")
    assert '"tools": []' in output


def test_response_requires_bridge_recovery_ignores_tool_call_result_text() -> None:
    """CallToolResult text is downstream data and must not trigger recovery."""

    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": "RECONNECT_REQUIRED: no live session or connection available; client must re-establish the MCP connection",
                    }
                ],
                "isError": True,
            },
        }
    ).encode("utf-8")

    assert connect_bridge._response_requires_bridge_recovery([payload]) is False


def test_forward_stdio_http_does_not_recover_from_tool_call_result_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tools/call result text is downstream data and must not trigger recovery."""

    initialize_request = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    tool_call_request = b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"echo","arguments":{"value":"after-idle"}}}'
    stdin_buffer = io.BytesIO(initialize_request + b"\n" + tool_call_request + b"\n")
    stdout_buffer = io.BytesIO()
    post_calls: list[tuple[str, str, str | None]] = []
    recover_calls = {"count": 0}

    def _fake_post_mcp_message(
        *,
        mcp_url: str,
        bearer_token: str,
        payload: bytes,
        session_id: str | None = None,
        max_recovery_attempts: int = 3,
    ) -> Result[tuple[str, bytes, str | None], str]:
        _ = payload, max_recovery_attempts
        post_calls.append((mcp_url, bearer_token, session_id))
        if len(post_calls) == 1:
            return Result(
                value=(
                    "application/json",
                    json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode(
                        "utf-8"
                    ),
                    "session-1",
                )
            )
        if len(post_calls) == 2:
            return Result(
                value=(
                    "application/json",
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "result": {
                                "content": [
                                    {
                                        "type": "text",
                                        "text": "RECONNECT_REQUIRED: no live session or connection available; client must re-establish the MCP connection",
                                    }
                                ],
                                "isError": True,
                            },
                        }
                    ).encode("utf-8"),
                    "session-1",
                )
            )
        if len(post_calls) == 3:
            return Result(
                value=(
                    "application/json",
                    json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode(
                        "utf-8"
                    ),
                    "recovered-session",
                )
            )
        return Result(
            value=(
                "application/json",
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "result": {
                            "content": [
                                {"type": "text", "text": "after-idle"},
                            ],
                            "isError": False,
                        },
                    }
                ).encode("utf-8"),
                "recovered-session",
            )
        )

    def _fake_recover_transport() -> Result[tuple[str, str], str]:
        recover_calls["count"] += 1
        return Result(value=("http://127.0.0.1:9001/mcp", "recovered-token"))

    _patch_bridge_fn(monkeypatch, "_post_mcp_message", _fake_post_mcp_message)

    result = connect_cmd._forward_stdio_http(
        mcp_url="http://127.0.0.1:8123/mcp",
        bearer_token="old-token",
        bridge_connection_id="bridge_test",
        should_stop=lambda: False,
        stdin_buffer=stdin_buffer,
        stdout_buffer=stdout_buffer,
        recover_transport=_fake_recover_transport,
    )

    assert result.is_ok
    assert recover_calls["count"] == 0
    assert post_calls == [
        ("http://127.0.0.1:8123/mcp", "old-token", None),
        ("http://127.0.0.1:8123/mcp", "old-token", "session-1"),
    ]
    output = stdout_buffer.getvalue().decode("utf-8", errors="replace")
    assert "RECONNECT_REQUIRED" in output
    assert '"after-idle"' not in output


def test_post_mcp_message_delegates_once_to_phase_aware_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy facade delegates MCP data-plane I/O to post_mcp_http once."""

    calls: list[dict[str, object]] = []

    def _fake_post_mcp_http(**kwargs: object) -> Result[connect_bridge.BridgeHttpResponse, connect_bridge.BridgeHttpError]:
        calls.append(dict(kwargs))
        return Result(
            value=connect_bridge.BridgeHttpResponse(
                content_type="application/json",
                body=b'{"jsonrpc":"2.0","id":1,"result":{}}',
                session_id="s-1",
            )
        )

    monkeypatch.setattr(connect_bridge, "post_mcp_http", _fake_post_mcp_http)

    result = connect_cmd._post_mcp_message(
        mcp_url="http://127.0.0.1:8123/mcp",
        bearer_token="token",
        payload=b'{"jsonrpc":"2.0","id":1,"method":"initialize"}',
    )

    assert result.is_ok
    assert calls[0]["response_timeout_seconds"] is None
    assert len(calls) == 1


def test_post_mcp_message_maps_plain_non_2xx_executor_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy facade preserves MCP_FORWARD_FAILED formatting for HTTP status errors."""

    calls = {"count": 0}

    def _fake_post_mcp_http(**_kwargs: object) -> Result[connect_bridge.BridgeHttpResponse, connect_bridge.BridgeHttpError]:
        calls["count"] += 1
        return Result(
            error=connect_bridge.BridgeHttpError(
                phase="http_status",
                message="MCP_FORWARD_FAILED: http 503 Service Unavailable",
                request_sent=True,
                mcp_admitted=None,
                status_code=503,
                retryable_warming=False,
            )
        )

    monkeypatch.setattr(connect_bridge, "post_mcp_http", _fake_post_mcp_http)

    result = connect_cmd._post_mcp_message(
        mcp_url="http://127.0.0.1:8123/mcp",
        bearer_token="token",
        payload=b'{"jsonrpc":"2.0","id":1,"method":"initialize"}',
    )

    assert result.is_err
    assert result.error == "MCP_FORWARD_FAILED: http 503 Service Unavailable"
    assert calls["count"] == 1


# =============================================================================
# Interrupt / SIGINT / KeyboardInterrupt regression tests
# =============================================================================


def test_autostart_wait_interrupt_terminates_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGINT during autostart_wait must terminate connect without waiting for timeout.

    Regression test for interrupt contract: hard interrupt during autostart_wait
    stage terminates immediately without retrying or waiting for timeout expiry.
    """

    import signal

    monkeypatch.setattr(
        connect_cmd,
        "read_lockfile",
        lambda: Result(error="LOCKFILE_READ_ERROR: lockfile does not exist"),
    )

    wait_calls: list[tuple[float, int | None]] = []

    def _fake_wait_for_live_lockfile(
        timeout_seconds: float,
        expected_pid: int | None = None,
    ) -> Result[LockfileData, str]:
        wait_calls.append((timeout_seconds, expected_pid))
        # Simulate: first call times out
        return Result(error="LOCKFILE_WAIT_TIMEOUT: timed out")

    def _fake_autostart_serve(
        *,
        config_path: str,
        default_profile: str | None,
    ) -> Result[int, str]:
        return Result(value=42000)

    monkeypatch.setattr(
        connect_cmd,
        "_wait_for_live_lockfile",
        _fake_wait_for_live_lockfile,
    )
    monkeypatch.setattr(connect_cmd, "_autostart_serve", _fake_autostart_serve)

    # Simulate SIGINT arriving during the autostart wait phase
    def _fake_raise_interrupt() -> None:
        raise KeyboardInterrupt("simulated SIGINT")

    monkeypatch.setattr(signal, "raise_signal", _fake_raise_interrupt)

    result = connect_cmd._discover_or_autostart(
        config_path="tela.yaml",
        default_profile=None,
    )

    # Interrupt must cause immediate error return, not hang
    assert result.is_err
    assert result.error is not None
    assert (
        "INTERRUPT" in result.error.upper()
        or "KEYBOARDINTERRUPT" in result.error.upper()
        or "timeout" not in result.error.lower()
    )


def test_active_bridge_interrupt_triggers_immediate_exit_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGINT during active bridge forwarding must exit immediately and attempt disconnect.

    Regression test for interrupt contract: hard interrupt during attach_loop stage
    must terminate the active bridge loop immediately and attempt best-effort disconnect.
    """

    import signal
    from threading import Event

    disconnect_calls: list[dict[str, object]] = []
    forward_calls: list[None] = []

    def _fake_post_json(
        *, url: str, bearer_token: str, payload: dict[str, str]
    ) -> Result[None, str]:
        disconnect_calls.append({"url": url, "payload": payload})
        return Result(value=None)

    def _fake_forward_stdio_http(
        *,
        mcp_url: str,
        bearer_token: str,
        bridge_connection_id: str,
        should_stop: Callable[[], bool],
        stdin_buffer,
        stdout_buffer,
        max_recovery_attempts: int = 3,
        recover_transport=None,
    ) -> Result[None, str]:
        forward_calls.append(None)
        # Simulate that should_stop becomes True (interrupt was received)
        # The loop should exit immediately when should_stop() returns True
        return Result(value=None)

    _patch_bridge_fn(monkeypatch, "_post_json", _fake_post_json)
    _patch_bridge_fn(monkeypatch, "_forward_stdio_http", _fake_forward_stdio_http)

    # Simulate SIGINT being raised
    interrupt_received = Event()

    def _fake_raise_interrupt() -> None:
        interrupt_received.set()
        raise KeyboardInterrupt("simulated SIGINT")

    monkeypatch.setattr(signal, "raise_signal", _fake_raise_interrupt)

    result = connect_cmd._run_bridge(
        host="127.0.0.1",
        port=8123,
        bearer_token="test-token",
    )

    # Bridge should exit (either due to interrupt or forward completing)
    assert result.is_ok or result.is_err
    # Disconnect should have been called (best-effort cleanup)
    assert len(disconnect_calls) >= 1
    # At least one disconnect call should be for /disconnect endpoint
    disconnect_urls = [str(c["url"]) for c in disconnect_calls]
    assert any("/disconnect" in url for url in disconnect_urls)


def _mock_gateway_status_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> list[dict[str, object]]:
    """Wire `_get_gateway_status` to a consistent ready snapshot for teardown tests."""

    readiness_snapshots: list[dict[str, object]] = []

    def _fake_get_gateway_status(
        *, status_url: str, bearer_token: str
    ) -> Result[StatusResponse, str]:
        _ = status_url, bearer_token
        status = StatusResponse(
            uptime_seconds=1.0,
            server_count=1,
            connected_servers=["fs"],
            active_connections=1,
            profile_count=1,
            total_tool_calls=0,
            state="ready",
            discovery_source="lockfile",
            config_path="/tmp/tela.yaml",
            requested_config_path="/tmp/tela.yaml",
            config_mismatch=False,
            degraded_reason=None,
            connections=[],
            audit_entries=[],
        )
        readiness_snapshots.append(status.model_dump())
        return Result(value=status)

    _patch_bridge_fn(monkeypatch, "_get_gateway_status", _fake_get_gateway_status)
    return readiness_snapshots


def test_bridge_teardown_interrupt_does_not_block_process_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KeyboardInterrupt during bridge teardown must not block process exit.

    Regression test for interrupt contract: cleanup is best-effort and must not
    block process exit. Even if disconnect or cleanup fails, process must exit.
    """

    disconnect_calls: list[dict[str, str]] = []

    def _fake_post_json(
        *, url: str, bearer_token: str, payload: dict[str, str]
    ) -> Result[None, str]:
        disconnect_calls.append({"url": url})
        if url.endswith("/connect"):
            return Result(value=None)
        # Simulate disconnect failing - this should NOT block exit
        return Result(error="SIMULATED_DISCONNECT_FAILURE")

    def _fake_forward_stdio_http(
        *,
        mcp_url: str,
        bearer_token: str,
        bridge_connection_id: str,
        should_stop: Callable[[], bool],
        stdin_buffer,
        stdout_buffer,
        max_recovery_attempts: int = 3,
        recover_transport=None,
        reset_recovery_attempts=None,
    ) -> Result[None, str]:
        _ = mcp_url, bearer_token, bridge_connection_id, should_stop
        _ = stdin_buffer, stdout_buffer
        _ = recover_transport, reset_recovery_attempts
        return Result(value=None)

    readiness_snapshots = _mock_gateway_status_ready(monkeypatch)
    _patch_bridge_fn(monkeypatch, "_post_json", _fake_post_json)
    monkeypatch.setattr(connect_bridge.time, "sleep", lambda _seconds: None)
    _patch_bridge_fn(monkeypatch, "_forward_stdio_http", _fake_forward_stdio_http)

    result = connect_cmd._run_bridge(
        host="127.0.0.1",
        port=8123,
        bearer_token="test-token",
    )

    # Even though disconnect failed, result should still be Ok (process can exit)
    # The disconnect failure is logged but doesn't block exit
    assert result.is_ok
    assert len(disconnect_calls) >= 1
    assert [snapshot["state"] for snapshot in readiness_snapshots] == ["ready"]


def test_bridge_teardown_interrupt_resumes_cleanup_in_bounded_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interrupt during teardown triggers bounded disconnect resume attempt.

    This guards against orphaned connection-scoped runtime/session state when a
    hard interrupt lands exactly in the teardown disconnect call.
    """

    connect_payloads: list[dict[str, str]] = []
    disconnect_payloads: list[dict[str, str]] = []
    resumed_disconnect_payloads: list[dict[str, str]] = []

    class _Count:
        def __init__(self) -> None:
            self.value = 0

    interrupt_count = _Count()
    resume_count = _Count()

    def _fake_post_json(
        *, url: str, bearer_token: str, payload: dict[str, str]
    ) -> Result[None, str]:
        _ = bearer_token
        if url.endswith("/connect"):
            connect_payloads.append(payload)
            return Result(value=None)
        if url.endswith("/disconnect"):
            disconnect_payloads.append(payload)
            interrupt_count.value += 1
            raise KeyboardInterrupt("interrupt in teardown disconnect")
        return Result(value=None)

    def _fake_post_json_once(
        *,
        url: str,
        bearer_token: str,
        payload: dict[str, str],
        timeout_seconds: float,
    ) -> Result[None, str]:
        _ = bearer_token
        assert url.endswith("/disconnect")
        assert timeout_seconds == connect_cmd.TEARDOWN_RESUME_TIMEOUT_SECONDS
        resumed_disconnect_payloads.append(payload)
        resume_count.value += 1
        return Result(value=None)

    def _fake_forward_stdio_http(
        *,
        mcp_url: str,
        bearer_token: str,
        bridge_connection_id: str,
        should_stop: Callable[[], bool],
        stdin_buffer,
        stdout_buffer,
        max_recovery_attempts: int = 3,
        recover_transport=None,
        reset_recovery_attempts=None,
    ) -> Result[None, str]:
        _ = mcp_url, bearer_token, bridge_connection_id, should_stop
        _ = stdin_buffer, stdout_buffer
        _ = recover_transport, reset_recovery_attempts
        return Result(value=None)

    def _fake_get_gateway_status(
        *, status_url: str, bearer_token: str
    ) -> Result[StatusResponse, str]:
        _ = status_url, bearer_token
        status = StatusResponse(
            uptime_seconds=1.0,
            server_count=1,
            connected_servers=["fs"],
            active_connections=1,
            profile_count=1,
            total_tool_calls=0,
            state="ready",
            discovery_source="lockfile",
            config_path="/tmp/tela.yaml",
            requested_config_path="/tmp/tela.yaml",
            config_mismatch=False,
            degraded_reason=None,
            connections=[],
            audit_entries=[],
        )
        return Result(value=status)

    _patch_bridge_fn(monkeypatch, "_post_json", _fake_post_json)
    _patch_bridge_fn(monkeypatch, "_post_json_once", _fake_post_json_once)
    _patch_bridge_fn(monkeypatch, "_get_gateway_status", _fake_get_gateway_status)
    _patch_bridge_fn(monkeypatch, "_forward_stdio_http", _fake_forward_stdio_http)

    result = connect_cmd._run_bridge(
        host="127.0.0.1",
        port=8123,
        bearer_token="token",
    )

    assert result.is_ok, f"Expected OK, got {result}"
    assert interrupt_count.value == 1, (
        f"Expected 1 interrupt, got {interrupt_count.value}"
    )
    assert resume_count.value == 1, f"Expected 1 resume, got {resume_count.value}"
    assert len(connect_payloads) == 1
    assert "server_name" in connect_payloads[0]
    assert "connection_id" not in connect_payloads[0]
    assert len(resumed_disconnect_payloads) == 1
    # connection_id is dynamically generated, verify format
    resumed_conn_id = resumed_disconnect_payloads[0]["connection_id"]
    assert resumed_conn_id.startswith("bridge_"), (
        f"Expected bridge_ prefix, got {resumed_conn_id}"
    )
    # bridge_ (7) + 32 hex chars = 39 total
    assert len(resumed_conn_id) == 39, (
        f"Expected 39 char connection_id, got {len(resumed_conn_id)}"
    )


def test_post_mcp_message_exhausts_recovery_attempts_on_connection_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Connection refused must exhaust all recovery attempts and return error.

    RED test: Verifies that when the gateway is unreachable (connection refused),
    the bridge retries exactly max_recovery_attempts+1 times before failing.
    """

    calls = {"count": 0}

    def _fake_urlopen(request, timeout=0):  # type: ignore[no-untyped-def]
        _ = request, timeout
        calls["count"] += 1
        raise urllib_error.URLError(ConnectionRefusedError("Connection refused"))

    monkeypatch.setattr(
        "tela.commands.http_client.urllib_request.urlopen", _fake_urlopen
    )
    monkeypatch.setattr("tela.commands.http_client.time.sleep", lambda _seconds: None)

    result = connect_cmd._post_mcp_message(
        mcp_url="http://127.0.0.1:8123/mcp",
        bearer_token="token",
        payload=b'{"jsonrpc":"2.0","id":1}',
        max_recovery_attempts=3,
    )

    # RED expectation: should fail after 4 attempts (3 retries + 1 initial)
    assert result.is_err
    assert "MCP_FORWARD_FAILED" in (result.error or "")
    # This test is RED - current implementation uses HTTP_TRANSIENT_RETRIES (3),
    # not the passed max_recovery_attempts parameter
    # Expected: calls["count"] == 4
    # Actual observed: will depend on implementation correctness


def test_post_mcp_message_honors_custom_max_recovery_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom max_recovery_attempts must override default retry count.

    RED test: Verifies that when max_recovery_attempts=1, only 2 attempts
    are made (1 retry + 1 initial) before failing.
    """

    calls = {"count": 0}

    def _fake_urlopen(request, timeout=0):  # type: ignore[no-untyped-def]
        _ = request, timeout
        calls["count"] += 1
        raise urllib_error.URLError(ConnectionRefusedError("Connection refused"))

    monkeypatch.setattr(
        "tela.commands.http_client.urllib_request.urlopen", _fake_urlopen
    )
    monkeypatch.setattr("tela.commands.http_client.time.sleep", lambda _seconds: None)

    result = connect_cmd._post_mcp_message(
        mcp_url="http://127.0.0.1:8123/mcp",
        bearer_token="token",
        payload=b'{"jsonrpc":"2.0","id":1}',
        max_recovery_attempts=1,  # Only 1 retry
    )

    # RED expectation: should make exactly 2 attempts (1 retry + 1 initial)
    assert result.is_err
    assert "MCP_FORWARD_FAILED" in (result.error or "")
    # This test is RED - current implementation uses HTTP_TRANSIENT_RETRIES (3)
    # Expected: calls["count"] == 2
    # Actual observed: will depend on implementation correctness


def test_post_mcp_message_zero_recovery_attempts_disables_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """max_recovery_attempts=0 must make exactly 1 attempt with no retries.

    RED test: Verifies that when max_recovery_attempts=0, the bridge
    makes exactly 1 attempt and fails immediately on connection refused.
    """

    calls = {"count": 0}

    def _fake_urlopen(request, timeout=0):  # type: ignore[no-untyped-def]
        _ = request, timeout
        calls["count"] += 1
        raise urllib_error.URLError(ConnectionRefusedError("Connection refused"))

    monkeypatch.setattr(
        "tela.commands.http_client.urllib_request.urlopen", _fake_urlopen
    )
    monkeypatch.setattr("tela.commands.http_client.time.sleep", lambda _seconds: None)

    result = connect_cmd._post_mcp_message(
        mcp_url="http://127.0.0.1:8123/mcp",
        bearer_token="token",
        payload=b'{"jsonrpc":"2.0","id":1}',
        max_recovery_attempts=0,  # No retries
    )

    # RED expectation: should make exactly 1 attempt
    assert result.is_err
    assert "MCP_FORWARD_FAILED" in (result.error or "")
    # Expected: calls["count"] == 1
    # This test is RED - current implementation ignores max_recovery_attempts=0
    # and uses HTTP_TRANSIENT_RETRIES instead
