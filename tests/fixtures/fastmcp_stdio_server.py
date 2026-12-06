"""Minimal FastMCP stdio server used by downstream runtime tests."""

from __future__ import annotations

import json
import os

from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel.server import request_ctx

server = FastMCP("tela-test-stdio")


@server.tool()
def ping() -> str:
    """Return static liveness response."""

    return "pong"


@server.tool()
def echo(value: str) -> str:
    """Echo an input string."""

    return value


@server.tool()
def inspect_meta() -> str:
    """Return protocol request metadata observed inside the stdio provider."""

    meta = request_ctx.get().meta
    # Keep explicitly transmitted nulls visible; exclude only SDK-default fields.
    return json.dumps(meta.model_dump(by_alias=True, exclude_unset=True) if meta else {})


if __name__ == "__main__":
    expected_cwd = os.environ.get("TELA_TEST_EXPECT_CWD")
    if expected_cwd is not None and os.getcwd() != expected_cwd:
        raise RuntimeError("stdio fixture did not inherit the expected runtime cwd")
    server.run(transport="stdio")
