---
title: Abandoned Cart Recovery System
subtitle: Solution Design & Implementation
---

This document describes the production design for an abandoned-cart recovery system and the companion Python implementation that proves its core behavior. The implementation is single-process and dependency-free at runtime, but its boundaries model replaceable cart, user/guardrail, event, scheduling, experimentation, personalization, and channel services.

## Contents

Goal and scope

Metrics and eligibility

Architecture and communication

Correctness and reliability decisions

Personalization

Guests, identity, and consent

Experimentation and attribution

Scaling and spike handling

Failure modes and edge cases

Companion implementation

Production gaps

Delivery milestones and task breakdown

## 1. Goal and scope

Abandoned-cart recovery sends timely, relevant reminders to shoppers who added items but did not complete checkout. The business objective is incremental margin, not raw conversions: purchases caused by the intervention, net of message and discount costs.

A cart is considered abandoned when it:

- contains at least one item;
- has seen no meaningful activity for a configurable inactivity threshold X; and
- has not been purchased since that activity.

Abandonment is derived by the recovery system; storefront clients never set it directly. The default companion configuration uses X = 15 minutes and reminder offsets of 30 minutes, 1 hour, and 24 hours after the abandonment anchor. Consequently, the first default reminder is 45 minutes after the last activity.

The exercise implementation stops at a mock provider boundary. It produces persisted triggers and records a `[WOULD SEND]` result; it does not contact a real customer.

### Implementation status

| Capability | Companion implementation | Production target |
|---|---|---|
| Cart and trigger state | In-memory by default; optional SQLite stores | Service-owned durable databases (PostgreSQL) |
| Event delivery | Synchronous in-memory bus | Durable, partitioned event backbone |
| Debounce and detection timing | In-memory per-cart watch with live-state validation | DynamoDB debounce keys plus a delayed-delivery queue (Apache Pulsar) |
| Consent and guardrails | User-keyed grants, opt-outs, regional gate; optional SQLite snapshot | Authoritative consent service and auditable policy store |
| Frequency caps | Atomic reserve-before-send with rollback (single-process critical section) | Distributed conditional increment (DB `UPDATE … WHERE count < cap` or Redis `INCR` with guard) |
| Concurrency control | Cart-version compare-and-swap in the SQLite store; monotonic lease fencing token on jobs | Optimistic locking in service DBs; ownership tokens / fenced leases across workers |
| Send commit | Provider acceptance makes FIRED terminal; post-send bookkeeping is best-effort behind a guard | Durable send-intent state machine with out-of-band provider reconciliation |
| Notification delivery | Mock email, SMS, and push adapters | Provider adapters with quotas and idempotency |
| Experiment lineage | Versioned, cart-cycle decision records; sent content recorded per stage | Durable event/warehouse tables |
| Operations | Deterministic ticks, metrics counters, retry and replay | Continuously running workers, SLOs, alerts, tracing, and runbooks |

## 2. Metrics and eligibility

The primary metric is:

> incremental recovery rate = treated recovery rate − holdout recovery rate

Both rates use the same eligible-abandoned population. In the companion scheduler, a cart enters that population only when it has items and at least one channel that is:

- reachable through a current email address, phone number, or push token;
- covered by affirmative marketing consent for that channel; and
- permitted by the configured jurisdiction allow-list.

Eligibility, including a full opt-out (clearing all channel consent), is evaluated before randomization and again immediately before the mock provider call. A consent revocation or lost handle after scheduling therefore suppresses the notification.

| Metric | Definition | Role |
|---|---|---|
| Incremental recovery rate | Treated recovery rate minus holdout recovery rate | Primary |
| Incremental margin per eligible cart | Treated-minus-holdout margin, net of send and discount cost | Success |
| Recovery conversion rate | Recovered eligible carts divided by eligible-abandoned carts | Diagnostic |
| Unsubscribe / complaint rate | Opt-outs or complaints divided by sends | Veto guardrail |
| Cost per incremental conversion | Send and discount cost divided by incremental conversions | Guardrail |
| Schedule-to-fire latency | Actual fire time minus scheduled fire time | Operational SLO |
| Deferred / dead-lettered triggers | Provider-budget deferrals and terminal failures | Operational |

Guardrails have veto power: increased recovery does not justify elevated complaints, invalid consent, or negative incremental margin.

## 3. Architecture and communication

The system separates event time, the abandonment threshold, and reminder offsets. It also separates a trigger becoming due from permission to send. Scheduled jobs contain no rendered content or selected channel; those decisions are made from fresh state.

![Figure 1 — Components, state ownership, and communication paths.](../diagrams/component_diagram.png)

