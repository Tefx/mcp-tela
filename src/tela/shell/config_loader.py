"""Read local YAML and delegate runtime configuration admission to Core."""

from __future__ import annotations

import os
from pathlib import Path

import yaml
from yaml.constructor import ConstructorError
from yaml.error import MarkedYAMLError
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from tela.core.config import parse_config
from tela.core.errors import CONFIG_FILE_MISSING, CONFIG_PARSE_ERROR, ConfigContractError
from tela.core.models import TelaConfig
from tela.shell import result


class _ConfigLoader(yaml.SafeLoader):
    def construct_document(self, node: Node) -> object:
        # Check written keys before PyYAML flattens merge keys or builds dicts.
        # A YAML alias can revisit the same node, including recursively.
        pending = [node]
        visited: set[Node] = set()
        while pending:
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            if isinstance(current, SequenceNode):
                pending.extend(current.value)
            elif isinstance(current, MappingNode):
                keys: set[tuple[str, str]] = set()
                for key, value in current.value:
                    if not isinstance(key, ScalarNode) or key.tag not in {
                        "tag:yaml.org,2002:str", "tag:yaml.org,2002:merge",
                    }:
                        raise ConstructorError(
                            problem="configuration mapping keys must be strings",
                            problem_mark=key.start_mark,
                        )
                    identity = (key.tag, key.value)
                    if identity in keys:
                        raise ConstructorError(
                            problem=f"duplicate mapping key {key.value!r}",
                            problem_mark=key.start_mark,
                        )
                    keys.add(identity)
                    pending.append(value)
        return super().construct_document(node)


def load_config(
    path: Path | None = None, default_profile: str | None = None
) -> result.Result[TelaConfig, str]:
    """Load a config or report a file, decoding or Core admission error.

    The retiring CLI callers still pass the keyword; no default is accepted.
    """
    if default_profile is not None:
        return result.Result(error=f"{CONFIG_PARSE_ERROR}: --default-profile was retired.")
    try:
        config_path = path.expanduser() if path is not None else Path("tela.yaml")
    except (OSError, RuntimeError) as exc:
        return result.Result(error=f"CONFIG_PATH_RESOLVE_ERROR: {exc}")

    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return result.Result(
            error=f"{CONFIG_FILE_MISSING}: configuration file not found at {config_path}"
        )
    except (OSError, UnicodeError) as exc:
        return result.Result(error=f"CONFIG_FILE_READ_ERROR: {exc}")

    try:
        loaded = yaml.load(raw_text, Loader=_ConfigLoader)
    except MarkedYAMLError as exc:
        mark = exc.problem_mark
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        return result.Result(error=f"{CONFIG_PARSE_ERROR}: invalid YAML{location}: {exc.problem}")
    except (yaml.YAMLError, RecursionError) as exc:
        return result.Result(error=f"{CONFIG_PARSE_ERROR}: invalid YAML: {exc}")

    try:
        return result.Result(value=parse_config(loaded, os.environ))
    except ConfigContractError as exc:
        return result.Result(error=str(exc))
