"""Type-level contract for transient ``/mcp`` admission rejection.

This module defines and validates the frozen external shape. Validation alone
is not replay authority: the transport must bind the response to an attempt at
an authenticated gateway, and the session owner must revalidate replay guards.

Current-slice constraints:
- The contract applies only to ``POST /mcp`` admission rejection.
- This contract is a pre-dispatch signal; HTTP ``503`` alone is insufficient.
- ``gateway_state`` uses the existing readiness vocabulary and remains
  ``"warming"`` for this slice.
- No new public lifecycle state is introduced here.
"""

from __future__ import annotations

import json
from typing import Literal, TypedDict, TypeAlias

from tela.core.errors import ADMISSION_REJECTED_WARMING

# This envelope has five fixed fields and one short human-readable diagnostic.
MAX_WARMING_BODY_BYTES = 4096

TransientAdmissionErrorCode: TypeAlias = Literal["ADMISSION_REJECTED_WARMING"]
TransientAdmissionGatewayState: TypeAlias = Literal["warming"]
RetryAuthorizationBasis: TypeAlias = Literal["gateway_signal"]
RetryExpectation: TypeAlias = Literal["bounded"]


class McpAdmissionRetryContract(TypedDict):
    """Machine-readable retry authorization emitted by the gateway.

    Consumers must derive retry eligibility from these gateway-authored fields,
    not from bridge-local guesswork about whether a transient failure might be
    safe to retry.
    """

    authorized: Literal[True]
    basis: RetryAuthorizationBasis
    expectation: RetryExpectation


class McpAdmissionTransient503(TypedDict):
    """Gateway-authored transient 503 response for not-ready-yet MCP admission.

    Consumers must treat this shape as the retry authority for the current
    slice. HTTP 503 without this contract is insufficient to justify retry.
    This projection does not create a second readiness authority; it reflects
    the gateway runtime lifecycle state already owned by ``GET /status``.
    """

    error: str
    code: TransientAdmissionErrorCode
    transient: Literal[True]
    retry: McpAdmissionRetryContract
    gateway_state: TransientAdmissionGatewayState


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate admission envelope field")
    return obj


def is_warming_admission_body(body: bytes) -> bool:
    """Validate the closed JSON envelope without using prose as authority."""
    if len(body) > MAX_WARMING_BODY_BYTES:
        return False
    try:
        payload = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return False
    if (
        not isinstance(payload, dict)
        or payload.keys() != McpAdmissionTransient503.__required_keys__
    ):
        return False
    error = payload["error"]
    retry = payload["retry"]
    return (
        isinstance(error, str)
        and error.startswith(f"{ADMISSION_REJECTED_WARMING}:")
        and payload["code"] == ADMISSION_REJECTED_WARMING
        and payload["transient"] is True
        and payload["gateway_state"] == "warming"
        and isinstance(retry, dict)
        and retry.keys() == McpAdmissionRetryContract.__required_keys__
        and retry["authorized"] is True
        and retry["basis"] == "gateway_signal"
        and retry["expectation"] == "bounded"
    )
