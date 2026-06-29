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
  core/              domain data: models.py (entities/enums), events.py, ports.py (inbound read ports, e.g. UserDirectory)
  infrastructure/    swappable seams: clock, event_bus, job_store, cart_store, user_store, channels, due_heap
  pipeline/          event-flow stages: cart_service, user_service, detector, scheduler, dispatcher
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

**The shopper is a first-class `User` aggregate**, not a per-cart identity. `User` (in
`core.models`, written through `UserService` + `UserStore`) owns contact handles, per-channel
marketing consent, and **cross-cart delivery history** (frequency + fatigue), keyed on a stable
`user_id`. A `Cart` only references `user_id`. The key is pinned at creation and preserved
across a guest→known promotion (`kind` flips, `account_ref` is recorded), so consent and
frequency caps survive identity stitching instead of resetting.

**Detection timeline (no early scheduling).** A cart is only scheduled *after* a real idle
window: activity arms a watch at `last_activity + abandonment_inactivity_threshold`;
`tick()`→`run_due_checks` re-validates real idle time and only then publishes
`CartAbandonedEvent`; the scheduler creates jobs from that. The scheduler fires immediately,
but the gate is upstream in the detector (debounced via `debounce_window`).

Event/data flow:
`CartService` (source of truth, publishes events) → `AbandonmentDetector` (debounced
per-cart checks) → `NotificationScheduler` (writes time-indexed jobs to the `JobStore`) →
`NotificationDispatcher` (the job runner: resolve → publish → mark FIRED → retry/DLQ),
consulting `SuppressionEngine`, `PersonalizationEngine`, `ExperimentRegistry`, and the
`NotificationChannel` strategies.

### Infrastructure seams (protocol + in-memory impl)

`Clock`, `EventBus`, `JobStore` (plus `SqliteJobStore`), `CartStore` (plus
`SqliteCartStore`), `UserStore` (plus `SqliteUserStore`), and
`NotificationChannel` are interfaces whose in-memory implementations are swapped for
durable infrastructure in production without changing the logic. When adding behaviour,
prefer extending these protocols over reaching around them. `CartService` writes cart
state through the `CartStore` and `UserService` writes consent/frequency/contact
through the `UserStore`, so authoritative recovery state (not just jobs) survives a restart —
`tests/test_durable_recovery.py` restarts the whole `Runtime` and fires a scheduled job.

### Invariants to preserve

These are the load-bearing rules of the dispatcher — do not break them:

- **Trigger-time resolution.** A scheduled job stores only
  `{cart, stage, cycle, fire_at, idempotency_key}`. Channel, content, and experiment
  variant are resolved when the job *fires*, so creative/channel experiments change
  without rescheduling.
- **Suppression is the authority; the reservation is the cap authority.** `SuppressionEngine`
  decides whether a job should still fire (purchase race, re-abandonment, frequency
  caps) — its count reads are a pre-check. Consent (including a full opt-out, i.e. an empty
  consent set) is enforced separately at dispatch by the eligibility / channel-pick re-check. The hard frequency cap is `UserService.reserve_send`,
  called in the dispatcher *before* publish (atomic re-check + increment), with `release_send`
  on a failed publish. Proactively deleting future jobs on purchase (`cancel_pending_for_cart`)
  is only an optimisation — correctness must not depend on it.
- **Reserve, publish, then mark FIRED** — never the reverse. Reserve the frequency slot,
  publish, then commit FIRED. Once the provider accepts, FIRED is **terminal**: post-send
  bookkeeping runs best-effort behind a guard and `_handle_failure` refuses to revert a FIRED
  job, so an interrupted post-send never re-delivers. The mock deduplicates successful
  idempotency keys; production still needs durable provider-acceptance reconciliation.
- **Leasing + fencing.** `claim_due(now)` leases a job and stamps a monotonic `lease_token`;
  `update` rejects a write whose token is older than the latest claim's (a stale-lease worker).
  This is a single-process analogue, not a complete multi-worker ownership protocol.
- **Optimistic cart writes.** `SqliteCartStore.upsert` is a `version` compare-and-swap that
  raises `ConcurrencyError` on a stale write (every `CartService` mutation bumps `version`
  once). `InMemoryCartStore` holds live references and is the non-durable dev impl.
- **Re-abandonment** is tracked with a `cycle` counter; stale-cycle jobs are suppressed.
  Idempotency keys have the shape `"{cart}:{cycle}:{stage}"`. Scheduling is idempotent on
  that key (the store dedups), so a replayed `CartAbandonedEvent` creates no duplicate jobs.
- **Eligibility before randomisation.** `EligibilityEngine` (consent +
  reachability + jurisdiction) gates a cart *before* the scheduler assigns it an arm or
  counts it in the eligible-abandoned denominator. A contact handle is reachability, not
  consent — only a `User` marketing-consent grant makes a channel sendable, and clearing all
  consent (`UserService.opt_out`) is how a shopper opts out of everything. Consent is
  re-checked at dispatch.
- **User-keyed guardrails.** Per-channel consent and the per-day/rolling-window frequency
  caps are properties of the stable `User` (looked up by `cart.user_id`), never the mutable
  identity ref — so a guest→known promotion can't reset a cap or restore revoked consent. The
  `DiversionUnit.IDENTITY` enum is unchanged; it's the experiment-bucketing concept (it now
  resolves to `cart.user_id`).
- **Stable experiment subject.** IDENTITY experiments divert on `cart.user_id`, pinned
  at creation and preserved across guest→known promotion, so stitching never re-buckets a
  shopper. Outcomes are attributed by joining the stored `ExposureLog` assignment, not by
  recomputing from live config.
- **Delivery outcome is synchronous.** The provider's immediate send result is the source of
  truth: a permanent failure is a hard bounce (recorded into the bounce guardrail and
  dead-lettered); a transient failure retries. Asynchronous signals (spam complaints,
  opens/clicks) are intentionally not modeled.
- **Due-time scheduling.** Both the detector's watches and `InMemoryJobStore.claim_due` use a
  `DueHeap` (min-heap keyed by due time, lazy-invalidated) so a tick is proportional to what's
  actually due, not the whole pending set — matching what `SqliteJobStore` gets from its
  `(status, fire_at)` index.
- **Per-job isolation.** The dispatcher processes each claimed job in its own try/except:
  a raised send dead-letters (permanent) or retries (transient) that one job without
  aborting the batch. DEAD jobs are replayable via `Runtime.replay_dead`.
- **Inward-only support deps.** The `support/` engines depend on `core.ports.UserDirectory`
  (a read-only view of user state), never on the concrete
  `pipeline.user_service.UserService` — this keeps the
  `core ← infrastructure ← pipeline ← support` dependency arrow pointing inward. `UserService`
  satisfies the protocol structurally; the composition root still injects the concrete service.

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
- Module boundaries are logical responsibilities, not mandatory deployment boundaries.
