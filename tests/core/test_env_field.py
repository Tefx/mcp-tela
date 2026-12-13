"""Preserved downstream environment expansion and rejection semantics."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tela.core.config import parse_config
from tela.core.errors import ConfigContractError
from tela.core.models import ServerConfig


@pytest.mark.parametrize("fields", [{}, {"env": {}}])
def test_default_and_explicit_empty_env_match(fields: dict[str, object]) -> None:
    assert ServerConfig(name="fs", command="cmd", **fields).env == {}
    assert parse_config({"version": "0.3.0", "servers": {
        "fs": {"command": "cmd", **fields},
    }}, {}).servers["fs"].env == {}


def test_parse_preserves_distinct_env_per_server() -> None:
    cfg = parse_config({"version": "0.3.0", "servers": {
        "fs": {"command": "cmd1", "env": {"TOKEN": "abc123", "PORT": "8080"}},
        "git": {"command": "cmd2", "env": {"B": "2"}},
    }}, {})
    assert cfg.servers["fs"].env == {"TOKEN": "abc123", "PORT": "8080"}
    assert cfg.servers["git"].env == {"B": "2"}


@pytest.mark.parametrize(("template", "expected"), [
    ("${HOST}", "example.com"), ("$HOST", "example.com"),
    ("https://${HOST}:8080/api", "https://example.com:8080/api"),
    ("${HOST}:${PORT}", "example.com:5432"),
    ("unfinished-${HOST", "unfinished-${HOST"), ("literal-$", "literal-$"),
])
def test_expand_env_templates(template: str, expected: str) -> None:
    config = parse_config({"version": "0.3.0", "servers": {
        "srv": {"command": "cmd", "env": {"VALUE": template, "OTHER": "${PORT}"}},
    }}, {"HOST": "example.com", "PORT": "5432"})
    assert config.servers["srv"].env == {"VALUE": expected, "OTHER": "5432"}


@pytest.mark.parametrize("template", ["${MISSING}", "$MISSING", "${KNOWN}/${MISSING}/${LATER}"])
def test_unresolved_env_reports_first_missing_var(template: str) -> None:
    with pytest.raises(ConfigContractError, match="CONFIG_ENV_UNSET.*MISSING"):
        parse_config({"version": "0.3.0", "servers": {
            "srv": {"command": "cmd", "env": {"KEY": template}},
        }}, {"KNOWN": "valid"})


def test_documented_server_env_with_optional_fields() -> None:
    config = parse_config({"version": "0.3.0", "servers": {
        "fs": {"command": "mcp-filesystem", "args": ["--root", "${ROOT_PATH}"],
               "env": {"LOG_LEVEL": "${LOG_LEVEL}", "PORT": "8080"},
               "family": "filesystem", "default_posture": "read_only"},
    }}, {"ROOT_PATH": "/data", "LOG_LEVEL": "info"})
    server = config.servers["fs"]
    assert server.name == "fs"
    assert server.command == "mcp-filesystem"
    assert server.args == ["--root", "/data"]
    assert server.env == {"LOG_LEVEL": "info", "PORT": "8080"}
    assert server.family == "filesystem"


def test_documented_url_env_and_remote_headers_expand() -> None:
    config = parse_config({"version": "0.3.0", "servers": {
        "remote": {"url": "http://${HOST}:8080/sse", "env": {"AUTH_TOKEN": "${TOKEN}"},
                   "transport": "sse", "headers": {"Authorization": "Bearer ${TOKEN}", "X-Custom": "$TOKEN"}},
    }}, {"HOST": "internal.example.com", "TOKEN": "tok123"})
    remote = config.servers["remote"]
    assert remote.url == "http://internal.example.com:8080/sse"
    assert remote.env == {"AUTH_TOKEN": "tok123"}
    assert remote.headers == {"Authorization": "Bearer tok123", "X-Custom": "tok123"}


@pytest.mark.parametrize("env", [{"PORT": 8080}, {42: "value"}, {"": "value"}])
def test_env_requires_string_values_and_valid_names(env: dict[object, object]) -> None:
    with pytest.raises(ValidationError):
        ServerConfig(name="fs", command="node", env=env)
    with pytest.raises(ConfigContractError, match="CONFIG_PARSE_ERROR.*env"):
        parse_config({"version": "0.3.0", "servers": {
            "fs": {"command": "cmd", "env": env},
        }}, {})
