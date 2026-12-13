"""Idle policy for every MCP session, including those opened by tela connect."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ReaperPolicyConfig(BaseModel):
    """Zero TTL disables idle reaping, not orphan cleanup or grant expiry."""

    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, revalidate_instances="always"
    )

    sweep_interval_seconds: float = Field(default=30.0, ge=0.0)
    native_idle_ttl_seconds: float = Field(default=0.0, ge=0.0)
