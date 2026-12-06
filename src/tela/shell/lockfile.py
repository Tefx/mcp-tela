"""Shell-level lockfile and bearer-token contracts.

Contracts in this module are intentionally declarative only.
Implementation is added in the corresponding runtime step.
"""

from __future__ import annotations

import fcntl
import os
import secrets
import subprocess
from collections.abc import Callable
from pathlib import Path

from tela.core.contracts import post, pre
from tela.core.models import LockfileData
from tela.shell.result import Result

LOCKFILE_PATH = Path.home() / ".tela" / "gateway.lock"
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
    "delete_lockfile",
    "delete_lockfile_if_owned",
    "delete_lockfile_if_stale",
    "generate_bearer_token",
]


class _IsStale:
    """Predicate used by lockfile stale checks."""

    def __call__(self, lockfile: LockfileData) -> bool:
        """Return True when lockfile's PID does not resolve to a live process."""

        zombie_result = _is_zombie_process(lockfile.pid)
        if isinstance(zombie_result, bool):
            return zombie_result
        if zombie_result.is_ok and zombie_result.value is True:
            return True

        try:
            os.kill(lockfile.pid, 0)
        except OverflowError:
            return True
        except ProcessLookupError:
            return True
        except PermissionError:
            # Process exists but we lack permission to signal it.
            return False
        except OSError:
            return True

        return False


is_stale = _IsStale()


def _is_zombie_process(pid: int) -> Result[bool, str]:
    """Return whether ``pid`` is a zombie process according to ``ps``.

    Inspection failures are returned explicitly so callers can decide whether
    to fall back to standard liveness checks.
    """

    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat="],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return Result(error=f"LOCKFILE_ZOMBIE_CHECK_ERROR: {exc}")

    if result.returncode != 0:
        return Result(value=False)

    return Result(value="Z" in result.stdout.strip().upper())


def _lock_discovery_directory() -> Result[int | None, str]:
    """Lock the stable directory inode, not the atomically replaced file."""
    try:
        fd = os.open(LOCKFILE_PATH.parent, os.O_RDONLY | os.O_DIRECTORY)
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


@pre(lambda data: isinstance(data, LockfileData))
@post(
    lambda result: (
        isinstance(result, Result)
        and (
            (result.value is None and result.error is None) or result.error is not None
        )
    )
)
# @shell_complexity: atomic publication handles directory, guard, and temp-file cleanup failures separately.
def write_lockfile(data: LockfileData) -> Result[None, str]:
    """Persist ``LockfileData`` to ``~/.tela/gateway.lock``.

    Contract requirements:
    - Write data atomically via temp-file write + ``os.rename``.
    - Temp file should use ``LOCKFILE_TMP_SUFFIX``.
    - Parent directory created with mode ``0o700``.
    - Lockfile file created with mode ``0o600``.

    Returns:
        ``Result[None, str]``
    """

    try:
        LOCKFILE_PATH.parent.mkdir(
            parents=True, exist_ok=True, mode=LOCKFILE_DIRECTORY_MODE
        )
        LOCKFILE_PATH.parent.chmod(LOCKFILE_DIRECTORY_MODE)
    except OSError as exc:
        return Result(error=f"LOCKFILE_WRITE_ERROR: {exc}")

    guard = _lock_discovery_directory()
    if guard.value is None:
        return Result(error=f"LOCKFILE_WRITE_ERROR: {guard.error or 'directory removed'}")

    temp_path = LOCKFILE_PATH.with_name(f"{LOCKFILE_PATH.name}{LOCKFILE_TMP_SUFFIX}")
    try:
        payload = data.model_dump_json()
        temp_path.write_text(payload, encoding="utf-8")
        temp_path.chmod(LOCKFILE_FILE_MODE)
        temp_path.replace(LOCKFILE_PATH)
        return Result()
    except OSError as exc:
        try:
            temp_path.unlink(missing_ok=True)
        except Exception:
            pass
        return Result(error=f"LOCKFILE_WRITE_ERROR: {exc}")
    finally:
        os.close(guard.value)


