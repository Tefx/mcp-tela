"""Direct gateway URL validation shared by the MCP transports."""

from urllib.parse import urlsplit

import pytest

from tela.commands.http_client import gateway_http_url


@pytest.mark.parametrize(
    "url",
    [
        "https://example.test/mcp?x=1",
        "http://127.0.0.1:8123/mcp",
        "http://[::1]:8123/mcp",
    ],
)
def test_gateway_http_url_accepts_https_and_literal_loopback(url: str) -> None:
    assert gateway_http_url(url) == urlsplit(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.test/mcp",
        "http://localhost/mcp",
        "http://192.0.2.1/mcp",
        "https:///mcp",
        "https://example.test:0/mcp",
        "https://example.test:bad/mcp",
        "https://user:secret@example.test/mcp",
        "https://example.test/mcp#fragment",
        "https://example.test/mcp\n",
        "ftp://example.test/mcp",
    ],
)
def test_gateway_http_url_rejects_unsafe_or_invalid_endpoints(url: str) -> None:
    assert gateway_http_url(url) is None
