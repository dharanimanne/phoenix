# Project Overview: Abandoned Cart Recovery Core Engine

This repository contains a runnable Python implementation of the core logic behind an
abandoned-cart recovery system. It detects when a cart becomes abandoned, schedules a
sequence of future notification triggers, and dispatches mock notifications when those
triggers become due.

The project is intentionally scoped to the recovery engine. It does not integrate with
real email, SMS, push, payment, identity, analytics, or message-broker providers. The
interfaces are present, and the in-memory or SQLite implementations model the behavior
that production infrastructure would provide.

## What Problem It Solves

E-commerce carts often become inactive before checkout. This engine answers four
questions:

1. When is a cart abandoned?
2. Which recovery reminders should be scheduled?
3. Should a scheduled reminder still fire when its time arrives?
4. What would be sent to the shopper if it does fire?

The central idea is that abandonment and notification eligibility are derived from
current cart state, not blindly trusted from an old scheduled task. A scheduled job is
only a time trigger. At trigger time, the dispatcher checks whether the cart is still
abandoned, still contactable, still in the same abandonment cycle, not purchased, not
opted out, and within frequency limits.

## Repository Shape

```text
cart_recovery/
  __init__.py          Public package exports: Runtime and RecoveryConfig
  config.py            Tunable thresholds, offsets, caps, retry, lease, jitter
  runtime.py           Composition root that wires all services together
  core/                Domain data shared by every layer
    models.py          Cart, item, identity, contact, job, status, channel models
    events.py          Cart activity, purchase, and abandoned event contracts
  infrastructure/      Swappable seams (in-memory now, durable in production)
    clock.py           SystemClock and deterministic FakeClock
    event_bus.py       Synchronous in-memory event bus abstraction
    job_store.py       In-memory and SQLite notification job stores
    channels.py        Mock email, SMS, and push adapters
  pipeline/            Event-flow stages (each maps to a deployable service)
    cart_service.py    Source of truth for cart state and lifecycle mutations
    detector.py        Abandonment detection from cart activity events
    scheduler.py       Writes notification jobs when abandonment is detected
    dispatcher.py      Due-job runner and send-time correctness gate
  support/             Services the pipeline consults at trigger time
    suppression.py     Trigger-time should-fire policy and guardrails
    personalization.py Versioned templates rendered at trigger time
    targeting.py       Domain-free Rule/Audience/Operator predicate primitives
    experimentation/   Stable assignment, holdout, timing and content variants
      framework.py     Generic mechanics: Arm, Experiment, DiversionUnit
      registry.py      ExperimentRegistry — cart-aware assignment orchestration
      catalog.py       ContentPayload + default holdout/timing/content experiments
    metrics.py         In-memory business and operational counters

tests/
  _support.py                         Deterministic runtime helpers
  test_detection.py                   Abandonment threshold and anchored jobs
  test_experiment_guest.py            Holdout, guests, channels, unreachable carts
  test_persistence.py                 SQLite scheduled-job durability
  test_scheduling_dispatch.py         Stage firing, idempotency, personalization
  test_suppression_cancellation.py    Purchase, race, opt-out, caps, re-abandonment

demo.py               Narrated fake-clock walkthrough
README.md             Quick start, high-level architecture, production mapping
diagrams/             Component, flow, and sequence diagrams
```

## Runtime Architecture

`Runtime` is the composition root. It wires the whole system together using injected
infrastructure:

- `FakeClock` by default, so tests and the demo can advance time deterministically.
- `InMemoryEventBus`, which behaves like a simple synchronous broker.
- `InMemoryJobStore` by default, with `SqliteJobStore` available for persistence.
- `CartService` as the only writer of cart state.
- `AbandonmentDetector`, subscribed to cart activity and purchase events.
- `NotificationScheduler`, subscribed to abandoned-cart events.
- `NotificationDispatcher`, which claims due jobs and resolves whether to fire.
- `SuppressionEngine`, `ExperimentRegistry`, `PersonalizationEngine`, channels,
  guardrails, and metrics.

