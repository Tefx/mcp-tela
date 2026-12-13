"""Inspect live gateway sessions, not cached client process attachments."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from tela.commands.remote_state import query_remote_state
from tela.shell.result import Result


def connections_command(
    *, credential_file: Path, server: str | None = None, json_output: bool = False
) -> Result[int, str]:
    queried = query_remote_state(credential_file=credential_file, server=server)
    if queried.value is None:
        return Result(error=queried.error)
    sessions = queried.value.connections
    if json_output:
        rows = []
        for session in sessions:
            row = asdict(session)
            if (deadline := session.grant_expires_at) is not None:
                row["grant_expires_at"] = deadline.isoformat()
            rows.append(row)
        print(json.dumps(rows, indent=2))
    elif not sessions:
        print("No active connections.")
    else:
        for session in sessions:
            print(
                f"  {session.connection_id} profile={session.profile_id} "
                f"since={session.connected_at} last_activity={session.last_activity} "
                f"in_flight={session.in_flight} calls={session.tool_call_count} "
                f"grant_expires_at={session.grant_expires_at or 'none'}"
            )
    return Result(value=0)
