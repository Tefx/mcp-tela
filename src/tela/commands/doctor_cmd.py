"""Cached local diagnostics and explicit, ownership-checked local recovery."""

from __future__ import annotations

import json
import math
import signal
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType

from tela import __version__
from tela.commands.connect_cmd import _autostart_serve
from tela.commands.remote_state import (
    HTTP_TIMEOUT_SECONDS,
    LocalDiscovery,
    OperatorQueryError,
    query_operator_probe,
    read_local_discovery,
)
from tela.commands.serve_cmd import _GrantSource
from tela.commands.stop_cmd import (
    local_gateway_url,
    probe_local_health,
    terminate_owned_gateway,
)
from tela.core.classification import RuntimeEvent, RuntimeEventKind
from tela.core.models import CredentialRole, HealthResponse, LockfileData
from tela.shell import lockfile
from tela.shell.adr008_registry_events import (
    append_runtime_event,
    read_attachment_registry,
    read_runtime_events,
)
from tela.shell.config_loader import load_config
from tela.shell.credential_store import (
    CredentialResolutionError,
    resolve_local_credential,
)
from tela.shell.result import Result
from tela.shell.startup_coordinator import discover_or_autostart, resolve_config_path

DEFAULT_RECOVER_TIMEOUT_SECONDS = 5.0


@dataclass
class DoctorRecovery:
    attempted: bool
    observation: str = "not_probed"
    state: str | None = None
    observed_pid: int | None = None
    degraded_reason: str | None = None
    recovery_succeeded: bool = False
    already_ready: bool = False
    cold_start_attempted: bool = False
    actions: list[str] = field(default_factory=list)
    events_appended: list[str] = field(default_factory=list)
    event_write_error: str | None = None
    error: str | None = None
    settlement_error: str | None = None

    def record(self, kind: RuntimeEventKind, details: dict[str, object]) -> None:
        appended = append_runtime_event(
            RuntimeEvent(
                kind=kind,
                client_id="doctor",
                client_kind="tela_cli",
                timestamp=datetime.now(UTC).isoformat(),
                details=details,
            )
        )
        if appended.is_ok:
            self.events_appended.append(kind.value)
        else:
            self.event_write_error = appended.error


def doctor_command(
    *,
    json_output: bool = False,
    recover: bool = False,
    probe_timeout: float | None = None,
    recover_timeout: float | None = None,
    credential_file: Path | None = None,
    data_credential_file: Path | None = None,
    grant_file: Path | None = None,
    config_path: str | None = None,
    server: str | None = None,
) -> Result[int, str]:
    """Diagnose local discovery; `--recover` is explicit local launch authority.

    `credential_file` is operator-only. Launch additionally requires a separate
    data credential and trusted grant file, neither sourced from discovery.
    """
    if server is not None:
        return Result(error="LOCAL_ONLY: doctor does not accept a remote server")
    if not recover and any(
        value is not None
        for value in (
            probe_timeout,
            recover_timeout,
            credential_file,
            data_credential_file,
            grant_file,
            config_path,
        )
    ):
        return Result(error="INVALID_ARGUMENT: recovery options require --recover")
    probe_timeout = HTTP_TIMEOUT_SECONDS if probe_timeout is None else probe_timeout
    recover_timeout = (
        DEFAULT_RECOVER_TIMEOUT_SECONDS if recover_timeout is None else recover_timeout
    )
    if any(
        not math.isfinite(value) or value <= 0
        for value in (probe_timeout, recover_timeout)
    ):
        return Result(
            error="INVALID_ARGUMENT: recovery timeouts must be positive and finite"
        )

    discovery = read_local_discovery()
    recovery = DoctorRecovery(attempted=recover)
    if recover:
        recovery.error = _recover_doctor_runtime(
            recovery,
            discovery,
            probe_timeout=probe_timeout,
            recover_timeout=recover_timeout,
            credential_file=credential_file,
            data_credential_file=data_credential_file,
            grant_file=grant_file,
            config_path=config_path,
        )
        if recovery.error:
            recovery.record(RuntimeEventKind.RECOVERY_FAILED, {"error": recovery.error})
        elif recovery.recovery_succeeded:
            recovery.record(
                RuntimeEventKind.RECOVERY_SUCCEEDED, {"state": recovery.state}
            )
        discovery = read_local_discovery()

    runtime_events = _read_doctor_runtime_events()
    registry = read_attachment_registry()
    attachments = {
        "source": "cached_history",
        "state": "unavailable"
        if registry.value is None
        else "available"
        if registry.value.attachments
        else "empty",
        "count": len(registry.value.attachments)
        if registry.value is not None
        else None,
        "registry_parse_error": registry.error,
    }
    same_owner = (
        discovery.data is not None and recovery.observed_pid == discovery.data.pid
    )
    observed_state = recovery.state if same_owner else None
    state = (
        observed_state
        or {
            "present": "unknown",
            "missing": "absent",
            "stale": "stale",
            "unavailable": "unknown",
        }[discovery.status]
    )
    shared_runtime = {
        "state": state,
        "pid": discovery.data.pid if discovery.data is not None else None,
        "endpoint": discovery.endpoint,
        "lockfile": discovery.status,
        "discovery_error": discovery.error,
        "degraded_reason": recovery.degraded_reason if same_owner else None,
    }
    recommendation = _doctor_recommendation(recovery)
    if json_output:
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "recover_performed": recover,
                    "probe_performed": any(
                        action in {"probe", "probe_health"}
                        for action in recovery.actions
                    ),
                    "observation": recovery.observation,
                    "shared_runtime": shared_runtime,
                    "recommendation": recommendation,
                    "runtime_events": runtime_events,
                    "client_attachments": attachments,
                    "recovery": asdict(recovery),
                },
                indent=2,
            )
        )
    else:
        if not recover:
            print(
                "Doctor source: cached runtime state only. No active probe was performed."
            )
        print(f"Observation: {recovery.observation.replace('_', ' ')}")
        for heading, block in (
            ("Shared Runtime", shared_runtime),
            ("Runtime Events", runtime_events),
            ("Client Attachments (not live sessions)", attachments),
            ("Recovery", asdict(recovery)),
        ):
            print(f"\n{heading}:")
            for key, value in block.items():
                if value is not None:
                    print(f"  {key}: {value}")
        print(f"  recommendation: {recommendation}")
    return Result(value=0)


