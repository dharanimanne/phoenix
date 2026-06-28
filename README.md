# Abandoned Cart Recovery — Core Engine

A runnable, single-process implementation of the **core** of an abandoned-cart
recovery system: detect when a cart is abandoned, and schedule future, personalised
notification **triggers** at configurable offsets. Per the brief, the actual *send* is
not implemented — the channel adapters are mocks that print a `[WOULD SEND]` preview
and report success, which is the minimal way to verify a trigger *would* fire.

For a comprehensive explanation of the project, see
[`PROJECT_OVERVIEW.md`](PROJECT_OVERVIEW.md).

The module boundaries map 1:1 onto the services in the accompanying design document.
The infrastructure seams (`Clock`, `EventBus`, `JobStore`, `NotificationChannel`) are
interfaces whose in-memory implementations here are swapped for durable infrastructure
in production — the logic does not change.

## Running

No third-party dependencies are required to run or test the engine (standard library
only).

```bash
# Narrated walkthrough under a deterministic clock
python demo.py

# Tests — either runner works
python -m pytest tests/ -q
python -m unittest discover -s tests -t .
```

## How it fits together

```
 Cart frontends
      │ add/update/remove/checkout            ┌────────────────────┐
      ▼                                       │  Experimentation  │ stable buckets,
 ┌──────────────┐  CartActivityEvent          │  Service          │ holdout, variants
 │ Cart Service │──────────────┐              └─────────┬──────────┘
 │ (source of   │  CartPurchasedEvent          assign  │  (read by both)
 │  truth)      │──────┐       │                        │
 └──────┬───────┘      │       ▼                        │
        │              │  ┌──────────────┐ CartAbandoned │  ┌──────────────────┐
        │              │  │ Abandonment  │──────────────▶│  │ Notification      │ minimal
        │              │  │ Detector     │   (X elapsed) └─▶│ Scheduler         │ jobs
        │              │  └──────────────┘                  └─────────┬─────────┘
        │              │                                              │ add
        │              ▼                                              ▼
        │     (cancel future jobs)                            ┌──────────────┐
        │                                                     │  Job Store   │ time-indexed,
        │                                                     │ (in-mem/SQL) │ leased
        │                                                     └──────┬───────┘
        │                                              claim_due(now)│
        ▼                                                            ▼
 ┌────────────────┐ should-fire? ┌──────────────┐  render   ┌──────────────────┐
 │  Suppression   │◀─────────────│ Notification │──────────▶│ Personalization   │
 │  Engine        │─────────────▶│ Dispatcher   │           │ Engine            │
 └────────────────┘              │ (job runner) │           └──────────────────┘
                                 └──────┬───────┘
                                        │ publish (mock), then mark FIRED
                                        ▼
                              Email / SMS / Push  (Strategy)
```

The key control-flow rules implemented in the dispatcher:

* **Trigger-time resolution** — the scheduled job stores only `{cart, stage, cycle,
  fire_at, idempotency_key}`. Channel, content and experiment variant are resolved when
  the job fires, so creative/channel experiments change without rescheduling.
* **Cancellation = a trigger-time state check.** The `SuppressionEngine` is the
  authority on whether a job should still fire (purchase race, re-abandonment, opt-out,
  caps). Proactively deleting future jobs on purchase is only an optimisation.
* **Publish, then mark FIRED** — never the reverse. The job's idempotency key is handed
  to the provider, so a retry after a crash between publish and commit is deduped:
  at-least-once mechanics + idempotency = effectively-once delivery.
* **Leasing** — `claim_due` leases a job so two workers can't run it at once (the
  in-process analogue of `SELECT … FOR UPDATE SKIP LOCKED`).

## Interface → production mapping

| Seam (interface)      | In this exercise        | In production                                            |
|-----------------------|-------------------------|---------------------------------------------------------|
| `Clock`               | `FakeClock`             | `SystemClock` / NTP-backed wall clock                   |
| `EventBus`            | `InMemoryEventBus`      | Kafka / SQS / Pulsar (durable, replayable, backpressure)|
| `JobStore`            | `InMemoryJobStore`      | SQL table partitioned **by time bucket**, `SKIP LOCKED` |
| `JobStore` (persistence) | `SqliteJobStore`     | the same SQL table; proves restart-survival here        |
| `NotificationChannel` | mock `[WOULD SEND]`     | SendGrid / Twilio / FCM adapters (idempotency-key aware)|

## Assumptions worth flagging

* **Inactivity threshold `X` is a tunable assumption** (default 15 min). The operational
  signal for tuning it is the *cancelled-after-scheduling* rate.
* **Compounding delay is explicit.** A cart is declared abandoned at
  `last_activity + X`, so the first reminder reaches the user at
  `last_activity + X + offsets[0]` (15m + 30m = 45m by default). Detection latency and
  the notification offset stack; we account for it rather than hide it.
* **Contactable is first-class.** The scheduler only creates work for carts reachable on
  some channel; the dispatcher only fires on a channel still reachable at trigger time.
  A cart with no handle is a no-op here (it would hand off to retargeting in production).
* **Re-abandonment** is tracked with a `cycle` counter: stale-cycle jobs are suppressed,
  and a cross-cycle cool-down stops a returning user from being restarted at "Stage 1".

## Layout

```
cart_recovery/
  config.py              tunables (threshold X, offsets, caps, lease, jitter)
  runtime.py             composition root + the tick() that drives time
  core/                  the data the system reasons about (no infra/pipeline deps)
    models.py            Cart, CartItem, Identity, ContactHandles, NotificationJob, enums
    events.py            CartActivity / CartPurchased / CartAbandoned
  infrastructure/        the swappable seams (in-mem here, durable in prod)
    clock.py             Clock protocol + System/Fake
    event_bus.py         EventBus protocol + in-memory (the broker seam)
    job_store.py         JobStore protocol + InMemory + SQLite (the persistence seam)
    channels.py          NotificationChannel Strategy + mock Email/SMS/Push
  pipeline/              the event-flow stages (each maps to a deployable service)
    cart_service.py      source of truth; publishes events; optimistic versioning
    detector.py          debounced per-cart abandonment checks
    scheduler.py         dumb time-indexed trigger writer
    dispatcher.py        the job runner (resolve → publish → mark FIRED → retry/DLQ)
  support/               services the pipeline consults at trigger time
    suppression.py       the should-fire authority + consent/frequency guardrails
    personalization.py   versioned, multi-language templates rendered at trigger time
    experimentation.py   stable bucketing, holdout, timing/content variants
    metrics.py           incremental-recovery + operational counters
tests/                   detection, dispatch, suppression/cancellation, experiment/guest, persistence
demo.py                  narrated fake-clock walkthrough
```
