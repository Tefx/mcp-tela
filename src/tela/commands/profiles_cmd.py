"""Read local profile definitions or explicitly query live projection sizes."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from tela.commands.remote_state import query_operator_projection
from tela.shell.config_loader import load_config
from tela.shell.http_routes import PROJECTION_MAX_LIMIT, ProjectionGroup, ProjectionSize
from tela.shell.result import Result


def profiles_command(
    config_path: str = "tela.yaml", json_output: bool = False
) -> Result[int, str]:
    """Read profile definitions without consulting the gateway or discovery."""
    loaded = load_config(path=Path(config_path))
    if loaded.value is None:
        return Result(error=loaded.error)
    profiles = loaded.value.profiles
    if json_output:
        print(
            json.dumps(
                {name: p.model_dump(mode="json") for name, p in profiles.items()},
                indent=2,
            )
        )
    elif not profiles:
        print("No profiles configured.")
    else:
        for name in profiles:
            print(f"  {name}")
    return Result(value=0)


def _format_size(size: ProjectionSize) -> str:
    return (
        f"count={size.count} total={size.total_bytes} input={size.input_bytes} "
        f"output={size.output_bytes} description={size.description_bytes}"
    )


def projection_command(
    *,
    credential_file: Path,
    server: str | None = None,
    group_by: ProjectionGroup = "profile",
    profile_id: str | None = None,
    provider_id: str | None = None,
    family: str | None = None,
    tool_name: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
    json_output: bool = False,
) -> Result[int, str]:
    """Render one page of gateway-measured UTF-8 byte sizes, not token counts."""
    if not 1 <= limit <= PROJECTION_MAX_LIMIT:
        return Result(
            error=f"INVALID_ARGUMENT: --limit must be between 1 and {PROJECTION_MAX_LIMIT}"
        )
    queried = query_operator_projection(
        credential_file=credential_file,
        server=server,
        group_by=group_by,
        profile_id=profile_id,
        provider_id=provider_id,
        family=family,
        tool_name=tool_name,
        cursor=cursor,
        limit=limit,
    )
    page = queried.value
    if page is None:
        return Result(error=queried.error)
    units = "UTF-8 bytes (not tokens)"
    if json_output:
        print(json.dumps({**asdict(page), "unit": units}, indent=2, ensure_ascii=False))
    else:
        print(f"Tool projections by {page.group_by}: {page.state} — {units}")
        print(
            f"Providers: available={page.providers_available} "
            f"not_probed={page.providers_not_probed} unavailable={page.providers_unavailable}"
        )
        if page.totals is not None:
            print(f"Matching totals: {_format_size(page.totals)}")
        for entry in page.entries or ():
            key = " ".join(
                f"{name}={value}"
                for name, value in asdict(entry.key).items()
                if value is not None
            )
            print(f"  {key}: {_format_size(entry.size)}")
        if page.next_cursor is not None:
            print(f"Next cursor: {page.next_cursor}")
    return Result(value=0)
