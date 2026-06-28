# Repository Guidelines

## Project Structure & Module Organization

`cart_recovery/` contains the Python package. Keep domain types and events in `core/`, replaceable adapters in `infrastructure/`, event-flow stages in `pipeline/`, and trigger-time policy services in `support/`. `runtime.py` is the composition root; `config.py` owns tunable settings. Tests live in `tests/`, with shared deterministic fixtures in `tests/_support.py`. Use `demo.py` for the narrated local walkthrough, `diagrams/` for architecture images, and `PROJECT_OVERVIEW.md` for detailed design context.

## Build, Test, and Development Commands

This Python 3.10+ project has no build step or runtime dependencies.

- `python3 demo.py` runs the engine with a deterministic fake clock.
- `python3 -m unittest discover -s tests -t .` runs the complete dependency-free suite.
- `python3 -m unittest tests.test_detection` runs one test module.
- `python3 -m pytest tests/ -q` is supported after installing optional `pytest`.

No formatter, linter, or type checker is configured; run the full unit suite before submitting changes.

## Coding Style & Naming Conventions

Follow standard Python conventions: four-space indentation, `snake_case` for modules/functions/variables, `PascalCase` for classes, and `UPPER_CASE` for enum members and constants. Retain type annotations and concise docstrings where behavior or invariants are non-obvious. Use absolute imports such as `from cart_recovery.core.models import Cart`. Put new configuration knobs in the frozen `RecoveryConfig` instead of hardcoding values. Inject `Clock`; never call `datetime.now()` in domain or pipeline logic.

## Testing Guidelines

Tests use `unittest`, `test_*.py` filenames, `*Tests` classes, and `test_*` methods. Build runtimes through `tests/_support.py`, disable experiment holdouts when exact dispatch assertions are needed, and advance the fake clock rather than waiting. Cover both the intended result and suppression, retry, persistence, or idempotency edge cases affected by a change.

## Commit & Pull Request Guidelines

Git history is not included in this checkout, so no repository-specific commit convention can be verified. Use short, imperative subjects (for example, `Add lease-expiry regression test`) and keep commits focused. Pull requests should explain the behavior change, identify affected invariants, list test commands and results, and link the relevant issue. Include screenshots only when changing diagrams or other rendered assets.

## Architecture Invariants

Preserve trigger-time channel/content resolution, suppression as the final dispatch authority, publish-before-marking-`FIRED`, leased job claims, and cycle-aware idempotency keys (`{cart}:{cycle}:{stage}`). Extend existing protocols instead of bypassing infrastructure seams.
