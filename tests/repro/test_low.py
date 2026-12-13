"""Black-box repro tests for low-severity findings L1-L21."""

from __future__ import annotations

from pathlib import Path


# --- L1: CLI no direct gateway import ---


class TestL1CliNoDirectGatewayImport:
    """L1: cli.py should not import gateway internals directly."""

    def test_cli_no_direct_gateway_state_import(self) -> None:
        """CLI orchestration must not import private gateway state."""
        source = Path("src/tela/cli.py").read_text()
        # Should not import private state like _registry, _connections, etc.
        forbidden = ["_registry", "_connections", "_audit_entries"]
        for item in forbidden:
            assert item not in source, f"cli.py imports internal {item}"


# L5: tests/core/test_core_purity.py checks imports and ambient effects
# without treating pure urllib.parse as network I/O.


# --- L11: __init__.py exists ---


class TestL11InitPy:
    """L11: All packages must have __init__.py."""

    def test_all_packages_have_init(self) -> None:
        src = Path("src/tela")
        for d in src.rglob("*"):
            if d.is_dir() and any(d.glob("*.py")):
                if d.name == "__pycache__":
                    continue
                init = d / "__init__.py"
                assert init.exists(), f"Missing __init__.py in {d}"


# --- L13: TelaError used ---


class TestL13TelaErrorUsed:
    """L13: TelaError model must be importable and usable."""

    def test_tela_error_importable(self) -> None:
        from tela.core.models import TelaError

        err = TelaError(code="TEST_ERR", message="something broke")
        assert err.code == "TEST_ERR"
        assert err.details is None

    def test_tela_error_with_details(self) -> None:
        from tela.core.models import TelaError

        err = TelaError(
            code="TEST_ERR", message="something broke", details={"key": "val"}
        )
        assert err.details == {"key": "val"}


# --- L17: Digest is SHA-256 ---


class TestL17DigestSHA256:
    """L17: L2 audit records hash the canonical argument payload."""

    # Reload change detection is exercised behaviorally in test_reload.py.
    def test_audit_param_hash_is_sha256(self) -> None:
        from hashlib import sha256

        from tela.core.models import (
            AuditLevel, ConnectionContext, EnforcementResult, EnforcementVerdict,
        )
        from tela.shell.audit import build_audit_entry

        connection = ConnectionContext(
            connection_id="c1", profile_id="dev", connected_at="2026-01-01T00:00:00Z",
        )
        result = build_audit_entry(
            AuditLevel.L2, connection, "read", "files",
            EnforcementResult(verdict=EnforcementVerdict.ALLOW),
            arguments={"key": "value"},
        )
        assert result.is_ok and result.value is not None
        assert result.value.param_hash == "sha256:" + sha256(b'{"key":"value"}').hexdigest()


# --- L18: License exists ---


class TestL18LicenseExists:
    """L18: Repository must have a LICENSE file."""

    def test_license_file_exists(self) -> None:
        # Check common locations
        assert any(
            Path(p).exists()
            for p in ["LICENSE", "LICENSE.md", "LICENSE.txt", "LICENCE"]
        ), "No LICENSE file found in repository root"


# --- L19: No source-text tests ---


class TestL19NoSourceTextTests:
    """L19: test_models.py must not use source-text matching."""

    def test_no_read_text_in_test_models(self) -> None:
        source = Path("tests/core/test_models.py").read_text()
        assert "read_text" not in source
        assert "models_path" not in source


# L20: The implicit builtin profile catalog is retired. Explicit-profile
# admission is exercised in tests/core/test_config.py and test_models.py.
# L21: The old decorator/helper witness is ported to a startup config test
# using both expansion forms in tests/core/test_models.py.