def _read_doctor_runtime_events() -> dict[str, object]:
    """Report the last cached event of each kind, never use history as authority."""
    result = read_runtime_events()
    summary: dict[str, object] = {
        "last_provider_exit": None,
        "last_provider_startup_event": None,
        "last_probe_event": None,
        "last_recovery_event": None,
        "malformed_line_count": result.value.malformed_line_count
        if result.value
        else None,
        "read_error": result.error,
    }
    fields = {
        RuntimeEventKind.CLIENT_PROVIDER_EXIT: "last_provider_exit",
        RuntimeEventKind.PROVIDER_STARTING: "last_provider_startup_event",
        RuntimeEventKind.PROVIDER_INITIALIZED: "last_provider_startup_event",
        RuntimeEventKind.PROVIDER_TOOLS_LIST_STARTED: "last_provider_startup_event",
        RuntimeEventKind.PROVIDER_TOOLS_LIST_COMPLETED: "last_provider_startup_event",
        RuntimeEventKind.PROVIDER_FAILED: "last_provider_startup_event",
        RuntimeEventKind.PROVIDER_TIMEOUT: "last_provider_startup_event",
        RuntimeEventKind.RECOVERY_PROBE: "last_probe_event",
        RuntimeEventKind.RECOVERY_FAILED: "last_recovery_event",
        RuntimeEventKind.RECOVERY_SUCCEEDED: "last_recovery_event",
    }
    if result.value is not None:
        for event in result.value.events:
            if (key := fields.get(event.kind)) is not None:
                summary[key] = event.model_dump(mode="json")
    return summary


def _observe(
    report: DoctorRecovery,
    discovery: LocalDiscovery,
    credential_file: Path,
    timeout: float,
) -> str | None:
    report.actions.append("probe")
    result = query_operator_probe(
        credential_file=credential_file, discovery=discovery, timeout=timeout
    )
    report.observation = (
        result.error.observation if result.error is not None else "available"
    )
    report.observed_pid = discovery.data.pid if discovery.data is not None else None
    report.state = result.value.state if result.value is not None else None
    report.degraded_reason = (
        result.value.degraded_reason if result.value is not None else None
    )
    report.record(
        RuntimeEventKind.RECOVERY_PROBE,
        {
            "state": report.state,
            "degraded_reason": report.degraded_reason,
            "error": result.error,
        },
    )
    return result.error


