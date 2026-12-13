"""Filesystem persistence for local attachment and runtime diagnostics only."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO

from pydantic import ValidationError

from tela.core.classification import (
    AttachmentRegistry,
    ClientAttachment,
    RuntimeEvent,
    RuntimeState,
    compact_attachment_registry,
)
from tela.shell.result import Result

ATTACHMENT_REGISTRY_FILENAME = "client-attachments.json"
ATTACHMENT_REGISTRY_LOCK_FILENAME = "client-attachments.json.lock"
RUNTIME_EVENTS_FILENAME = "runtime-events.jsonl"
TELA_DIRECTORY_MODE = 0o700
DIAGNOSTIC_FILE_MODE = 0o600
MAX_RUNTIME_EVENT_BYTES = 16 * 1024
ATTACHMENT_TERMINAL_TTL = timedelta(days=14)
ATTACHMENT_TERMINAL_LIMIT = 500

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RuntimeEventsRead:
    events: list[RuntimeEvent]
    malformed_line_count: int

    @property
    def malformed_lines(self) -> int:
        return self.malformed_line_count


def attachment_registry_path() -> Path:
    return Path.home() / ".tela" / ATTACHMENT_REGISTRY_FILENAME


def runtime_events_path() -> Path:
    return Path.home() / ".tela" / RUNTIME_EVENTS_FILENAME


def _has_duplicate_attachments(registry: AttachmentRegistry) -> bool:
    return len({item.client_id for item in registry.attachments}) != len(
        registry.attachments
    )


def _read_attachment_registry(path: Path) -> Result[AttachmentRegistry, str]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return Result(value=AttachmentRegistry())
    try:
        registry = AttachmentRegistry.model_validate_json(raw)
    except ValidationError:
        return Result(
            error="ATTACHMENT_REGISTRY_PARSE_ERROR: invalid attachment registry"
        )
    # Model defaults initialize new records; only an explicit marker on disk
    # identifies this generation. Never import a pre-cutover snapshot.
    if "generation" not in registry.model_fields_set:
        return Result(value=AttachmentRegistry())
    if _has_duplicate_attachments(registry):
        return Result(
            error="ATTACHMENT_REGISTRY_PARSE_ERROR: duplicate client identity"
        )
    return Result(value=registry)


def read_attachment_registry() -> Result[AttachmentRegistry, str]:
    """Read one atomic snapshot without taking a writer lock or changing modes."""
    try:
        return _read_attachment_registry(attachment_registry_path())
    except OSError as exc:
        return Result(error=f"ATTACHMENT_REGISTRY_READ_ERROR: {exc}")


def write_attachment_registry(registry: AttachmentRegistry) -> Result[None, str]:
    """Replace the snapshot independently of whether old history can be read."""
    if _has_duplicate_attachments(registry):
        return Result(
            error="ATTACHMENT_REGISTRY_WRITE_ERROR: duplicate client identity"
        )
    path = attachment_registry_path()
    try:
        with _attachment_registry_lock(path):
            _publish_attachment_registry(registry, path)
    except OSError as exc:
        return Result(error=f"ATTACHMENT_REGISTRY_WRITE_ERROR: {exc}")
    return Result()


def upsert_attachment_registry(
    attachment: ClientAttachment,
) -> Result[AttachmentRegistry, str]:
    """Upsert by local connect process identity, never by gateway session ID.

    The connect caller supplies the same client ID across handshakes. Registry
    history is not evidence of a live process and never grants admission.
    """
    path = attachment_registry_path()
    try:
        with _attachment_registry_lock(path):
            decoded = _read_attachment_registry(path)
            if decoded.value is None:
                return decoded
            attachments = decoded.value.attachments
            for index, previous in enumerate(attachments):
                if previous.client_id == attachment.client_id:
                    # A fresh handshake does not restart the local process.
                    attachments[index] = attachment.model_copy(
                        update={"connected_at": previous.connected_at}
                    )
                    break
            else:
                attachments.append(attachment)
            return Result(value=_publish_attachment_registry(decoded.value, path))
    except OSError as exc:
        return Result(error=f"ATTACHMENT_REGISTRY_WRITE_ERROR: {exc}")


upsert_attachment = upsert_attachment_registry
upsert_client_attachment = upsert_attachment_registry


def _publish_attachment_registry(
    registry: AttachmentRegistry, path: Path
) -> AttachmentRegistry:
    registry = compact_attachment_registry(
        registry, datetime.now(UTC), ATTACHMENT_TERMINAL_TTL, ATTACHMENT_TERMINAL_LIMIT
    )
    nonterminal_count = sum(
        item.runtime_state != RuntimeState.EXITED for item in registry.attachments
    )
    if nonterminal_count > ATTACHMENT_TERMINAL_LIMIT:
        logger.warning(
            "%s",
            {
                "event": "attachment_registry_nonterminal_overflow",
                "nonterminal_count": nonterminal_count,
                "terminal_limit": ATTACHMENT_TERMINAL_LIMIT,
            },
        )

    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            os.fchmod(handle.fileno(), DIAGNOSTIC_FILE_MODE)
            handle.write(registry.model_dump_json())
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except OSError:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass  # Preserve the primary publication error.
        raise
    return registry


def append_runtime_event(event: RuntimeEvent) -> Result[None, str]:
    """Append a diagnostic event whose producer has excluded sensitive values."""
    try:
        payload = (
            json.dumps(
                event.model_dump(mode="json"), separators=(",", ":"), sort_keys=True
            )
            + "\n"
        )
    except (TypeError, ValueError):
        return Result(error="RUNTIME_EVENT_SERIALIZE_ERROR: invalid diagnostic event")
    if len(payload.encode("utf-8")) > MAX_RUNTIME_EVENT_BYTES:
        return Result(error="RUNTIME_EVENT_TOO_LARGE: event exceeds 16 KiB")

    path = runtime_events_path()
    try:
        _ensure_tela_directory(path.parent)
        with _locked_file_for_append(path) as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        return Result(error=f"RUNTIME_EVENT_WRITE_ERROR: {exc}")
    return Result()


def append_runtime_event_best_effort(event: RuntimeEvent) -> None:
    # Diagnostic persistence must not fail a connect caller.
    append_runtime_event(event)


def read_runtime_events() -> Result[RuntimeEventsRead, str]:
    """Read JSONL without creating files or mistaking malformed data for events."""
    try:
        with runtime_events_path().open("rb") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
            lines = handle.readlines()
    except FileNotFoundError:
        return Result(value=RuntimeEventsRead(events=[], malformed_line_count=0))
    except OSError as exc:
        return Result(error=f"RUNTIME_EVENTS_READ_ERROR: {exc}")

    events: list[RuntimeEvent] = []
    malformed_line_count = 0
    for line in lines:
        if not line.strip():
            continue
        try:
            event = RuntimeEvent.model_validate_json(line)
            if "generation" in event.model_fields_set:
                events.append(event)
        except ValidationError:
            malformed_line_count += 1
    return Result(value=RuntimeEventsRead(events, malformed_line_count))


def _ensure_tela_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=TELA_DIRECTORY_MODE)
    os.chmod(path, TELA_DIRECTORY_MODE)


@contextmanager
def _attachment_registry_lock(registry_path: Path) -> Iterator[None]:
    # Writers synchronize on a stable inode, not the replaced registry.
    _ensure_tela_directory(registry_path.parent)
    with _locked_file_for_append(
        registry_path.parent / ATTACHMENT_REGISTRY_LOCK_FILENAME
    ):
        yield


@contextmanager
def _locked_file_for_append(path: Path) -> Iterator[IO[str]]:
    def open_private(name: str, flags: int) -> int:
        return os.open(name, flags | os.O_NOFOLLOW, DIAGNOSTIC_FILE_MODE)

    with open(path, "a", encoding="utf-8", opener=open_private) as handle:
        os.fchmod(handle.fileno(), DIAGNOSTIC_FILE_MODE)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield handle


__all__ = [
    "ATTACHMENT_REGISTRY_FILENAME",
    "ATTACHMENT_REGISTRY_LOCK_FILENAME",
    "ATTACHMENT_TERMINAL_LIMIT",
    "ATTACHMENT_TERMINAL_TTL",
    "DIAGNOSTIC_FILE_MODE",
    "MAX_RUNTIME_EVENT_BYTES",
    "RUNTIME_EVENTS_FILENAME",
    "RuntimeEventsRead",
    "TELA_DIRECTORY_MODE",
    "append_runtime_event",
    "append_runtime_event_best_effort",
    "attachment_registry_path",
    "read_attachment_registry",
    "read_runtime_events",
    "runtime_events_path",
    "upsert_attachment",
    "upsert_attachment_registry",
    "upsert_client_attachment",
    "write_attachment_registry",
]
