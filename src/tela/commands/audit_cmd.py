"""Display one bounded page of operator audit history."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from tela.commands.remote_state import query_operator_audit
from tela.shell.result import Result


def _parse_timestamp(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("expected timezone")
    return timestamp


def audit_command(
    *,
    credential_file: Path,
    server: str | None = None,
    since: str | None = None,
    cursor: str | None = None,
    limit: int = 100,
    json_output: bool = False,
) -> Result[int, str]:
    """Apply the time filter to the returned page without consuming its cursor."""
    if limit <= 0:
        return Result(error="AUDIT_QUERY_ERROR: --limit must be positive")
    try:
        threshold = _parse_timestamp(since) if since is not None else None
    except ValueError:
        return Result(
            error="AUDIT_QUERY_ERROR: --since requires an ISO-8601 timestamp with timezone"
        )

    queried = query_operator_audit(
        credential_file=credential_file, server=server, cursor=cursor, limit=limit
    )
    page = queried.value
    if page is None:
        return Result(error=queried.error)
    try:
        entries = [
            entry
            for entry in page.entries
            if threshold is None or _parse_timestamp(entry.timestamp) >= threshold
        ]
    except ValueError:
        return Result(error="OPERATOR_INVALID_RESPONSE: invalid audit entry timestamp")

    if json_output:
        print(
            json.dumps(
                {
                    "entries": [entry.model_dump(mode="json") for entry in entries],
                    "next_cursor": page.next_cursor,
                    "has_more": page.has_more,
                },
                indent=2,
            )
        )
    else:
        if not entries:
            print("No matching audit entries on this page.")
        for entry in entries:
            attempt = (
                f"{entry.attempt.hop}#{entry.attempt.number}"
                if entry.attempt
                else "call"
            )
            print(
                f"[{entry.timestamp}] {entry.verdict.value.upper()} {entry.tool_name} "
                f"({entry.server_name}) profile={entry.profile_id} call_id={entry.call_id} "
                f"attempt={attempt} outcome={entry.outcome.value}"
            )
        if page.next_cursor is not None:
            print(f"Next cursor: {page.next_cursor}")
    return Result(value=0)