def _recover_doctor_runtime(
    report: DoctorRecovery,
    discovery: LocalDiscovery,
    *,
    credential_file: Path | None,
    data_credential_file: Path | None,
    grant_file: Path | None,
    config_path: str | None,
    probe_timeout: float,
    recover_timeout: float,
) -> str | None:
    if discovery.status == "unavailable":
        report.observation = "unavailable"
        return discovery.error or OperatorQueryError.NO_DISCOVERY
    if credential_file is None:
        report.observation = "unauthorized"
        return OperatorQueryError.CREDENTIAL_REQUIRED

    current = discovery.data
    if current is not None and config_path is not None:
        selected = resolve_config_path(config_path)
        if selected.value is None:
            return selected.error
        if str(selected.value) != current.config_path:
            return "LOCKFILE_CONFIG_MISMATCH: discovery belongs to another config"
        config_path = str(selected.value)
    health = None
    if current is not None:
        report.actions.append("probe_health")
        probed = probe_local_health(current)
        if probed.value is None:
            report.observation = "unavailable"
            return probed.error or OperatorQueryError.UNAVAILABLE
        health = probed.value
        error = _observe(report, discovery, credential_file, probe_timeout)
        if error is not None:
            return error  # Denial or ambiguity never permits replacement.
        if health.version == __version__:
            report.already_ready = report.state == "ready"
            if report.state in {"ready", "degraded", "warming"}:
                return None  # The existing owner manages its own provider recovery.
            return "RECOVERY_UNVERIFIED: existing gateway lifecycle is unknown"

    if data_credential_file is None or grant_file is None:
        return "RECOVERY_LAUNCH_AUTHORITY_REQUIRED: specify a private data Bearer and grant file"
    try:
        source = _GrantSource(grant_file)
    except ValueError:
        return "GRANT_SOURCE_INVALID: cannot read a valid private grant file"
    try:
        credential_file = credential_file.expanduser().absolute()
        operator = resolve_local_credential(
            credential_file, endpoint=discovery.endpoint
        )
    except (CredentialResolutionError, OSError, RuntimeError):
        if current is None:
            report.observation = "unauthorized"
        return OperatorQueryError.CREDENTIAL_INVALID
    if (
        source.verifier.verify(operator.get_secret_value(), CredentialRole.OPERATOR)
        is None
    ):
        if current is None:
            report.observation = "unauthorized"
        return OperatorQueryError.DENIED
    try:
        data_credential_file = data_credential_file.expanduser().absolute()
        data = resolve_local_credential(data_credential_file)
    except (CredentialResolutionError, OSError, RuntimeError):
        return "LOCAL_DATA_CREDENTIAL_INVALID: cannot read a valid private data Bearer"
    grant = source.verifier.verify(data.get_secret_value(), CredentialRole.DATA)
    if grant is None:
        return "LOCAL_DATA_CREDENTIAL_DENIED: credential is not an active data grant"

    requested = (
        config_path
        if config_path is not None
        else current.config_path
        if current
        else "tela.yaml"
    )
    resolved = resolve_config_path(requested)
    if resolved.value is None:
        return (
            resolved.error or "CONFIG_PATH_RESOLVE_ERROR: cannot resolve configuration"
        )
    if current is not None and str(resolved.value) != current.config_path:
        return "LOCKFILE_CONFIG_MISMATCH: discovery belongs to another config"
    loaded = load_config(path=resolved.value)
    if loaded.value is None:
        return loaded.error or "CONFIG_LOAD_ERROR: cannot load configuration"
    if grant.profile_id not in loaded.value.profiles:
        return "LOCAL_DATA_CREDENTIAL_DENIED: data grant profile is not configured"

    return _coordinate_recovery(
        report,
        current=current,
        health=health,
        config_path=resolved.value,
        grant_file=source.path,
        credential_file=credential_file,
        data_credential_file=data_credential_file,
        probe_timeout=probe_timeout,
        recover_timeout=recover_timeout,
    )


