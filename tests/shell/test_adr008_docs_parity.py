"""Exercise the shipped passive CLI examples instead of matching prose."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _cli(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *("-O" for _ in range(sys.flags.optimize)), "-m", "tela", *args],
        cwd=home,
        env={**os.environ, "HOME": str(home), "PYTHONPATH": str(ROOT / "src")},
        capture_output=True,
        text=True,
        timeout=15,
    )


@pytest.mark.parametrize("args", [("status",), ("status", "--clients"), ("doctor",)])
def test_passive_examples_never_create_state(tmp_path: Path, args: tuple[str, ...]) -> None:
    result = _cli(tmp_path, *args, "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["shared_runtime"]["state"] == "absent"
    assert payload["observation"] == "not_probed"
    assert payload["probe_performed"] is False
    assert not (tmp_path / ".tela").exists()


def test_profiles_example_is_passive_and_uses_explicit_profiles(tmp_path: Path) -> None:
    result = _cli(tmp_path, "profiles", "--config", str(ROOT / "tela.yaml.example"), "--json")
    assert result.returncode == 0, result.stderr
    assert set(json.loads(result.stdout)) == {"personal", "work"}
    assert not (tmp_path / ".tela").exists()


def test_recovery_is_local_only(tmp_path: Path) -> None:
    result = _cli(tmp_path, "doctor", "--recover", "--server", "https://mcp.example.com")
    assert result.returncode == 1
    assert "LOCAL_ONLY:" in result.stderr
    assert not (tmp_path / ".tela").exists()