| Component | Responsibility | Communication |
|---|---|---|
| Cart Service / Cart Store | Sole command path for cart lifecycle and recovery state | Publishes activity and purchase events; persists every mutation |
| User Service / User Store | Sole writer for the stable shopper aggregate: contact handles, consent, opt-out, and cross-cart delivery history | Read by eligibility and suppression; keyed on `user_id` |
| Abandonment Detector | Revalidates inactivity and emits CartAbandoned | Consumes cart events and reads current cart state |
| Eligibility Engine | Resolves consented, reachable, jurisdiction-allowed channels | Consulted before enrollment and at dispatch |
| Notification Scheduler | Binds holdout/timing, adds deterministic jitter, and batch-writes unique trigger jobs | Consumes CartAbandoned; writes jobs and schedule-time decisions |
| Job Store | Time-indexed durable triggers with leasing and unique idempotency keys | Claimed by dispatchers; exposes dead jobs for replay |
| Notification Dispatcher | Suppresses, resolves content/channel, renders, revalidates cart state and version, applies channel budget, and publishes | Claims jobs and calls policy, experiment, rendering, and channel adapters |
| Experiment Registry / Exposure Log | Stable assignment and decision-time lineage | Consulted at schedule and trigger time; outcomes use stored assignments |
| Personalization Engine | Selects a versioned template and renders from current cart context | Called at trigger time |
| Metrics Collector | Tracks denominators, outcomes, decisions, deferrals, skips, and failures | Updated at decision and outcome points |

Main-flow communication is asynchronous in the production design. The companion uses a synchronous event bus for deterministic execution. Policy and rendering calls are direct in-process calls in the companion and low-latency service or feature-store reads in a distributed deployment.

### Production architecture: pre-detector debounce and delayed delivery

The companion debounces per-cart abandonment checks inside one process. At production scale the same logic moves in front of the detector so that bursts are collapsed before they create work, and timers survive process loss. The mechanism is described first, then the concrete technologies chosen for it.

**Durable cart-state and debounce keys.** Every cart write lands in a durable, keyed store that holds, per `cart_id`, a `last_updated_time` (the latest meaningful activity) and a `last_publish_time` (when an abandonment check was last enqueued). Writes are **conditional on the incoming event timestamp**: an update is applied only when its timestamp is newer than the stored `last_updated_time`, so reordered or duplicated events cannot corrupt the cart's view of "most recent activity". A long **time-to-live (about 48 hours)** lets the store reclaim completed carts automatically rather than through a separate cleanup job. In the production design this store is **Amazon DynamoDB** (conditional writes plus item TTL map directly onto these requirements).

**Debounce before the detector.** A cart activity does not immediately schedule a check. The cart service enqueues an abandonment-check message only when `last_publish_time` is older than a debounce threshold (about 15 minutes); otherwise the in-flight check still covers the cart and the event is dropped. This collapses a storm of rapid edits to one pending check per cart and shields every downstream stage.

**Delayed delivery.** The abandonment-check message is published to a queue that delivers it after a fixed delay. To honour the `threshold + 60 s` detection SLO in §8, that delay must be the inactivity window plus a small headroom (about 15 min + 60 s), **not** the inactivity window plus a further 15 minutes — an earlier "~30 min" figure here was inconsistent with the SLO and is corrected in §10 (review finding 4). In the production design this is an **Apache Pulsar** topic using its native delayed-delivery support. When the message is delivered, the detector re-reads the cart and compares the message against the current `last_updated_time`: if the shopper acted in the meantime, the cart is not yet idle and the check is dropped or re-deferred. The scheduler then anchors notification offsets on `last_updated_time`, so timing reflects real idle time rather than queue mechanics.

**Re-scheduling and state verification at dispatch.** Because delayed delivery is best-effort, a message can be consumed "too early" — before the cart is genuinely due. The dispatch layer therefore re-checks the due window and **re-schedules (re-enqueues) rather than firing** when a job arrives early. Before any send it verifies **cart state, not merely timestamps**: a completed purchase, an emptied cart, or a fresh opt-out suppresses the notification even if the timing looks valid. This is the same suppression authority the companion already enforces, applied against durable production state.

| Mechanism | Companion implementation | Production technology |
|---|---|---|
| Cart and recovery state | In-memory dict / SQLite JSON snapshot | PostgreSQL (cart service), DynamoDB cart-state/debounce keys |
| Out-of-order protection | Single-threaded deterministic ticks | DynamoDB conditional writes guarded by event timestamp |
| Burst debounce | Per-cart in-memory watch (`DueHeap`) | DynamoDB `last_publish_time` threshold check |
| Delayed abandonment check | `FakeClock` advance + due-heap drain | Apache Pulsar delayed delivery (~threshold + 60 s) |
| Automated state cleanup | Process exit / test teardown | DynamoDB item TTL (~48 h) |
| User consent and frequency | In-memory / SQLite `UserStore` | PostgreSQL (user service) |
| Too-early / not-yet-due trigger | Re-validate at tick and skip | Dispatch re-enqueue to Pulsar |

![Figure 2 — Production topology: pre-detector debounce, delayed delivery, and durable per-service stores.](../diagrams/production_diagram.png)

## 4. Correctness and reliability decisions

### Detection and anchoring

