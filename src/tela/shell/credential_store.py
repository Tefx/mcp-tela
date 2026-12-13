"""Resolve provisioned Bearers from explicit, private files, never env or discovery."""

from __future__ import annotations

from ipaddress import ip_address
import os
from pathlib import Path
import stat

import httpx
from pydantic import SecretStr

from tela.core.bearer import MAX_BEARER_LENGTH, is_bearer_token


class CredentialResolutionError(ValueError):
    """Safe to report without exposing the credential, its path, or the URL."""


def _read_private_bearer(path: Path) -> SecretStr:
    # Reject symlinks and avoid blocking on FIFOs before checking the open fd.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            if (
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.geteuid()
                and info.st_mode & 0o077 == 0
                and info.st_size <= MAX_BEARER_LENGTH + 1
            ):
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    # Cap the read even if a cooperative writer changed the file.
                    raw = stream.read(MAX_BEARER_LENGTH + 2)
                token = raw.removesuffix(b"\n").decode("ascii")
                if is_bearer_token(token):
                    return SecretStr(token)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        pass
    raise CredentialResolutionError("cannot read a valid private Bearer credential")


def _endpoint(value: str, *, remote: bool) -> httpx.URL:
    try:
        if not any(char.isspace() or ord(char) < 32 for char in value) and not any(
            char in value for char in "\\?#"
        ):
            endpoint = httpx.URL(value)
            if (
                endpoint.is_absolute_url and not endpoint.userinfo and endpoint.host
                and (endpoint.port is None or 1 <= endpoint.port <= 65535)
            ):
                if remote and endpoint.scheme == "https":
                    return endpoint
                if (
                    not remote and endpoint.scheme in {"http", "https"}
                    and ip_address(endpoint.host).is_loopback
                ):
                    return endpoint
    except (httpx.InvalidURL, ValueError):
        pass
    raise CredentialResolutionError("invalid credential endpoint")


def resolve_local_credential(path: Path, *, endpoint: str | None = None) -> SecretStr:
    """Read an explicit credential for cold start or reuse of a loopback gateway.

    On cold start the endpoint is not yet known; the launcher must separately
    require local launch authority. For reuse, pass the discovered endpoint so
    it is checked before reading the file. Discovery supplies no credential.
    """
    if endpoint is not None:
        _endpoint(endpoint, remote=False)
    return _read_private_bearer(path)


def resolve_remote_credential(endpoint: str, path: Path) -> tuple[httpx.URL, SecretStr]:
    """Resolve an explicit HTTPS target and file with no local fallback.

    The caller must use TLS verification and not forward the credential on
    redirects. Keep the file's contents out of launch specs and environments.
    """
    return _endpoint(endpoint, remote=True), _read_private_bearer(path)
