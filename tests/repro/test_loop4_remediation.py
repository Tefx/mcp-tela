"""The on-demand operator profile view stays passive and config-owned.

Gateway instruction concatenation and source/evidence-marker witnesses are
retired. Documentation parity now belongs to the 0.3 contract gate.
"""

import json

from tela.cli import main
from tela.shell import lockfile


def test_profiles_config_lists_mapping_owned_profiles_without_discovery(
    tmp_path, monkeypatch, capsys
):
    config = tmp_path / "tela.yaml"
    config.write_text(
        "version: 0.3.0\nprofiles:\n  developer:\n    capabilities:\n      storage: read_only\n"
    )
    discovery = tmp_path / ".tela/gateway.lock"
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", discovery)
    assert main(["profiles", "--config", str(config), "--json"]) == 0
    profiles = json.loads(capsys.readouterr().out)
    assert set(profiles) == {"developer"}
    assert profiles["developer"] == {
        "name": "developer",
        "capabilities": {"storage": "read_only"},
        "tool_overrides": {},
    }
    assert not discovery.parent.exists()
