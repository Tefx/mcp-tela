"""Regression tests for the transient ``POST /mcp`` readiness contract freeze."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import json

from jsonschema import Draft202012Validator
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.routing import Route
from starlette.testclient import TestClient

from tela.core.models import CredentialRole, VerifiedGrant
from tela.shell.gateway_runtime import get_runtime_status_snapshot, set_runtime_running
from tela.shell.http_auth import BearerAuthMiddleware, GrantVerifier
from tela.shell.mcp_admission_contract import is_warming_admission_body


PROJECT_ROOT = Path(__file__).resolve().parents[2]
INTERFACES_DOC = PROJECT_ROOT / "docs" / "INTERFACES.md"
SURFACE_CONTRACT_DOC = PROJECT_ROOT / "docs" / "CONFIRMED-SURFACE-CONTRACT.md"
TRANSIENT_SCHEMA = (
    PROJECT_ROOT / "contracts" / "mcp_admission_transient_503.schema.json"
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _read_schema() -> dict[str, object]:
    return json.loads(_read(TRANSIENT_SCHEMA))


def test_transient_schema_freezes_required_machine_readable_fields() -> None:
    """Schema must freeze the gateway-authored retry contract fields."""
    schema = _read_schema()
    assert schema["required"] == [
        "error",
        "code",
        "transient",
        "retry",
        "gateway_state",
    ]

    properties = schema["properties"]
    assert isinstance(properties, dict)
    assert properties["code"]["const"] == "ADMISSION_REJECTED_WARMING"
    assert properties["transient"]["const"] is True
    assert properties["gateway_state"]["const"] == "warming"

    retry = properties["retry"]
    assert isinstance(retry, dict)
    retry_properties = retry["properties"]
    assert isinstance(retry_properties, dict)
    assert retry_properties["authorized"]["const"] is True
    assert retry_properties["basis"]["const"] == "gateway_signal"
    assert retry_properties["expectation"]["const"] == "bounded"


def test_interface_contract_explicitly_rejects_client_guesswork() -> None:
    """Interface spec must bind retry authorization to gateway-authored signal."""
    interface_text = _read(INTERFACES_DOC)
    assert "must reject ordinary MCP admission with HTTP\n`503`" in interface_text
    assert (
        "gateway-authored fields `code`, `transient`, and `retry.authorized`"
        in interface_text
    )
    assert (
        "must not** authorize retry from bare\n  client inference over HTTP `503`, connection timing, or prior `/connect`\n  success"
        in interface_text
    )
    assert "`POST /connect` remains registration plumbing only" in interface_text
    assert "`gateway_state` remains `warming`" in interface_text


def test_confirmed_surface_contract_preserves_boundary_and_vocabulary_freeze() -> None:
    """Surface contract must preserve /connect and lifecycle-vocabulary boundaries."""
    surface_text = _read(SURFACE_CONTRACT_DOC)
    assert (
        "`POST /connect` remains connection registration and lifecycle plumbing only."
        in surface_text
    )
    assert (
        "gateway runtime lifecycle plus `GET /status` is the sole readiness authority."
        in surface_text
    )
    assert (
        "Retry authorization must not be inferred from bare client guesswork,"
        in surface_text
    )
    assert (
        "does not add any new public lifecycle label beyond `warming`." in surface_text
    )


def test_authenticated_gateway_warming_producer_matches_schema_and_consumer() -> None:
    async def must_not_dispatch(request: Request) -> None:
        raise AssertionError("warming requests must be rejected before dispatch")

    token = "fixture-data-token"
    now = datetime.now(timezone.utc)
    grant = VerifiedGrant(
        grant_id="data-grant",
        grant_digest=sha256(token.encode()).hexdigest(),
        subject="alice",
        audience="gateway",
        role=CredentialRole.DATA,
        profile_id="work",
        expires_at=now + timedelta(minutes=1),
    )
    verifier = GrantVerifier(
        audience="gateway",
        lookup=lambda digest: grant if digest == grant.grant_digest else None,
        is_revoked=lambda _: False,
        now=lambda: now,
    )
    snapshot = get_runtime_status_snapshot()
    assert snapshot is not None
    set_runtime_running(False)
    try:
        app = Starlette(routes=[Route("/mcp", must_not_dispatch, methods=["POST"])])
        with TestClient(BearerAuthMiddleware(app, verifier=verifier)) as client:
            unauthorized = client.post("/mcp")
            response = client.post("/mcp", headers={"Authorization": f"Bearer {token}"})
    finally:
        set_runtime_running(snapshot.running)

    assert unauthorized.status_code == 401 and not is_warming_admission_body(
        unauthorized.content
    )
    assert response.status_code == 503 and token.encode() not in response.content
    payload = response.json()
    validator = Draft202012Validator(_read_schema())
    validator.validate(payload)
    assert is_warming_admission_body(response.content)
    invalid_payloads = [
        {**payload, "error": "warming"},
        {**payload, "additional": True},
        {**payload, "retry": {**payload["retry"], "additional": True}},
        {**payload, "retry": {**payload["retry"], "authorized": 1}},
        {**payload, "transient": 1},
        {key: value for key, value in payload.items() if key != "code"},
    ]
    for invalid in invalid_payloads:
        assert not validator.is_valid(invalid)
        assert not is_warming_admission_body(json.dumps(invalid).encode())
    assert not is_warming_admission_body(b'{"transient":false,' + response.content[1:])
    assert not is_warming_admission_body(response.content + b" " * 4096)