Each cart is evaluated against its authoritative `last_activity_at`. When the inactivity threshold has elapsed, the detector marks the cart abandoned and anchors the journey at:

> abandoned_at = last_activity_at + inactivity_threshold

This prevents coarse worker ticks from shifting every reminder. The companion watch is in-memory and re-anchors to the latest activity; production replaces the process-local watch with the DynamoDB debounce keys and the Pulsar delayed check described in §3, so timers survive restarts.

### Minimal, idempotent trigger jobs

A job stores only:

> {job_id, cart_id, fire_at, stage, cycle, idempotency_key, status, attempts, lease_until, lease_token}

The idempotency key is `{cart_id}:{cycle}:{stage}`. Both stores reject duplicate keys, and the SQLite implementation enforces a unique index. The scheduler batch-inserts all stages in one transaction, so redelivery of CartAbandoned does not create duplicate pending work or overwrite an in-flight job. The `lease_token` is a monotonic fencing token (see *Optimistic concurrency and lease fencing* below).

### Dispatch sequence

![Figure 3 — Debounced detection, eligibility-first scheduling, and trigger-time dispatch decisions.](../diagrams/flow_diagram.png)

For each due job, the dispatcher:

- claims it under a prototype lease;
- re-schedules the job if it was consumed before its due window (production delayed-delivery race);
- checks live suppression state, including cart state, and successful-send idempotency;
- resolves the content experiment and an eligible channel;
- renders from the current cart;
- re-reads the cart and unconditionally rechecks suppression and channel eligibility;
- skips an earlier stage if a later stage for the journey is already due;
- defers the job if the channel's per-tick budget is exhausted;
- **reserves the user's frequency slot atomically** (the authority for the cap), releasing it if the publish then fails;
- publishes to the idempotent mock provider; and
- marks FIRED — **terminal once the provider accepts** — and records the content decision and remaining bookkeeping best-effort.

The fresh cart and policy recheck catches purchases and consent changes during rendering. It cannot eliminate the interval around an external provider call. The mock deduplicates keys, but production needs provider idempotency plus durable send reconciliation.

### Atomic frequency reservation

The per-day and rolling-window frequency caps are customer-fatigue and compliance limits, so they must hold under concurrency, not just on a single-threaded read. The `SuppressionEngine` *reads* the user's send counts as a cheap pre-check, but the authoritative decision is a **reserve-before-send**: `UserService.reserve_send` re-checks both caps and commits the increment in one step, and the dispatcher calls it immediately before publishing. Two triggers for the same user can both pass the suppression read, but only one can win the reservation, so a daily cap of one sends exactly once. A failed publish calls `release_send` to return the slot, so a transient provider error does not permanently consume a cap. The read-check-write runs under a per-service lock, so it is a genuine single-process critical section that holds under concurrent dispatch threads (verified by a two-thread reservation test; see §10, review finding 1). Production still needs a distributed atomic conditional increment (a database `UPDATE … SET count = count + 1 WHERE count < cap`, or a Redis `INCR` guarded by a compare) with the same reserve/rollback semantics and a reconciliation sweep for reservations whose send outcome was lost.

### Send-intent and reconciliation

Once the provider **accepts** a send, the job is terminal: FIRED is persisted first, and the remaining bookkeeping (cart notification counter, exposure lineage, metrics) runs behind a guard that only logs a reconciliation warning on failure. This closes a duplicate-delivery hole — previously a failure in one of those independent post-send writes pushed the already-delivered job back to PENDING and a retry sent it again. The retry path also refuses to revert a FIRED job. Production should make this explicit as a durable **send-intent state machine** — `PENDING → SENDING → SENT(provider_ref)` written transactionally around the provider call — plus an out-of-band reconciliation job that resolves intents stuck in `SENDING` against the provider's idempotency ledger (the irreducible crash-after-acceptance window).

### Optimistic concurrency and lease fencing

Two state races are now guarded in the durable layer rather than merely asserted:

- **Cart compare-and-swap.** Every `CartService` mutation bumps `Cart.version` once. The `SqliteCartStore` persists `version` as a column and writes with a conditional `UPDATE … WHERE version = expected`; a row that moved on under the writer matches zero rows and raises `ConcurrencyError` instead of the old unconditional `INSERT OR REPLACE` clobbering it. Production uses the same optimistic-locking pattern in the normalized service databases.
- **Lease fencing token.** A job lease previously set only `lease_until`, so a zombie worker whose lease had expired could still write over a job a second worker had reclaimed. Each claim now bumps a monotonic `lease_token`; a write whose carried token is older than the latest claim's is rejected. Both stores hand the worker a **snapshot** of the job — the `SqliteJobStore` via its row mapping, the `InMemoryJobStore` via `dataclasses.replace` — so the token each worker carries is frozen at claim time and a reclaim genuinely fences the original (see §10, review finding 2). Production pairs fenced leases (or `FOR UPDATE SKIP LOCKED` ownership) with the same token check at every state transition.

