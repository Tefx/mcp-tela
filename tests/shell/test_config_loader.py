"""Filesystem, YAML and Core admission together at the Shell boundary."""

from __future__ import annotations

from pathlib import Path

import pytest

from tela.shell.config_loader import load_config


@pytest.mark.parametrize("spelling", ["absolute", "tilde", "default"])
def test_load_explicit_profiles_and_expanded_remote_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    config_file = tmp_path / "tela.yaml"
    config_file.write_text("""
version: '0.3.0'
servers:
  remote:
    url: https://example.com/mcp
    headers:
      Authorization: Bearer ${DOWNSTREAM_KEY}
profiles:
  dev:
    capabilities:
      remote: read_only
""", encoding="utf-8")
    monkeypatch.setenv("DOWNSTREAM_KEY", "expanded-value")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    path = {"absolute": config_file, "tilde": Path("~/tela.yaml"), "default": None}[spelling]
    result = load_config(path)
    assert result.is_ok, result.error
    assert result.value is not None
    assert list(result.value.profiles) == ["dev"]
    assert result.value.servers["remote"].headers == {"Authorization": "Bearer expanded-value"}


def test_load_config_unexpandable_home_returns_error() -> None:
    result = load_config(Path("~tela-test-nonexistent-user/tela.yaml"))
    assert result.error is not None
    assert result.error.startswith("CONFIG_PATH_RESOLVE_ERROR:")


def test_default_path_missing_file_is_explicit_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    result = load_config()
    assert result.is_err and result.error is not None
    assert result.error.startswith("CONFIG_FILE_MISSING:")


def test_config_read_error(tmp_path: Path) -> None:
    bad_file = tmp_path / "tela.yaml"
    bad_file.write_bytes(b"\xff")
    result = load_config(bad_file)
    assert result.is_err and result.error is not None
    assert result.error.startswith("CONFIG_FILE_READ_ERROR:")


def test_cli_default_profile_is_retired(tmp_path: Path) -> None:
    config_file = tmp_path / "tela.yaml"
    config_file.write_text("version: 0.3.0\nprofiles: {dev: {}}", encoding="utf-8")
    result = load_config(config_file, default_profile="dev")
    assert result.is_err and result.error is not None
    assert "--default-profile was retired" in result.error


@pytest.mark.parametrize("yaml_body", [
    "", "[some, sequence]", "profiles: [", "auth: {mode: token, secrets: []}",
    "profiles: {dev: {default: true}}", "profiles: {dev: {}, prod: {default: true}}",
    "servers: {p: {command: cmd, nested_gateway: true}}",
    "servers: {p: {command: cmd, headers: {42: invalid}}}",
    "servers: {p: {command: !!binary Y21k}}",
    "servers: &a {loop: *a}",
])
def test_invalid_config_reports_parse_error(tmp_path: Path, yaml_body: str) -> None:
    config_file = tmp_path / "tela.yaml"
    prefix = "" if yaml_body.startswith("[") or not yaml_body else "version: 0.3.0\n"
    config_file.write_text(prefix + yaml_body, encoding="utf-8")
    result = load_config(config_file)
    assert result.is_err and result.value is None and result.error is not None
    assert result.error.startswith("CONFIG_PARSE_ERROR:")


@pytest.mark.parametrize(("yaml_body", "key"), [
    ("version: 0.3.0", "version"),
    ("servers: {dup: {command: one}, 'dup': {command: two}}", "dup"),
    ("profiles: {dev: {capabilities: {fs: none, fs: read_only}}}", "fs"),
    ("servers: {r: {url: 'https://example.com', headers: {X-Key: one, X-Key: two}}}", "X-Key"),
    ("servers: {r: {<<: {url: one, url: two}}}", "url"),
])
def test_duplicate_yaml_keys_are_not_overwritten(
    tmp_path: Path, yaml_body: str, key: str
) -> None:
    config_file = tmp_path / "tela.yaml"
    config_file.write_text("version: 0.3.0\n" + yaml_body, encoding="utf-8")
    result = load_config(config_file)
    assert result.is_err and result.value is None and result.error is not None
    assert "line 2" in result.error
    assert f"duplicate mapping key {key!r}" in result.error


def test_yaml_merges_still_use_yaml_precedence(tmp_path: Path) -> None:
    config_file = tmp_path / "tela.yaml"
    config_file.write_text("""
version: 0.3.0
servers:
  alpha: &defaults {command: cmd, args: [one]}
  beta: {<<: *defaults, args: [two]}
""", encoding="utf-8")
    result = load_config(config_file)
    assert result.is_ok and result.value is not None
    assert result.value.servers["alpha"].args == ["one"]
    assert result.value.servers["beta"].command == "cmd"
    assert result.value.servers["beta"].args == ["two"]
    assert result.value.servers["beta"].name == "beta"


def test_unset_env_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TELA_ADMISSION_MISSING", raising=False)
    config_file = tmp_path / "tela.yaml"
    config_file.write_text("""
version: 0.3.0
servers:
  local:
    command: cmd
    env:
      CONFIG: '${TELA_ADMISSION_MISSING}'
""", encoding="utf-8")
    result = load_config(config_file)
    assert result.is_err and result.error is not None
    assert result.error.startswith("CONFIG_ENV_UNSET:")
    assert "TELA_ADMISSION_MISSING" in result.error
