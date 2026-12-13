"""Bearer generation, trusted grants, session lifetime, and credential isolation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
import os
from pathlib import Path
import re
import subprocess
import sys
from zoneinfo import ZoneInfo

import pytest

from tela.core.bearer import (
    MAX_BEARER_LENGTH,
    bind_connection,
    extract_bearer_from_header_value,
    grant_is_active,
    session_matches_grant,
)
from tela.core.models import ConnectionContext, CredentialRole, VerifiedGrant
from tela.shell.credential_store import (
    CredentialResolutionError,
    resolve_local_credential,
    resolve_remote_credential,
)
from tela.shell.http_auth import GrantVerifier
from tela.shell.lockfile import generate_bearer_token


def test_generate_bearer_token_is_urlsafe_and_long_enough() -> None:
    result = generate_bearer_token()
    assert result.is_ok
    assert result.value is not None
    token = result.value

    assert isinstance(token, str)
    assert len(token) >= 43
    assert re.fullmatch(r"[A-Za-z0-9_\-]+", token) is not None


def test_generate_bearer_token_is_not_constant_across_calls() -> None:
    tokens: set[str] = set()
    for _ in range(16):
        result = generate_bearer_token()
        assert result.is_ok
        assert result.value is not None
        tokens.add(result.value)
    assert len(tokens) == 16


_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_TOKEN = "opaque-test-secret"


def _grant(token: str = _TOKEN, grant_id: str = "grant-1") -> VerifiedGrant:
    return VerifiedGrant(
        grant_id=grant_id,
        grant_digest=sha256(token.encode()).hexdigest(),
        subject="alice",
        audience="gateway",
        role=CredentialRole.DATA,
        profile_id="work",
        not_before=_NOW,
        expires_at=_NOW + timedelta(minutes=1),
    )


def test_opaque_token_length_and_grammar() -> None:
    token = "a" * MAX_BEARER_LENGTH
    assert extract_bearer_from_header_value(f"Bearer {token}") == token
    assert extract_bearer_from_header_value(f"Bearer {token}a") is None
    assert extract_bearer_from_header_value("Bearer   Ab.c/1+=\t") == "Ab.c/1+="
    assert extract_bearer_from_header_value("Bearer a=b") is None
    assert extract_bearer_from_header_value("Bearer a\r\n") is None


@pytest.mark.parametrize(
    ("delta", "active"),
    [(timedelta(microseconds=-1), False), (timedelta(0), True),
     (timedelta(seconds=59, microseconds=999_999), True), (timedelta(minutes=1), False)],
)
def test_verifies_half_open_grant_lifetime(delta: timedelta, active: bool) -> None:
    grant = _grant()
    seen: list[str] = []

    def lookup(digest: str) -> VerifiedGrant | None:
        seen.append(digest)
        return {grant.grant_digest: grant}.get(digest)

    verifier = GrantVerifier(
        audience="gateway", lookup=lookup, is_revoked=lambda _: False, now=lambda: _NOW + delta,
    )
    assert verifier.verify(_TOKEN, CredentialRole.DATA) == (grant if active else None)
    assert seen == [grant.grant_digest]
    assert _TOKEN not in repr(grant)


@pytest.mark.parametrize("overrides", [
    pytest.param({"issued_at": _NOW + timedelta(days=2), "not_before": None}, id="after-expiry"),
    pytest.param({"issued_at": _NOW + timedelta(seconds=1)}, id="after-not-before"),
    pytest.param({"issued_at": _NOW.replace(tzinfo=None)}, id="naive-issuance"),
])
def test_invalid_issuance_from_resolver_is_rejected(overrides: dict[str, datetime | None]) -> None:
    original = _grant()
    grant = VerifiedGrant.model_construct(**(original.model_dump() | overrides))
    # For the not_before case, check after issuance to isolate invalid ordering.
    now = _NOW + timedelta(seconds=2)
    session = bind_connection(original, connection_id="session-1", now=now)
    assert session is not None
    verifier = GrantVerifier(
        audience="gateway", lookup={grant.grant_digest: grant}.get,
        is_revoked=lambda _: False, now=lambda: now,
    )
    assert not grant_is_active(grant, now=now, revoked=False)
    assert verifier.verify(_TOKEN, CredentialRole.DATA) is None
    assert bind_connection(grant, connection_id="session-2", now=now) is None
    assert verifier.revalidate_session(session) is None


def test_issue_time_is_inclusive_without_not_before() -> None:
    grant = VerifiedGrant.model_validate(
        _grant().model_dump() | {"issued_at": _NOW, "not_before": None}
    )
    now = _NOW - timedelta(microseconds=1)
    verifier = GrantVerifier(
        audience="gateway", lookup={grant.grant_digest: grant}.get,
        is_revoked=lambda _: False, now=lambda: now,
    )
    assert verifier.verify(_TOKEN, CredentialRole.DATA) is None
    assert bind_connection(grant, connection_id="session-1", now=now) is None
    now = _NOW
    assert verifier.verify(_TOKEN, CredentialRole.DATA) == grant
    assert bind_connection(grant, connection_id="session-1", now=now) is not None


def test_lifetime_is_instant_based_and_rejects_naive_clock() -> None:
    zone = ZoneInfo("America/New_York")
    first = datetime(2025, 11, 2, 1, 30, tzinfo=zone)
    second = first.replace(fold=1)
    grant = VerifiedGrant.model_validate({
        **_grant().model_dump(), "not_before": first, "expires_at": second,
    })
    assert grant_is_active(grant, now=first, revoked=False)
    assert not grant_is_active(grant, now=second, revoked=False)
    assert not grant_is_active(grant, now=first.replace(tzinfo=None), revoked=False)
    assert not grant_is_active(grant, now=first, revoked=True)


def test_binding_denies_different_grant_even_for_same_subject() -> None:
    other_token = "different-secret"
    first = _grant()
    other = _grant(other_token, "grant-2")
    grants = {item.grant_digest: item for item in (first, other)}
    verifier = GrantVerifier(
        audience="gateway", lookup=grants.get, is_revoked=lambda _: False, now=lambda: _NOW,
    )
    admitted = verifier.verify(_TOKEN, CredentialRole.DATA)
    assert admitted is not None
    session = bind_connection(admitted, connection_id="session-1", now=_NOW)
    assert session is not None
    assert session.client_info_snapshot is None
    assert session.profile_id == "work"
    assert _TOKEN not in session.model_dump_json()
    assert verifier.verify(_TOKEN, CredentialRole.DATA, connection=session) == first
    assert verifier.verify(other_token, CredentialRole.DATA) == other
    assert verifier.verify(other_token, CredentialRole.DATA, connection=session) is None
    assert verifier.revalidate_session(session) == first
    assert not session_matches_grant(ConnectionContext(
        connection_id="legacy", profile_id="work", connected_at="then",
    ), first)

    for field, value in [
        ("grant_id", "different-id"), ("grant_digest", "different-digest"),
        ("subject", "bob"), ("audience", "different-audience"), ("profile_id", "personal"),
        ("expires_at", first.expires_at + timedelta(seconds=1)),
    ]:
        changed = VerifiedGrant.model_validate({**first.model_dump(), field: value})
        assert not session_matches_grant(session, changed), field
    equivalent_expiry = VerifiedGrant.model_validate({
        **first.model_dump(),
        "expires_at": first.expires_at.astimezone(timezone(timedelta(hours=2))),
    })
    assert session_matches_grant(session, equivalent_expiry)
    operator = VerifiedGrant.model_validate({
        **first.model_dump(), "role": CredentialRole.OPERATOR, "profile_id": None,
    })
    assert bind_connection(operator, connection_id="operator", now=_NOW) is None
    assert bind_connection(first, connection_id="expired", now=first.expires_at) is None


def test_session_revalidation_observes_revocation_after_source_rollback_and_expiry() -> None:
    grant = _grant()
    trusted = {grant.grant_digest: grant}
    snapshot = trusted.copy()
    revoked: set[str] = set()
    now = _NOW
    verifier = GrantVerifier(
        audience="gateway", lookup=trusted.get, is_revoked=revoked.__contains__, now=lambda: now,
    )
    admitted = verifier.verify(_TOKEN, CredentialRole.DATA)
    assert admitted is not None
    session = bind_connection(admitted, connection_id="active-stream", now=now)
    assert session is not None

    revoked.add(grant.grant_id)
    trusted.clear()
    assert verifier.revalidate_session(session) is None
    trusted.update(snapshot)
    assert verifier.revalidate_session(session) is None
    assert verifier.verify(_TOKEN, CredentialRole.DATA) is None

    # A separately issued grant has its own expiry even with no revocation.
    second_token = "independent-secret"
    second = _grant(second_token, "grant-2")
    trusted[second.grant_digest] = second
    admitted = verifier.verify(second_token, CredentialRole.DATA)
    assert admitted is not None
    second_session = bind_connection(admitted, connection_id="session-2", now=now)
    assert second_session is not None
    assert verifier.revalidate_session(second_session) == second
    now = second.expires_at
    assert verifier.revalidate_session(second_session) is None
    assert verifier.verify(second_token, CredentialRole.DATA) is None


@pytest.mark.parametrize("reason", ["digest", "audience", "snapshot-revoked", "unknown-revocation", "resolver-error"])
def test_untrusted_or_unavailable_authority_fails_closed(
    reason: str, caplog: pytest.LogCaptureFixture,
) -> None:
    fields: dict[str, object] = {
        "digest": {"grant_digest": "wrong"},
        "audience": {"audience": "another-gateway"},
        "snapshot-revoked": {"revoked": True},
    }.get(reason, {})
    grant = VerifiedGrant.model_validate({**_grant().model_dump(), **fields})

    def revocation_check(_: str) -> bool | None:
        if reason == "resolver-error":
            raise OSError(f"backend said {_TOKEN}")
        return None if reason == "unknown-revocation" else False

    verifier = GrantVerifier(
        audience="gateway", lookup=lambda _: grant, is_revoked=revocation_check, now=lambda: _NOW,
    )
    assert verifier.verify(_TOKEN, CredentialRole.DATA) is None
    assert _TOKEN not in caplog.text


def _credential_file(path: Path, token: str = _TOKEN) -> Path:
    path.write_text(f"{token}\n", encoding="ascii")
    path.chmod(0o600)
    return path


def test_credentials_stay_out_of_discovery_argv_and_child_env(tmp_path: Path) -> None:
    local = _credential_file(tmp_path / "local.bearer")
    remote_token = "unrelated-remote-secret"
    remote = _credential_file(tmp_path / "remote.bearer", remote_token)
    env_before = dict(os.environ)

    cold = resolve_local_credential(local)
    discovery = {"endpoint": "http://127.0.0.1:8123/mcp"}
    reuse = resolve_local_credential(local, endpoint=discovery["endpoint"])
    target, explicit = resolve_remote_credential("https://id.example.com/mcp", remote)
    assert cold.get_secret_value() == reuse.get_secret_value() == _TOKEN
    assert str(target) == "https://id.example.com/mcp"
    assert explicit.get_secret_value() == remote_token
    grant = _grant()
    verifier = GrantVerifier(
        audience="gateway", lookup={grant.grant_digest: grant}.get,
        is_revoked=lambda _: False, now=lambda: _NOW,
    )
    assert verifier.verify(reuse.get_secret_value(), CredentialRole.DATA) == grant
    assert verifier.verify(explicit.get_secret_value(), CredentialRole.DATA) is None
    assert dict(os.environ) == env_before
    assert all(secret not in repr((cold, reuse, target, explicit, discovery)) for secret in (_TOKEN, remote_token))

    # Resolve credentials first, then observe a real unrelated child inheriting the environment.
    child = subprocess.run(
        [sys.executable, "-c", "import os, sys; print(os.environ); print(sys.argv)"],
        capture_output=True, text=True, check=True, timeout=5,
    )
    for secret in (_TOKEN, remote_token):
        assert secret not in child.stdout
        assert secret not in child.stderr
        assert secret not in repr(child.args)


@pytest.mark.parametrize("kind", ["missing", "symlink", "directory", "fifo", "public", "malformed", "too-large"])
def test_rejects_unsafe_credential_files_without_echoing_path_or_content(tmp_path: Path, kind: str) -> None:
    path = tmp_path / _TOKEN
    if kind == "symlink":
        path.symlink_to(_credential_file(tmp_path / "real"))
    elif kind == "directory":
        path.mkdir(mode=0o700)
    elif kind == "fifo":
        os.mkfifo(path, 0o600)
    elif kind == "public":
        _credential_file(path).chmod(0o644)
    elif kind == "malformed":
        _credential_file(path, f"{_TOKEN}\n{_TOKEN}")
    elif kind == "too-large":
        _credential_file(path, _TOKEN * MAX_BEARER_LENGTH)
    with pytest.raises(CredentialResolutionError, match="^cannot read a valid private Bearer credential$") as info:
        resolve_local_credential(path)
    assert _TOKEN not in str(info.value)


@pytest.mark.parametrize("endpoint", [
    "http://127.0.0.1:8123/mcp", "http://id.example.com/mcp",
    f"https://alice:{_TOKEN}@id.example.com/mcp", f"https://id.example.com/mcp?token={_TOKEN}",
    f"https://id.example.com/mcp#{_TOKEN}", "//id.example.com/mcp",
])
def test_explicit_remote_rejects_unsafe_targets_before_read(tmp_path: Path, endpoint: str) -> None:
    with pytest.raises(CredentialResolutionError, match="^invalid credential endpoint$") as info:
        resolve_remote_credential(endpoint, tmp_path / "not-read")
    assert _TOKEN not in str(info.value)


def test_no_local_fallback_for_remote_and_no_local_secret_for_non_loopback(tmp_path: Path) -> None:
    local = _credential_file(tmp_path / "local")
    with pytest.raises(CredentialResolutionError, match="invalid credential endpoint"):
        resolve_local_credential(local, endpoint="https://id.example.com/mcp")
    with pytest.raises(CredentialResolutionError, match="cannot read"):
        resolve_remote_credential("https://id.example.com/mcp", tmp_path / "unprovisioned-remote")
