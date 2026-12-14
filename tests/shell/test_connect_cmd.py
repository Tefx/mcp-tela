"""CLI facade: selection, data credential isolation and startup interruption."""

import io
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier

import pytest

from tela.commands import connect_cmd
from tela.commands.connect_transport import (
    FramingError,
    read_framed_message,
    write_framed_message,
)
from tela.shell import lockfile, startup_coordinator
from tela.shell.result import Result


@pytest.fixture
def local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", home / ".tela/gateway.lock")
    monkeypatch.setattr(startup_coordinator, "STARTUP_LOCK_DIR", home / ".tela")
    config = tmp_path / "tela.yaml"
    config.write_text(
        f"version: 0.3.0\nprofiles:\n  dev: {{}}\naudit:\n  output: {tmp_path / 'audit.jsonl'}\n"
    )
    credential = tmp_path / "data"
    credential.write_text("data-credential\n")
    credential.chmod(0o600)
    grants = tmp_path / "grants.json"
    digest = sha256(b"data-credential").hexdigest()
    grants.write_text(
        '{"audience":"gateway","grants":[{"grant_id":"data","subject":"alice",'
        f'"audience":"gateway","role":"data","grant_digest":"{digest}",'
        '"profile_id":"dev","expires_at":"2100-01-01T00:00:00Z"}]}'
    )
    grants.chmod(0o600)
    return config, credential, grants


@pytest.mark.parametrize(
    ("server", "options"),
    [
        ("id.example.com:8443", {}),
        ("https://id.example.com:8443/mcp", {"exit_on_session_loss": True}),
    ],
)
def test_explicit_remote_bypasses_all_local_resolution_and_recovery(
    local, monkeypatch, server, options
) -> None:
    _, credential, _ = local

    def forbidden(*args, **kwargs):
        pytest.fail("explicit remote selection attempted local discovery")

    def run_bridge(**kwargs):
        endpoint = kwargs["endpoint"]
        assert endpoint.mcp_url == "https://id.example.com:8443/mcp"
        assert endpoint.bearer_token == "data-credential"
        assert endpoint.trusted_local_gateway is False
        assert kwargs["recover_endpoint"] is None
        assert kwargs["exit_on_session_loss"] is options.get(
            "exit_on_session_loss", False
        )
        return Result(error="MCP_ADMISSION_REJECTED")

    monkeypatch.setattr(connect_cmd, "discover_or_autostart", forbidden)
    monkeypatch.setattr(connect_cmd, "resolve_config_path", forbidden)
    monkeypatch.setattr(connect_cmd, "run_bridge", run_bridge)
    result = connect_cmd.connect_command(
        "/not-even-a-file/",
        server=server,
        credential_file=credential,
        allow_local_launch=True,
        **options,
    )
    assert result.error == "MCP_ADMISSION_REJECTED"


@pytest.mark.parametrize(
    "server",
    [
        "http://id.example.com:8443",
        "https://user:secret@id.example.com",
        "id.example.com:0",
    ],
)
def test_invalid_remote_transport_fails_without_local_fallback(
    local, monkeypatch, server
) -> None:
    _, credential, _ = local

    def forbidden(*args, **kwargs):
        pytest.fail("invalid remote selection attempted local discovery or bridging")

    monkeypatch.setattr(connect_cmd, "discover_or_autostart", forbidden)
    monkeypatch.setattr(connect_cmd, "run_bridge", forbidden)
    result = connect_cmd.connect_command(
        server=server, credential_file=credential, allow_local_launch=True
    )
    assert result.error and "secret" not in result.error


@pytest.mark.parametrize(
    "denial", ["no_authority", "no_credential", "invalid_credential", "no_data_grant"]
)
def test_cold_start_requires_independent_launch_authority_and_data_grant(
    local, denial
) -> None:
    config, credential, grants = local
    if denial == "invalid_credential":
        credential.chmod(0o644)
    if denial == "no_data_grant":
        credential.write_text("wrong-token")
    result = connect_cmd.connect_command(
        config_path=str(config),
        credential_file=None if denial == "no_credential" else credential,
        allow_local_launch=denial != "no_authority",
        grant_file=grants,
    )
    assert (
        result.error
        and result.error.split(":", 1)[0]
        == {
            "no_authority": "LOCAL_LAUNCH_DENIED",
            "no_credential": "DATA_CREDENTIAL_REQUIRED",
            "invalid_credential": "LOCAL_DATA_CREDENTIAL_INVALID",
            "no_data_grant": "LOCAL_DATA_CREDENTIAL_DENIED",
        }[denial]
    )
    assert not startup_coordinator.STARTUP_LOCK_DIR.exists()


