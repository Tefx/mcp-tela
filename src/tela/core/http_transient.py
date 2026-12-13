"""Pure transient-error classification helpers for HTTP retry logic."""

from __future__ import annotations

import errno

TRANSIENT_CONNECTION_EXCEPTIONS = (
    ConnectionRefusedError,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    TimeoutError,
)
TRANSIENT_ERRNOS = frozenset(
    {errno.ECONNREFUSED, errno.ECONNRESET, errno.ECONNABORTED, errno.EPIPE, errno.ETIMEDOUT}
)


def is_transient_url_error(exc: Exception) -> bool:
    """Return whether a URLError is a transient connection failure.

    Examples:
        >>> class DummyError(Exception):
        ...     def __init__(self, reason):
        ...         self.reason = reason
        >>> is_transient_url_error(DummyError("Connection refused"))
        True
        >>> is_transient_url_error(DummyError("Name or service not known"))
        False
    """

    try:
        reason = getattr(exc, "reason")
    except AttributeError:
        raise TypeError("exc must have a reason attribute") from None
    if isinstance(reason, OSError):
        if isinstance(reason, TRANSIENT_CONNECTION_EXCEPTIONS):
            return True
        return reason.errno in TRANSIENT_ERRNOS
    if isinstance(reason, str):
        normalized_reason = reason.lower()
        transient_reason_markers = (
            "connection refused",
            "connection reset",
            "connection aborted",
            "broken pipe",
            "timed out",
            "temporarily unavailable",
        )
        return any(marker in normalized_reason for marker in transient_reason_markers)
    return False
