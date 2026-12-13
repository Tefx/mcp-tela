"""Publish configuration with the pool's prepared working set, never before it."""

from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from tela.core.config import parse_config, validate_config
from tela.core.errors import CONFIG_PARSE_ERROR, TOOL_CONFLICT, ConfigContractError
from tela.core.models import (
    AuditLevel,
    ConnectionContext,
    EnforcementResult,
    EnforcementVerdict,
    TelaConfig,
)
from tela.shell import downstream
from tela.shell.audit import audit_write, build_audit_entry, prepare_audit_sink
from tela.shell.config_loader import _ConfigLoader
from tela.shell.gateway_runtime import notify_sessions, set_runtime_config
from tela.shell.result import Result


async def _report_conflict() -> None:
    # The pool returns a diagnostic, not structured provider/tool identities.
    # Do not reconstruct them by splitting untrusted display text.
    entry = build_audit_entry(
        level=AuditLevel.L1,
        connection=ConnectionContext(
            connection_id="system", profile_id="system", connected_at=""
        ),
        tool_name="",
        server_name="",
        result=EnforcementResult(
            verdict=EnforcementVerdict.DENY,
            denied_by="tool_conflict",
            error_code=TOOL_CONFLICT,
        ),
    )
    if entry.value is not None:
        await audit_write(entry.value)


async def on_config_changed(new_config: TelaConfig) -> Result[None, str]:
    """Use for both initial startup and replacement, including profile-only edits."""
    candidate = new_config.model_copy(deep=True)
    errors = validate_config(candidate)
    if errors:
        return Result(error=str(errors[0]))

    sink = await prepare_audit_sink(candidate.audit)
    publish = sink.value
    if publish is None:
        return Result(error=sink.error)
    notification: asyncio.Future[None] | None = None

    def commit() -> None:
        nonlocal notification
        publish()
        set_runtime_config(candidate)
        downstream.set_change_callback(notify_sessions)
        # The pool can still be draining an in-flight call on a retired handle.
        # Dispatch after this synchronous swap, independently of that drain.
        notification = notify_sessions()

    result = await downstream.connect_all(candidate.servers, on_commit=commit)
    if notification is not None:
        await notification
    if result.error and result.error.startswith(f"{TOOL_CONFLICT}:"):
        await _report_conflict()
    return result


@dataclass
class ConfigWatcher:
    """One serial poller per file; read and parse the very same bytes off-loop.

    The first poll includes startup so a write between startup and watcher
    installation cannot be missed. A rejected revision is observed, not accepted.
    """

    path: Path
    # Apply the same startup CLI overrides without making the watcher own them.
    prepare: Callable[[TelaConfig], TelaConfig] | None = None
    _observed: tuple[int, bytes] | None = field(default=None, init=False)

    def _read(self) -> tuple[tuple[int, bytes] | None, Result[TelaConfig, str]]:
        try:
            with self.path.open("rb") as stream:
                modified = os.fstat(stream.fileno()).st_mtime_ns
                contents = stream.read()
        except OSError:
            return None, Result(
                error="CONFIG_FILE_READ_ERROR: cannot read configuration"
            )
        signature = (modified, hashlib.sha256(contents).digest())
        if signature == self._observed:
            return signature, Result()
        try:
            raw = yaml.load(contents.decode("utf-8"), Loader=_ConfigLoader)
            config = parse_config(raw, os.environ)
            return signature, Result(
                value=self.prepare(config) if self.prepare else config
            )
        except ConfigContractError as exc:
            return signature, Result(error=str(exc))
        except (ValueError, yaml.YAMLError, RecursionError):
            return signature, Result(error=f"{CONFIG_PARSE_ERROR}: invalid YAML")

    async def poll(self) -> Result[None, str]:
        signature, candidate = await asyncio.to_thread(self._read)
        result = (
            await on_config_changed(candidate.value)
            if candidate.value is not None
            else Result(error=candidate.error)
        )
        # Never advance the cursor from a cancelled read or interrupted staging.
        self._observed = signature
        return result