def test_concurrent_cold_discovery_publishes_within_budget(local) -> None:
    config, credential, grants = local
    wait = connect_cmd.LOCKFILE_WAIT_TIMEOUT_SECONDS
    callers = 8
    ready = Barrier(callers, timeout=wait)
    launches = []

    def launch(canonical_config):
        started = time.monotonic()
        child = subprocess.Popen(
            [
                sys.executable,
                *(["-O"] if sys.flags.optimize else []),
                "-m",
                "tela",
                "serve",
                "--config",
                canonical_config,
                "--grant-file",
                str(grants),
            ],
            cwd=Path.home(),
            stdin=subprocess.DEVNULL,
        )
        launches.append((started, child))
        return Result(value=child.pid)

    def discover(_):
        ready.wait()
        started = time.monotonic()
        discovery = startup_coordinator.discover_or_autostart(
            config_path=str(config),
            autostart_serve=launch,
            lockfile_wait_timeout_seconds=wait,
            allow_local_launch=True,
            data_credential_file=credential,
        )
        return started, time.monotonic(), discovery

    try:
        with ThreadPoolExecutor(max_workers=callers) as pool:
            observations = list(pool.map(discover, range(callers)))
        assert len(launches) == 1
        launched_at, child = launches[0]
        for _, _, discovery in observations:
            assert discovery.value is not None, discovery.error
            assert discovery.value.pid == child.pid
        observed_after = min(end for _, end, _ in observations) - launched_at
        slowest = max(end - start for start, end, _ in observations)
        print(
            f"{callers} callers, one serve: publication observed within {observed_after:.3f}s; "
            f"slowest discovery {slowest:.3f}s, margin {wait - slowest:.3f}s of {wait:.1f}s"
        )
        assert slowest < wait
    finally:
        for _, child in launches:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=1)


def test_autostart_wait_interrupt_settles_exact_unpublished_child(
    local, monkeypatch
) -> None:
    config, credential, grants = local
    launched = []
    popen = subprocess.Popen
    monkeypatch.setenv("TELA_BEARER_TOKEN", "legacy-not-for-the-child")

    def spawn(command, **kwargs):
        # Keep real process ownership and real coordinator polling; make the
        # launched process intentionally never publish discovery.
        assert command == [
            sys.executable,
            "-m",
            "tela",
            "serve",
            "--config",
            str(config.resolve()),
            "--grant-file",
            str(grants),
        ]
        assert kwargs["cwd"] == Path.home()
        assert "TELA_BEARER_TOKEN" not in kwargs["env"]
        assert kwargs["start_new_session"]
        child = popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
        launched.append(child)
        os.kill(os.getpid(), signal.SIGINT)
        return child

    monkeypatch.setattr(connect_cmd.subprocess, "Popen", spawn)
    result = connect_cmd.connect_command(
        str(config),
        credential_file=credential,
        allow_local_launch=True,
        grant_file=grants,
    )
    assert result.error == "ATTACH_INTERRUPTED: local gateway discovery interrupted"
    assert len(launched) == 1 and launched[0].poll() == -signal.SIGTERM
    assert not lockfile.LOCKFILE_PATH.exists()


@pytest.mark.parametrize("framed", [False, True])
def test_stdio_framing_round_trip(framed) -> None:
    payload = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
    buffer = io.BytesIO()
    write_framed_message(buffer, payload, framed=framed, should_stop=lambda: False)
    frame = read_framed_message(io.BytesIO(buffer.getvalue()))
    assert frame is not None and frame.payload == payload
    assert frame.is_content_length_framed is framed


@pytest.mark.parametrize(
    "wire",
    [
        b"Content-Length: invalid\r\n\r\n",
        b"Content-Length: 5\r\n",
        b"Content-Length: 9\r\nContent-Length: 5\r\n\r\n",
        b"Content-Length: 9\r\n\r\n{}",
    ],
)
def test_stdio_framing_rejects_malformed_or_truncated_frames(wire) -> None:
    with pytest.raises(FramingError):
        read_framed_message(io.BytesIO(wire))
    assert read_framed_message(io.BytesIO()) is None
