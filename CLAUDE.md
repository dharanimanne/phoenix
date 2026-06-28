# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A runnable, single-process implementation of the **core** of an abandoned-cart recovery
system: detect cart abandonment, then schedule personalised notification *triggers* at
configurable offsets. The actual *send* is intentionally not implemented — channel
adapters are mocks that print `[WOULD SEND]` and report success. See `README.md` and
`PROJECT_OVERVIEW.md` for the full design rationale.

Python ≥3.10, **standard library only** — no third-party runtime or test dependencies.

## Commands

```bash
python3 demo.py                              # narrated walkthrough under a deterministic clock
python3 -m unittest discover -s tests -t .   # run the test suite (stdlib, no install needed)
python3 -m unittest tests.test_detection     # single test module
python3 -m unittest tests.test_scheduling_dispatch.DispatchTests.test_message_is_personalised  # single test
```

Use `python3` (there is no `python` on PATH here). The suite is plain `unittest`, so it
runs with zero dependencies. pytest is also supported (`testpaths` is set in
`pyproject.toml`) but is **not installed by default** — `pip install pytest` first, then
`python3 -m pytest tests/ -q`.

There is no build, lint, or typecheck step configured. `conftest.py` marks the project
root so the `cart_recovery` package is importable during test collection.

## Architecture

The package is organized by architectural role (not flat). Imports are absolute
(`from cart_recovery.<layer>.<module> import ...`):

```
cart_recovery/
  config.py          RecoveryConfig — all tunables
  runtime.py         composition root + tick()
  core/              domain data: models.py (entities/enums), events.py
  infrastructure/    swappable seams: clock, event_bus, job_store, cart_store, guardrails_store, channels
  pipeline/          event-flow stages: cart_service, detector, scheduler, dispatcher
  support/           trigger-time services: eligibility, suppression, personalization, experimentation, metrics
```

Public API: `from cart_recovery import RecoveryConfig, Runtime`. The domain models live at
`cart_recovery.core.models` and the SQLite store at `cart_recovery.infrastructure.job_store`.

`runtime.py` is the **composition root**: `Runtime.__init__` constructs and wires every
component onto a single `InMemoryEventBus`. Components subscribe to events in their own
constructors. In production each component would be a separately deployed service over a
durable broker; here they share one process.

Time is injected, never read from the wall clock. `Runtime.tick()` (a) runs due
abandonment checks and (b) fires due jobs. Tests and the demo drive everything via
`rt.advance(delta)` / `rt.advance_to(when)` against a `FakeClock`, then assert exactly
what fired. Never call `datetime.now()` directly — take the `Clock`.

Event/data flow:
`CartService` (source of truth, publishes events) → `AbandonmentDetector` (debounced
per-cart checks) → `NotificationScheduler` (writes time-indexed jobs to the `JobStore`) →
`NotificationDispatcher` (the job runner: resolve → publish → mark FIRED → retry/DLQ),
consulting `SuppressionEngine`, `PersonalizationEngine`, `ExperimentRegistry`, and the
`NotificationChannel` strategies.

### Infrastructure seams (protocol + in-memory impl)

`Clock`, `EventBus`, `JobStore` (plus `SqliteJobStore`), `CartStore` (plus
`SqliteCartStore`), `GuardrailsStore` (plus `SqliteGuardrailsStore`), and
`NotificationChannel` are interfaces whose in-memory implementations are swapped for
durable infrastructure in production without changing the logic. When adding behaviour,
prefer extending these protocols over reaching around them. `CartService` writes cart
state through the `CartStore` and `Guardrails` writes consent/opt-out/frequency through the
`GuardrailsStore`, so authoritative recovery state (not just jobs) survives a restart —
`tests/test_durable_recovery.py` restarts the whole `Runtime` and fires a scheduled job.

### Invariants to preserve

These are the load-bearing rules of the dispatcher — do not break them:

- **Trigger-time resolution.** A scheduled job stores only
  `{cart, stage, cycle, fire_at, idempotency_key}`. Channel, content, and experiment
  variant are resolved when the job *fires*, so creative/channel experiments change
  without rescheduling.
- **Suppression is the authority.** `SuppressionEngine` decides whether a job should
  still fire (purchase race, re-abandonment, opt-out, frequency caps). Proactively
  deleting future jobs on purchase (`cancel_pending_for_cart`) is only an optimisation —
  correctness must not depend on it.
- **Publish, then mark FIRED** — never the reverse. The idempotency key is handed to the
  provider so a crash-retry between publish and commit is deduped (at-least-once +
  idempotency = effectively-once).
- **Leasing.** `claim_due(now)` leases a job so two workers can't run it at once (the
  in-process analogue of `SELECT … FOR UPDATE SKIP LOCKED`).
- **Re-abandonment** is tracked with a `cycle` counter; stale-cycle jobs are suppressed.
  Idempotency keys have the shape `"{cart}:{cycle}:{stage}"`. Scheduling is idempotent on
  that key (the store dedups), so a replayed `CartAbandonedEvent` creates no duplicate jobs.
- **Eligibility before randomisation.** `EligibilityEngine` (consent + reachability +
  jurisdiction) gates a cart *before* the scheduler assigns it an arm or counts it in the
  eligible-abandoned denominator. A contact handle is reachability, not consent — only a
  `Guardrails` grant makes a channel sendable. Consent is re-checked at dispatch.
- **Stable experiment subject.** IDENTITY experiments divert on `cart.subject_id`, pinned
  at creation and preserved across guest→known promotion, so stitching never re-buckets a
  shopper. Outcomes are attributed by joining the stored `ExposureLog` assignment, not by
  recomputing from live config.
- **Per-job isolation.** The dispatcher processes each claimed job in its own try/except:
  a raised send dead-letters (permanent) or retries (transient) that one job without
  aborting the batch. DEAD jobs are replayable via `Runtime.replay_dead`.

## Conventions

- All tunable assumptions live in `RecoveryConfig` (`config.py`), a frozen dataclass —
  add new knobs there with an explanatory comment rather than hardcoding magic numbers.
- Compounding delay is explicit: a cart is abandoned at `last_activity + threshold`, so
  the first reminder fires at `last_activity + threshold + offsets[0]`.
- Tests build a deterministic runtime via helpers in `tests/_support.py`:
  `build_runtime(holdout_percent=0, offsets=None, **config_overrides)`,
  `add_known_cart(...)`, `add_guest_cart(...)`. They disable holdout and use a single
  timing/content variant so assignment is fixed and assertions are exact. The holdout and
  bucketing paths are exercised explicitly in `test_experiment_guest.py`.
- Module boundaries map 1:1 onto the services in the design document; keep that mapping.