These are logical boundaries, not a prescription to deploy every module independently.
A production design would choose service boundaries from ownership, scaling, and failure
isolation needs, and replace the in-memory bus, SQLite store, and mock channels.

## Main Lifecycle

### 1. Cart Activity

Cart mutations happen through `CartService`:

- `create_cart`
- `add_item`
- `update_item_quantity`
- `remove_item`
- `start_checkout`
- `purchase`
- `link_guest_to_user`

Every meaningful cart mutation updates the cart version and publishes an event. The
frontend never marks a cart as abandoned directly. Abandonment is a derived state.

### 2. Abandonment Detection

`AbandonmentDetector` subscribes to `CartActivityEvent` and arms a per-cart check at:

```text
last_activity_at + abandonment_inactivity_threshold
```

The default threshold is 15 minutes. Rapid edits are debounced so the detector does not
thrash, but correctness does not rely on the debounce. When a check comes due, the
detector re-reads the cart and validates the real current state before marking the cart
abandoned.

If the cart still has items, is active, and has been idle for at least the threshold,
the detector:

- marks the cart `ABANDONED`;
- sets `abandoned_at` to the true anchor time;
- increments the cart `cycle`;
- publishes `CartAbandonedEvent`.

The anchor matters. Reminder offsets are measured from `abandoned_at`, not from the
time the runtime happened to tick.

### 3. Scheduling

`NotificationScheduler` listens for `CartAbandonedEvent`. It assigns the cart to an
experiment bucket, logs the decision to the `ExposureLog` (and the aggregate per-arm
roll-up on `MetricsCollector`), records abandoned metrics, and then decides whether to
create jobs. The content arm is resolved per stage and logged only after the mock send
succeeds. These records are decision telemetry, not evidence that a shopper read a message.

It schedules nothing when:

- the cart is assigned to the holdout group;
- the cart has no reachable channel;
- the cart no longer exists or has no items.

Otherwise, it writes one `NotificationJob` per reminder stage. By default, the journey
has three offsets:

```text
30 minutes after abandonment
1 hour after abandonment
24 hours after abandonment
```

Because abandonment itself defaults to 15 minutes of inactivity, the first default
notification would occur 45 minutes after the last activity:

```text
last activity + 15 minutes + 30 minutes
```

Scheduled jobs are deliberately minimal. They store:

- `job_id`
- `cart_id`
- `fire_at`
- `stage`
- `cycle`
- `idempotency_key`
- status, attempts, lease, and last error

They do not store the channel, rendered message, or content variant. Those are resolved
later when the job fires.

### 4. Dispatch

`NotificationDispatcher.run_due(now)` asks the job store to claim due jobs under a
prototype lease. SQLite demonstrates persistence and basic lease expiry; a production
multi-worker store also needs atomic ownership tokens or equivalent queue semantics.

For each claimed job, the dispatcher:

1. Calls `SuppressionEngine.evaluate`.
2. Skips the job if it should no longer fire.
3. Skips the job when a later stage in the same cycle is already due.
4. Checks the idempotency key.
5. Recomputes the stable experiment assignment.
6. Picks the first eligible channel and renders personalized content.
7. Re-reads cart and policy state immediately before publishing.
8. Calls the idempotent mock channel adapter.
9. Marks the job `FIRED` and records content telemetry only after success.

The publish-before-commit order and mock deduplication demonstrate the intended adapter
contract. A real integration additionally needs durable reconciliation for a crash after
provider acceptance but before local state is committed.

### 5. Purchase And Recovery

When a cart is purchased, `CartService.purchase` marks it:

- `PURCHASED` if it was never abandoned;
- `RECOVERED` if it had entered an abandonment cycle.

`Runtime` also subscribes to purchase events and proactively cancels pending jobs for
that cart. This proactive cancellation is an optimization, not the correctness
guarantee. Even if cancellation were lost, delayed, or out of order, the dispatcher
would still suppress the job at trigger time because the cart is already purchased or
recovered.

## Domain Model

The main domain types are in `cart_recovery/core/models.py`.

