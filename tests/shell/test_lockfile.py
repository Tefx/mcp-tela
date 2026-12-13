"""Local discovery round trips, publication and ownership-checked cleanup."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tela.core.models import LockfileData
from tela.shell import lockfile


@pytest.fixture
def path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    discovery_path = tmp_path / "discovery" / "gateway.lock"
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", discovery_path)
    return discovery_path


def _record(*, pid: int | None = None, port: int = 39123) -> LockfileData:
    return LockfileData(
        pid=os.getpid() if pid is None else pid,
        host="127.0.0.1",
        port=port,
        started_at="2026-01-01T00:00:00Z",
        config_path="/tmp/tela.yaml",
        version="0.3.0",
    )


def test_write_and_read_secret_free_discovery_with_private_modes(path: Path) -> None:
    data = _record()
    assert lockfile.write_lockfile(data).is_ok
    assert lockfile.read_lockfile().value == data
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600

    payload = json.loads(path.read_bytes())
    assert payload == {
        "pid": os.getpid(),
        "host": "127.0.0.1",
        "port": 39123,
        "started_at": "2026-01-01T00:00:00Z",
        "config_path": "/tmp/tela.yaml",
        "version": "0.3.0",
    }
    # The projected record contains neither credentials nor any readiness facts.
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize(
    "case",
    [
        "file_link",
        "dir_link",
        "file_mode",
        "dir_mode",
        "dir_owner",
        "file_owner",
        "fifo",
    ],
)
def test_rejects_untrusted_discovery_without_mutation(path, case, monkeypatch):
    data = _record()
    assert lockfile.write_lockfile(data).is_ok
    if case.endswith("link"):
        target = path if case == "file_link" else path.parent
        moved = target.rename(target.with_suffix(".real"))
        target.symlink_to(moved)
    elif case == "fifo":
        path.unlink()
        os.mkfifo(path, mode=0o600)
    elif case.endswith("owner"):
        target = (path if case == "file_owner" else path.parent).stat()
        fstat = os.fstat

        def observed(fd):
            info = fstat(fd)
            if os.path.samestat(target, info):
                fields = list(info)
                fields[stat.ST_UID] = os.getuid() + 1
                return os.stat_result(fields)
            return info

        monkeypatch.setattr(os, "fstat", observed)
    else:
        (path if case == "file_mode" else path.parent).chmod(0o750)
    before = path.lstat(), path.parent.lstat()
    assert lockfile.read_lockfile().is_err
    assert lockfile.delete_lockfile_if_owned(data.pid).is_err
    assert (path.lstat(), path.parent.lstat()) == before


def test_publication_and_cleanup_share_the_discovery_guard(path: Path) -> None:
    data = _record()
    assert lockfile.write_lockfile(data).is_ok
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert lockfile.write_lockfile(_record(port=39124)).is_err
        assert lockfile.delete_lockfile_if_owned(data.pid).is_err
        assert lockfile.delete_lockfile_if_stale().is_err
        assert lockfile.read_lockfile().value == data
    finally:
        os.close(fd)
    assert lockfile.write_lockfile(_record(port=39124)).is_ok
    assert lockfile.read_lockfile().value == _record(port=39124)


def test_owned_cleanup_and_publication_preserve_another_live_pid(path: Path) -> None:
    data = _record()
    assert lockfile.delete_lockfile_if_owned(data.pid).value is False
    assert lockfile.write_lockfile(data).is_ok
    original = path.read_bytes()
    with subprocess.Popen(
        [sys.executable, "-c", "input()"], stdin=subprocess.PIPE
    ) as other:
        try:
            assert lockfile.write_lockfile(_record(pid=other.pid)).is_err
            assert lockfile.delete_lockfile_if_owned(other.pid).value is False
            assert lockfile.delete_lockfile_if_stale().value is False
            assert path.read_bytes() == original
        finally:
            other.terminate()
    assert lockfile.delete_lockfile_if_owned(data.pid).value is True
    assert lockfile.read_lockfile().error == lockfile.LOCKFILE_MISSING


def test_stale_cleanup_checks_for_a_dead_pid(path: Path) -> None:
    with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
        child.wait(timeout=5)
        assert lockfile.write_lockfile(_record(pid=child.pid)).is_ok
    error = lockfile.read_lockfile().error
    assert error is not None and error.startswith(lockfile.LOCKFILE_STALE)
    assert lockfile.delete_lockfile_if_stale().value is True
    assert not path.exists()


def test_unreaped_zombie_is_stale(path: Path) -> None:
    with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
        assert lockfile.write_lockfile(_record(pid=child.pid)).is_ok
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = lockfile.read_lockfile()
            if result.is_err:
                break
            time.sleep(0.01)
        else:
            pytest.fail("unreaped child was not detected as stale")
        assert result.error is not None and result.error.startswith(
            lockfile.LOCKFILE_STALE
        )
        os.kill(child.pid, 0)  # Still present in the process table until reaped.


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("pid", "1234"),
        ("pid", True),
        ("pid", 0),
        ("pid", -1),
        ("port", "not-a-port"),
        ("host", None),
    ],
)
def test_rejects_invalid_discovery_fields(path: Path, field: str, value: Any) -> None:
    assert lockfile.write_lockfile(_record()).is_ok
    payload = _record().model_dump()
    payload[field] = value
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert (lockfile.read_lockfile().error or "").startswith("LOCKFILE_PARSE_ERROR:")
    assert (lockfile.delete_lockfile_if_stale().error or "").startswith(
        "LOCKFILE_PARSE_ERROR:"
    )
    assert path.exists()


@pytest.mark.parametrize("field", list(LockfileData.model_fields))
def test_rejects_missing_discovery_fields(path: Path, field: str) -> None:
    assert lockfile.write_lockfile(_record()).is_ok
    payload = _record().model_dump()
    del payload[field]
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert (
        lockfile.read_lockfile().error
        == "LOCKFILE_PARSE_ERROR: invalid discovery record"
    )


@pytest.mark.parametrize(
    "extra_key", ["token", "not-in-schema", "private-secret-as-key"]
)
def test_rejects_extensions_without_echoing_keys_or_bearers(
    path: Path, extra_key: str
) -> None:
    data = _record()
    assert lockfile.write_lockfile(data).is_ok
    payload = data.model_dump() | {extra_key: "private-bearer-as-value"}
    original = json.dumps(payload).encode()
    path.write_bytes(original)

    for result in (
        lockfile.read_lockfile(),
        lockfile.delete_lockfile_if_owned(data.pid),
        lockfile.delete_lockfile_if_stale(),
        lockfile.write_lockfile(data),
    ):
        assert result.error == "LOCKFILE_PARSE_ERROR: invalid discovery record"
    assert path.read_bytes() == original


@pytest.mark.parametrize("raw", [b'{"pid": 12345, "host":', b"\xff"])
def test_rejects_malformed_discovery(path: Path, raw: bytes) -> None:
    assert lockfile.write_lockfile(_record()).is_ok
    path.write_bytes(raw)
    assert (
        lockfile.read_lockfile().error
        == "LOCKFILE_PARSE_ERROR: invalid discovery record"
    )