These are single-process analogues that make the guarantees real and testable; the distributed equivalents are the production target.

### Cancellation and re-abandonment

A purchase proactively cancels pending jobs, but trigger-time state remains authoritative. Every abandonment increments a cycle counter. Jobs from older cycles are suppressed, and cross-cycle cooldowns prevent a returning shopper from immediately restarting at stage 1.

### Failure isolation and replay

Each claimed job is processed independently. A transient returned failure or exception increments attempts and reschedules with exponential backoff; it does not abort sibling jobs in the batch. `PermanentDeliveryError` transitions directly to DEAD, while exhausted transient failures do so after the configured attempt count. `Runtime.replay_dead()` resets one or all dead jobs for controlled replay.

The companion's DEAD status and replay API model a DLQ. Production should add an operator-facing queue/table, audit records, authorization, and replay rate controls.

## 5. Personalization

Messages are rendered at trigger time from live cart and contact context:

- first name, with a neutral fallback for guests;
- highest-value cart line as the anchor item;
- item quantity and number of additional distinct items;
- current total and currency;
- locale, country, attempt number, and abandonment cycle; and
- experiment-selected content family and channel order.

Templates are versioned data selected by rules. The companion includes email, SMS, and push templates, control and discount families, a Spanish email example, and attempt-based copy. A production renderer would add reviewed template storage, link generation, inventory policy, promotion eligibility, and a defined fallback for upstream cart-data failure. The companion does not currently carry a cart snapshot in the trigger.

## 6. Guests, identity, and consent

Reachability and permission are separate. A guest email captured during checkout does not automatically authorize marketing. The shopper is modeled as a first-class `User` aggregate, written through the User Service and persisted in the User Store, which records affirmative consent independently for email, SMS, and push; the Eligibility Engine intersects those grants with current handles and the configured region policy.

The `User` aggregate is keyed on a stable `user_id`, pinned when the cart is created and preserved across a guest-to-account promotion (the identity `kind` flips and an `account_ref` is recorded, but the key does not change). Consent, opt-out, and the per-day and rolling-window **frequency caps are therefore properties of the stable user, not of the mutable identity reference**. A guest-to-known promotion cannot reset a frequency cap or drop an opt-out, because all guardrails are looked up by `cart.user_id`. Production identity stitching still needs to define cart-merge conflict rules when two previously distinct users are reconciled, but consent and frequency state no longer reset at promotion.

With SQLite-backed stores, cart state, the user aggregate (consent, opt-outs, daily and rolling-window send counters), and scheduled jobs all survive a runtime restart; `tests/test_durable_recovery.py` restarts the whole runtime and still fires a scheduled job. The in-memory defaults remain useful for tests and demonstrations.

## 7. Experimentation and attribution

The system maintains a permanent no-notification holdout alongside timing and content experiments. Assignment uses SHA-256 over a stable subject, experiment name, and registry salt, making it deterministic and independent across experiments. IDENTITY experiments divert on `cart.user_id` — the same stable key that anchors consent and frequency — so identity stitching never re-buckets a shopper mid-journey.

Timing binds at schedule time because it determines `fire_at`. Content and channel order bind at trigger time so new creative does not require rewriting persisted jobs.

Experiment decision records include:

> {cart_id, user_id, experiment, arm, experiment_version, cycle, decision_point, timestamp}

The key includes cart, cycle, experiment version, and decision point, so two carts owned by one user remain distinct. Schedule-time holdout/timing decisions are recorded during enrollment; content is recorded per stage only after a successful mock send. Outcomes are attributed by joining the stored exposure assignment, not by recomputing from live config, so a purchase reads the exact cart-cycle holdout decision. These records do not claim that a person opened or read a message.

In the companion, exposures, outcome deduplication, and aggregate metrics are in-memory. Production must persist them and require a new immutable experiment version/salt whenever arms, weights, targeting, or payload meaning changes.

### Measuring strategy effectiveness

The companion proves the *machinery* — deterministic assignment, immutable lineage, and a holdout-versus-treated incremental rate — but it does not yet *evaluate* which timing or content actually works. A production measurement contract adds:

- **Per-arm and per-version outcome join.** Attribute each recovery to the stored timing *and* content arm (and their `experiment_version`) by joining the exposure lineage, not only the holdout flag, so per-variant incremental recovery and margin are comparable. Today only the schedule-time holdout decision is joined.
- **Attribution window.** Count a purchase as a recovery only within a defined window after exposure (for example 72 hours), recorded with the outcome, so late organic purchases are not over-credited to the program.
- **Sample-ratio-mismatch (SRM) monitoring.** Alarm when realized arm proportions diverge from configured weights (a chi-square test on exposure counts); an SRM failure invalidates a readout and usually signals an assignment or logging bug.
- **Valid inference.** Pre-register metrics; apply sequential-testing or fixed-horizon analysis with multiple-comparison correction across arms; gate launches on guardrail non-regression (opt-out/complaint rate, cost per incremental conversion).
- **Cannibalization and novelty controls.** Hold a fraction back per arm to separate incremental lift from purchases that would have happened anyway, and monitor engagement decay from over-notification.

