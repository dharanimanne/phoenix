"""Pipeline — the event-flow stages from cart activity to a fired trigger.

`CartService` (source of truth, publishes events) -> `AbandonmentDetector` (debounced
checks) -> `NotificationScheduler` (writes time-indexed jobs) -> `NotificationDispatcher`
(resolves, publishes, marks FIRED, retries/DLQs). Each stage maps onto a deployable
service in the production design.
"""
