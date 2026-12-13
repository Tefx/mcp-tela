"""Signals stop bridge reads and restore prior process handlers."""

import os
import signal
import subprocess
import sys

import pytest

from test_connect_bridge_readiness_contract_freeze import WAIT


@pytest.mark.parametrize(
    "signals", [(signal.SIGINT, signal.SIGTERM), (signal.SIGTERM, signal.SIGINT)]
)
def test_repeated_stop_signals_while_reading_partial_stdin_frame(tmp_path, signals):
    script = """
import signal
from tela.commands.connect_bridge import BridgeEndpoint, run_bridge
previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
result = run_bridge(endpoint=BridgeEndpoint('http://127.0.0.1:1/mcp', 'test-data-credential'))
if result.error != 'ATTACH_INTERRUPTED: bridge shutdown requested':
    raise SystemExit(result.error or 'stopped without interrupt settlement')
if any(signal.getsignal(sig) != handler for sig, handler in previous.items()):
    raise SystemExit('bridge did not restore handlers')
"""
    with subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "HOME": str(tmp_path)},
        bufsize=0,
    ) as process:
        try:
            process.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
            import select

            assert select.select([process.stdout], [], [], WAIT)[0]
            assert b"MCP_SESSION_REQUIRED" in process.stdout.readline()
            process.stdin.write(b"Content-Length: 100\r\n\r\n{")
            for sig in signals:
                process.send_signal(sig)
            assert process.wait(timeout=WAIT) == 0, process.stderr.read()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=WAIT)