## 8. Scaling and spike handling

Flash sales create correlated abandonment cohorts, which can make millions of reminders due at the same offsets. The design uses several complementary controls:

- **Pre-detector debounce:** DynamoDB `last_publish_time` keys collapse rapid edits to one pending check per cart before any downstream work is created.
- **Durable buffering:** the Pulsar delayed-delivery topic, event backbone, and job store absorb bursts.
- **Batch scheduling:** all stages for an abandonment are inserted in one transaction.
- **Time-oriented claiming:** production workers query due-time buckets under leases.
- **Deterministic per-job jitter:** `hash(idempotency_key) % jitter_window` spreads a synchronized cohort reproducibly.
- **Provider protection:** an optional per-channel per-tick budget defers excess due jobs without dropping them.
- **Failure isolation:** one provider exception cannot poison the claimed batch.
- **Stale-stage collapse:** when several stages are overdue, only the latest one fires.
- **Backlog-driven scaling:** due-job lag and queue depth are better signals than CPU.

The companion verifies burst draining, jitter spreading, and local channel deferral. The per-tick budget is process-local; production needs distributed provider quotas, retry jitter, circuit breakers, and explicit late-message/drop policies. Time buckets and DynamoDB partitions should be sub-sharded when a single hot key exceeds one partition's write or claim rate.

### Worked capacity estimate

These choices need numbers, not just a topology. Illustrative sizing (replace with measured traffic before launch):

- **Volume.** 50 M daily active carts, ~20% abandonment → ~10 M abandonments/day. Steady state ≈ 116/s; a flash sale concentrating a day's cohort into one hour → ~2,800/s, with correlated spikes far higher. Three reminder stages → up to ~3× that in due triggers.
- **SLO.** Schedule-to-fire P99 ≤ 60 s; abandonment-detection latency ≤ inactivity threshold + 60 s; zero sends after a known purchase or revoked consent (a correctness SLO, never traded for throughput).
- **Debounce store (DynamoDB).** One item per active cart, conditional write per edit. At a P99 ~6 edits/cart that is ~3.5 K WCU steady, ~17 K WCU at flash peak; partition on `cart_id` (well distributed) with a 48 h TTL sweeping completed cycles. A single hot campaign key is sub-sharded with a salt suffix.
- **Delayed queue (Pulsar).** Sized for the *due* rate, not the backlog: ~350 msg/s steady, ~8.5 K/s peak; partition count = ceil(peak ÷ per-partition throughput) with headroom, keyed by `cart_id` for ordering.
- **Job store / claim throughput.** Partition due-time buckets so no single claim shard exceeds its write/lease rate; target each worker draining a bounded batch under lease within the fire SLO; scale workers on due-job lag, not CPU.
- **Cost sketch.** Dominated by provider send fees and per-message DynamoDB/Pulsar operations; the per-channel budget and stale-stage collapse cap provider spend during spikes. Quantify cost-per-incremental-conversion against the margin objective before enabling discounts.

### Debounce-to-queue outbox protocol

The debounce record and the delayed-check enqueue are a dual write: if the DynamoDB `last_publish_time` update commits but the Pulsar publish fails, the only abandonment check for that cart can be silently suppressed. Production must make the two atomic via an outbox: either (a) write the intended check to a DynamoDB outbox/stream in the same conditional write and relay it to Pulsar from the stream (DynamoDB Streams + a relay, at-least-once with idempotent consumers), or (b) treat the stream as the source of truth and derive the debounce state from it. The detector's live-state revalidation already makes a duplicate delayed check harmless, so at-least-once relay is safe; the unsafe case is *losing* the check, which the outbox removes.

## 9. Failure modes and edge cases

![Figure 4 — Lifecycle sequence, including debounce, delayed delivery, persistence, consent, purchase cancellation, and replay.](../diagrams/sequence_diagram.png)

