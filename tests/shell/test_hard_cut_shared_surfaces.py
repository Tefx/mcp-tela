"""The grant, connection and persisted audit agree on canonical profile identity.

The old TokenInitBinding, bridge registration response, built-in profile tool
and default-profile fields have no successor on their retired wire surfaces.
"""

from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest
from pydantic import ValidationError

from tela.core.bearer import bind_connection
from tela.core.models import ConnectionContext, EnforcementResult, VerifiedGrant
from tela.shell.audit import CallAuditEntry, build_audit_entry


def test_verified_profile_survives_connection_and_audit_serialization():
    now = datetime.now(UTC)
    grant = VerifiedGrant(
        grant_id="grant",
        grant_digest=sha256(b"fixture-credential").hexdigest(),
        subject="alice",
        audience="gateway",
        role="data",
        profile_id="dev",
        expires_at=now + timedelta(minutes=1),
    )
    connection = bind_connection(grant, connection_id="test-c1", now=now)
    assert connection is not None
    entry = build_audit_entry(
        "L1", connection, "ping", "local", EnforcementResult(verdict="allow")
    ).value
    assert entry is not None
    assert (
        ConnectionContext.model_validate_json(connection.model_dump_json()).profile_id
        == "dev"
    )
    assert (
        CallAuditEntry.model_validate_json(entry.model_dump_json()).profile_id == "dev"
    )
    for model, payload in (
        (ConnectionContext, connection.model_dump()),
        (CallAuditEntry, entry.model_dump()),
    ):
        with pytest.raises(ValidationError, match="profile"):
            model.model_validate({**payload, "profile_name": "legacy"})
        del payload["profile_id"]
        with pytest.raises(ValidationError, match="profile_id"):
            model.model_validate(payload)
