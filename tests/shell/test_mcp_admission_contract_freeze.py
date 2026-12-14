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

from tela.core.models import CredentialRole, ServerConfig, TelaConfig, VerifiedGrant
from tela.shell import downstream, gateway_runtime as runtime
from tela.shell.http_auth import BearerAuthMiddleware, GrantVerifier
from tela.shell.mcp_admission_contract import is_warming_admission_body


PROJECT_ROOT = Path(__file__).resolve().parents[2]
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
    config = TelaConfig(servers={"srv": ServerConfig(name="srv", command="unused")})
    downstream.begin_downstream_startup_tracking(set(config.servers))
    try:
        runtime.publish_runtime_startup(config, started_at=1.0)
        app = Starlette(routes=[Route("/mcp", must_not_dispatch, methods=["POST"])])
        with TestClient(BearerAuthMiddleware(app, verifier=verifier)) as client:
            unauthorized = client.post("/mcp")
            response = client.post("/mcp", headers={"Authorization": f"Bearer {token}"})
    finally:
        runtime.fence_runtime_admission()
        downstream.begin_downstream_startup_tracking(set())
        runtime.set_runtime_config(None)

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
