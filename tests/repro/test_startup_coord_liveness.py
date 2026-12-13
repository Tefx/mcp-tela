"""Local startup liveness against real processes and the discovery filesystem."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from tela.core.models import LockfileData
from tela.shell import lockfile, startup_coordinator
from tela.shell.result import Result

# The serve CLI is migrated separately. This child exercises real publication,
# ownership and liveness without depending on the retired open-mode CLI.
_PUBLISH_AND_WAIT = """
import os
import sys
from pathlib import Path
from tela.core.models import LockfileData
from tela.shell import lockfile

lockfile.LOCKFILE_PATH = Path(sys.argv[1])
result = lockfile.write_lockfile(LockfileData(
    pid=os.getpid(), host='127.0.0.1', port=39123,
    started_at='2026-01-01T00:00:00Z', config_path=sys.argv[2], version='0.3.0',
))
if result.is_err:
    raise SystemExit(result.error)
sys.stdin.buffer.read()
"""


@pytest.fixture
def local_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path]:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(startup_coordinator, "STARTUP_LOCK_DIR", home / ".tela")
    discovery = home / ".tela" / "gateway.lock"
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", discovery)
    config = tmp_path / "tela.yaml"
    config.touch()
    credential = tmp_path / "data.bearer"
    fd = os.open(credential, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write("fixture-local-data-bearer\n")
    return discovery, config, credential


@pytest.fixture
def launch(
    local_state: tuple[Path, Path, Path],
) -> Iterator[Callable[[str], Result[int, str]]]:
    discovery, _, _ = local_state
    children: list[subprocess.Popen[bytes]] = []

    def start(path: str) -> Result[int, str]:
        proc = subprocess.Popen(
            [sys.executable, "-c", _PUBLISH_AND_WAIT, str(discovery), path],
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        children.append(proc)
        return Result(value=proc.pid)

    try:
        yield start
    finally:
        for child in children:
            try:
                _, stderr = child.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
                raise
            assert child.returncode == 0, stderr.decode(errors="replace")


def test_cold_start_and_concurrent_follower_reuse_one_live_process(
    local_state, launch
) -> None:
    discovery, config, credential = local_state
    launch_entered = Event()
    follower_polling = Event()
    launch_count = 0
    follower_reads = 0

    def start(path: str) -> Result[int, str]:
        nonlocal launch_count
        launch_count += 1
        launch_entered.set()
        assert follower_polling.wait(5), (
            "follower did not contend for startup leadership"
        )
        return launch(path)

    def follower_read() -> Result[LockfileData, str]:
        nonlocal follower_reads
        result = lockfile.read_lockfile()
        follower_reads += 1
        if follower_reads == 2:
            follower_polling.set()
        return result

    kwargs = dict(
        config_path=str(config),
        autostart_serve=start,
        lockfile_wait_timeout_seconds=5,
        allow_local_launch=True,
        data_credential_file=credential,
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        leader = executor.submit(startup_coordinator.discover_or_autostart, **kwargs)
        assert launch_entered.wait(5)
        follower = executor.submit(
            startup_coordinator.discover_or_autostart, read=follower_read, **kwargs
        )
        leader_result = leader.result(timeout=6)
        follower_result = follower.result(timeout=6)

    assert launch_count == 1
    assert leader_result.value is not None, leader_result.error
    assert follower_result.value == leader_result.value
    assert lockfile.read_lockfile().value == leader_result.value
    assert b"fixture-local-data-bearer" not in discovery.read_bytes()
    assert b'"token"' not in discovery.read_bytes()
    assert (discovery.parent / "startup.lock").stat().st_mode & 0o777 == 0o600

    # Reuse only returns discovery, even with no launch authority or credential.
    result = startup_coordinator.discover_or_autostart(
        config_path=str(config),
        autostart_serve=_must_not_launch,
        lockfile_wait_timeout_seconds=0,
    )
    assert result.value == leader_result.value


def _must_not_launch(path: str) -> Result[int, str]:
    pytest.fail(f"unexpected launch for {path}")


def _seed_dead_discovery(config: Path) -> LockfileData:
    with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
        child.wait(timeout=5)
        data = LockfileData(
            pid=child.pid,
            host="127.0.0.1",
            port=39124,
            started_at="2026-01-01T00:00:00Z",
            config_path=str(config),
            version="0.3.0",
        )
    assert lockfile.write_lockfile(data).is_ok
    return data


@pytest.mark.parametrize(
    ("allow", "credential_state", "expected"),
    [
        (False, "valid", "LOCAL_LAUNCH_DENIED:"),
        (True, "missing", "LOCAL_DATA_CREDENTIAL_REQUIRED:"),
        (True, "insecure", "LOCAL_DATA_CREDENTIAL_INVALID:"),
    ],
)
def test_autostart_requires_both_authorities_without_cleaning_on_denial(
    local_state, allow: bool, credential_state: str, expected: str
) -> None:
    discovery, config, credential = local_state
    _seed_dead_discovery(config)
    original = discovery.read_bytes()
    if credential_state == "insecure":
        credential.chmod(0o644)
    result = startup_coordinator.discover_or_autostart(
        config_path=str(config),
        autostart_serve=_must_not_launch,
        lockfile_wait_timeout_seconds=0,
        allow_local_launch=allow,
        data_credential_file=None if credential_state == "missing" else credential,
    )
    assert result.error is not None and result.error.startswith(expected)
    assert discovery.read_bytes() == original


def test_authorized_startup_cleans_stale_discovery(local_state, launch) -> None:
    discovery, config, credential = local_state
    previous = _seed_dead_discovery(config)
    assert (lockfile.read_lockfile().error or "").startswith(lockfile.LOCKFILE_STALE)

    def start(path: str) -> Result[int, str]:
        assert not discovery.exists()
        return launch(path)

    result = startup_coordinator.discover_or_autostart(
        config_path=str(config),
        autostart_serve=start,
        lockfile_wait_timeout_seconds=5,
        allow_local_launch=True,
        data_credential_file=credential,
    )
    assert result.value is not None, result.error
    assert result.value.pid != previous.pid
    assert lockfile.read_lockfile().value == result.value


@pytest.mark.parametrize("auth_error_on_read", [1, 2])
def test_auth_error_is_never_absence_or_evidence_for_cleanup(
    local_state, auth_error_on_read: int
) -> None:
    discovery, config, credential = local_state
    _seed_dead_discovery(config)
    original = discovery.read_bytes()
    reads = 0

    def observe() -> Result[LockfileData, str]:
        nonlocal reads
        reads += 1
        if reads == auth_error_on_read:
            return Result(error="UNAUTHORIZED: data-plane authentication failed")
        return lockfile.read_lockfile()

    result = startup_coordinator.discover_or_autostart(
        config_path=str(config),
        autostart_serve=_must_not_launch,
        lockfile_wait_timeout_seconds=0,
        allow_local_launch=True,
        data_credential_file=credential,
        read=observe,
    )
    assert result.error == "UNAUTHORIZED: data-plane authentication failed"
    assert discovery.read_bytes() == original


def test_config_mismatch_cannot_replace_a_live_process(local_state, launch) -> None:
    discovery, config, credential = local_state
    kwargs = dict(
        lockfile_wait_timeout_seconds=5,
        allow_local_launch=True,
        data_credential_file=credential,
    )
    started = startup_coordinator.discover_or_autostart(
        config_path=str(config), autostart_serve=launch, **kwargs
    )
    assert started.value is not None, started.error
    original = discovery.read_bytes()
    other = config.with_name("other.yaml")
    other.touch()
    result = startup_coordinator.discover_or_autostart(
        config_path=str(other), autostart_serve=_must_not_launch, **kwargs
    )
    assert (result.error or "").startswith("LOCKFILE_CONFIG_MISMATCH:")
    assert discovery.read_bytes() == original


def test_late_publication_does_not_allow_a_second_launch_while_pid_is_live(
    local_state, launch
) -> None:
    _, config, credential = local_state
    kwargs = dict(
        config_path=str(config),
        allow_local_launch=True,
        data_credential_file=credential,
    )
    with subprocess.Popen(
        [sys.executable, "-c", "input()"], stdin=subprocess.PIPE
    ) as child:
        try:
            first = startup_coordinator.discover_or_autostart(
                autostart_serve=lambda _: Result(value=child.pid),
                lockfile_wait_timeout_seconds=0,
                **kwargs,
            )
            assert (first.error or "").startswith("LOCKFILE_WAIT_TIMEOUT:")
            follower = startup_coordinator.discover_or_autostart(
                autostart_serve=_must_not_launch,
                lockfile_wait_timeout_seconds=0,
                **kwargs,
            )
            assert follower.error == first.error
            assert child.poll() is None
        finally:
            child.terminate()
            child.wait(timeout=5)
    restarted = startup_coordinator.discover_or_autostart(
        autostart_serve=launch,
        lockfile_wait_timeout_seconds=5,
        **kwargs,
    )
    assert restarted.value is not None, restarted.error
    assert restarted.value.pid != child.pid


def test_post_launch_discovery_requires_the_launched_pid(local_state) -> None:
    _, config, credential = local_state
    with subprocess.Popen(
        [sys.executable, "-c", "input()"], stdin=subprocess.PIPE
    ) as child:
        try:

            def start(path: str) -> Result[int, str]:
                # An independent publisher gets there first with the same config.
                record = LockfileData(
                    pid=os.getpid(),
                    host="127.0.0.1",
                    port=39124,
                    started_at="2026-01-01T00:00:00Z",
                    config_path=path,
                    version="0.3.0",
                )
                assert lockfile.write_lockfile(record).is_ok
                return Result(value=child.pid)

            result = startup_coordinator.discover_or_autostart(
                config_path=str(config),
                autostart_serve=start,
                lockfile_wait_timeout_seconds=0,
                allow_local_launch=True,
                data_credential_file=credential,
            )
            assert (result.error or "").startswith("LOCKFILE_PID_MISMATCH:")
            assert lockfile.read_lockfile().value is not None
        finally:
            child.terminate()


def test_can_discover_from_an_unlinked_cwd(local_state, launch, tmp_path: Path) -> None:
    _, config, credential = local_state
    started = startup_coordinator.discover_or_autostart(
        config_path=str(config),
        autostart_serve=launch,
        lockfile_wait_timeout_seconds=5,
        allow_local_launch=True,
        data_credential_file=credential,
    )
    assert started.value is not None, started.error
    launch_script = """
import os
import sys
from tela.shell.startup_coordinator import discover_or_autostart, resolve_stable_runtime_cwd

def unexpected_launch(path):
    raise AssertionError(path)

os.chdir(sys.argv[1])
os.rmdir(sys.argv[1])
for spelling in ('tela.yaml', sys.argv[2]):
    result = discover_or_autostart(
        config_path=spelling, autostart_serve=unexpected_launch, lockfile_wait_timeout_seconds=0,
    )
    if result.value is None:
        raise SystemExit(result.error)
    print(result.value.pid)
if resolve_stable_runtime_cwd().value is None:
    raise SystemExit('No stable runtime cwd')
"""
    cwd = tmp_path / "vanished"
    cwd.mkdir()
    result = subprocess.run(
        [sys.executable, "-c", launch_script, str(cwd), str(config)],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [str(started.value.pid)] * 2
