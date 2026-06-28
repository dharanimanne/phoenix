# Solution: Abandoned-Cart Recovery Core

## Overview

This is the **core engine** of an abandoned-cart recovery system: it detects when a cart
goes idle, schedules a sequence of reminder *triggers* at configurable offsets, and — when
each trigger comes due — decides at that moment whether a notification should still go out,
then "sends" it through a mock channel. The send itself is intentionally not implemented:
channel adapters print `[WOULD SEND]` and report success. Everything runs in a single
process on the Python standard library, with time injected so behaviour is fully
deterministic.

The one idea everything else follows from: **a scheduled job is only a time trigger, not a
decision to send.** Whether to actually contact a shopper is re-derived from live cart
state when the trigger fires.

## Architecture

![Component diagram](diagrams/component_diagram.png)

The package is organised by architectural role; imports are absolute
(`from cart_recovery.<layer>.<module> import ...`):

| Layer | Module(s) | Role |
|-------|-----------|------|
| root | `config.py` | `RecoveryConfig` — every tunable in one frozen dataclass |
| root | `runtime.py` | **Composition root**: constructs and wires every component onto one event bus; exposes `tick()` / `advance()` |
| `core/` | `models.py`, `events.py` | Domain entities/enums and the event contracts that flow on the bus |
| `infrastructure/` | `clock.py`, `event_bus.py`, `job_store.py`, `channels.py` | Swappable seams — protocol + in-memory (and SQLite) implementations |
| `pipeline/` | `cart_service.py`, `detector.py`, `scheduler.py`, `dispatcher.py` | The event-flow stages; each maps 1:1 onto a deployable service |
| `support/` | `suppression.py`, `personalization.py`, `metrics.py`, `targeting.py`, `experimentation/` | Trigger-time policy and analytics consulted by the pipeline |

`Runtime.__init__` is where the system is assembled: every component is constructed and
subscribes to its events in its own constructor, all sharing one `InMemoryEventBus`. In
production each component would be a separately deployed service over a durable broker; here
they share a process. Time is **never** read from the wall clock — components take a
`Clock`, and tests/the demo drive everything with a `FakeClock`.

## Key components & how they communicate

Communication is **event-driven** for the main flow (publish/subscribe over the bus) and
**direct calls** for the trigger-time services the dispatcher and scheduler consult.

| Component | Responsibility | Talks to (how) |
|-----------|----------------|----------------|
| `CartService` | Sole writer of cart state; the source of truth | Publishes `CartActivityEvent` / `CartPurchasedEvent` to the bus |
| `AbandonmentDetector` | Debounced per-cart idle check; re-validates live state before declaring abandonment, sets the `abandoned_at` anchor, bumps `cycle` | Subscribes to activity/purchase; publishes `CartAbandonedEvent` |
| `NotificationScheduler` | Writes one minimal job per reminder stage at `abandoned_at + offset` | Subscribes to `CartAbandonedEvent`; reads `Experimentation` (holdout/timing), writes `JobStore`, records `Metrics` |
| `JobStore` | Time-indexed job storage with **leased** claiming (`claim_due`) | Read/written by scheduler & dispatcher; `SqliteJobStore` for durability |
| `NotificationDispatcher` | The job runner: claim → suppress-check → resolve variant/channel/content → publish → mark FIRED → retry/DLQ | Calls `Suppression`, `Experimentation`, `Personalization`, `Channels`, `Guardrails`, `Metrics` |
| `SuppressionEngine` (+ `Guardrails`) | The authoritative "should this still fire?" check at trigger time | Called by dispatcher with live cart + job |
| `PersonalizationEngine` | Renders message content at trigger time from data-driven templates | Called by dispatcher; reuses `Targeting` predicates |
| `Experimentation` (`ExperimentRegistry` + framework + catalog) | Stable, deterministic assignment (holdout / timing / content) | Called by scheduler & dispatcher; reuses `Targeting` predicates |
| `Targeting` (`Rule` / `Audience` / `Operator`) | Domain-free predicate primitives | Shared by experimentation and personalization |
| `MetricsCollector` | Business KPIs + operational counters | Recorded into by scheduler & dispatcher |

