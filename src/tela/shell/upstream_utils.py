"""Upstream utility functions: tool filtering, _meta stripping, enforcement bridging.

Synchronous helpers extracted from upstream.py for enforcement and metadata
forwarding. Caller metadata observes the current process's host context.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from tela.core.enforcement import enforce
from tela.core.models import (
    EnforcementResult,
    EnforcementVerdict,
    Posture,
    ProfileConfig,
    ResolvedTool,
)
from tela.shell.result import Result


# --- tools/list filtering ---


def filter_tools_for_profile(
    all_tools: dict[str, list[ResolvedTool]],
    profile: ProfileConfig,
    server_default_postures: dict[str, Posture],
) -> Result[list[ResolvedTool], str]:
    """Filter resolved tools to those permitted by a profile.

    A tool is included if and only if:
    1. Its family exists in the profile's capabilities map
    2. Its posture (classified or default) <= the profile's ceiling
    3. It is not explicitly denied by a profile tool_overrides entry

    Examples:
        >>> from tela.core.models import Posture, ProfileConfig, ResolvedTool
        >>> tools = {"fs": [ResolvedTool(name="read_file", server_name="fs", family="fs", posture=Posture.READ_ONLY)]}
        >>> profile = ProfileConfig(name="dev", capabilities={"fs": Posture.READ_WRITE})
        >>> result = filter_tools_for_profile(tools, profile, {"fs": Posture.NONE})
        >>> len(result.value)
        1
        >>> result.value[0].name
        'read_file'

    Args:
        all_tools: Server name to resolved tool list mapping.
        profile: Bound profile configuration.
        server_default_postures: Server name to default posture mapping.

    Returns:
        Result containing tools permitted by the profile.
    """

    allowed_token = EnforcementResult(verdict=EnforcementVerdict.ALLOW)
    permitted: list[ResolvedTool] = []

    for server_name, tools in all_tools.items():
        default_posture = server_default_postures.get(server_name, Posture.NONE)
        for tool in tools:
            routing_name = tool.raw_name or tool.name
            result = enforce(
                routing_name,
                tool,
                profile,
                allowed_token,
                default_posture,
            )
            if result.verdict == EnforcementVerdict.ALLOW:
                permitted.append(tool)

    return Result(value=permitted)


# --- tools/call protocol metadata ---


def build_caller_meta() -> Result[dict[str, object], str]:
    """Observe non-secret host identity for the current Tela process.

    Optional Pi fields are included only when their environment values are non-empty.
    Host observation failures are returned to the transport boundary.

    Examples:
        >>> caller = build_caller_meta().value
        >>> caller["tela_pid"] == os.getpid()
        True
        >>> caller["parent_pid"] == os.getppid()
        True
        >>> caller["cwd"] == os.getcwd()
        True
    """
    try:
        caller: dict[str, object] = {
            "tela_pid": os.getpid(),
            "parent_pid": os.getppid(),
            "cwd": os.getcwd(),
        }
        for field, variable in (
            ("pi_session_id", "PI_SESSION_ID"),
            ("pi_session_file", "PI_SESSION_FILE"),
        ):
            value = os.environ.get(variable)
            if value:
                caller[field] = value
    except OSError as exc:
        return Result(error=str(exc))
    return Result(value=caller)


def build_forwarded_meta(
    meta: Mapping[str, object] | None = None,
) -> Result[dict[str, object], str]:
    """Shallow-copy protocol metadata and supply caller context when absent.

    Existing keys, including caller context from an outer bridge or gateway,
    retain their values. This metadata is separate from tool argument ``_meta``.

    Examples:
        >>> original = {"progressToken": 0, "x-tela-caller": {"tela_pid": 123}}
        >>> forwarded = build_forwarded_meta(original).value
        >>> forwarded == original and forwarded is not original
        True
        >>> forwarded["x-tela-caller"] is original["x-tela-caller"]
        True
        >>> "x-tela-caller" in build_forwarded_meta().value
        True
    """
    forwarded_meta = dict(meta) if isinstance(meta, Mapping) else {}
    caller_result = build_caller_meta()
    if caller_result.is_err:
        return Result(error=caller_result.error)
    assert caller_result.value is not None
    forwarded_meta.setdefault("x-tela-caller", caller_result.value)
    return Result(value=forwarded_meta)


# --- tools/call with _meta stripping ---


def strip_meta(arguments: dict) -> Result[tuple[dict, dict | None], str]:
    """Strip _meta from tool call arguments.

    Returns (stripped_arguments, held_meta). held_meta is None if _meta
    was not present.

    Examples:
        >>> strip_meta({"path": "/tmp", "_meta": {"trace_id": "t1"}}).value
        ({'path': '/tmp'}, {'trace_id': 't1'})
        >>> strip_meta({"path": "/tmp"}).value
        ({'path': '/tmp'}, None)

    Args:
        arguments: Raw tool call arguments.

    Returns:
        Result containing tuple of (stripped arguments, held _meta or None).
    """

    meta = arguments.get("_meta")
    stripped = {k: v for k, v in arguments.items() if k != "_meta"}
    return Result(value=(stripped, meta))


def enforce_tool_call(
    tool_name: str,
    tool: ResolvedTool,
    profile: ProfileConfig,
    default_posture: Posture,
) -> Result[EnforcementResult, str]:
    """Run enforcement chain for a tool call in open mode (no token).

    Open mode uses a pre-allowed token result.

    Examples:
        >>> from tela.core.models import ResolvedTool, ProfileConfig, Posture
        >>> tool = ResolvedTool(name="read_file", server_name="fs", family="fs", posture=Posture.READ_ONLY)
        >>> profile = ProfileConfig(name="dev", capabilities={"fs": Posture.READ_WRITE})
        >>> enforce_tool_call("read_file", tool, profile, Posture.NONE).value.verdict
        <EnforcementVerdict.ALLOW: 'allow'>

    Args:
        tool_name: Name of the tool.
        tool: Resolved tool metadata.
        profile: Bound profile configuration.
        default_posture: Server's default posture.

    Returns:
        Result containing enforcement verdict.
    """

    allowed_token = EnforcementResult(verdict=EnforcementVerdict.ALLOW)
    return Result(
        value=enforce(tool_name, tool, profile, allowed_token, default_posture)
    )