`Cart` contains:

- identity: known user or guest session/device;
- contact handles: email, phone, push token, name, locale, currency;
- items;
- status;
- `last_activity_at` and `abandoned_at`;
- `cycle` for re-abandonment;
- `version` for optimistic concurrency;
- notification bookkeeping for cooldowns and caps.

`NotificationJob` represents a persisted trigger. It is keyed by a generated `job_id`
and has an idempotency key shaped like:

```text
{cart_id}:{cycle}:{stage}
```

This means stage 0 for cart `c1` in abandonment cycle 1 becomes:

```text
c1:1:0
```

The job status lifecycle includes:

- `PENDING`
- `FIRED`
- `SKIPPED`
- `CANCELLED`
- `DEAD`

## Suppression And Guardrails

`SuppressionEngine` is the authoritative should-fire policy. It evaluates live state
when a job is due.

It suppresses when:

- the cart is missing;
- the job belongs to a stale abandonment cycle;
- the cart is already purchased or recovered;
- the cart is no longer abandoned;
- the cart is empty;
- the user opted out;
- the cart has hit its per-cycle message cap;
- a cross-cycle cooldown is still active;
- the user has hit the per-day message cap;
- the user has hit the rolling-window fatigue cap.

The consent, opt-out, and frequency/fatigue facts all live on the stable `User` (keyed by
`cart.user_id`), not on a mutable identity ref, so a guest→known promotion can't reset a cap
or drop an opt-out.

This makes cancellation state-based and robust. A pending job in the store does not
mean a notification will be sent. It only means there is a future time at which the
system should re-evaluate whether a notification is still appropriate.

## Experimentation

`ExperimentRegistry` (over the generic experiment `framework` and `catalog`) provides
stable deterministic assignment using SHA-256 bucketed into 0-99 ranges. The stable key
is `cart.user_id` — the id of the owning `User`:

- a guest's `user_id` is their device/session id, pinned at cart creation;
- it is preserved across a guest→known promotion (the `User`'s `kind` flips to KNOWN and
  the resolved account id is recorded as `account_ref`), so stitching never re-buckets a
  shopper.

There are three dimensions:

- holdout assignment;
- timing variant;
- content/channel variant.

The holdout group receives no notifications. This makes incremental recovery rate
measurable, because treated carts can be compared against an eligible control group.

Timing variants bind at schedule time because they determine `fire_at`. Content and
channel variants bind at trigger time because they can be resolved when the job fires
without rewriting persisted jobs.

## Personalization

`PersonalizationEngine` renders message content at trigger time. It uses:

- first name when available, otherwise a neutral `"there"` greeting;
- top cart item;
- number of additional distinct items;
- total cart value;
- locale language;
- currency;
- discount code for the discount template.

Templates are data-driven and keyed by:

```text
(template_id, language, channel)
```

The project includes English templates for control and discount variants, plus a
Spanish control email template to show the localization path. If a specific language
or template is missing, rendering falls back to English and then to the control
template.

## Channels

`channels.py` defines the `NotificationChannel` protocol and mock implementations for:

- email;
- SMS;
- push.

The mock adapters validate that the required contact handle exists, print a
`[WOULD SEND]` preview when verbose mode is enabled, and return a successful
`SendResult`. They do not send real messages.

The dispatcher passes the job idempotency key to the channel. In production, provider
adapters should forward that key to providers that support idempotent sends.

## Persistence

There are two job stores:

- `InMemoryJobStore` for fast deterministic tests and demos.
- `SqliteJobStore` to prove scheduled jobs survive process restart.

Both implement the same `JobStore` protocol. The protocol is shaped around efficient
time-based claiming:

```text
claim_due(now, lease, limit)
```

The SQLite store creates an index on `(status, fire_at)`, which is the important access
pattern for a scheduler asking "what is due now?" Production should use the same idea,
usually with time-bucket partitioning rather than cart-id partitioning.

## Metrics

`MetricsCollector` stores in-memory counters for business and operational signals.

Business-oriented counters include:

