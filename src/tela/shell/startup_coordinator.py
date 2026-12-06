"""Startup coordination for lockfile discovery and autostart leadership.

This module owns race-sensitive startup arbitration for ``tela connect``:

- config ownership matching for lockfile discovery
- single-leader autostart lock per resolved config path
- follower wait/attach behavior while leader is starting

The coordinator only sequences discovery/autostart entry flow. It does not own
readiness, downstream convergence, or notification/audit policy.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
from pathlib import Path
import tempfile
import time
from typing import IO, Callable, Literal

from tela.core.models import LockfileData
from tela.shell.result import Result
from tela.shell.lockfile import delete_lockfile_if_stale


STARTUP_LOCK_DIR = Path.home() / ".tela"
STARTUP_LOCK_PREFIX = "startup."
STARTUP_LOCK_SUFFIX = ".lock"
FOLLOWER_WAIT_POLL_SECONDS = 0.1
RACE_WAIT_SECONDS = 0.3
START_RACE_RETRIES = 3


ReadLockfile = Callable[[], Result[LockfileData, str]]
WaitForLiveLockfile = Callable[[float, int | None], Result[LockfileData, str]]
AutostartServe = Callable[[str, str | None], Result[int, str]]


def validate_config_path_spelling(raw_path: str | Path) -> Result[None, str]:
    """Reject directory suffixes before pathlib can discard them."""
    spelling = os.fspath(raw_path)
    # Home expansion only changes the prefix; check the original suffix so
    # that even a missing leaf cannot become eligible for wildcard discovery.
    if spelling.endswith((os.sep, f"{os.sep}.")):
        return Result(error=f"CONFIG_PATH_RESOLVE_ERROR: expected a file path, got {spelling!r}")
    return Result(value=None)


# @shell_complexity: distinguish native lookup failures, missing files, and wildcard discovery.
def resolve_config_path(
    raw_path: str | Path, *, missing: Literal["reject", "preserve", "wildcard"] = "reject"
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
                return Result(value=None)
            absolute_path = path.absolute()
            if missing == "reject":
                return Result(error=f"CONFIG_FILE_MISSING: configuration file not found at {absolute_path}")
            # A failed lookup (including dangling symlinks) must not become a
            # different path that might load successfully.
            return Result(value=absolute_path)
        return Result(value=path.resolve(strict=True))
    except (OSError, RuntimeError) as exc:
        return Result(error=f"CONFIG_PATH_RESOLVE_ERROR: {exc}")


def resolve_stable_runtime_cwd() -> Result[Path, str]:
    """Select the first observable directory from home, temp, and root."""

    for candidate in (Path.home, lambda: Path(tempfile.gettempdir()), lambda: Path("/")):
        try:
            path = candidate()
            if path.is_dir():
                return Result(value=path)
        except (OSError, RuntimeError):
            continue
    return Result(error="RUNTIME_CWD_UNAVAILABLE: no usable home, temp, or root directory")


# @shell_complexity: distinguish a pinned owner, path-resolution failures, and hash-only fallback.
def _startup_lock_path(
    requested_config_path: str, *, owner_path: str | None = None
) -> Result[Path, str]:
    """Build a startup lock path; the fallback key is not a config load path."""

    spelling = validate_config_path_spelling(requested_config_path)
    if spelling.is_err:
        return Result(error=spelling.error)

    key = owner_path
    if key is None:
        try:
            path = Path(requested_config_path).expanduser()
            try:
                absolute_path = path.absolute()
            except FileNotFoundError:
                # Only a vanished cwd permits a hash-only fallback, never an
                # invalid config lookup or traversal through a missing parent.
                if ".." in path.parts:
                    raise
                stable_cwd = resolve_stable_runtime_cwd()
                if stable_cwd.value is None:
                    return Result(error=stable_cwd.error)
                key = str(stable_cwd.value / path)
            else:
                resolved = resolve_config_path(absolute_path, missing="preserve")
                if resolved.value is None:
                    return Result(error=resolved.error)
                key = str(resolved.value)
        except (OSError, RuntimeError) as exc:
            return Result(error=f"CONFIG_PATH_RESOLVE_ERROR: {exc}")
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return Result(
        value=STARTUP_LOCK_DIR / f"{STARTUP_LOCK_PREFIX}{digest}{STARTUP_LOCK_SUFFIX}"
    )


# @shell_complexity: Lifecycle event handlers with inherently branching behavior — routes/priorities/status modes are mutually exclusive by design.
def _try_acquire_startup_lock(
    requested_config_path: str, *, owner_path: str | None = None
) -> Result[IO[str] | None, str]:
    """Try to acquire non-blocking startup leadership lock for config."""

    lock_path_result = _startup_lock_path(requested_config_path, owner_path=owner_path)
    if lock_path_result.is_err:
        return Result(error=lock_path_result.error)
    assert lock_path_result.value is not None
    lock_path = lock_path_result.value
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_handle = lock_path.open("a+", encoding="utf-8")
    except OSError as exc:
        return Result(error=f"STARTUP_LOCK_ERROR: {exc}")

    try:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return Result(value=lock_handle)
    except BlockingIOError:
        lock_handle.close()
        return Result(value=None)
    except OSError as exc:
        lock_handle.close()
        return Result(error=f"STARTUP_LOCK_ERROR: {exc}")


# @shell_orchestration: releases OS file lock handle acquired for startup leadership.
def _release_startup_lock(lock_handle: IO[str] | None) -> None:
    """Release startup lock handle best-effort."""

    if lock_handle is None:
        return
    try:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        lock_handle.close()


# @shell_complexity: polling loop handles stale cleanup, ownership filter, and optional PID filter.
def _wait_for_owned_live_lockfile(
    *,
    timeout_seconds: float,
    owner_path: str | None,
    read_lockfile: ReadLockfile,
    expected_pid: int | None = None,
) -> Result[LockfileData, str]:
    """Wait for a live lockfile owned by the requested config path.

    If ``expected_pid`` is provided, only that process id is accepted.
    """

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        lockfile_result = read_lockfile()
        if lockfile_result.is_ok:
            assert lockfile_result.value is not None
            lockfile = lockfile_result.value
            if expected_pid is not None and lockfile.pid != expected_pid:
                time.sleep(FOLLOWER_WAIT_POLL_SECONDS)
                continue
            if owner_path not in (None, lockfile.config_path):
                time.sleep(FOLLOWER_WAIT_POLL_SECONDS)
                continue
            return Result(value=lockfile)

        if lockfile_result.error is not None and lockfile_result.error.startswith(
            "LOCKFILE_STALE"
        ):
            _ = delete_lockfile_if_stale()

        time.sleep(FOLLOWER_WAIT_POLL_SECONDS)

    return Result(error="LOCKFILE_WAIT_TIMEOUT: timed out waiting for gateway.lock")


# @shell_complexity: startup arbitration branches leader/follower lock ownership and autostart sequencing.
def discover_or_autostart(
    *,
    config_path: str,
    default_profile: str | None,
    read_lockfile: ReadLockfile,
    wait_for_live_lockfile: WaitForLiveLockfile,
    autostart_serve: AutostartServe,
    lockfile_wait_timeout_seconds: float,
) -> Result[LockfileData, str]:
    """Discover running lockfile owner or coordinate one autostart leader.

    This coordinator guarantees that followers do not spawn a second leader while
    a leader lock is held for the same config.
    """

    # Resolve the request once. The lockfile already contains the canonical
    # owner captured by serve; resolving it again could transfer ownership.
    requested = resolve_config_path(config_path, missing="wildcard")
    if requested.is_err:
        return Result(error=requested.error)
    owner_path = str(requested.value) if requested.value is not None else None

    immediate_result = read_lockfile()
    if immediate_result.value is not None and owner_path in (
        None, immediate_result.value.config_path
    ):
        return immediate_result

    for _attempt in range(START_RACE_RETRIES):
        lock_result = _try_acquire_startup_lock(config_path, owner_path=owner_path)
        if lock_result.is_err:
            return Result(error=lock_result.error)
        lock_handle = lock_result.value

        if lock_handle is not None:
            try:
                race_wait_result = wait_for_live_lockfile(RACE_WAIT_SECONDS, None)
                if race_wait_result.value is not None and owner_path in (
                    None, race_wait_result.value.config_path
                ):
                    return race_wait_result

                launch_path = owner_path
                if launch_path is None:
                    # Anchor a wildcard before handing it to the launcher, so
                    # its relative-path fallback cannot rewrite a failed lookup.
                    resolved = resolve_config_path(config_path, missing="preserve")
                    if resolved.value is None:
                        return Result(error=resolved.error)
                    launch_path = str(resolved.value)
                start_result = autostart_serve(launch_path, default_profile)
                if start_result.is_err:
                    continue
                assert start_result.value is not None
                spawned_pid = start_result.value

                wait_result = wait_for_live_lockfile(
                    lockfile_wait_timeout_seconds,
                    spawned_pid,
                )
                if wait_result.value is not None and owner_path in (
                    None, wait_result.value.config_path
                ):
                    return wait_result
                continue
            finally:
                _release_startup_lock(lock_handle)

        follower_wait_result = _wait_for_owned_live_lockfile(
            timeout_seconds=lockfile_wait_timeout_seconds,
            owner_path=owner_path,
            read_lockfile=read_lockfile,
        )
        if follower_wait_result.is_ok:
            assert follower_wait_result.value is not None
            return Result(value=follower_wait_result.value)

    return Result(
        error=(
            "DISCOVERY_FAILED: could not discover or auto-start tela serve via lockfile"
        )
    )
