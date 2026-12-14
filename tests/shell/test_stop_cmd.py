"""Stop requires matching live health and current discovery ownership."""

import os
import signal
import subprocess
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tela import __version__
from tela.cli import main
from tela.commands import stop_cmd
from tela.core.models import HealthResponse, LockfileData
from tela.shell import lockfile


@pytest.fixture
def discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LockfileData:
    path = tmp_path / "gateway.lock"
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", path)
    data = LockfileData(
        pid=os.getppid(),
        host="127.0.0.1",
        port=12345,
        started_at="2026-04-25T12:00:00Z",
        config_path="/tmp/tela.yaml",
        version=__version__,
    )
    assert lockfile.write_lockfile(data).is_ok
    return data


def test_cli_stop_reports_missing_without_top_level_help(discovery, capsys) -> None:
    lockfile.LOCKFILE_PATH.unlink()
    assert main(["stop"]) == 1
    captured = capsys.readouterr()
    assert "NO_RUNNING_SERVER:" in captured.err
    assert "usage:" not in captured.out


def test_stop_health_does_not_send_credentials_or_follow_redirects(
    discovery: LockfileData,
) -> None:
    requests: list[tuple[str, str | None]] = []

    class Gateway(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append((self.path, self.headers.get("Authorization")))
            self.send_response(307 if self.path == "/health" else 404)
            self.send_header("Location", "/status")
            self.end_headers()

    with (
        HTTPServer(("127.0.0.1", 0), Gateway) as gateway,
        ThreadPoolExecutor(1) as pool,
    ):
        record = discovery.model_copy(update={"port": gateway.server_port})
        assert lockfile.write_lockfile(record).is_ok
        server = pool.submit(gateway.serve_forever, 0.01)
        try:
            result = stop_cmd.stop_command()
        finally:
            gateway.shutdown()
            server.result()

    assert result.error == "HEALTH_UNAVAILABLE: gateway health probe failed"
    assert requests == [("/health", None)]
    assert lockfile.read_lockfile().value == record


def test_changed_owner_cannot_be_signalled(discovery, monkeypatch) -> None:
    replacement = discovery.model_copy(update={"port": 23456})
    lockfile.LOCKFILE_PATH.write_text(replacement.model_dump_json())

    original_kill = os.kill

    def kill(pid, sig):
        assert sig == 0, "attempt to signal a different discovery owner"
        original_kill(pid, sig)

    monkeypatch.setattr(stop_cmd.os, "kill", kill)
    result = stop_cmd.terminate_owned_gateway(
        discovery, HealthResponse(pid=discovery.pid, version=__version__)
    )
    assert result.error and result.error.startswith("STOP_OWNER_MISMATCH:")
    assert lockfile.LOCKFILE_PATH.read_text() == replacement.model_dump_json()


@pytest.mark.parametrize("owner", [str(os.getuid() + 1), "", "unknown"])
def test_stop_requires_same_uid_even_with_matching_health(
    discovery, monkeypatch, owner
):
    run, kill = subprocess.run, os.kill

    def ps(argv, **kwargs):
        if argv[-1] == "uid=":
            return subprocess.CompletedProcess(argv, 0, stdout=owner)
        return run(argv, **kwargs)

    def observe(pid, sig):
        if sig != 0:
            pytest.fail("attempted to signal an unverified owner")
        kill(pid, sig)

    monkeypatch.setattr(subprocess, "run", ps)
    monkeypatch.setattr(os, "kill", observe)
    result = stop_cmd.terminate_owned_gateway(
        discovery, HealthResponse(pid=discovery.pid, version=__version__)
    )
    assert result.error.startswith("STOP_OWNER_MISMATCH:")
    assert lockfile.read_lockfile().value == discovery


def test_stop_timeout_leaves_discovery_untouched(discovery, monkeypatch) -> None:
    signals = []
    original_kill = os.kill

    def kill(pid, sig):
        if sig == signal.SIGTERM:
            signals.append(pid)
        else:
            original_kill(pid, sig)

    monkeypatch.setattr(stop_cmd.os, "kill", kill)
    monkeypatch.setattr(stop_cmd, "STOP_WAIT_TIMEOUT_SECONDS", 0)
    result = stop_cmd.terminate_owned_gateway(
        discovery, HealthResponse(pid=discovery.pid, version=__version__)
    )
    assert signals == [discovery.pid]
    assert result.error and result.error.startswith("STOP_TIMEOUT:")
    assert lockfile.LOCKFILE_PATH.read_text() == discovery.model_dump_json()
