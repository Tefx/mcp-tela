"""Compare the provider's final M2 definition and the SDK wire result."""

import asyncio
from pathlib import Path

from test_gateway import configuration, mounted, request

from tela.shell.gateway_runtime import get_authorized_view


def test_list_tools_output_includes_only_present_fields(tmp_path: Path) -> None:
    async def run() -> None:
        async with mounted(configuration(tmp_path, count=1)) as client:
            await request(client, "initialize")
            full, bare = (await request(client, "tools/list"))["result"]["tools"]
            assert full == {
                "name": "demo_Echo-Tool",
                "inputSchema": {"type": "object", "additionalProperties": True},
                "description": "See `demo_Echo-Tool`",
                "title": "Echo",
                "outputSchema": {"type": "object"},
                "annotations": {"readOnlyHint": True},
                "_meta": {"vendor": 7},
                "custom": "retained",
            }
            assert bare == {"name": "demo_item_000", "inputSchema": {}}
            view = get_authorized_view("work")
            assert view and [full, bare] == [
                view.tools[key].mcp_definition() for key in sorted(view.tools)
            ]

    asyncio.run(run())
