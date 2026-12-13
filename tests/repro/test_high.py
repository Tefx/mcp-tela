"""Black-box repro tests for retained high-severity findings H1-H3."""

from __future__ import annotations

import asyncio

import pytest

from tela.core.models import (
    AuditLevel,
    EnforcementVerdict,
)


# H1 ledger: the 0.3 contract retires decorator enforcement and the identity-
# lambda source scan. Keep behavioral checks for real admission and policy
# preconditions; run the same tests under ordinary and optimized Python.


class TestH1ExplicitPreconditions:
    def test_empty_provider_identity_is_rejected(self) -> None:
        from tela.core.family import resolve_tools
        from tela.core.models import ServerConfig

        server = ServerConfig(name="fs", command="cmd")
        inventory = [{"name": "read", "inputSchema": {"type": "object"}}]
        assert len(resolve_tools("fs", server, inventory)) == 1
        with pytest.raises(ValueError, match="provider id must be a non-empty identifier"):
            resolve_tools("", server, inventory)

    def test_explicit_none_cannot_inherit_an_allowing_default(self) -> None:
        from tela.core.enforcement import check_posture
        from tela.core.models import Posture

        default = Posture.READ_ONLY
        ceiling = Posture.READ_WRITE
        assert check_posture(None, ceiling, default).verdict is EnforcementVerdict.ALLOW
        assert check_posture(Posture.NONE, ceiling, default).verdict is EnforcementVerdict.DENY


# --- H2: Concurrent audit writes ---


class TestH2ConcurrentAuditWrites:
    """H2: Concurrent audit writes must be safe."""

    def test_concurrent_audit_writes_no_data_loss(self, tmp_path) -> None:
        from tela.shell.audit import (
            audit_close,
            audit_init,
            audit_write,
            clear_audit_entries,
            get_audit_entries,
        )
        from tela.core.models import AuditConfig, AuditEntry

        async def write_many(output):
            assert (await audit_init(AuditConfig(output=str(output)))).is_ok
            tasks = []
            for i in range(50):
                entry = AuditEntry(
                    timestamp=f"2026-01-01T00:00:{i:02d}Z",
                    level=AuditLevel.L1,
                    connection_id=f"c{i}",
                    profile_id="dev",
                    tool_name=f"tool_{i}",
                    server_name="s1",
                    verdict=EnforcementVerdict.ALLOW,
                )
                tasks.append(audit_write(entry))
            try:
                assert all(result.is_ok for result in await asyncio.gather(*tasks))
            finally:
                await audit_close()

        # A contended writer must not remain bound to the previous gateway loop.
        for epoch in (1, 2):
            clear_audit_entries()
            output = tmp_path / f"{epoch}.jsonl"
            asyncio.run(write_many(output))
            entries_result = get_audit_entries()
            assert entries_result.is_ok and entries_result.value is not None
            assert len(entries_result.value) == 50
            assert output.read_text().splitlines() == [
                entry.model_dump_json() for entry in entries_result.value
            ]


# --- H3: No NotImplementedError stubs ---


class TestH3NoStubs:
    """H3: All former stubs must be implemented (no raise NotImplementedError)."""

    def test_no_raise_not_implemented_in_shell(self) -> None:
        from pathlib import Path

        shell_dir = Path("src/tela/shell")
        for py_file in shell_dir.glob("*.py"):
            source = py_file.read_text()
            lines = source.split("\n")
            for i, line in enumerate(lines):
                stripped = line.strip()
                if stripped.startswith("raise NotImplementedError"):
                    pytest.fail(
                        f"{py_file.name}:{i + 1} has NotImplementedError stub: {stripped}"
                    )


# H4: HMAC signing is retired. Known and unknown Bearers and hard expiry
# are exercised at the grant boundary in tests/shell/test_http_auth.py.
