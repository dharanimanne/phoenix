"""Infrastructure seams — the swappable boundaries.

`Clock`, `EventBus`, `JobStore` (in-memory + SQLite), and `NotificationChannel` are
interfaces whose in-memory implementations here are replaced by durable infrastructure
(a real broker, a partitioned SQL job table, real provider adapters) in production
without changing the logic above them.
"""
