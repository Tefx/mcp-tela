# Tela repo-local shared-surface gates

The [target contract](TELA-0.3-CONTRACT.md) and [released interfaces](INTERFACES.md) describe the surface; [checked-in schemas and IDs](../contracts/) are verified against running code. CI runs on PRs and pushes to `main` with Python 3.12 and the frozen development environment. The green job depends on the negative control.

```sh
uv sync --frozen --group dev
uv run --frozen python scripts/ci/mcp_tela_shared_surface_gate.py expected-red
uv run --frozen python scripts/ci/mcp_tela_shared_surface_gate.py green
```

An existing development virtualenv can run the same script with its `python`. Child checks use that interpreter from the repository root, with `PYTHONPATH` and `MYPYPATH` set to this checkout's `src`. The gate does not need another repo, network credentials or an installed Pi host.

**Expected-red.** Run the same gateway producer/schema test with the checked-in schema, then change the warming `code` constraint in a temporary copy. A genuine authenticated warming response must fail validation at that field and pytest must exit `1`. A passed test, collection failure, or unrelated failure fails the gate. Discard the temporary candidate, then rerun against the original. Success of the whole demonstration exits `0`; no tracked file is written, even during the red run.

**Green.** Run Ruff, mypy, focused pure-Core import direction, and the schema/configuration/behavioral suites in `tests/` both normally and under `python -O`. This covers role separation, admission and revalidation, observable non-replay and reload, resource and projection contracts, and the shipped YAML through `config_loader`. Pytest rewrites tests in both modes; testing production with optimization checks that production preconditions do not depend on `assert`.

Both modes run all of `tests/` without deselections. The obsolete `/connect` prose checks were removed from `tests/shell/test_mcp_admission_contract_freeze.py`; its schema and real producer/consumer checks still run. The stale root `test_bounded_503.py` was removed, so bare `python -m pytest` from the repository root collects without exclusions as well. The manual `tests/repro/soak_cold_start.sh` is not part of this gate. See the [regression matrix](CONFIRMED-SURFACE-CONTRACT.md#baseline-regression-inheritance-matrix) for replacements.

This is a source-checkout gate, not evidence of clean-wheel cutover or rollback, real Pi host/model-request validation, or operation against live provider accounts.
