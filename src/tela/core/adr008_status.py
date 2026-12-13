"""Pure ADR-008 status classification helpers."""

from __future__ import annotations

ADR008_RUNTIME_STATES = frozenset(
    {"absent", "degraded", "ready", "stale", "starting", "unknown"}
)
ADR008_PROBED_STATES = frozenset(
    {
        "config_mismatch",
        "concurrent_startup_follower",
        "degraded",
        "discoverable",
        "ready",
        "starting",
        "warming",
    }
)
ADR008_RECOVERABILITY_STATES = frozenset(
    {"not_recoverable", "recoverable", "unknown"}
)


def classify_shared_runtime_state(
    lockfile_present: bool,
    lockfile_stale: bool,
    probed_state: str | None,
    startup_in_progress: bool = False,
) -> str:
    """Classify ADR-008 shared runtime state.

    Args:
        lockfile_present: Whether discovery lockfile data exists.
        lockfile_stale: Whether the discovery PID is no longer live.
        probed_state: Optional runtime state observed from ``GET /status``.
        startup_in_progress: Whether startup is explicitly in progress.

    Returns:
        Normalized ADR-008 runtime state.

    Examples:
        >>> classify_shared_runtime_state(False, False, None)
        'absent'
        >>> classify_shared_runtime_state(True, False, 'warming')
        'starting'
        >>> classify_shared_runtime_state(True, False, 'config_mismatch')
        'degraded'
    """

    if not isinstance(lockfile_present, bool):
        raise TypeError("lockfile_present must be a bool")
    if not isinstance(lockfile_stale, bool):
        raise TypeError("lockfile_stale must be a bool")
    if probed_state is not None and not isinstance(probed_state, str):
        raise TypeError("probed_state must be a str or None")
    if not isinstance(startup_in_progress, bool):
        raise TypeError("startup_in_progress must be a bool")

    if startup_in_progress:
        return "starting"
    if not lockfile_present:
        return "absent"
    if lockfile_stale:
        return "stale"
    if probed_state == "ready":
        return "ready"
    if probed_state == "degraded":
        return "degraded"
    starting_states = {
        "warming",
        "starting",
        "discoverable",
        "concurrent_startup_follower",
    }
    if probed_state in starting_states:
        return "starting"
    if probed_state == "config_mismatch":
        return "degraded"
    return "unknown"


def classify_status_recoverability(
    runtime_state: str,
    last_error: str | None,
    recovery_command_available: bool,
) -> str:
    """Classify ADR-008 runtime recoverability.

    Args:
        runtime_state: Normalized ADR-008 runtime state.
        last_error: Last observed diagnostic error, if any.
        recovery_command_available: Whether explicit recovery can be invoked.

    Returns:
        ADR-008 recoverability state.

    Examples:
        >>> classify_status_recoverability('ready', None, True)
        'not_recoverable'
        >>> classify_status_recoverability('absent', 'missing', True)
        'recoverable'
    """

    if not isinstance(runtime_state, str) or runtime_state not in ADR008_RUNTIME_STATES:
        raise ValueError("runtime_state must be a recognized ADR-008 runtime state")
    if last_error is not None and not isinstance(last_error, str):
        raise TypeError("last_error must be a str or None")
    if not isinstance(recovery_command_available, bool):
        raise TypeError("recovery_command_available must be a bool")

    if runtime_state == "ready":
        return "not_recoverable"
    if runtime_state == "starting":
        return "unknown"
    if runtime_state in {"degraded", "stale", "absent"}:
        return "recoverable" if recovery_command_available else "not_recoverable"
    return "unknown"


def make_status_recommendation(runtime_state: str, recoverability_state: str) -> str:
    """Build ADR-008 human recovery guidance.

    Args:
        runtime_state: Normalized ADR-008 runtime state.
        recoverability_state: ADR-008 recoverability state.

    Returns:
        Human-readable next action.

    Examples:
        >>> make_status_recommendation('ready', 'not_recoverable')
        'Runtime is ready; no recovery action is needed.'
        >>> 'tela status --probe' in make_status_recommendation('unknown', 'unknown')
        True
    """

    if not isinstance(runtime_state, str) or runtime_state not in ADR008_RUNTIME_STATES:
        raise ValueError("runtime_state must be a recognized ADR-008 runtime state")
    if (
        not isinstance(recoverability_state, str)
        or recoverability_state not in ADR008_RECOVERABILITY_STATES
    ):
        raise ValueError("recoverability_state must be a recognized ADR-008 recoverability state")

    if runtime_state == "ready":
        return "Runtime is ready; no recovery action is needed."
    if runtime_state == "starting":
        return "Runtime is starting; wait or run tela status --probe again."
    if runtime_state == "absent" and recoverability_state == "recoverable":
        return "Run tela doctor --recover to attempt explicit recovery."
    if runtime_state == "stale" and recoverability_state == "recoverable":
        return "Run tela doctor --recover to clean stale discovery and recover."
    if runtime_state == "degraded" and recoverability_state == "recoverable":
        return (
            "Run tela doctor --recover to retry recovery; "
            "inspect degraded_reason if it persists."
        )
    if recoverability_state == "not_recoverable":
        return "No automatic recovery is available for this state."
    if runtime_state == "unknown":
        return (
            "State is ambiguous; inspect runtime-events and run "
            "tela status --probe to determine state."
        )
    return "Run tela status --probe to verify reachability."
