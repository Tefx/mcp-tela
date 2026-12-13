"""Exercise the real negative control and verify the checkout stays clean."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "scripts/ci/mcp_tela_shared_surface_gate.py"
SCHEMA = ROOT / "contracts/mcp_admission_transient_503.schema.json"


def test_expected_red_uses_real_green_test_and_isolates_schema_drift(tmp_path: Path) -> None:
    before = SCHEMA.read_bytes()
    original_mtime = SCHEMA.stat().st_mtime_ns
    result = subprocess.run(
        [sys.executable, str(GATE), "expected-red"],
        cwd=tmp_path,
        env={**os.environ, "TMPDIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Runtime warming response violates schema at ['code']" in result.stdout
    assert "Expected-red observed: pytest exit 1" in result.stdout
    assert SCHEMA.read_bytes() == before
    assert SCHEMA.stat().st_mtime_ns == original_mtime
    assert not list(tmp_path.glob("tela-expected-red-*"))
