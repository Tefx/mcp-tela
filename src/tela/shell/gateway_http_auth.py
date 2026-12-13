"""Gateway-local HTTP auth helpers for route handlers."""

from __future__ import annotations

from starlette.requests import Request

from tela.shell.http_auth import AUTH_ERROR, extract_unique_bearer
from tela.shell.result import Result


def extract_bearer_token(request: Request) -> Result[str, str]:
    """Extract one unambiguous Bearer for the not-yet-migrated route callers."""
    token = extract_unique_bearer(request.headers.raw)
    if token is None:
        return Result(error=AUTH_ERROR)

    return Result(value=token)