### Decision flow

![Flow diagram](diagrams/flow_diagram.png)

### Lifecycle sequence

![Sequence diagram](diagrams/sequence_diagram.png)

## Key metrics

Source: [`support/metrics.py`](cart_recovery/support/metrics.py).

The headline (north-star) metric is **incremental recovery rate** — the lift attributable
to the system, measured against a no-notification holdout:

```text
incremental recovery rate = treated recovery rate − holdout recovery rate
```

The denominator is **eligible-abandoned** carts, not all carts — this is why a holdout
group exists at all: it gives a control population to measure lift against. Supporting
counters:

- `abandoned_eligible_treated` / `abandoned_eligible_holdout` — the two denominators
- `recovered_treated` / `recovered_holdout` — the two numerators
- **Operational:** `scheduled`, `fired`, `unreachable`, `dead_lettered`, and
  `skipped` broken down by suppression reason (purchased, stale-cycle, cap, cool-down,
  opt-out, duplicate, …)

## Design decisions & reasoning

- **Trigger-time resolution.** A job stores only
  `{cart, stage, cycle, fire_at, idempotency_key}`. Channel, content, and experiment
  variant are resolved when the job *fires* — so creative/channel experiments change
  without rescheduling persisted jobs. (Timing is the exception: it determines `fire_at`,
  so it binds at schedule time.)
- **Suppression is the authority.** `SuppressionEngine` decides whether a due job should
  still fire (purchase race, re-abandonment, opt-out, frequency caps). Proactively deleting
  future jobs on purchase is only an optimisation — correctness must not depend on it, so a
  lost/late cancellation never causes a wrong send.
- **Publish, then mark FIRED — never the reverse.** The idempotency key is handed to the
  provider, so a crash between publish and commit is de-duplicated on retry. At-least-once
  delivery + idempotency = effectively-once.
- **Leasing.** `claim_due(now)` leases a job so two workers can't run it at once — the
  in-process analogue of `SELECT … FOR UPDATE SKIP LOCKED`.
- **Re-abandonment via a `cycle` counter.** Idempotency keys are shaped `{cart}:{cycle}:{stage}`;
  stale-cycle jobs are suppressed, so a re-abandoned cart gets a fresh, non-colliding journey.
- **Injected clock, never `datetime.now()`.** Makes the whole system deterministically
  testable; `FakeClock` in tests/demo, `SystemClock` in production.
- **All tunables in one frozen `RecoveryConfig`.** Thresholds, offsets, caps, retry/lease
  settings live together so product/ops assumptions are explicit and challengeable.
- **Experimentation / targeting split.** Predicate primitives (`Targeting`) are domain-free
  and shared; the experiment *framework* is generic mechanics; the *registry* is the only
  cart-aware piece; the *catalog* is the concrete experiments as data. New experiments are
  data, not code.
- **Protocol seams everywhere.** `Clock`, `EventBus`, `JobStore`, `NotificationChannel` are
  interfaces; the in-memory implementations swap for Kafka/SQS, a SQL scheduler table, and
  SendGrid/Twilio/FCM without touching business logic.

## How to run

Standard library only — no install needed. Use `python3` (there is no `python` on PATH).

```bash
python3 demo.py                              # narrated walkthrough under a deterministic clock
python3 -m unittest discover -s tests -t .   # full test suite (stdlib, zero dependencies)
python3 -m unittest tests.test_detection     # a single test module
```

`pytest` is also supported (`testpaths` is set in `pyproject.toml`) but is **not installed
by default** — `pip install pytest`, then `python3 -m pytest tests/ -q`.

### Regenerating the diagrams

The diagrams are generated from committed Mermaid sources in
[`diagrams/src/`](diagrams/src/). After editing a `.mmd` file, re-render with:

```bash
bash diagrams/src/render.sh     # needs Node; uses npx to fetch mermaid-cli (first run downloads Chromium)
```
