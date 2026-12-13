"""Atomic, secret-free discovery for the local gateway."""

from __future__ import annotations

import fcntl
import os
import secrets
import stat
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from pydantic import ValidationError

from tela.core.models import LockfileData
from tela.shell.result import Result

LOCKFILE_PATH = Path.home() / ".tela" / "gateway.lock"
LOCKFILE_MISSING = "LOCKFILE_READ_ERROR: lockfile does not exist"
LOCKFILE_STALE = "LOCKFILE_STALE:"
LOCKFILE_TMP_SUFFIX = ".tmp"
LOCKFILE_DIRECTORY_MODE = 0o700
LOCKFILE_FILE_MODE = 0o600


__all__ = [
    "LOCKFILE_PATH",
    "LOCKFILE_TMP_SUFFIX",
    "LOCKFILE_DIRECTORY_MODE",
    "LOCKFILE_FILE_MODE",
    "is_stale",
    "write_lockfile",
    "read_lockfile",
    "delete_lockfile_if_owned",
    "delete_lockfile_if_stale",
]


def is_stale(lockfile: LockfileData) -> bool:
    """Check the local process, never the credential or its endpoint."""
    return local_pid_is_stale(lockfile.pid)


def local_pid_is_stale(pid: int) -> bool:
    """Return true only for an invalid, missing, or defunct local PID."""
    if pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except (OverflowError, ProcessLookupError):
        return True
    except OSError:
        # Permission and other inspection failures do not prove absence.
        return False

    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat="],
            cwd="/",
            env={"PATH": os.defpath, "LC_ALL": "C"},
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False
    return result.returncode == 0 and result.stdout.lstrip().startswith("Z")


def _open_directory() -> int:
    fd = os.open(LOCKFILE_PATH.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_uid != os.getuid():
            raise PermissionError("unexpected discovery directory owner")
        return fd
    except OSError:
        os.close(fd)
        raise


def _lock_discovery_directory() -> Result[int | None, str]:
    """Lock the stable directory inode, not the atomically replaced file."""
    try:
        fd = _open_directory()
    except FileNotFoundError:
        return Result(value=None)
    except OSError as exc:
        return Result(error=f"LOCKFILE_GUARD_ERROR: {exc}")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        return Result(error=f"LOCKFILE_GUARD_ERROR: {exc}")
    return Result(value=fd)


def write_lockfile(data: LockfileData) -> Result[None, str]:
    """Publish local discovery atomically without replacing another live PID."""
    if data.pid <= 0:
        return Result(error="LOCKFILE_WRITE_ERROR: expected a positive PID")

    try:
        LOCKFILE_PATH.parent.mkdir(
            parents=True, exist_ok=True, mode=LOCKFILE_DIRECTORY_MODE
        )
    except OSError as exc:
        return Result(error=f"LOCKFILE_WRITE_ERROR: {exc}")

    guard = _lock_discovery_directory()
    if guard.value is None:
        return Result(
            error=f"LOCKFILE_WRITE_ERROR: {guard.error or 'directory removed'}"
        )

    temp_path: Path | None = None
    try:
        os.fchmod(guard.value, LOCKFILE_DIRECTORY_MODE)
        current = _read_discovery()
        if current.value is not None:
            if current.value.pid != data.pid and not is_stale(current.value):
                return Result(
                    error="LOCKFILE_WRITE_ERROR: another live PID owns discovery"
                )
        elif current.error != LOCKFILE_MISSING:
            return Result(error=current.error)

        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=LOCKFILE_PATH.parent,
            prefix=f".{LOCKFILE_PATH.name}.",
            suffix=LOCKFILE_TMP_SUFFIX,
            delete=False,
        ) as stream:
            temp_path = Path(stream.name)
            os.fchmod(stream.fileno(), LOCKFILE_FILE_MODE)
            stream.write(data.model_dump_json())
            stream.flush()
            os.fsync(stream.fileno())
        temp_path.replace(LOCKFILE_PATH)
        temp_path = None
        return Result()
    except OSError as exc:
        return Result(error=f"LOCKFILE_WRITE_ERROR: {exc}")
    finally:
        try:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
        except OSError:
            pass  # Keep the primary publication error.
        finally:
            os.close(guard.value)


def _read_discovery() -> Result[LockfileData, str]:
    try:
        directory = _open_directory()
        try:
            if stat.S_IMODE(os.fstat(directory).st_mode) != LOCKFILE_DIRECTORY_MODE:
                raise PermissionError("expected private discovery directory")
            fd = os.open(
                LOCKFILE_PATH.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory,
            )
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != LOCKFILE_FILE_MODE
                ):
                    raise PermissionError(
                        "expected private discovery file owned by current user"
                    )
                raw = stream.read()
        finally:
            os.close(directory)
    except FileNotFoundError:
        return Result(error=LOCKFILE_MISSING)
    except OSError as exc:
        return Result(error=f"LOCKFILE_READ_ERROR: {exc}")

    try:
        data = LockfileData.model_validate_json(raw, strict=True)
    except ValidationError:
        # Even a validation location can echo a secret used as an unknown key.
        return Result(error="LOCKFILE_PARSE_ERROR: invalid discovery record")
    if data.pid <= 0:
        return Result(error="LOCKFILE_PARSE_ERROR: expected a positive PID")
    return Result(value=data)


def read_lockfile() -> Result[LockfileData, str]:
    """Read local discovery; a live PID is not proof of admission or readiness."""
    result = _read_discovery()
    if result.value is not None and is_stale(result.value):
        return Result(
            error=f"{LOCKFILE_STALE} no live process found for pid {result.value.pid}"
        )
    return result


def delete_lockfile_if_stale() -> Result[bool, str]:
    """Delete the current lockfile only if its process is still stale."""
    return _delete_matching_lockfile(is_stale)


def delete_lockfile_if_owned(expected_pid: int) -> Result[bool, str]:
    """Delete the current lockfile only if it belongs to the expected PID."""
    return _delete_matching_lockfile(lambda data: data.pid == expected_pid)


def _delete_matching_lockfile(
    matches: Callable[[LockfileData], bool],
) -> Result[bool, str]:
    """Keep publication excluded from the ownership read through unlink."""
    guard = _lock_discovery_directory()
    if guard.is_err:
        return Result(error=guard.error)
    if guard.value is None:
        return Result(value=False)

    try:
        result = _read_discovery()
        if result.value is None:
            if result.error == LOCKFILE_MISSING:
                return Result(value=False)
            return Result(error=result.error)
        if not matches(result.value):
            return Result(value=False)

        try:
            LOCKFILE_PATH.unlink()
        except FileNotFoundError:
            return Result(value=False)
        except OSError as exc:
            return Result(error=f"LOCKFILE_DELETE_ERROR: {exc}")
        return Result(value=True)
    finally:
        os.close(guard.value)


def generate_bearer_token() -> str:
    """Return a random Bearer; discovery never stores or prints it."""
    return secrets.token_urlsafe(32)
