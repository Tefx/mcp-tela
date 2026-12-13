"""Pure Bearer syntax, grant lifetime, and session binding rules."""

from __future__ import annotations

from datetime import UTC, datetime
import re

from tela.core.models import ConnectionContext, CredentialRole, VerifiedGrant

MAX_BEARER_LENGTH = 4096
_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*", re.ASCII)
_HEADER = re.compile(r"Bearer +([^ \t]+)[ \t]*", re.ASCII | re.IGNORECASE)


def is_bearer_token(token: str) -> bool:
    """Recognize a bounded RFC 6750 opaque credential, without normalizing it."""
    return len(token) <= MAX_BEARER_LENGTH and _TOKEN.fullmatch(token) is not None


def extract_bearer_from_header_value(value: str) -> str | None:
    """Parse one Authorization value; reject lists and non-ASCII credentials."""
    if len(value) > MAX_BEARER_LENGTH + 32:
        return None
    match = _HEADER.fullmatch(value)
    if match is None or not is_bearer_token(match[1]):
        return None
    return match[1]


def grant_is_active(grant: VerifiedGrant, *, now: datetime, revoked: bool) -> bool:
    """Evaluate independent revocation and the half-open grant lifetime in UTC."""
    if revoked or grant.revoked or now.utcoffset() is None:
        return False
    instant = now.astimezone(UTC)
    expires_at = grant.expires_at.astimezone(UTC)
    not_before = grant.not_before.astimezone(UTC) if grant.not_before is not None else None
    if grant.issued_at is not None:
        if grant.issued_at.utcoffset() is None:
            return False
        issued_at = grant.issued_at.astimezone(UTC)
        if (
            issued_at > expires_at
            or (not_before is not None and issued_at > not_before)
            or instant < issued_at
        ):
            return False
    return instant < expires_at and (not_before is None or not_before <= instant)


def bind_connection(
    grant: VerifiedGrant, *, connection_id: str, now: datetime
) -> ConnectionContext | None:
    """Build the initial context from freshly admitted data-plane grant facts.

    The caller must acquire the grant via Shell verification, including the
    independent revocation check; this function never rebinds an old context.
    """
    if (
        grant.role is not CredentialRole.DATA or grant.profile_id is None
        or not grant_is_active(grant, now=now, revoked=False)
    ):
        return None
    return ConnectionContext(
        connection_id=connection_id,
        profile_id=grant.profile_id,
        connected_at=now.astimezone(UTC).isoformat(),
        grant_id=grant.grant_id,
        grant_digest=grant.grant_digest,
        subject=grant.subject,
        audience=grant.audience,
        grant_expires_at=grant.expires_at.astimezone(UTC),
    )


def session_matches_grant(connection: ConnectionContext, grant: VerifiedGrant) -> bool:
    """Match the full binding, including the original hard expiry; not liveness."""
    expiry = connection.grant_expires_at
    return (
        grant.role is CredentialRole.DATA
        and expiry is not None
        and expiry.astimezone(UTC) == grant.expires_at.astimezone(UTC)
        and connection.grant_id == grant.grant_id
        and connection.grant_digest == grant.grant_digest
        and connection.subject == grant.subject
        and connection.audience == grant.audience
        and connection.profile_id == grant.profile_id
    )
