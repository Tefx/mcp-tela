<!-- VECTL:AGENTS:BEGIN -->
## Plan Tracking (vectl)

vectl tracks this repo's implementation plan as a structured `plan.yaml`:
what to do next, who claimed it, and what counts as done (with verification evidence).

Full guide: `vectl_guide` (CLI fallback: `vectl guide`)
Quick view: `vectl_status` (CLI fallback: `vectl status`)

### MCP vs CLI
- Source of truth: `plan.yaml` (channel-agnostic).
- **Always prefer MCP tools** (`vectl_status`, `vectl_claim`, `vectl_complete`, etc.) when available.
- CLI fallback priority: `uv run vectl` > `vectl` > `uvx vectl`.
- Evidence requirements are identical across MCP and CLI.

### Claim-time Guidance
- `vectl claim` may emit a bounded Guidance block delimited by:
  - `--- VECTL:GUIDANCE:BEGIN ---`
  - `--- VECTL:GUIDANCE:END ---`
- For automation/CI: use `vectl claim --no-guidance` to keep stdout clean.

### plan.yaml — Managed File (DO NOT EDIT DIRECTLY)

`plan.yaml` is exclusively owned by vectl. Direct edits (Edit, Write, sed, or
any file tool) **will** corrupt plan state — vectl performs CAS writes, lock
recalculation, and schema validation on every save, none of which run on direct
edits.

**To modify plan state, ONLY use:**
- MCP (preferred): `vectl_claim`, `vectl_complete`, `vectl_mutate`, etc.
- CLI (fallback): `uv run vectl claim`, `vectl claim`, or `uvx vectl claim`, etc.

If a vectl command fails, report the error — do **not** edit `plan.yaml`
directly as a workaround. Use `vectl guide stuck` for troubleshooting.

### Rules
- One claimed step at a time.
- Evidence is mandatory when completing (commands run + outputs + gaps).
- Spec uncertainty: leave `# SPEC QUESTION: ...` in code, do not guess.

### Step ID Uniqueness
**Step IDs must be globally unique across ALL phases.**
- Example: `auth.login` and `api.login` are different step IDs.
- Example: Using just `login` in two phases creates a duplicate — not allowed.
- If you have legacy duplicate step IDs, use `vectl migrate-step-id --dry-run`
  to preview and `--yes` to repair.

### For Architects / Planners
- **Design Mode**: Run `vectl_guide` (CLI fallback: `vectl guide --on planning`) to learn the Architect Protocol.
- **Ambiguity = Failure**: Workers will hallucinate if steps are vague.
- **Constraint Tools**:
  - `--evidence-template`: Force workers to provide specific proof (e.g., "Paste logs here").
  - `--refs`: Pin specific files (e.g., "src/auth.py") to the worker's context.
<!-- VECTL:AGENTS:END -->

---

## Shared Contract Discipline

Use [`docs/TELA-0.3-CONTRACT.md`](../docs/TELA-0.3-CONTRACT.md) as the
repo-local Tela 0.3.0 target contract. Consult `docs/INTERFACES.md`,
`docs/CONFIRMED-SURFACE-CONTRACT.md`, `contracts/`, and existing callers and
tests for inherited behavior. The target contract supersedes conflicting legacy
requirements. No external checkout is required.

Keep schemas, runtime behavior, tests, and interface documentation consistent.
Reject malformed shared input; do not add compatibility aliases for retired
surfaces. Keep authorization and audit semantics consistent across entry points,
and derive profiles from accepted configuration rather than hidden fallbacks.

Keep Core pure: dependencies may point from Shell to Core, not the reverse.
Keep I/O at the boundary and pass required values, such as the current time,
into Core. Use explicit validation for external input in both ordinary and
optimized Python; do not depend on decorators or assertions.

### Verification

Run `uv run ruff check` and `uv run mypy src` (also pre-commit checks). Run
`uv run pytest` and `uv run python -O -m pytest` to verify ordinary and optimized
behavior. Verify Core import direction with
`uv run pytest tests/core/test_core_purity.py`.

An existing development virtualenv can run the equivalent checks directly
(for example, `.venv/bin/ruff check`). If that environment does not import Tela
from this checkout, run from the checkout root with
`PYTHONPATH="$PWD/src" MYPYPATH="$PWD/src"`. Use absolute paths because some tests
launch subprocesses from temporary directories. The integration subprocess
tests support unset parent variables and default to the checkout's `src`.

### Evidence Standard

For every shared-surface blocker:

- provide pre-fix red proof
- provide at least one runtime/integration-level proof when applicable
- rerun the applicable verification checks above, including the full test suite
- rerun docs/tests parity scans
- perform a fresh self-review before claiming PASS

Never return PASS with `Open Problems` or `Residual Risk` other than `none`.
