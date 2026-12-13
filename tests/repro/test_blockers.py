"""Retained CLI, on-disk audit, and config-identity regressions.

Atomic rollback replaces legacy mutable-registrar snapshot/restore; see the
real calls in ``tests/integration/test_end_to_end.py`` and ``test_reload.py``.
"""

from __future__ import annotations

import asyncio
import json
from hashlib import sha256

import pytest

from tela.cli import main
from tela.core.config import parse_config
from tela.core.errors import ConfigContractError
from tela.core.models import (
    AuditConfig,
    AuditLevel,
    ConnectionContext,
    EnforcementResult,
)
from tela.shell import audit, lockfile


@pytest.mark.parametrize(
    "command",
    (
        "serve",
        "connect",
        "status",
        "profiles",
        "connections",
        "audit",
        "doctor",
        "stop",
    ),
)
def test_public_command_is_registered(command, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main([command, "--help"])
    assert exit_info.value.code == 0
    assert f"usage: tela {command}" in capsys.readouterr().out


def test_no_command_prints_help(capsys):
    assert main([]) == 1
    assert "usage: tela" in capsys.readouterr().out


def test_passive_status_and_online_absence_are_distinct(tmp_path, monkeypatch, capsys):
    discovery = tmp_path / ".tela/gateway.lock"
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", discovery)
    credential = tmp_path / "operator"
    credential.write_text("offline-operator\n")
    credential.chmod(0o600)
    assert main(["status", "--json"]) == 0
    passive = json.loads(capsys.readouterr().out)
    assert passive["shared_runtime"]["state"] == "absent"
    for command in ("connections", "audit"):
        assert main([command, "--credential-file", str(credential), "--json"]) == 1
        output = capsys.readouterr()
        assert not output.out
        assert "NO_RUNNING_SERVER" in output.err
    assert not discovery.parent.exists()


@pytest.mark.parametrize("configured", ["absolute", "tilde"])
@pytest.mark.parametrize("level", [AuditLevel.L1, AuditLevel.L2])
def test_audit_config_reaches_disk_at_requested_level(
    tmp_path, monkeypatch, configured, level
):
    monkeypatch.setenv("HOME", str(tmp_path))
    output = tmp_path / "audit.jsonl"
    config = AuditConfig(
        level=level, output=str(output) if configured == "absolute" else "~/audit.jsonl"
    )

    async def run():
        assert (await audit.audit_init(config)).is_ok
        try:
            built = audit.build_audit_entry(
                config.level,
                ConnectionContext(
                    connection_id="c1", profile_id="dev", connected_at=""
                ),
                "test_tool",
                "local",
                EnforcementResult(verdict="allow"),
                arguments={"key": "val"},
            )
            assert built.value is not None, built.error
            assert (await audit.audit_write(built.value)).is_ok
            persisted = json.loads(output.read_text())
            assert persisted["tool_name"] == "test_tool"
            assert persisted["profile_id"] == "dev"
            assert persisted.get("param_hash") == (
                "sha256:" + sha256(b'{"key":"val"}').hexdigest()
                if level is AuditLevel.L2
                else None
            )
        finally:
            await audit.audit_close()
            audit.clear_audit_entries()

    asyncio.run(run())


@pytest.mark.parametrize("section", ["servers", "profiles"])
def test_config_keys_own_identity_and_reject_inline_names(section):
    raw = {
        "version": "0.3.0",
        "servers": {"fs": {"command": "node"}},
        "profiles": {"dev": {}},
    }
    loaded = parse_config(raw, {})
    assert loaded.servers["fs"].name == "fs"
    assert loaded.profiles["dev"].name == "dev"
    entry = next(iter(raw[section].values()))
    entry["name"] = "competing-name"
    with pytest.raises(ConfigContractError, match="name"):
        parse_config(raw, {})
