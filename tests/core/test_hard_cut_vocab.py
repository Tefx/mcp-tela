"""Regression tests for the hard-cut shared vocabulary boundary.

Verifies canonical profile/config vocabulary, fail-closed legacy-alias
rejection, and removal of the old alias-normalization module.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tela.core.models import Posture, ProfileConfig


_LEGACY_TOOLS_KEY = "to" + "ols"


# ==============================================================================
# (1) ProfileConfig rejects the retired legacy keyword argument
# ==============================================================================


class TestProfileConfigRejectsToolsAlias:
    """ProfileConfig must not accept the retired legacy keyword argument."""

    def test_tools_kwarg_rejected(self) -> None:
        """Legacy keyword input must raise because the alias is removed."""
        with pytest.raises((TypeError, ValidationError)):
            ProfileConfig.model_validate(
                {"name": "dev", _LEGACY_TOOLS_KEY: {"fs": Posture.READ_WRITE}}
            )

    def test_tools_property_removed(self) -> None:
        """ProfileConfig must NOT have a `.tools` property."""
        p = ProfileConfig(name="dev", capabilities={"fs": Posture.READ_WRITE})
        with pytest.raises(AttributeError):
            _ = getattr(p, _LEGACY_TOOLS_KEY)

    def test_capabilities_is_canonical(self) -> None:
        """ProfileConfig(capabilities={...}) must work as the canonical field."""
        p = ProfileConfig(name="dev", capabilities={"fs": Posture.READ_WRITE})
        assert p.capabilities["fs"] == Posture.READ_WRITE

    def test_capabilities_default_empty(self) -> None:
        """ProfileConfig with no capabilities must default to empty dict."""
        p = ProfileConfig(name="dev")
        assert p.capabilities == {}


# ==============================================================================
# (2) parse_config rejects the retired legacy profile key in YAML data
# ==============================================================================


class TestParseConfigRejectsToolsKey:
    """parse_config must not accept the retired legacy profile key."""

    def test_parse_config_rejects_tools_key_in_profile(self) -> None:
        """Legacy-key profile data must be rejected instead of normalized."""
        from tela.core.config import parse_config
        from tela.core.errors import ConfigContractError

        raw_config = {
            "version": "0.3.0",
            "profiles": {"dev": {"tools": {"filesystem": "read_only"}}},
        }
        with pytest.raises(ConfigContractError, match=r"profiles\.dev\.tools: Extra inputs"):
            parse_config(raw_config, {})

    def test_parse_config_accepts_capabilities_key(self) -> None:
        """Profile data with `capabilities:` key must still work."""
        from tela.core.config import parse_config

        raw_config = {
            "version": "0.3.0",
            "profiles": {"dev": {"capabilities": {"filesystem": "read_write"}}},
        }
        config = parse_config(raw_config, {})
        assert config.profiles["dev"].capabilities["filesystem"] == Posture.READ_WRITE


# ==============================================================================
# (3) normalize_profile_config_aliases module deleted
# ==============================================================================


class TestProfileAliasesModuleDeleted:
    """The profile_aliases module must no longer exist."""

    def test_import_profile_aliases_raises(self) -> None:
        """Importing tela.core.profile_aliases must raise ImportError."""
        with pytest.raises(ImportError):
            import tela.core.profile_aliases  # type: ignore[import]  # noqa: F401
