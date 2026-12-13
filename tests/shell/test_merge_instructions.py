"""Provider instructions are untrusted, revisioned resources, never a manifest."""

import asyncio
from pathlib import Path

import pytest
from test_gateway import configuration, mounted, request

from tela.shell.reload import on_config_changed
from tela.shell.upstream_utils import instruction_uri


@pytest.mark.parametrize("permission", [False, True])
def test_direct_reads_require_grant_visible_tool_and_current_revision(
    tmp_path: Path, permission: bool
) -> None:
    async def run() -> None:
        config = configuration(tmp_path)
        provider = config.servers["local"]
        async with mounted(config, documentation=permission) as client:
            assert "instructions" not in (await request(client, "initialize"))["result"]
            original = str(instruction_uri("local", provider.env["DOCS"]))
            direct = await request(client, "resources/read", uri=original)
            resources = (await request(client, "resources/list"))["result"]["resources"]
            if not permission:
                assert resources == [] and "error" in direct
                return
            assert direct["result"]["contents"] == [
                {
                    "uri": original,
                    "mimeType": "text/plain",
                    "text": provider.env["DOCS"],
                }
            ]
            assert [r["uri"] for r in resources] == [original]
            await request(client, "tools/list")
            provider.instructions = "replacement"
            assert (await on_config_changed(config)).is_ok
            (replacement,) = (await request(client, "resources/list"))["result"][
                "resources"
            ]
            uri = replacement["uri"]
            assert uri != original
            assert "result" in await request(
                client, "tools/call", name="demo_Echo-Tool"
            )
            assert "error" in await request(client, "resources/read", uri=original)
            assert (await request(client, "resources/read", uri=uri))["result"][
                "contents"
            ][0]["text"] == "replacement"
            provider.instructions = False
            assert (await on_config_changed(config)).is_ok
            assert "error" in await request(client, "resources/read", uri=uri)
            assert not (await request(client, "resources/list"))["result"]["resources"]
            provider.instructions = None
            assert (await on_config_changed(config)).is_ok
            assert "result" in await request(client, "resources/read", uri=original)
            config.profiles["work"].capabilities.clear()
            assert (await on_config_changed(config)).is_ok
            assert "error" in await request(client, "resources/read", uri=original)
            assert not (await request(client, "resources/list"))["result"]["resources"]

    asyncio.run(run())


def test_instruction_uris_do_not_alias_reserved_path_components() -> None:
    providers = ["..", "a/b", "a%2Fb", "a?b", "a#b", "é"]
    assert len({instruction_uri(name, "same") for name in providers}) == len(providers)
