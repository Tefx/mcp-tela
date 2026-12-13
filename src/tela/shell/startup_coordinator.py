"""Startup coordination for the single local gateway discovery slot."""

from __future__ import annotations

import fcntl
import math
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from tela.core.models import LockfileData
from tela.shell.credential_store import (
    CredentialResolutionError,
    resolve_local_credential,
)
from tela.shell.lockfile import (
    LOCKFILE_MISSING,
    LOCKFILE_STALE,
    delete_lockfile_if_stale,
    local_pid_is_stale,
    read_lockfile,
)
from tela.shell.result import Result

STARTUP_LOCK_DIR = Path.home() / ".tela"
FOLLOWER_WAIT_POLL_SECONDS = 0.1

ReadLockfile = Callable[[], Result[LockfileData, str]]
AutostartServe = Callable[[str], Result[int, str]]


def validate_config_path_spelling(raw_path: str | Path) -> Result[None, str]:
    """Reject directory suffixes before pathlib can discard them."""
    spelling = os.fspath(raw_path)
    # Home expansion only changes the prefix; check the original suffix so
    # that even a missing leaf cannot become eligible for wildcard discovery.
    if spelling.endswith((os.sep, f"{os.sep}.")):
        return Result(
            error=f"CONFIG_PATH_RESOLVE_ERROR: expected a file path, got {spelling!r}"
        )
    return Result()


def resolve_config_path(
    raw_path: str | Path,
    *,
    missing: Literal["reject", "preserve", "wildcard"] = "reject",
) -> Result[Path | None, str]:
    """Resolve an existing config. Only discovery permits missing configs.

    Preserve mode anchors the original spelling, without rewriting the failed
    lookup. Wildcard mode does the same for absolute paths and returns None for
    missing relative paths.
    """
    spelling = validate_config_path_spelling(raw_path)
    if spelling.is_err:
        return Result(error=spelling.error)

    try:
        path = Path(raw_path).expanduser()
        try:
            # Python 3.12 resolve() can collapse file/.. even in strict mode.
            path.stat()
        except FileNotFoundError:
            parts = path.parts
            if ".." in parts:
                # Check traversal through the last '..' separately from the leaf.
                # ENOENT before that point is not an ordinary missing config.
                end = len(parts) - parts[::-1].index("..")
                Path(*parts[:end]).stat()
            if missing == "wildcard" and not path.is_absolute():
                return Result()
            absolute_path = path.absolute()
            if missing == "reject":
                return Result(
                    error=f"CONFIG_FILE_MISSING: configuration file not found at {absolute_path}"
                )
            # A failed lookup (including dangling symlinks) must not become a
            # different path that might load successfully.
            return Result(value=absolute_path)
        return Result(value=path.resolve(strict=True))
    except (OSError, RuntimeError) as exc:
        return Result(error=f"CONFIG_PATH_RESOLVE_ERROR: {exc}")


def resolve_stable_runtime_cwd() -> Result[Path, str]:
    """Select the first observable directory from home, temp, and root."""
    for candidate in (
        Path.home,
        lambda: Path(tempfile.gettempdir()),
        lambda: Path("/"),
    ):
        try:
            path = candidate()
            if path.is_dir():
                return Result(value=path)
        except (OSError, RuntimeError):
            continue
    return Result(
        error="RUNTIME_CWD_UNAVAILABLE: no usable home, temp, or root directory"
    )


def _observe_discovery(
    read: ReadLockfile, owner_path: str | None, *, expected_pid: int | None = None
) -> Result[LockfileData, str]:
    result = read()
    if result.value is not None:
        if owner_path is not None and result.value.config_path != owner_path:
            return Result(
                error="LOCKFILE_CONFIG_MISMATCH: discovery belongs to another config"
            )
        if expected_pid is not None and result.value.pid != expected_pid:
            return Result(
                error="LOCKFILE_PID_MISMATCH: discovery belongs to another process"
            )
        return result
    error = result.error or "LOCKFILE_READ_ERROR: no discovery result"
    if error == LOCKFILE_MISSING or error.startswith(LOCKFILE_STALE):
        return Result()
    # Only filesystem absence or a dead PID is eligible for startup. In
    # particular an authorization failure must not be turned into absence.
    return Result(error=error)


