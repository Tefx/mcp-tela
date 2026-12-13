"""Pure admission of Tela configuration from decoded data and supplied env."""

from __future__ import annotations

import re
from typing import Mapping
from urllib.parse import urlsplit

from pydantic import ValidationError

from tela.core.errors import CONFIG_ENV_UNSET, CONFIG_PARSE_ERROR, ConfigContractError
from tela.core.models import ServerConfig, TelaConfig


_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")


def expand_env_vars(value: str, env_vars: Mapping[str, str]) -> str:
    """Expand `$VAR` and `${VAR}` once, rejecting unset variables."""

    result: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char != "$":
            result.append(char)
            index += 1
            continue

        start = index + 1
        if start < len(value) and value[start] == "{":
            end = value.find("}", start + 1)
            if end == -1:
                result.append(char)
                index += 1
                continue
            var_name = value[start + 1 : end]
            index = end + 1
        else:
            end = start
            while end < len(value) and (value[end].isalnum() or value[end] == "_"):
                end += 1
            if end == start:
                result.append(char)
                index += 1
                continue
            var_name = value[start:end]
            index = end

        replacement = env_vars.get(var_name)
        if replacement is None:
            raise ConfigContractError(
                CONFIG_ENV_UNSET, f"Environment variable {var_name!r} is not set."
            )
        result.append(replacement)

    return "".join(result)


def _expand_env_in_object(value: object, env_vars: Mapping[str, str]) -> object:
    if isinstance(value, str):
        return expand_env_vars(value, env_vars)
    if isinstance(value, list):
        return [_expand_env_in_object(item, env_vars) for item in value]
    if isinstance(value, dict):
        return {key: _expand_env_in_object(item, env_vars) for key, item in value.items()}
    if value is None or isinstance(value, (bool, int, float)):
        return value
    raise ConfigContractError(CONFIG_PARSE_ERROR, "Unsupported configuration value type.")


def parse_config(raw: object, env_vars: Mapping[str, str]) -> TelaConfig:
    """Admit a versioned mapping; only mapping keys can supply identities."""
    if not isinstance(raw, Mapping):
        raise ConfigContractError(CONFIG_PARSE_ERROR, "Configuration must be a mapping.")
    if "version" not in raw:
        raise ConfigContractError(CONFIG_PARSE_ERROR, "The version field is required.")

    try:
        data = {
            key: value if key == "version" else _expand_env_in_object(value, env_vars)
            for key, value in raw.items()
        }
        for section in ("servers", "profiles"):
            entries = data.get(section)
            if not isinstance(entries, dict):
                continue  # The model reports invalid collection shapes.
            for name, entry in entries.items():
                if not isinstance(entry, dict):
                    continue
                if "name" in entry or "id" in entry:
                    raise ConfigContractError(
                        CONFIG_PARSE_ERROR,
                        f"{section}: inline name/id is not allowed; use the mapping key.",
                    )
                entry["name"] = name  # The expanded tree doesn't alias the input.
        config = TelaConfig.model_validate(data)
    except RecursionError:
        raise ConfigContractError(
            CONFIG_PARSE_ERROR, "Configuration is cyclic or nested too deeply."
        ) from None
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors(include_input=False, include_context=False)
        )
        raise ConfigContractError(CONFIG_PARSE_ERROR, details) from None

    errors = validate_config(config)
    if errors:
        raise errors[0]
    return config


def _is_remote_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        return (
            url.scheme in {"http", "https"}
            and bool(url.hostname)
            and not any(ch.isspace() for ch in value)
            and url.username is None
            and url.port != 0
        )
    except ValueError:
        return False


def _validate_transport(server: ServerConfig) -> ConfigContractError | None:
    name = server.name
    if server.command is None and server.url is None:
        return ConfigContractError(
            "SERVER_MISSING_TRANSPORT", f"Server {name!r} must define command or url."
        )
    if server.command is not None:
        if server.url is not None:
            return ConfigContractError(
                "SERVER_AMBIGUOUS_TRANSPORT",
                f"Server {name!r} must define command or url, not both.",
            )
        if server.headers:
            return ConfigContractError(
                "SERVER_HEADERS_WITH_STDIO",
                f"Server {name!r}: headers require a URL transport.",
            )
        if server.transport is not None:
            return ConfigContractError(
                "SERVER_REMOTE_TRANSPORT_WITH_STDIO",
                f"Server {name!r}: HTTP/SSE requires a URL.",
            )
    elif server.url is not None:
        if not _is_remote_url(server.url):
            return ConfigContractError(
                "SERVER_INVALID_URL",
                f"Server {name!r}: expected an HTTP(S) URL without userinfo.",
            )
        if server.args:
            return ConfigContractError(
                "SERVER_ARGS_WITH_URL",
                f"Server {name!r}: args require a command transport.",
            )
    return None


def validate_config(config: TelaConfig) -> list[ConfigContractError]:
    """Check static references and constraints without downstream inventory."""
    errors: list[ConfigContractError] = []
    for name, server in config.servers.items():
        if server.name != name:
            errors.append(ConfigContractError(
                CONFIG_PARSE_ERROR, f"Server {name!r} has inconsistent identity."
            ))
        transport_error = _validate_transport(server)
        if transport_error is not None:
            errors.append(transport_error)
        if (
            any("\x00" in arg for arg in server.args)
            or any("=" in key or "\x00" in value for key, value in server.env.items())
        ):
            errors.append(ConfigContractError(
                CONFIG_PARSE_ERROR, f"Server {name!r} has invalid arguments or environment."
            ))
        headers = server.headers
        if len({key.lower() for key in headers}) != len(headers) or any(
            _HEADER_NAME.fullmatch(key) is None
            or value != value.strip(" \t")
            or any(ch != "\t" and not 32 <= ord(ch) <= 126 for ch in value)
            for key, value in headers.items()
        ):
            errors.append(ConfigContractError(
                "SERVER_INVALID_HEADERS", f"Server {name!r} has invalid or duplicate HTTP headers."
            ))
    for name, profile in config.profiles.items():
        if profile.name != name:
            errors.append(ConfigContractError(
                CONFIG_PARSE_ERROR, f"Profile {name!r} has inconsistent identity."
            ))
        for provider in profile.tool_overrides:
            if provider not in config.servers:
                errors.append(ConfigContractError(
                    "CONFIG_UNKNOWN_PROVIDER",
                    f"Profile {name!r} refers to unknown provider {provider!r}.",
                ))
    return errors
