"""Check the delivered Tela contracts against their shipped producers and consumers."""

import ast
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
import re

import pytest
import yaml
from jsonschema import Draft202012Validator
from starlette.applications import Starlette
from starlette.testclient import TestClient

from tela.core import errors
from tela.core.models import CredentialRole, ServerConfig, TelaConfig, VerifiedGrant
from tela.shell import downstream, gateway_runtime as runtime
from tela.shell.http_auth import BearerAuthMiddleware, GrantVerifier
from tela.shell.mcp_admission_contract import (
    MAX_WARMING_BODY_BYTES,
    is_warming_admission_body,
)

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / "contracts"
WARMING_SCHEMA = "mcp_admission_transient_503.schema.json"


def test_only_current_contract_schemas_ship() -> None:
    assert {path.name for path in CONTRACTS.glob("*.schema.json")} == {WARMING_SCHEMA}


def _shipped_error_codes() -> set[str]:
    # Core declares stable classifications. The old token and nested-gateway
    # constants have no 0.3 producer; the token entries only survive in an
    # audit allowlist. Keep the supported HTTP mappings and DOWNSTREAM_ERROR
    # (reserved by Core for gateway-owned protocol failures).
    codes = {
        name for name, value in vars(errors).items() if name.isupper() and name == value
    } - {"TOKEN_INVALID", "TOKEN_EXPIRED", "NESTED_TELA_PREFIX_REQUIRED"}
    prefix = re.compile(r"([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+):")
    for path in (ROOT / "src" / "tela").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            match node:
                case ast.Call(
                    func=ast.Name(id="ConfigContractError"),
                    args=[ast.Constant(value=str(code)), *_],
                ):
                    codes.add(code)
                case ast.Constant(value=str(text)) if diagnostic := prefix.match(text):
                    codes.add(
                        diagnostic[1]
                    )  # Tela-authored Result/CLI/HTTP diagnostics.
                case ast.Constant(value=str(text)) if (
                    path.name == "connect_bridge.py" and text.startswith("MCP_")
                ) or text in {
                    "BRIDGE_RECOVERY_EXHAUSTED",
                    "STARTUP_CONVERGENCE_FAILED",
                    "UNCLASSIFIED_FAILURE",
                }:
                    codes.add(text)  # Bare structured codes and diagnostic fallbacks.
    return codes


def test_error_catalog_matches_shipped_tela_codes() -> None:
    catalog = yaml.safe_load((CONTRACTS / "errors.yaml").read_text(encoding="utf-8"))
    assert set(catalog) == {"errors"}
    entries = catalog["errors"]
    assert set(entries) == _shipped_error_codes()
    ids = set()
    for entry in entries.values():
        assert set(entry) == {"code", "description"}
        code = entry["code"]
        assert type(code) is int
        assert 200 <= code <= 299 or code >= 500
        assert code not in ids
        ids.add(code)
        assert isinstance(entry["description"], str) and entry["description"].strip()


@pytest.fixture(scope="module")
def warming_validator() -> Draft202012Validator:
    schema = json.loads((CONTRACTS / WARMING_SCHEMA).read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


@pytest.fixture(scope="module")
def warming_body() -> bytes:
    token = "fixture-data-token"
    now = datetime(2026, 1, 1, tzinfo=UTC)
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
        with TestClient(BearerAuthMiddleware(Starlette(), verifier=verifier)) as client:
            response = client.post("/mcp", headers={"Authorization": f"Bearer {token}"})
    finally:
        runtime.fence_runtime_admission()
        downstream.begin_downstream_startup_tracking(set())
        runtime.set_runtime_config(None)
    assert response.status_code == 503
    return response.content


def test_warming_schema_accepts_gateway_response(
    warming_validator: Draft202012Validator, warming_body: bytes
) -> None:
    warming_validator.validate(json.loads(warming_body))
    assert is_warming_admission_body(warming_body)


@pytest.mark.parametrize(
    "path",
    [(key,) for key in ("error", "code", "transient", "retry", "gateway_state")]
    + [("retry", key) for key in ("authorized", "basis", "expectation")],
)
def test_warming_schema_rejects_missing_fields(
    warming_validator: Draft202012Validator, warming_body: bytes, path: tuple[str, ...]
) -> None:
    payload = json.loads(warming_body)
    target = payload if len(path) == 1 else payload[path[0]]
    del target[path[-1]]
    assert not warming_validator.is_valid(payload)
    assert not is_warming_admission_body(json.dumps(payload).encode())


@pytest.mark.parametrize(
    "path, value",
    [
        ((), []),
        ((), None),
        (("error",), "gateway not ready"),
        (("error",), 42),
        (("code",), "GATEWAY_NOT_STARTED"),
        (("transient",), False),
        (("transient",), 1),
        (("gateway_state",), "degraded"),
        (("retry",), []),
        (("retry", "authorized"), False),
        (("retry", "authorized"), 1),
        (("retry", "basis"), "client_guess"),
        (("retry", "expectation"), "unbounded"),
        (("extra",), True),
        (("retry", "extra"), True),
    ],
)
def test_warming_schema_rejects_invalid_fields(
    warming_validator: Draft202012Validator,
    warming_body: bytes,
    path: tuple[str, ...],
    value: object,
) -> None:
    payload = json.loads(warming_body)
    if not path:
        payload = value
    else:
        target = payload if len(path) == 1 else payload[path[0]]
        target[path[-1]] = value
    assert not warming_validator.is_valid(payload)
    assert not is_warming_admission_body(json.dumps(payload).encode())


def test_runtime_checks_wire_constraints_before_using_schema_shape(
    warming_body: bytes,
) -> None:
    # JSON Schema validates decoded values, not the original wire encoding.
    at_limit = warming_body.ljust(MAX_WARMING_BODY_BYTES)
    assert is_warming_admission_body(at_limit)
    for body in (
        at_limit + b" ",
        warming_body[:-1],
        warming_body.replace(b"gateway not ready", b"\xff"),
        b'{"transient":false,' + warming_body[1:],
        warming_body.replace(
            b'"authorized": true', b'"authorized": false, "authorized": true'
        ),
    ):
        assert not is_warming_admission_body(body)
