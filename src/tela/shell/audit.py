"""Audit projections and bounded in-memory/JSONL storage."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
from itertools import islice
import json
import logging
import os
from pathlib import Path
import re
from threading import Lock
from typing import Literal, TextIO
from uuid import UUID, uuid4

import anyio
from pydantic_core import PydanticSerializationError

from tela.core import errors
from tela.core.models import (
    AuditConfig,
    AuditEntry,
    AuditLevel,
    ConnectionContext,
    EnforcementResult,
    EnforcementVerdict,
)
from tela.shell.result import Result

logger = logging.getLogger(__name__)

# Never promote downstream-supplied prose (even an apparent code prefix).
_ERROR_CODES = frozenset(
    {
        errors.AUTHZ_DENY,
        errors.AUTH_INVALID_TOKEN,
        errors.PROFILE_NOT_FOUND,
        errors.TOOL_CONFLICT,
        errors.TOOL_UNCLASSIFIED,
        errors.DOWNSTREAM_ERROR,
        errors.DOWNSTREAM_CONNECT_FAILED,
        errors.DOWNSTREAM_UNAVAILABLE,
        "TOOL_NOT_FOUND",
        "invalid_tool_name",
        "INTERNAL_ERROR",
    }
)
_DENIAL_STAGES = frozenset(
    {
        "family_admission",
        "tool_identity",
        "tool_override",
        "posture_ceiling",
        "shared_surface_validation",
        "registry_lookup",
        "profile_lookup",
        "downstream_call",
        "builtin_tool_error",
        "tool_conflict",
    }
)
_TRACE = re.compile(r"[A-Za-z0-9._-]{1,128}", re.ASCII)


class AuditOutcome(str, Enum):
    """Settlement of the particular call/attempt, independent of authorization."""

    UNOBSERVED = "unobserved"
    NOT_SENT = "not_sent"
    SENT_UNKNOWN = "sent_unknown"
    RETURNED_SUCCESS = "returned_success"
    RETURNED_BUSINESS_ERROR = "returned_business_error"
    RETURNED_PROTOCOL_ERROR = "returned_protocol_error"


@dataclass(frozen=True)
class AuditCall:
    """Mint once at gateway ingress; pass the same object to both hop owners."""

    call_id: UUID = field(default_factory=uuid4, init=False)


@dataclass(frozen=True)
class AuditAttempt:
    """Attempt number is scoped to the gateway call ID and this hop."""

    hop: Literal["client_gateway", "gateway_provider"]
    number: int


class CallAuditEntry(AuditEntry):
    """Audit history projection. Base status summaries carry legacy facts only."""

    call_id: UUID
    attempt: AuditAttempt | None = None
    outcome: AuditOutcome
    grant_id: str | None = None
    raw_name: str | None = None
    untrusted_trace_hash: str | None = None
    untrusted_client_trace_hash: str | None = None


def _sha256(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _trace_hash(value: object) -> str | None:
    # Preserve correlation without persisting attacker-controlled strings.
    if isinstance(value, str) and _TRACE.fullmatch(value):
        return _sha256(value.encode("ascii"))
    return None


def _error_class(code: str | None) -> str | None:
    if code is None:
        return None
    return code if code in _ERROR_CODES else "UNCLASSIFIED_FAILURE"


def _diagnostic_shape(payload: Mapping[str, object] | None) -> dict[str, int] | None:
    """Retain object shape diagnostics, never arbitrary payload keys or values."""
    if payload is None:
        return None
    return {"field_count": len(payload)}


def build_audit_entry(
    level: AuditLevel,
    connection: ConnectionContext,
    tool_name: str,
    server_name: str,
    result: EnforcementResult,
    latency_ms: float | None = None,
    arguments: Mapping[str, object] | None = None,
    request_content: Mapping[str, object] | None = None,
    response_content: Mapping[str, object] | None = None,
    *,
    call: AuditCall | None = None,
    attempt: AuditAttempt | None = None,
    outcome: AuditOutcome = AuditOutcome.UNOBSERVED,
    raw_name: str | None = None,
    protocol_meta: Mapping[str, object] | None = None,
    client_trace_id: str | None = None,
) -> Result[CallAuditEntry, str]:
    """Project only trusted call facts and allowlisted untrusted correlation.

    ``tool_name`` and ``server_name`` are exposed tool and configured provider
    identities. Use the original M2 binding to supply these and ``raw_name``.
    Unavailable attempt facts remain unobserved, not implied by ALLOW.
    """
    if attempt is not None and (call is None or attempt.number < 1):
        return Result(
            error="AUDIT_ENTRY_ERROR: attempt requires its original call and positive number"
        )
    param_hash = None
    if level != AuditLevel.L1 and arguments is not None:
        try:
            serialized = json.dumps(
                dict(arguments), sort_keys=True, separators=(",", ":"), allow_nan=False
            )
            param_hash = _sha256(serialized.encode("ascii"))
        except (TypeError, ValueError, RecursionError):
            return Result(
                error="AUDIT_ENTRY_ERROR: arguments are not JSON serializable"
            )

    if response_content is not None and response_content.get("isError") is True:
        outcome = AuditOutcome.RETURNED_BUSINESS_ERROR
    error_code = (
        None
        if outcome is AuditOutcome.RETURNED_BUSINESS_ERROR
        else _error_class(result.error_code)
    )
    diagnostic = (
        level == AuditLevel.L3
        and result.verdict == EnforcementVerdict.ALLOW
        and outcome is AuditOutcome.RETURNED_SUCCESS
        and error_code is None
    )
    return Result(
        value=CallAuditEntry(
            timestamp=datetime.now(timezone.utc).isoformat(),
            level=level,
            connection_id=connection.connection_id,
            profile_id=connection.profile_id,
            grant_id=connection.grant_id,
            tool_name=tool_name,
            server_name=server_name,
            raw_name=raw_name,
            verdict=result.verdict,
            denied_by=result.denied_by if result.denied_by in _DENIAL_STAGES else None,
            error_code=error_code,
            latency_ms=latency_ms,
            param_hash=param_hash,
            request_content=_diagnostic_shape(request_content) if diagnostic else None,
            response_content=_diagnostic_shape(response_content)
            if diagnostic
            else None,
            call_id=(call if call is not None else AuditCall()).call_id,
            attempt=attempt,
            outcome=outcome,
            untrusted_trace_hash=_trace_hash(protocol_meta.get("trace_id"))
            if protocol_meta is not None
            else None,
            untrusted_client_trace_hash=_trace_hash(client_trace_id),
        )
    )


_AUDIT_QUERY_MAX_LIMIT = 100
_audit_entries: deque[AuditEntry] = deque(maxlen=AuditConfig().max_entries)
# The pool's commit is synchronous. Pin the sink and update the FIFO in one
# critical section, never holding the publication lock across a file operation.
_audit_lock = Lock()
_append_lock = anyio.Lock(fast_acquire=True)
_audit_log_path: Path | None = None


@dataclass(frozen=True)
class AuditPage:
    """Entries in append order, with a cursor for a stable history."""

    entries: list[AuditEntry]
    next_cursor: str | None
    has_more: bool


def _normalize_audit_page_limit(limit: int | None) -> int:
    if limit is None or limit <= 0:
        return _AUDIT_QUERY_MAX_LIMIT
    return min(limit, _AUDIT_QUERY_MAX_LIMIT)


def _decode_audit_cursor(cursor: str | None) -> int:
    if cursor is None:
        return 0
    if len(cursor) > len("offset:") + 20 or not cursor.startswith("offset:"):
        raise ValueError("invalid cursor")
    raw = cursor.removeprefix("offset:")
    if not raw.isascii() or not raw.isdecimal():
        raise ValueError("invalid cursor")
    return int(raw)


def _open_log(path: Path) -> TextIO:
    return open(
        path,
        "a",
        encoding="utf-8",
        opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK, 0o600),
    )


def _prepare_output(output: str) -> Path:
    path = Path(output).expanduser()
    if not path.is_absolute():
        path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _open_log(path):
        return path


async def prepare_audit_sink(config: AuditConfig) -> Result[Callable[[], None], str]:
    """Probe the append destination off-loop; publish only on pool commit."""
    path = None
    try:
        retained: deque[AuditEntry] = deque(maxlen=config.max_entries)
        if config.output is not None:
            path = await asyncio.to_thread(_prepare_output, config.output)
    except (OSError, RuntimeError, ValueError, OverflowError):
        return Result(error="AUDIT_INIT_ERROR: cannot prepare audit output")

    def publish() -> None:
        global _audit_entries, _audit_log_path
        with _audit_lock:
            # Include entries received while the downstream pool was staging.
            if _audit_entries.maxlen != retained.maxlen:
                retained.extend(_audit_entries)
                _audit_entries = retained
            _audit_log_path = path

    return Result(value=publish)


async def audit_init(config: AuditConfig) -> Result[None, str]:
    prepared = await prepare_audit_sink(config)
    if prepared.value is not None:
        prepared.value()
    return Result(error=prepared.error)


def get_audit_entries() -> Result[list[AuditEntry], str]:
    """Return the retained entries for existing in-process test callers."""
    return Result(value=list(_audit_entries))


def get_recent_audit_entries(limit: int | None = None) -> Result[list[AuditEntry], str]:
    """Return a bounded status summary in append order."""
    recent = list(islice(reversed(_audit_entries), _normalize_audit_page_limit(limit)))
    return Result(value=recent[::-1])


def clear_audit_entries() -> None:
    _audit_entries.clear()


def _append_entry(path: Path, entry: AuditEntry) -> str | None:
    try:
        line = entry.model_dump_json() + "\n"
        with _open_log(path) as stream:
            stream.write(line)
    except (OSError, ValueError, PydanticSerializationError):
        error = "AUDIT_WRITE_ERROR: cannot persist entry"
        logger.warning(error)
        return error
    return None


async def audit_write(entry: AuditEntry) -> Result[None, str]:
    """Store the event before attempting disk persistence. Never retry the call."""
    if not isinstance(entry, CallAuditEntry):
        # Legacy in-process facts have no trusted proof of payload provenance.
        entry = entry.model_copy(
            update={
                "request_content": None,
                "response_content": None,
                "param_hash": None,
                "error_code": _error_class(entry.error_code),
                "denied_by": entry.denied_by
                if entry.denied_by in _DENIAL_STAGES
                else None,
            }
        )
    async with _append_lock:
        with _audit_lock:
            _audit_entries.append(entry)
            path = _audit_log_path
        if path is not None:
            append = asyncio.create_task(asyncio.to_thread(_append_entry, path, entry))
            # Settle the append before releasing the write lock, even if the
            # request owner is cancelled again while the file worker finishes.
            cancelled = False
            while not append.done():
                try:
                    await asyncio.shield(append)
                except asyncio.CancelledError:
                    cancelled = True
            if cancelled:
                raise asyncio.CancelledError
            return Result(error=append.result())
    return Result(value=None)


async def audit_close() -> Result[None, str]:
    """Stop optional persistence after pending writes settle."""
    global _audit_log_path
    async with _append_lock:
        with _audit_lock:
            _audit_log_path = None
    return Result(value=None)


def _matching(entries: Iterable[AuditEntry], since: str | None) -> Iterable[AuditEntry]:
    if since is None:
        return entries
    threshold = datetime.fromisoformat(since)
    if threshold.tzinfo is None:
        raise ValueError("expected timezone")
    return (
        entry
        for entry in entries
        if datetime.fromisoformat(entry.timestamp) >= threshold
    )


async def audit_query(
    since: str | None = None, limit: int | None = None
) -> Result[list[AuditEntry], str]:
    """Return up to one page of the most recent facts matching an optional time."""
    if since is None:
        return get_recent_audit_entries(limit)
    try:
        matching = _matching(reversed(_audit_entries), since)
        entries = list(islice(matching, _normalize_audit_page_limit(limit)))
    except (ValueError, TypeError):
        return Result(error="AUDIT_QUERY_ERROR: invalid timestamp")
    return Result(value=entries[::-1])


async def audit_query_paginated(
    cursor: str | None = None, limit: int | None = None, *, since: str | None = None
) -> Result[AuditPage, str]:
    """Offsets count matching entries in append order; repeat since on each page."""
    try:
        offset = _decode_audit_cursor(cursor)
    except ValueError:
        return Result(error="AUDIT_QUERY_ERROR: invalid cursor")
    start = min(offset, len(_audit_entries))
    size = _normalize_audit_page_limit(limit)
    try:
        entries = list(
            islice(_matching(_audit_entries, since), start, start + size + 1)
        )
    except (ValueError, TypeError):
        return Result(error="AUDIT_QUERY_ERROR: invalid timestamp")
    has_more = len(entries) > size
    return Result(
        value=AuditPage(
            entries=entries[:size],
            next_cursor=f"offset:{start + size}" if has_more else None,
            has_more=has_more,
        )
    )