| Scenario | Current handling | Production follow-up |
|---|---|---|
| Duplicate abandonment event | Unique idempotency key makes scheduling a no-op | Persist consumer-event ledger where semantic keys are insufficient |
| Out-of-order cart events | Single-threaded deterministic ticks | DynamoDB conditional writes guarded by event timestamp |
| Duplicate purchase event | One recovery per cart/cycle in the runtime ledger | Durable outcome table with a unique semantic key |
| Purchase during render | Version compare-and-swap rejects the stale cart write; fresh suppression recheck | Transactional send intent; document irreducible provider race |
| Concurrent triggers exceed a frequency cap | Atomic reserve-before-send wins once; loser skipped, failed publish releases the slot | Distributed conditional increment with reconciliation |
| Bookkeeping fails after provider acceptance | FIRED is terminal; post-send writes are best-effort and never re-deliver | Durable send-intent record reconciled against the provider ledger |
| Zombie worker writes after lease expiry | Monotonic fencing token rejects the stale-lease write | Fenced leases / ownership tokens across distributed workers |
| Consent revoked after schedule or during render | Final eligibility check finds no permitted channel | Consume consent events and proactively cancel where useful |
| Message consumed too early | Re-validated at tick and skipped | Dispatch re-enqueues the delayed check until genuinely due |
| Runtime restart after scheduling | SQLite cart, job, and user stores allow the job to fire | Persist exposure/outcome lineage and operational metrics |
| Runtime restart before abandonment | Process-local detector watch is lost | DynamoDB debounce keys plus Pulsar delayed check survive restart |
| Provider timeout or exception | Per-job exponential retry; siblings continue | Retry jitter, circuit breaker, and provider-specific SLO |
| Permanent provider error | Immediate DEAD status | Audited DLQ with controlled replay and suppression feedback |
| Synchronized cohort | Per-job jitter, local channel budget, and stale-stage collapse | Distributed rate limits and capacity-tested sharding |
| Cart resumed or re-abandoned | Status and cycle suppression | Retention and cleanup policies (DynamoDB TTL) for completed cycles |
| Quiet hours or user timezone | Not implemented | Window-aware scheduling; jitter constrained inside allowed window |
| Stale inventory or price | Render reads current cart values | Inventory policy and explicit fallback behavior |

## 10. Companion implementation

The package is organized by architectural role:

| Layer | Modules | Role |
|---|---|---|
| Root | `config.py, runtime.py` | Tunables, composition root, deterministic tick loop, DLQ replay |
| Core | `models.py, events.py` | Cart/user/job entities, stable `user_id`, cycle/version state, event contracts |
| Infrastructure | `clock.py, event_bus.py, job_store.py, cart_store.py, user_store.py, due_heap.py, channels.py` | Replaceable in-memory and SQLite seams plus mock providers |
| Pipeline | `cart_service.py, user_service.py, detector.py, scheduler.py, dispatcher.py` | Detect, schedule, validate, render, publish, retry, and record outcomes |
| Support | `eligibility.py, suppression.py, personalization.py, targeting.py, experimentation/, metrics.py` | Consent, policy, content, assignment, lineage, and analytics |

Run the demonstration and complete test suite with:

```
python3 demo.py
python3 -m unittest discover -s tests -t .
```

The current suite contains 105 deterministic tests. It covers abandonment anchoring, activity resets, personalization, consent and jurisdiction, guest channels, stable identity promotion, user-keyed frequency and consent guardrails, experiment targeting and exposure lineage, duplicate scheduling and outcomes, SQLite restart recovery of cart, user, and job state, purchase races, failure isolation, DLQ replay, jitter spreading, channel budgets, cancellation, cooldowns, frequency caps, and burst draining. The distributed-correctness invariants added for this review are tested directly, each against the interaction it claims to cover: atomic frequency reservation under two genuinely concurrent threads and rollback (`test_frequency_reservation`), idempotent metrics on a replayed abandonment (`test_replay_idempotent_metrics`), no re-delivery when bookkeeping fails after provider acceptance (`test_crash_after_acceptance`), cart compare-and-swap rejecting a stale write (`test_optimistic_locking`), and lease-fencing rejecting a zombie worker without a defensive copy (`test_lease_fencing`).

### Review findings: known issues and overstated claims

A review of the demoable codebase surfaced five issues. They are recorded here rather than papered over, because the most defensible version of this submission is the one that states precisely what it does and does not guarantee. Findings 1–3 were concrete defects and have been fixed (each with a test that exercises the interaction it names); finding 4 was a design-document inconsistency, now corrected; finding 5 is a standing scope judgement.

1. **Frequency reservation was not atomic under real concurrency.** `UserService.reserve_send` (`cart_recovery/pipeline/user_service.py`) was an ordinary read–check–write with no lock, so two triggers for one user could both read headroom and both commit. The original `test_frequency_reservation` "two racing reservations" case called the method **sequentially**, so it never exercised the interleaving it named. **Resolved:** the read-check-write (and the matching `release_send`/`record_send` mutators) now run under a per-service lock — a genuine single-process critical section — and `tests/test_frequency_reservation.py` drives it with two real threads forced to interleave at the cap check, asserting exactly one of two reservations wins against a cap of one. This is the single-process realisation of the cap; the cross-process target remains a distributed conditional increment (DB `UPDATE … WHERE count < cap` / Redis `INCR` with a guard), because a `SqliteUserStore` read-modify-write across statements is still not atomic between processes.

2. **In-memory lease fencing did not hold under the natural interaction.** `InMemoryJobStore.claim_due` returned the store's **live** `NotificationJob` object (`cart_recovery/infrastructure/job_store.py`), so a reclaiming worker and the original worker shared one instance and both saw the bumped token — the stale worker's `update` then passed the fence. The original test masked this by copying the worker's object (`replace(worker_a)`). **Resolved:** `claim_due` now returns a `dataclasses.replace` **snapshot**, freezing the token each worker claimed with, so a reclaim genuinely fences the original; `tests/test_lease_fencing.py` now exercises the natural interaction with no defensive copy. The `SqliteJobStore` was already sound here (its `UPDATE … WHERE lease_token = ?` operates on row snapshots).

