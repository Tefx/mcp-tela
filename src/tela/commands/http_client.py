"""Validate direct gateway HTTP endpoints."""

from __future__ import annotations

import ipaddress
from urllib.parse import SplitResult, urlsplit


def gateway_http_url(url: str) -> SplitResult | None:
    """Validate a direct gateway URL without rendering it in diagnostics."""
    if any(ord(char) < 33 or ord(char) == 127 for char in url):
        return None
    try:
        parsed = urlsplit(url)
        if (
            parsed.hostname is None
            or parsed.port == 0
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or parsed.scheme not in {"http", "https"}
        ):
            return None
    except ValueError:
        return None
    if parsed.scheme == "http":
        try:
            if not ipaddress.ip_address(parsed.hostname).is_loopback:
                return None
        except ValueError:
            return None
    return parsed