- eligible abandoned carts in treated population;
- eligible abandoned carts in holdout population;
- recovered treated carts;
- recovered holdout carts;
- treated recovery rate;
- holdout recovery rate;
- incremental recovery rate.

Operational counters include:

- scheduled triggers;
- fired triggers;
- unreachable carts;
- dead-lettered jobs;
- skipped jobs by suppression reason.

The most important business metric is:

```text
incremental recovery rate = treated recovery rate - holdout recovery rate
```

The denominator is eligible abandoned carts, not all carts.

## Configuration

`RecoveryConfig` centralizes tunable assumptions:

- abandonment inactivity threshold;
- detector debounce window;
- reminder offsets;
- holdout percentage;
- cooldown between messages;
- maximum messages per cart per cycle;
- maximum messages per identity per day;
- job lease duration;
- maximum delivery attempts;
- retry backoff base;
- schedule jitter.

Keeping these values in one dataclass makes it clear which product and operational
assumptions can be challenged or tuned.

## Reliability Properties

The implementation models several production reliability patterns:

- Event-driven component boundaries.
- Deterministic fake time for verification.
- Time-indexed durable job storage.
- Leased job claiming to avoid two workers processing the same job.
- Idempotency keys per cart, cycle, and stage.
- Trigger-time suppression instead of trusting old schedule-time assumptions.
- Publish-then-mark-fired ordering.
- Retry with exponential backoff.
- Dead-letter status after maximum attempts.
- Re-abandonment cycle tracking.
- Cross-cycle cooldowns and frequency caps.

## What The Tests Cover

The test suite verifies the behavior most likely to regress:

- carts are not abandoned before the inactivity threshold;
- abandonment creates anchored jobs at the correct offsets;
- renewed activity resets detection;
- each stage fires once;
- re-ticking the same instant does not duplicate sends;
- messages are personalized;
- idempotency keys are stable and correctly shaped;
- purchases cancel pending triggers and count recovery;
- purchase races are caught at trigger time;
- immediate re-abandonment is suppressed by cooldown;
- per-cycle caps work;
- opt-outs suppress;
- guests can be contacted by email or push;
- guests without handles are unreachable;
- holdout carts schedule nothing;
- experiment assignment is stable;
- SQLite jobs survive a simulated restart.

Run them with:

```bash
python -m pytest tests/ -q
```

or:

```bash
python -m unittest discover -s tests -t .
```

## Demo

`demo.py` runs a narrated walkthrough under a deterministic clock:

```bash
python demo.py
```

It creates known and guest carts, advances time past the abandonment threshold, fires
mock reminders, records a purchase recovery, cancels remaining triggers, and prints a
metrics summary. Holdout is disabled in the demo so the notification path is visible.

## Current Limitations

This is a core-engine exercise, not a full production service. Important omissions are
intentional:

- no real database for carts;
- no real event broker;
- no actual email, SMS, or push provider;
- no HTTP API;
- no admin UI;
- no authentication or authorization layer;
- no distributed tracing;
- no production analytics sink;
- no real consent-management integration;
- no identity-merge conflict resolution beyond a simple guest-to-user method.

The code is structured so these can be added behind existing interfaces rather than by
rewriting the business logic.

## How To Extend It

Likely extension points are:

- Replace `InMemoryEventBus` with a durable broker adapter.
- Replace in-memory cart storage with a real cart database.
- Use `SqliteJobStore` as the reference shape for a production SQL job table.
- Add provider-backed `NotificationChannel` implementations.
- Ship the in-memory `ExposureLog` to a durable analytics sink (warehouse / event stream).
- Add more content templates and languages.
- Carry a lightweight cart snapshot in jobs as a fallback for live rendering failures.
- Add HTTP or worker entry points around `Runtime`.
- Add observability for claim latency, send latency, suppression reasons, retries, and
  dead-letter replay.

The most important invariant to preserve while extending the system is this: scheduled
jobs are only triggers. The decision to contact a shopper must remain a trigger-time
decision based on current cart state and guardrails.
