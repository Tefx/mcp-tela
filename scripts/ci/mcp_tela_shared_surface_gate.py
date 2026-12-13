"""Run the Tela 0.3 shared-surface gates from this checkout."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "contracts/mcp_admission_transient_503.schema.json"
SCHEMA_TEST = "tests/shell/test_surface_contract.py::test_warming_response_matches_schema"
DRIFT = "INCOMPATIBLE_WARMING_CODE"


def _run(*args: str, schema: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = env["MYPYPATH"] = str(ROOT / "src")
    env.pop("PYTHONOPTIMIZE", None)
    env.pop("TELA_CI_WARMING_SCHEMA", None)
    if schema is not None:
        env["TELA_CI_WARMING_SCHEMA"] = str(schema)
    command = [sys.executable, *args]
    print(f"$ {' '.join(command)}", flush=True)
    result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True)
    print(result.stdout, end="", flush=True)
    print(result.stderr, end="", file=sys.stderr, flush=True)
    return result


def _require(result: subprocess.CompletedProcess[str]) -> None:
    if result.returncode:
        raise SystemExit(result.returncode if result.returncode > 0 else 1)


def run_green() -> None:
    _require(_run("-m", "ruff", "check", "src", "tests", "scripts/ci/mcp_tela_shared_surface_gate.py"))
    _require(_run("-m", "mypy", "src"))
    _require(_run("-m", "pytest", "-q", "tests/core/test_core_purity.py"))
    suite = ("-m", "pytest", "-q", "tests")
    _require(_run(*suite))
    _require(_run("-O", *suite))


def run_expected_red() -> None:
    """Require a real producer/schema mismatch, without writing to the checkout."""
    test = ("-m", "pytest", "-q", SCHEMA_TEST)
    _require(_run(*test))
    payload = json.loads(SCHEMA.read_bytes())
    payload["properties"]["code"]["const"] = DRIFT
    with TemporaryDirectory(prefix="tela-expected-red-") as directory:
        candidate = Path(directory) / SCHEMA.name
        candidate.write_text(json.dumps(payload), encoding="utf-8")
        failure = _run(*test, schema=candidate)
        diagnostic = f"Runtime warming response violates schema at ['code']: '{DRIFT}' was expected"
        if failure.returncode != 1 or diagnostic not in failure.stdout:
            raise SystemExit("Expected pytest exit 1 for the seeded runtime/schema mismatch.")
    print("Expected-red observed: pytest exit 1 at schema field 'code'; temporary schema removed.")
    _require(_run(*test))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("expected-red", "green"))
    if parser.parse_args().mode == "expected-red":
        run_expected_red()
    else:
        run_green()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
