"""Argparse entrypoint for the Tela gateway and its operator commands."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tela import __version__
from tela.commands.audit_cmd import audit_command
from tela.commands.connect_cmd import connect_command
from tela.commands.connections_cmd import connections_command
from tela.commands.doctor_cmd import doctor_command
from tela.commands.profiles_cmd import profiles_command, projection_command
from tela.commands.serve_cmd import serve_command
from tela.commands.status_cmd import status_command
from tela.commands.stop_cmd import stop_command
from tela.shell.result import Result


def _exit_code(result: Result[int, str]) -> int:
    if result.value is not None:
        return result.value
    print(f"error: {result.error}", file=sys.stderr)
    return 1


def _operator_options(
    parser: argparse.ArgumentParser, *, required: bool = False
) -> None:
    parser.add_argument(
        "--credential-file",
        type=Path,
        required=required,
        help="Private operator Bearer credential file",
    )
    parser.add_argument("--server", help="Explicit HTTPS gateway origin")


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments and return the command's process exit code."""
    parser = argparse.ArgumentParser(prog="tela", description="MCP capability gateway")
    parser.add_argument(
        "--version", "-v", action="version", version=f"tela {__version__}"
    )
    commands = parser.add_subparsers(dest="command")

    serve = commands.add_parser("serve", help="Start the Tela HTTP gateway")
    serve.add_argument("--config", default="tela.yaml", help="Configuration file")
    serve.add_argument(
        "--port", type=int, default=0, help="HTTP bind port (0 for ephemeral)"
    )
    serve.add_argument("--host", default="127.0.0.1", help="Loopback HTTP bind address")
    serve.add_argument(
        "--idle-timeout",
        type=int,
        default=300,
        help="Idle shutdown timeout in seconds (default: 300, 0 disables)",
    )
    serve.add_argument(
        "--reaper-sweep-interval",
        type=float,
        help="Override the reaper sweep interval in seconds",
    )
    serve.add_argument(
        "--reaper-native-ttl",
        type=float,
        help="Override native idle TTL in seconds (0 disables native reaping)",
    )
    serve.add_argument("--grant-file", type=Path, help="Private trusted grant file")
    serve.add_argument(
        "--documentation-grant",
        action="append",
        default=[],
        help="Grant ID permitted to access provider documentation (repeatable)",
    )

    connect = commands.add_parser("connect", help="Start the stdio bridge")
    connect.add_argument("--config", default="tela.yaml", help="Configuration file")
    connect.add_argument("--server", help="Explicit HTTPS gateway endpoint")
    connect.add_argument(
        "--credential-file", type=Path, help="Private data Bearer credential file"
    )
    connect.add_argument(
        "--allow-local-launch",
        action="store_true",
        help="Authorize starting a local gateway if needed",
    )
    connect.add_argument(
        "--grant-file", type=Path, help="Private trusted grant file for local launch"
    )
    connect.add_argument(
        "--exit-on-session-loss",
        action="store_true",
        help=(
            "Close stdio when an established MCP session ends, instead of waiting "
            "for another handshake; use for single-session stdio hosts"
        ),
    )
    connect.add_argument(
        "--max-recovery-attempts",
        type=int,
        default=3,
        help=(
            "Maximum session recovery attempts after transport or session loss "
            "(default: 3); applies to recovery, not initial warming admission polling"
        ),
    )
    connect.add_argument(
        "--client-kind",
        help="Client attachment label (default: TELA_CLIENT_KIND, then unknown)",
    )

    commands.add_parser("stop", help="Stop the running local Tela HTTP gateway")

    status = commands.add_parser("status", help="Show gateway status")
    observation = status.add_mutually_exclusive_group()
    observation.add_argument(
        "--probe", action="store_true", help="Actively observe the gateway"
    )
    observation.add_argument(
        "--clients", action="store_true", help="Read local attachment history"
    )
    status.add_argument(
        "--probe-timeout",
        type=float,
        help="Probe timeout in seconds (requires --probe)",
    )
    status.add_argument(
        "--credential-file",
        type=Path,
        help="Private operator Bearer credential file (requires --probe)",
    )
    status.add_argument(
        "--server", help="Explicit HTTPS gateway origin (requires --probe)"
    )

    doctor = commands.add_parser(
        "doctor", help="Diagnose local state and explicitly recover"
    )
    doctor.add_argument(
        "--recover", action="store_true", help="Probe and attempt local recovery"
    )
    doctor.add_argument(
        "--probe-timeout",
        type=float,
        help="Probe timeout in seconds (requires --recover)",
    )
    doctor.add_argument(
        "--recover-timeout",
        type=float,
        help="Cold-start timeout in seconds (requires --recover)",
    )
    doctor.add_argument(
        "--credential-file", type=Path, help="Private operator Bearer credential file"
    )
    doctor.add_argument(
        "--data-credential-file", type=Path, help="Private data Bearer credential file"
    )
    doctor.add_argument(
        "--grant-file", type=Path, help="Private trusted grant file for local launch"
    )
    doctor.add_argument("--config", help="Configuration file for local recovery")
    doctor.add_argument(
        "--server", help="Remote recovery is not supported; use status --probe instead"
    )

    profiles = commands.add_parser(
        "profiles",
        help="Read local profiles or measure live tool projections",
        epilog=(
            "Projection sizes are UTF-8 bytes (not tokens): compact, sorted-key JSON "
            "with literal Unicode, summed per visible profile/tool pair. Breakdown "
            "counts serialized field values; absent values contribute zero. Totals "
            "cover all matches before paging. Rows sort by group key (tool: profile, "
            "provider, family, exposed name, raw name). Reuse the cursor with the same "
            "filters and grouping; restart after catalog changes."
        ),
    )
    mode = profiles.add_mutually_exclusive_group()
    mode.add_argument(
        "--config", help="Read a local configuration file (default: tela.yaml)"
    )
    mode.add_argument(
        "--projection", action="store_true", help="Query live tool projection sizes"
    )
    _operator_options(profiles)
    profiles.add_argument(
        "--group-by",
        choices=("profile", "provider", "family", "tool"),
        help="Projection grouping (default: profile)",
    )
    profiles.add_argument("--profile-id", help="Exact profile filter")
    profiles.add_argument("--provider-id", help="Exact provider filter")
    profiles.add_argument("--family", help="Exact family filter")
    profiles.add_argument("--tool-name", help="Exact exposed tool name filter")
    profiles.add_argument("--cursor", help="Next projection cursor")
    profiles.add_argument(
        "--limit", type=int, help="Projection page size (1–100; default: 50)"
    )

    connections = commands.add_parser("connections", help="List live gateway sessions")
    _operator_options(connections, required=True)

    audit = commands.add_parser(
        "audit",
        help="Query recent audit entries or an explicit forward page",
        epilog=(
            "By default --json emits recent matching entries as JSONL in append "
            "order. With --cursor it emits a JSON page; repeat --since on "
            "subsequent pages."
        ),
    )
    _operator_options(audit, required=True)
    audit.add_argument(
        "--since",
        help="Include entries at or after an ISO-8601 timestamp with timezone",
    )
    audit.add_argument("--cursor", help="Forward page cursor (start at offset:0)")
    audit.add_argument(
        "--limit",
        type=int,
        default=100,
        help="Maximum matching entries (1–100; default: 100)",
    )

    for command in (status, doctor, profiles, connections, audit):
        command.add_argument(
            "--json",
            dest="json_output",
            action="store_true",
            help="Output in JSON format",
        )

    try:
        args = parser.parse_args(argv)
        if args.command == "profiles":
            if args.projection and args.credential_file is None:
                profiles.error("--projection requires --credential-file")
            if not args.projection and any(
                value is not None
                for value in (
                    args.credential_file,
                    args.server,
                    args.group_by,
                    args.profile_id,
                    args.provider_id,
                    args.family,
                    args.tool_name,
                    args.cursor,
                    args.limit,
                )
            ):
                profiles.error("operator options require --projection")
    except SystemExit as exc:
        if argv is not None:
            raise
        return exc.code if isinstance(exc.code, int) else 1

    if args.command == "status":
        return _exit_code(
            status_command(
                json_output=args.json_output,
                probe=args.probe,
                clients=args.clients,
                probe_timeout=args.probe_timeout,
                credential_file=args.credential_file,
                server=args.server,
            )
        )
    if args.command == "doctor":
        return _exit_code(
            doctor_command(
                json_output=args.json_output,
                recover=args.recover,
                probe_timeout=args.probe_timeout,
                recover_timeout=args.recover_timeout,
                credential_file=args.credential_file,
                data_credential_file=args.data_credential_file,
                grant_file=args.grant_file,
                config_path=args.config,
                server=args.server,
            )
        )
    if args.command == "serve":
        return _exit_code(
            serve_command(
                config_path=args.config,
                port=args.port,
                host=args.host,
                idle_timeout=args.idle_timeout,
                reaper_sweep_interval=args.reaper_sweep_interval,
                reaper_native_ttl=args.reaper_native_ttl,
                grant_file=args.grant_file,
                documentation_grants=frozenset(args.documentation_grant),
            )
        )
    if args.command == "connect":
        return _exit_code(
            connect_command(
                config_path=args.config,
                server=args.server,
                max_recovery_attempts=args.max_recovery_attempts,
                exit_on_session_loss=args.exit_on_session_loss,
                client_kind=args.client_kind,
                credential_file=args.credential_file,
                allow_local_launch=args.allow_local_launch,
                grant_file=args.grant_file,
            )
        )
    if args.command == "stop":
        return _exit_code(stop_command())
    if args.command == "profiles":
        if args.projection:
            return _exit_code(
                projection_command(
                    credential_file=args.credential_file,
                    server=args.server,
                    group_by=args.group_by or "profile",
                    profile_id=args.profile_id,
                    provider_id=args.provider_id,
                    family=args.family,
                    tool_name=args.tool_name,
                    cursor=args.cursor,
                    limit=50 if args.limit is None else args.limit,
                    json_output=args.json_output,
                )
            )
        return _exit_code(
            profiles_command(
                config_path="tela.yaml" if args.config is None else args.config,
                json_output=args.json_output,
            )
        )
    if args.command == "connections":
        return _exit_code(
            connections_command(
                credential_file=args.credential_file,
                server=args.server,
                json_output=args.json_output,
            )
        )
    if args.command == "audit":
        return _exit_code(
            audit_command(
                credential_file=args.credential_file,
                server=args.server,
                since=args.since,
                cursor=args.cursor,
                limit=args.limit,
                json_output=args.json_output,
            )
        )

    parser.print_help()
    return 1
