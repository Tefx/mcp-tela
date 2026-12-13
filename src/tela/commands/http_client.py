"""Control-plane HTTP; MCP data requests use the single-attempt executor."""

from __future__ import annotations

import http.client
import ipaddress
import time
from collections.abc import Callable
from typing import IO
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import SplitResult, urlsplit

from tela.core.bearer import extract_bearer_from_header_value
from tela.core.http_transient import is_transient_url_error as _is_transient_url_error
from tela.core.models import CredentialRole
from tela.shell.result import Result


class _NoRedirect(urllib_request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib_request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> None:
        # A redirect must not forward gateway credentials to a different target.
        return None


_opener = urllib_request.build_opener(urllib_request.ProxyHandler({}), _NoRedirect())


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


def retry_http_request(
    *,
    url: str,
    method: str = "POST",
    headers: dict[str, str],
    data: bytes | None = None,
    max_retries: int = 3,
    timeout_seconds: float = 10.0,
    backoff_seconds: float = 0.5,
    retry_on_503: bool = True,
    retry_on_transient: bool = True,
    is_503_retryable: Callable[[urllib_error.HTTPError], bool] | None = None,
    credential_role: CredentialRole | None = None,
) -> Result[http.client.HTTPResponse, str]:
    """Retry only read-only control-plane observations; never replay a POST.

    Operator callers must identify their credential as operator-sourced. The
    HTTP server remains the authority that verifies the actual credential.
    Successful responses are open and must be closed by the caller.
    """
    parsed = gateway_http_url(url)
    if parsed is None:
        return Result(
            error="HTTP_INVALID_URL: expected HTTPS or a loopback HTTP gateway"
        )
    method = method.upper()
    auth_names = [key for key in headers if key.lower() == "authorization"]
    path = parsed.path
    public_probe = path == "/health" and method == "GET"
    if public_probe:
        headers = {
            key: value for key, value in headers.items() if key not in auth_names
        }
        auth_names = []
    if len(auth_names) > 1 or (
        auth_names and extract_bearer_from_header_value(headers[auth_names[0]]) is None
    ):
        return Result(
            error="HTTP_CREDENTIAL_ROLE: expected one unambiguous Bearer credential"
        )
    if path == "/status" or path.startswith("/operator/"):
        if credential_role is not CredentialRole.OPERATOR or not auth_names:
            return Result(error="HTTP_CREDENTIAL_ROLE: operator credential required")
        if any(char in path for char in "%\\;") or any(
            segment in {"", ".", ".."} for segment in path[1:].split("/")
        ):
            return Result(error="HTTP_INVALID_URL: expected a canonical operator route")
    elif (
        path.rstrip("/") == "/mcp"
        or (credential_role is not None and not public_probe)
        or auth_names
    ):
        return Result(
            error="HTTP_CREDENTIAL_ROLE: route not supported by control-plane client"
        )

    read_only = method in {"GET", "HEAD"} and data is None
    retries = max(0, max_retries) if read_only else 0
    request = urllib_request.Request(url, data=data, method=method, headers=headers)
    for attempt in range(retries + 1):
        try:
            return Result(value=_opener.open(request, timeout=timeout_seconds))
        except urllib_error.HTTPError as exc:
            code = exc.code
            with exc:
                if (
                    code != 503
                    or not retry_on_503
                    or attempt == retries
                    or (is_503_retryable is not None and not is_503_retryable(exc))
                ):
                    return Result(error=f"HTTP_{code}: gateway request failed")
        except urllib_error.URLError as exc:
            if (
                not retry_on_transient
                or attempt == retries
                or not _is_transient_url_error(exc)
            ):
                return Result(error="HTTP_CONNECT_ERROR: gateway connection failed")
        except (OSError, http.client.HTTPException, ValueError):
            return Result(error="HTTP_CONNECT_ERROR: gateway connection failed")
        time.sleep(backoff_seconds * (attempt + 1))
    raise RuntimeError("unreachable HTTP retry loop exit")
