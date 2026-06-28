---
title: "Abandoned Cart Recovery System"
subtitle: "Solution Design & Implementation"
---

This document describes the production design for an abandoned-cart recovery system and
the companion Python implementation that proves its core behavior. The implementation is
single-process and dependency-free at runtime, but its boundaries model replaceable cart,
guardrail, event, scheduling, experimentation, personalization, and channel services.

## Contents

1. [Goal and scope](#goal-and-scope)
2. [Metrics and eligibility](#metrics-and-eligibility)
3. [Architecture and communication](#architecture-and-communication)
4. [Correctness and reliability decisions](#correctness-and-reliability-decisions)
5. [Personalization](#personalization)
6. [Guests, identity, and consent](#guests-identity-and-consent)
7. [Experimentation and attribution](#experimentation-and-attribution)
8. [Scaling and spike handling](#scaling-and-spike-handling)
9. [Failure modes and edge cases](#failure-modes-and-edge-cases)
10. [Companion implementation](#companion-implementation)
11. [Production gaps](#production-gaps)
12. [Delivery milestones and task breakdown](#delivery-milestones-and-task-breakdown)

## 1. Goal and scope

Abandoned-cart recovery sends timely, relevant reminders to shoppers who added items but
did not complete checkout. The business objective is **incremental margin**, not raw
conversions: purchases caused by the intervention, net of message and discount costs.

A cart is considered abandoned when it:

- contains at least one item;
- has seen no meaningful activity for a configurable inactivity threshold `X`; and
- has not been purchased since that activity.

Abandonment is derived by the recovery system; storefront clients never set it directly.
The default companion configuration uses `X = 15 minutes` and reminder offsets of 30
minutes, 1 hour, and 24 hours after the abandonment anchor. Consequently, the first
default reminder is 45 minutes after the last activity.

The exercise implementation stops at a mock provider boundary. It produces persisted
triggers and records a `[WOULD SEND]` result; it does not contact a real customer.

### Implementation status

| Capability | Companion implementation | Production target |
|---|---|---|
| Cart and trigger state | In-memory by default; optional SQLite stores | Service-owned durable databases |
| Event delivery | Synchronous in-memory bus | Durable, partitioned event backbone |
| Abandonment timing | In-memory per-cart watch with live-state validation | Durable timers or stream-processing state |
| Consent and guardrails | Per-channel grants, opt-outs, regional gate; optional SQLite snapshot | Authoritative consent service and auditable policy store |
| Notification delivery | Mock email, SMS, and push adapters | Provider adapters with quotas and idempotency |
| Experiment lineage | Versioned, deduplicated in-memory exposure log | Durable event/warehouse tables |
| Operations | Deterministic ticks, metrics counters, retry and replay | Continuously running workers, SLOs, alerts, tracing, and runbooks |

## 2. Metrics and eligibility

The primary metric is:

```text
incremental recovery rate = treated recovery rate - holdout recovery rate
```

Both rates use the same **eligible-abandoned** population. In the companion scheduler, a
cart enters that population only when it has items and at least one channel that is:

- reachable through a current email address, phone number, or push token;
- covered by affirmative marketing consent for that channel; and
- permitted by the configured jurisdiction allow-list.

Eligibility is evaluated before randomization and again at trigger time. A consent
revocation or lost handle after scheduling therefore suppresses the notification. Global
opt-out is also checked at trigger time; production eligibility should apply that policy
before randomization as well so the analytical denominator exactly matches policy.

| Metric | Definition | Role |
|---|---|---|
| Incremental recovery rate | Treated recovery rate minus holdout recovery rate | Primary |
| Incremental margin per eligible cart | Treated-minus-holdout margin, net of send and discount cost | Success |
| Recovery conversion rate | Recovered eligible carts divided by eligible-abandoned carts | Diagnostic |
| Unsubscribe / complaint rate | Opt-outs or complaints divided by sends | Veto guardrail |
| Cost per incremental conversion | Send and discount cost divided by incremental conversions | Guardrail |
| Schedule-to-fire latency | Actual fire time minus scheduled fire time | Operational SLO |
| Deferred / dead-lettered triggers | Provider-budget deferrals and terminal failures | Operational |

Guardrails have veto power: increased recovery does not justify elevated complaints,
invalid consent, or negative incremental margin.

## 3. Architecture and communication

The system separates event time, the abandonment threshold, and reminder offsets. It also
separates **a trigger becoming due** from **permission to send**. Scheduled jobs contain no
rendered content or selected channel; those decisions are made from fresh state.

![Figure 1 — Components, state ownership, and communication paths.](diagrams/component_diagram.png)

| Component | Responsibility | Communication |
|---|---|---|
| Cart Service / Cart Store | Sole command path for cart lifecycle and recovery state | Publishes activity and purchase events; persists every mutation |
| Abandonment Detector | Revalidates inactivity and emits `CartAbandoned` | Consumes cart events and reads current cart state |
| Eligibility Engine / Guardrails | Resolves consented, reachable, jurisdiction-allowed channels; enforces opt-outs and caps | Consulted before enrollment and at dispatch; optional durable snapshot |
| Notification Scheduler | Binds holdout/timing, adds deterministic jitter, and batch-writes unique trigger jobs | Consumes `CartAbandoned`; writes the Job Store and exposure log |
| Job Store | Time-indexed durable triggers with leasing and unique idempotency keys | Claimed by dispatchers; exposes dead jobs for replay |
| Notification Dispatcher | Suppresses, resolves content/channel, renders, revalidates cart version, applies channel budget, and publishes | Claims jobs and calls policy, experiment, rendering, and channel adapters |
| Experiment Registry / Exposure Log | Stable assignment and decision-time lineage | Consulted at schedule and trigger time; outcomes use stored assignments |
| Personalization Engine | Selects a versioned template and renders from current cart context | Called at trigger time |
| Metrics Collector | Tracks denominators, outcomes, exposures, deferrals, skips, and failures | Updated at decision and outcome points |

Main-flow communication is asynchronous in the production design. The companion uses a
synchronous event bus for deterministic execution. Policy and rendering calls are direct
in-process calls in the companion and low-latency service or feature-store reads in a
distributed deployment.

## 4. Correctness and reliability decisions

### Detection and anchoring

Each cart is evaluated against its authoritative `last_activity_at`. When the inactivity
threshold has elapsed, the detector marks the cart abandoned and anchors the journey at:

```text
abandoned_at = last_activity_at + inactivity_threshold
```

This prevents coarse worker ticks from shifting every reminder. The companion watch is
in-memory and re-anchors to the latest activity; production needs a durable timer or
partitioned stream state rather than a process-local watch.

### Minimal, idempotent trigger jobs

A job stores only:

```text
{job_id, cart_id, fire_at, stage, cycle, idempotency_key, status, attempts, lease}
```

The idempotency key is `{cart_id}:{cycle}:{stage}`. Both stores reject duplicate keys, and
the SQLite implementation enforces a unique index. The scheduler batch-inserts all stages
in one transaction, so redelivery of `CartAbandoned` does not create duplicate pending
work or overwrite an in-flight job.

### Dispatch sequence

![Figure 2 — Eligibility-first scheduling and trigger-time dispatch decisions.](diagrams/flow_diagram.png)

For each due job, the dispatcher:

1. claims it under a lease;
2. checks live suppression state and successful-send idempotency;
3. resolves the content experiment and an eligible channel;
4. renders from the current cart;
5. re-reads the cart and rechecks suppression if its version changed;
6. defers the job if the channel's per-tick budget is exhausted;
7. publishes to the mock provider; and
8. marks `FIRED` only after a successful publish.

The version recheck bounds the purchase-versus-send race when a purchase lands during
resolution or rendering. It cannot eliminate the irreducible interval after a provider
accepts a message; production adapters must pass the idempotency key to providers, and the
accepted in-flight boundary must be documented operationally.

### Cancellation and re-abandonment

A purchase proactively cancels pending jobs, but trigger-time state remains authoritative.
Every abandonment increments a cycle counter. Jobs from older cycles are suppressed, and
cross-cycle cooldowns prevent a returning shopper from immediately restarting at stage 1.

### Failure isolation and replay

Each claimed job is processed independently. A transient returned failure or exception
increments attempts and reschedules with exponential backoff; it does not abort sibling
jobs in the batch. `PermanentDeliveryError` transitions directly to `DEAD`, while exhausted
transient failures do so after the configured attempt count. `Runtime.replay_dead()` resets
one or all dead jobs for controlled replay.

The companion's `DEAD` status and replay API model a DLQ. Production should add an
operator-facing queue/table, audit records, authorization, and replay rate controls.

## 5. Personalization

Messages are rendered at trigger time from live cart and contact context:

- first name, with a neutral fallback for guests;
- highest-value cart line as the anchor item;
- item quantity and number of additional distinct items;
- current total and currency;
- locale, country, attempt number, and abandonment cycle; and
- experiment-selected content family and channel order.

Templates are versioned data selected by rules. The companion includes email, SMS, and
push templates, control and discount families, a Spanish email example, and attempt-based
copy. A production renderer would add reviewed template storage, link generation, inventory
policy, promotion eligibility, and a defined fallback for upstream cart-data failure. The
companion does not currently carry a cart snapshot in the trigger.

## 6. Guests, identity, and consent

Reachability and permission are separate. A guest email captured during checkout does not
automatically authorize marketing. `Guardrails` records affirmative consent independently
for email, SMS, and push; `EligibilityEngine` intersects those grants with current handles
and the configured region policy.

Every cart receives a stable experimentation `subject_id` when created. Promoting a guest
cart to a known account changes its live identity but retains this subject, preventing
mid-journey rebucketing. Frequency caps and consent currently use the live identity
reference. Production identity stitching must reconcile guest and account consent, opt-out,
and frequency state and define cart-merge conflict rules.

With SQLite-backed stores, cart state, consent, opt-outs, and daily send counters survive a
runtime restart. The in-memory defaults remain useful for tests and demonstrations.

## 7. Experimentation and attribution

The system maintains a permanent no-notification holdout alongside timing and content
experiments. Assignment uses SHA-256 over a stable subject, experiment name, and registry
salt, making it deterministic and independent across experiments.

Timing binds at schedule time because it determines `fire_at`. Content and channel order
bind at trigger time so new creative does not require rewriting persisted jobs.

Exposure records include:

```text
{cart_id, subject_id, experiment, arm, registry_version, cycle, decision_point, timestamp}
```

The exposure key deduplicates repeated resolution within the same subject, cycle,
experiment, and decision point. Purchase attribution reads the stored holdout arm rather
than recomputing from live experiment configuration. A per-cart/per-cycle outcome ledger
prevents duplicate purchase events from incrementing recovery twice.

In the companion, exposures, outcome deduplication, and aggregate metrics are in-memory.
Production must persist them and require a new immutable experiment version/salt whenever
arms, weights, targeting, or payload meaning changes.

## 8. Scaling and spike handling

Flash sales create correlated abandonment cohorts, which can make millions of reminders
due at the same offsets. The design uses several complementary controls:

- **Durable buffering:** the event backbone and job store absorb bursts.
- **Batch scheduling:** all stages for an abandonment are inserted in one transaction.
- **Time-oriented claiming:** production workers query due-time buckets under leases.
- **Deterministic per-job jitter:** `hash(idempotency_key) % jitter_window` spreads a
  synchronized cohort reproducibly.
- **Provider protection:** an optional per-channel per-tick budget defers excess due jobs
  without dropping them.
- **Failure isolation:** one provider exception cannot poison the claimed batch.
- **Backlog-driven scaling:** due-job lag and queue depth are better signals than CPU.

The companion verifies burst draining, jitter spreading, and local channel deferral. The
per-tick budget is process-local; production needs distributed provider quotas, retry
jitter, circuit breakers, and explicit late-message/drop policies. Time buckets should be
sub-sharded when a single hot bucket exceeds one database partition's write or claim rate.

## 9. Failure modes and edge cases

![Figure 3 — Lifecycle sequence, including persistence, consent, purchase cancellation, and replay.](diagrams/sequence_diagram.png)

| Scenario | Current handling | Production follow-up |
|---|---|---|
| Duplicate abandonment event | Unique idempotency key makes scheduling a no-op | Persist consumer-event ledger where semantic keys are insufficient |
| Duplicate purchase event | One recovery per cart/cycle in the runtime ledger | Durable outcome table with a unique semantic key |
| Purchase during render | Version change triggers a fresh suppression check | Transactional send intent; document irreducible provider race |
| Consent revoked after schedule | Trigger-time eligibility finds no permitted channel | Consume consent events and proactively cancel where useful |
| Runtime restart after scheduling | SQLite cart, job, and guardrail stores allow the job to fire | Persist exposure/outcome lineage and operational metrics |
| Runtime restart before abandonment | Process-local detector watch is lost | Durable timers or streaming state with recovery checkpoints |
| Provider timeout or exception | Per-job exponential retry; siblings continue | Retry jitter, circuit breaker, and provider-specific SLO |
| Permanent provider error | Immediate `DEAD` status | Audited DLQ with controlled replay and suppression feedback |
| Synchronized cohort | Per-job jitter and local channel budget | Distributed rate limits and capacity-tested sharding |
| Cart resumed or re-abandoned | Status and cycle suppression | Retention and cleanup policies for completed cycles |
| Quiet hours or user timezone | Not implemented | Window-aware scheduling; jitter constrained inside allowed window |
| Stale inventory or price | Render reads current cart values | Inventory policy and explicit fallback behavior |

## 10. Companion implementation

The package is organized by architectural role:

| Layer | Modules | Role |
|---|---|---|
| Root | `config.py`, `runtime.py` | Tunables, composition root, deterministic tick loop, DLQ replay |
| Core | `models.py`, `events.py` | Cart/job entities, stable subject, cycle/version state, event contracts |
| Infrastructure | `clock.py`, `event_bus.py`, `job_store.py`, `cart_store.py`, `guardrails_store.py`, `channels.py` | Replaceable in-memory and SQLite seams plus mock providers |
| Pipeline | `cart_service.py`, `detector.py`, `scheduler.py`, `dispatcher.py` | Detect, schedule, validate, render, publish, retry, and record outcomes |
| Support | `eligibility.py`, `suppression.py`, `personalization.py`, `targeting.py`, `experimentation/`, `metrics.py` | Consent, policy, content, assignment, lineage, and analytics |

Run the demonstration and complete test suite with:

```bash
python3 demo.py
python3 -m unittest discover -s tests -t .
```

The current suite contains **78 deterministic tests**. It covers abandonment anchoring,
activity resets, personalization, consent and jurisdiction, guest channels, stable identity
promotion, experiment targeting and exposure lineage, duplicate scheduling and outcomes,
SQLite restart recovery, purchase races, failure isolation, DLQ replay, jitter spreading,
channel budgets, cancellation, cooldowns, frequency caps, and burst draining.

## 11. Production gaps

The companion proves behavior; it is not a deployable production service. Important work
that remains:

- replace the synchronous event bus with a durable, keyed broker and transactional outbox;
- persist and recover abandonment timers before a cart reaches `ABANDONED`;
- persist experiment exposures, outcome idempotency, and business/operational metrics;
- replace SQLite JSON snapshots with normalized, concurrency-safe service databases;
- implement conditional writes/CAS in the production cart store;
- integrate an authoritative consent and identity service, including merge reconciliation;
- add real provider adapters, distributed quotas, circuit breakers, retry jitter, and
  accepted-message reconciliation;
- enforce quiet hours, timezone policy, retention, and late-message expiration;
- add tracing, dashboards, alerting, operator authorization, and audited DLQ replay; and
- validate partitioning and capacity with measured peak traffic rather than assumed scale.

## 12. Delivery milestones and task breakdown

The companion code is a behavior prototype. Production delivery should proceed in measured
stages, with the holdout and attribution contract present from the first customer launch.

| Milestone | Tasks | Dependencies | Exit criteria |
|---|---|---|---|
| P0 — Contracts and foundations | Finalize event/job/consent/exposure schemas; provision broker and service databases; implement outbox and observability baseline | None | Versioned contracts reviewed; replay and schema compatibility tested; dashboards receive synthetic traffic |
| P1 — Durable single-channel pilot | Implement durable abandonment timers, unique SQL scheduling, cart/consent reads, email provider idempotency, suppression, cancellation, and DLQ operations | P0 | One region and one channel run end-to-end; restart and duplicate-event tests pass; no send after known purchase or revoked consent |
| P2 — Trustworthy experimentation | Persist eligibility, holdout, timing/content exposure, experiment version, outcomes, costs, and guardrails; add sample-ratio checks | P0; integrates with P1 | Treated and holdout populations reconcile; duplicate outcomes do not move metrics; first readout passes analytics review |
| P3 — Personalization and guest identity | Launch reviewed templates/locales; implement guest-to-account reconciliation, channel consent transfer rules, and cart merge policy | P1 and identity/consent owners | Guest journeys retain assignment; compliance signs off; template and fallback tests pass |
| P4 — Multi-channel and scale hardening | Add SMS/push, distributed provider quotas, jitter/quiet-hour scheduling, circuit breakers, sharded due-time claims, and controlled load shedding | P1-P3 | Sustains at least 2x forecast peak within fire-latency SLO; provider outage game day passes; no correctness checks are shed |
| P5 — Optimization | Evaluate send-time, channel, cadence, offer, and recommendation models against permanent holdout | P2-P4 | A pre-registered experiment improves incremental margin without violating guardrails |

P1 and P2 can proceed in parallel after contracts stabilize. P3 depends on explicit
identity and consent semantics. P4 must complete before major-sale traffic is enabled, and
P5 begins only after measurement and operational reliability are trusted.

## Appendix — Glossary

| Term | Meaning |
|---|---|
| Eligible-abandoned | An abandoned cart with items and at least one reachable, consented, jurisdiction-allowed channel |
| Subject ID | Stable experimentation key retained across guest-to-user promotion |
| Cycle | Counter incremented for each abandonment journey |
| Stage | Reminder position within a cycle (`0`, `1`, `2`, ...) |
| Anchor | `last_activity_at + inactivity_threshold`, from which reminder offsets are measured |
| Idempotency key | `{cart_id}:{cycle}:{stage}`, unique for one trigger |
| Lease | Temporary claim preventing another worker from processing the same job concurrently |
| Exposure | Stored decision-time experiment assignment and version |
| DLQ | Terminal failed-job collection that can be inspected and replayed |
| Effectively once | At-least-once processing combined with storage and provider idempotency |