3. **Replayed abandonment corrupted experiment metrics.** Jobs and exposures dedupe on the idempotency key, but `NotificationScheduler.on_abandoned` recorded the holdout exposure and incremented `record_abandoned` — the eligible-treated denominator — on *every* invocation, **before** the deduplicating job insert (`cart_recovery/pipeline/scheduler.py`). Replaying one `CartAbandonedEvent` moved that denominator from one to two while the job count stayed at three, biasing the incremental-recovery rate. **Resolved:** the scheduler now guards all metric/exposure recording behind a once-per-`{cart_id, cycle}` set (the in-process analogue of a persisted consumer-event ledger), so a replayed event is a no-op for measurement as well as for job creation; `tests/test_replay_idempotent_metrics.py` replays the event and asserts the denominator, exposures, and scheduled counter are unchanged.

4. **The proposed production timer violated its own detection SLO.** §3 originally proposed a fixed ~30-minute delayed abandonment check for a 15-minute inactivity threshold, while §8 promises detection within `threshold + 60 s` — a single-activity cart would not be evaluated until ~30 minutes, ~15 minutes past the SLO. **Resolved (document only):** §3 and the production-technology table now specify the delayed-delivery headroom as `threshold + ~60 s`, consistent with the SLO. The companion code never had this defect — its detector arms at `last_activity + threshold` and re-validates on each tick, so no constant changed; the inconsistency was confined to the production narrative. Reminder *anchoring* was unaffected throughout (offsets are measured from `last_activity + threshold`).

5. **Breadth displaced precision.** The submission is ~5,600 lines of Python plus this design document, implementing dispatch, metrics, experimentation, fatigue, multiple stores, four diagrams, and a production rollout plan for an exercise centred on detection and scheduled triggers. The ambition is genuine and much of it is sound, but the cost showed: the guarantees in items 1–3 were overstated until fixed, the "throughput" test drains only 250 in-memory carts in a single process (`tests/test_throughput.py`), and some test names asserted properties the tests did not exercise. This is recorded as a standing judgement, not a defect to patch: fewer, defensible invariants — each tested against the interaction it claims to cover — read as stronger staff-level work than a broad surface with misleading names.

## 11. Production gaps

The companion proves behavior; it is not a deployable production service.

**Durability is narrower than "durable recovery" suggests, and is stated precisely here.** What survives a restart through the SQLite stores: the cart aggregate, the user aggregate (consent, opt-out, frequency counters), and scheduled jobs — all keyed on a stable `user_id`. What does **not** survive in the companion: the detector's in-memory abandonment **watches** (a restart between a cart's last activity and its abandonment check loses the timer, so the cart can stay ACTIVE until new activity re-arms it), and the experiment **exposure lineage and outcome-dedup set** (a restart after scheduling but before purchase loses the holdout assignment, so a later recovery is not attributed). Both are disclosed limitations, not silent ones; production removes them by moving timers in front of the detector (DynamoDB debounce keys + Pulsar delayed delivery, which are themselves durable) and by persisting the exposure/outcome lineage, each with an explicit restart-recovery objective.

Important work that remains:

- replace the synchronous event bus with a durable, keyed broker and transactional outbox;
- move debounce and abandonment timing in front of the detector using DynamoDB debounce keys (conditional writes, ~48 h TTL) and an Apache Pulsar delayed-delivery topic, so timers survive before a cart reaches ABANDONED;
- add dispatch-layer re-scheduling for messages consumed before their due window, and verify durable cart state (not only timestamps) at dispatch;
- persist experiment exposures, outcome idempotency, and business/operational metrics;
- replace SQLite JSON snapshots with normalized, concurrency-safe service databases (PostgreSQL for the cart and user services);
- integrate an authoritative consent and identity service, including guest-to-account merge reconciliation and cart-merge conflict rules;
- add real provider adapters, distributed quotas, circuit breakers, retry jitter, and accepted-message reconciliation;
- enforce quiet hours, timezone policy, retention, and late-message expiration;
- harden security and privacy: redact PII in logs (the companion's mock channel logs destination handles and full message bodies at INFO — production must hash/truncate handles, drop bodies, and gate any payload behind audited DEBUG), capture consent-evidence provenance (source, timestamp, version) for every send, enforce retention/deletion and right-to-erasure across cart/user/exposure stores, and put audit and least-privilege access controls on PII and DLQ replay;
- add tracing, dashboards, alerting, operator authorization, and audited DLQ replay; and
- validate partitioning and capacity with measured peak traffic rather than assumed scale.

## 12. Delivery milestones and task breakdown

The companion code is a behavior prototype. Production delivery should proceed in measured stages, with the holdout and attribution contract present from the first customer launch.

| Milestone | Tasks | Dependencies | Exit criteria |
|---|---|---|---|
| P0 — Contracts and foundations | Finalize event/job/consent/exposure schemas; provision broker, DynamoDB debounce table, Pulsar topic, and service databases; implement outbox and observability baseline | None | Versioned contracts reviewed; replay and schema compatibility tested; dashboards receive synthetic traffic |
| P1 — Durable single-channel pilot | Implement DynamoDB debounce + Pulsar delayed abandonment checks, unique SQL scheduling, cart/consent reads, dispatch re-scheduling and state verification, email provider idempotency, suppression, cancellation, and DLQ operations | P0 | One region and one channel run end-to-end; restart and duplicate-event tests pass; no send after known purchase or revoked consent |
| P2 — Trustworthy experimentation | Persist eligibility, holdout, timing/content exposure, experiment version, outcomes, costs, and guardrails; add sample-ratio checks | P0; integrates with P1 | Treated and holdout populations reconcile; duplicate outcomes do not move metrics; first readout passes analytics review |
| P3 — Personalization and guest identity | Launch reviewed templates/locales; implement guest-to-account reconciliation, channel consent transfer rules, and cart merge policy | P1 and identity/consent owners | Guest journeys retain assignment; compliance signs off; template and fallback tests pass |
| P4 — Multi-channel and scale hardening | Add SMS/push, distributed provider quotas, jitter/quiet-hour scheduling, circuit breakers, sharded due-time claims and DynamoDB partitions, and controlled load shedding | P1–P3 | Sustains at least 2× forecast peak within fire-latency SLO; provider outage game day passes; no correctness checks are shed |
| P5 — Optimization | Evaluate send-time, channel, cadence, offer, and recommendation models against permanent holdout | P2–P4 | A pre-registered experiment improves incremental margin without violating guardrails |

P1 and P2 can proceed in parallel after contracts stabilize. P3 depends on explicit identity and consent semantics. P4 must complete before major-sale traffic is enabled, and P5 begins only after measurement and operational reliability are trusted.

### Rollout, rollback, ownership, and effort

Effort is a rough order of magnitude for a small team; treat as planning input, not commitment.

| Milestone | Owner | Effort | Rollout and rollback |
|---|---|---|---|
| P0 — Contracts and foundations | Platform / messaging | ~4–6 weeks | Provision behind flags; no customer traffic. Rollback = tear down infra; contracts versioned for compatibility |
| P1 — Durable single-channel pilot | Recovery service team | ~6–8 weeks | Ship dark, then ramp by traffic percentage in one region/one channel; kill-switch flag disables sends while still recording would-send. Rollback = flag off; jobs drain harmlessly |
| P2 — Trustworthy experimentation | Data/experimentation + recovery | ~4–6 weeks (parallel with P1) | Start at 100% measurement, 0% treatment, validate SRM and lineage, then enable holdout split. Rollback = collapse to holdout-only; outcomes remain attributable |
| P3 — Personalization and guest identity | Recovery + identity/consent owners | ~5–7 weeks | Per-locale/template canary; consent-transfer rules behind a flag. Rollback = revert to default template family; promotion path no-ops to guest behavior |
| P4 — Multi-channel and scale hardening | Recovery + platform SRE | ~6–10 weeks | Add SMS/push channel-by-channel with per-channel quotas; load-test to ≥2× peak; game-day a provider outage before a major sale. Rollback = disable a channel's flag; circuit breaker sheds load without shedding correctness checks |
| P5 — Optimization | Data science + recovery | ongoing | Pre-registered experiments against the permanent holdout; any model ships behind a flag and is reverted on guardrail regression |

Every stage ships behind a flag, ramps by traffic percentage, and has a single-flag kill-switch; the permanent holdout and the correctness SLOs (no send after purchase or revoked consent) are never disabled by a rollout or a load-shedding control.

## Appendix — Glossary

| Term | Meaning |
|---|---|
| Eligible-abandoned | An abandoned cart with items and at least one reachable, consented, jurisdiction-allowed channel |
| User ID | Stable key for the shopper `User` aggregate; retained across guest-to-account promotion and used for consent, frequency caps, and IDENTITY experiment bucketing |
| Cycle | Counter incremented for each abandonment journey |
| Stage | Reminder position within a cycle (0, 1, 2, …) |
| Anchor | `last_activity_at + inactivity_threshold`, from which reminder offsets are measured |
| Idempotency key | `{cart_id}:{cycle}:{stage}`, unique for one trigger |
| Lease | Prototype claim window; production also needs atomic claim ownership |
| Debounce key | DynamoDB `last_publish_time` / `last_updated_time` per cart, written conditionally on event timestamp, used to collapse bursts before the detector |
| Exposure | Companion name for stored experiment-decision telemetry; not proof of a human read |
| DLQ | Terminal failed-job collection that can be inspected and replayed |
| Idempotent mock delivery | Reusing a successful idempotency key returns the prior mock result |