def discover_or_autostart(
    *,
    config_path: str,
    autostart_serve: AutostartServe,
    lockfile_wait_timeout_seconds: float,
    allow_local_launch: bool = False,
    data_credential_file: Path | None = None,
    read: ReadLockfile = read_lockfile,
) -> Result[LockfileData, str]:
    """Return discovery metadata, or launch once with explicit local authority.

    This does not authenticate a data-plane session. The launcher receives only
    the config path, owns child supervision, and must not pass secrets in argv.
    """
    if (
        not math.isfinite(lockfile_wait_timeout_seconds)
        or lockfile_wait_timeout_seconds < 0
    ):
        return Result(
            error="STARTUP_WAIT_INVALID: expected a finite nonnegative timeout"
        )
    requested = resolve_config_path(config_path, missing="wildcard")
    if requested.is_err:
        return Result(error=requested.error)
    owner_path = str(requested.value) if requested.value is not None else None
    observed = _observe_discovery(read, owner_path)
    if observed.is_err or observed.value is not None:
        return observed
    if not allow_local_launch:
        return Result(
            error="LOCAL_LAUNCH_DENIED: explicit local launch authority is required"
        )

    lock_path = STARTUP_LOCK_DIR / "startup.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        return Result(error=f"STARTUP_LOCK_ERROR: {exc}")

    try:
        os.fchmod(fd, 0o600)
        deadline = time.monotonic() + lockfile_wait_timeout_seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                observed = _observe_discovery(read, owner_path)
                if observed.is_err or observed.value is not None:
                    return observed
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return Result(
                        error="LOCKFILE_WAIT_TIMEOUT: waited for startup leader"
                    )
                time.sleep(min(FOLLOWER_WAIT_POLL_SECONDS, remaining))
    except OSError as exc:
        return Result(error=f"STARTUP_LOCK_ERROR: {exc}")
    else:
        return _launch_under_lock(
            fd,
            config_path,
            owner_path,
            data_credential_file,
            read,
            autostart_serve,
            lockfile_wait_timeout_seconds,
        )
    finally:
        os.close(fd)


def _launch_under_lock(
    fd: int,
    config_path: str,
    owner_path: str | None,
    data_credential_file: Path | None,
    read: ReadLockfile,
    autostart_serve: AutostartServe,
    wait_seconds: float,
) -> Result[LockfileData, str]:
    # Recheck after election: the preceding leader may have just published.
    observed = _observe_discovery(read, owner_path)
    if observed.is_err or observed.value is not None:
        return observed

    # A wait timing out says nothing about the previous child's lifetime.
    # Read its PID from the same stable inode used for leadership, under lock.
    try:
        previous = os.pread(fd, 12, 0)
    except OSError as exc:
        return Result(error=f"STARTUP_LOCK_ERROR: {exc}")
    if previous:
        if len(previous) != 10 or not previous.isdigit():
            return Result(error="STARTUP_LOCK_ERROR: invalid pending PID")
        previous_pid = int(previous)
        if not local_pid_is_stale(previous_pid):
            return _wait_for_publication(read, owner_path, previous_pid, wait_seconds)

    if data_credential_file is None:
        return Result(
            error="LOCAL_DATA_CREDENTIAL_REQUIRED: specify a private Bearer file"
        )
    try:
        resolve_local_credential(data_credential_file)
    except CredentialResolutionError:
        return Result(
            error="LOCAL_DATA_CREDENTIAL_INVALID: cannot read a valid private Bearer credential"
        )

    if owner_path is None:
        resolved = resolve_config_path(config_path)
        if resolved.value is None:
            return Result(error=resolved.error)
        owner_path = str(resolved.value)

    # Revalidate under the discovery writer's guard before unlinking; another
    # publisher could have replaced the stale record during credential lookup.
    cleaned = delete_lockfile_if_stale()
    if cleaned.is_err:
        return Result(error=cleaned.error)
    observed = _observe_discovery(read, owner_path)
    if observed.is_err or observed.value is not None:
        return observed

    started = autostart_serve(owner_path)
    pid = started.value
    if started.is_err or pid is None or not 0 < pid <= 2**31 - 1:
        return Result(error="AUTOSTART_FAILED: local launcher did not return a process")
    try:
        if os.pwrite(fd, f"{pid:010d}".encode("ascii"), 0) != 10:
            return Result(error="STARTUP_LOCK_ERROR: incomplete pending PID write")
    except OSError as exc:
        return Result(error=f"STARTUP_LOCK_ERROR: {exc}")
    return _wait_for_publication(read, owner_path, pid, wait_seconds)


def _wait_for_publication(
    read: ReadLockfile, owner_path: str | None, pid: int, wait_seconds: float
) -> Result[LockfileData, str]:
    deadline = time.monotonic() + wait_seconds
    while True:
        observed = _observe_discovery(read, owner_path, expected_pid=pid)
        if observed.is_err or observed.value is not None:
            return observed
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # No publication is not proof that the launched process is dead.
            return Result(
                error="LOCKFILE_WAIT_TIMEOUT: launched process did not publish discovery"
            )
        time.sleep(min(FOLLOWER_WAIT_POLL_SECONDS, remaining))
