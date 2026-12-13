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
    """Request a recent window or an explicit forward page, filtered at source."""
    if not 1 <= limit <= 100:
        return Result(error="AUDIT_QUERY_ERROR: --limit must be between 1 and 100")
    try:
        if since is not None:
            _parse_timestamp(since)
    except ValueError:
        return Result(
            error="AUDIT_QUERY_ERROR: --since requires an ISO-8601 timestamp with timezone"
        )

    queried = query_operator_audit(
        credential_file=credential_file,
        server=server,
        cursor=cursor,
        window="recent" if cursor is None else None,
        limit=limit,
        since=since,
    )
    page = queried.value
    if page is None:
        return Result(error=queried.error)
    try:
        for entry in page.entries:
            _parse_timestamp(entry.timestamp)
    except ValueError:
        return Result(error="OPERATOR_INVALID_RESPONSE: invalid audit entry timestamp")

    entries = page.entries
    if json_output and cursor is None:
        for entry in entries:
            print(entry.model_dump_json())
    elif json_output:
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
