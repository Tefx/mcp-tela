"""Official MCP SDK stdio provider. Extra lifecycle probes are opt-in."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from mcp.server.fastmcp import Context, FastMCP

server = FastMCP(
    "tela-test-stdio", instructions=os.environ.get("TELA_TEST_INSTRUCTIONS")
)


@server.tool()
def ping() -> str:
    """Return static liveness response."""
    return "pong"


@server.tool()
def echo(value: str) -> str:
    """Echo an input string."""
    return value


@server.tool()
def inspect_meta(ctx: Context) -> str:
    """Return protocol request metadata observed inside the stdio provider."""
    meta = ctx.request_context.meta
    return json.dumps(
        meta.model_dump(by_alias=True, exclude_unset=True) if meta else {}
    )


if path := os.environ.get("TELA_TEST_EFFECT_FILE"):
    effects = Path(path)
    released = asyncio.Event()
    cancelled = asyncio.Event()

    def record(value: str) -> None:
        with effects.open("a") as log:
            print(value, file=log)

    @server.tool()
    async def effect(value: str, ctx: Context) -> str:
        """Report progress and allow loss after the effect, before the reply."""
        record(value)
        if value == "lost":
            os._exit(1)
        if value == "changed":
            await ctx.session.send_tool_list_changed()
        if value.startswith("hold"):
            await ctx.report_progress(1, 2, value)
            try:
                await released.wait()
            except asyncio.CancelledError:
                record(f"cancelled:{value}")
                cancelled.set()
                raise
            await ctx.report_progress(2, 2, value)
        return value

    @server.tool()
    async def release(after_cancel: bool) -> str:
        if after_cancel:
            await cancelled.wait()
        released.set()
        return "released"


if __name__ == "__main__":
    expected_cwd = os.environ.get("TELA_TEST_EXPECT_CWD")
    if expected_cwd is not None and os.getcwd() != expected_cwd:
        raise RuntimeError("stdio fixture did not inherit the expected runtime cwd")
    server.run(transport="stdio")