def _coordinate_recovery(
    report: DoctorRecovery,
    *,
    current: LockfileData | None,
    health: HealthResponse | None,
    config_path: Path,
    grant_file: Path,
    credential_file: Path,
    data_credential_file: Path,
    probe_timeout: float,
    recover_timeout: float,
) -> str | None:
    child: subprocess.Popen[bytes] | None = None
    published = False
    interrupted = False
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    def interrupt(_signum: int, _frame: FrameType | None) -> None:
        nonlocal interrupted
        interrupted = True

    def read() -> Result[LockfileData, str]:
        if interrupted:
            raise KeyboardInterrupt
        if child is not None and child.poll() is not None:
            return Result(error="AUTOSTART_FAILED: gateway exited before publication")
        return lockfile.read_lockfile()

    def launch(path: str) -> Result[int, str]:
        nonlocal child
        if interrupted:
            raise KeyboardInterrupt
        report.cold_start_attempted = True
        report.actions.append("cold_start")
        started = _autostart_serve(config_path=path, grant_file=grant_file)
        child = started.value
        return (
            Result(value=child.pid)
            if child is not None
            else Result(error=started.error)
        )

    try:
        for sig in previous:
            signal.signal(sig, interrupt)
        if current is not None and health is not None:
            if interrupted:
                raise KeyboardInterrupt
            stopped = terminate_owned_gateway(current, health)
            if stopped.is_err:
                return stopped.error
            report.actions.append("version_handover")
            # The previous observation belongs to the retired owner.
            report.state = report.degraded_reason = None
            report.observed_pid = None
            report.observation = "not_probed"
        report.actions.append("coordinate_startup")
        started = discover_or_autostart(
            config_path=str(config_path),
            autostart_serve=launch,
            read=read,
            lockfile_wait_timeout_seconds=recover_timeout,
            allow_local_launch=True,
            data_credential_file=data_credential_file,
        )
        owner = started.value
        if owner is None:
            return (
                started.error or "RECOVERY_STARTUP_UNAVAILABLE: no discovery published"
            )
        published = child is not None and owner.pid == child.pid
        endpoint = local_gateway_url(owner)
        if endpoint is None:
            report.observation = "unavailable"
            return OperatorQueryError.INVALID_ENDPOINT
        report.actions.append("probe_health")
        probed = probe_local_health(owner)
        if probed.value is None or probed.value.version != __version__:
            report.observation = "unavailable"
            return (
                probed.error
                or "GATEWAY_VERSION_MISMATCH: expected the current gateway version"
            )
        discovery = LocalDiscovery("present", owner, endpoint)
        deadline = time.monotonic() + recover_timeout
        while (remaining := deadline - time.monotonic()) > 0:
            if interrupted:
                raise KeyboardInterrupt
            error = _observe(
                report, discovery, credential_file, min(probe_timeout, remaining)
            )
            if error is not None:
                return error
            if report.state in {"ready", "degraded"}:
                report.recovery_succeeded = True
                return None
            if report.state != "warming":
                break
            time.sleep(max(0, min(0.1, deadline - time.monotonic())))
        return "RECOVERY_NOT_READY: no ready or degraded gateway observed before the deadline"
    except KeyboardInterrupt:
        return "RECOVERY_INTERRUPTED: local gateway recovery interrupted"
    finally:
        try:
            if not published and child is not None and child.poll() is None:
                observed = lockfile.read_lockfile()
                if (
                    observed.error == lockfile.LOCKFILE_MISSING
                    or (observed.error or "").startswith(lockfile.LOCKFILE_STALE)
                    or (observed.value is not None and observed.value.pid != child.pid)
                ):
                    try:
                        child.terminate()
                        try:
                            child.wait(timeout=0.5)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            child.wait(timeout=0.5)
                    except (OSError, subprocess.TimeoutExpired):
                        report.settlement_error = "AUTOSTART_SETTLEMENT_ERROR: unpublished child did not settle"
                elif observed.value is None:
                    report.settlement_error = "AUTOSTART_SETTLEMENT_UNKNOWN: discovery is unreadable; child was not signalled"
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


def _doctor_recommendation(report: DoctorRecovery) -> str:
    if not report.attempted:
        return "Doctor is passive; run tela doctor --recover to probe and attempt local recovery."
    if report.already_ready:
        return "Runtime is already ready; no recovery mutation was needed."
    if report.observation == "unauthorized":
        return "Provide an authorized operator credential; denial is not evidence of a dead owner."
    if report.state == "degraded" and report.error is None:
        return "Gateway is running with degraded providers; inspect degraded_reason."
    if report.state == "warming" and report.error is None:
        return "Gateway startup is in progress; no replacement was attempted."
    if report.recovery_succeeded:
        return "Recovery succeeded; reconnect clients if their transports were closed."
    return "Recovery did not establish readiness; inspect the local discovery and runtime events."