@post(
    lambda result: (
        isinstance(result, Result)
        and (
            (result.value is None and result.error is not None)
            or (isinstance(result.value, LockfileData) and result.error is None)
        )
    )
)
# @shell_complexity: lockfile I/O branches on file-read, JSON-parse, and stale-PID detection.
def read_lockfile() -> Result[LockfileData, str]:
    """Read and parse ``~/.tela/gateway.lock``.

    Additional contract checks:
    - Extra fields in the lockfile are **accepted** (per Pydantic's default
      ``extra="ignore"`` behavior) and will not cause parse errors.
    - Only the 7 required fields defined in ``LockfileData`` are guaranteed
      to be present; extra fields are silently ignored.
    - Stale entries must be detected via PID liveness checks.

    Staleness rule:
    - lockfile data is considered stale when ``pid`` is not alive.

    Returns:
        ``Result[LockfileData, str]``
    """

    try:
        raw = LOCKFILE_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Result(error="LOCKFILE_READ_ERROR: lockfile does not exist")
    except OSError as exc:
        return Result(error=f"LOCKFILE_READ_ERROR: {exc}")

    try:
        data = LockfileData.model_validate_json(raw)
    except Exception as exc:
        return Result(error=f"LOCKFILE_PARSE_ERROR: {exc}")

    if is_stale(data):
        return Result(
            error=(
                f"LOCKFILE_STALE: no live process found for pid {data.pid}; "
                "lockfile should be considered stale"
            )
        )

    return Result(value=data)


def delete_lockfile_if_stale() -> Result[bool, str]:
    """Delete the current lockfile only if its process is still stale."""
    return _delete_matching_lockfile(is_stale)


def delete_lockfile_if_owned(expected_pid: int) -> Result[bool, str]:
    """Delete the current lockfile only if it belongs to the expected PID."""
    return _delete_matching_lockfile(lambda data: data.pid == expected_pid)


# @shell_complexity: conditional cleanup distinguishes guard, read, parse, and unlink outcomes.
def _delete_matching_lockfile(matches: Callable[[LockfileData], bool]) -> Result[bool, str]:
    """Keep publication excluded from the ownership read through unlink."""
    guard = _lock_discovery_directory()
    if guard.is_err:
        return Result(error=guard.error)
    if guard.value is None:
        return Result(value=False)

    try:
        try:
            raw = LOCKFILE_PATH.read_text(encoding="utf-8")
        except FileNotFoundError:
            return Result(value=False)
        except (OSError, UnicodeError) as exc:
            return Result(error=f"LOCKFILE_READ_ERROR: {exc}")

        try:
            data = LockfileData.model_validate_json(raw)
        except ValueError as exc:
            return Result(error=f"LOCKFILE_PARSE_ERROR: {exc}")
        if not matches(data):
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


@post(
    lambda result: (
        isinstance(result, Result)
        and (
            (result.value is None and result.error is None) or result.error is not None
        )
    )
)
def delete_lockfile() -> Result[None, str]:
    """Delete ``~/.tela/gateway.lock`` during shutdown.

    Stale lockfiles should be removed safely as a cleanup step.

    Returns:
        ``Result[None, str]``
    """

    try:
        LOCKFILE_PATH.unlink()
        return Result()
    except FileNotFoundError:
        return Result()
    except OSError as exc:
        return Result(error=f"LOCKFILE_DELETE_ERROR: {exc}")


@post(
    lambda result: (
        isinstance(result, Result)
        and result.error is None
        and isinstance(result.value, str)
        and len(result.value) >= 43
    )
)
def generate_bearer_token() -> Result[str, str]:
    """Generate bearer token for gateway startup.

    MUST use ``secrets.token_urlsafe(32)`` and return the generated token string.
    The token is printed to stderr by the startup flow and stored in the lockfile
    ``token`` field.

    Notes:
        ``secrets.token_urlsafe(32)`` typically yields at least 43 printable chars.

    Examples:
        >>> result = generate_bearer_token()
        >>> result.is_ok
        True
        >>> token = result.value
        >>> token is not None
        True

    Returns:
        Result containing generated bearer token.
    """

    return Result(value=secrets.token_urlsafe(32))
