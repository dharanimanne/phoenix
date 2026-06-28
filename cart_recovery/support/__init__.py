"""Support services — consulted by the pipeline at trigger time.

`SuppressionEngine` (the should-fire authority + user-keyed consent/frequency guardrails),
`PersonalizationEngine` (trigger-time template rendering), the `experimentation`
package (generic weighted experiments — holdout, timing, content — via
`ExperimentRegistry`), and `MetricsCollector` (incremental-recovery + operational
counters).
"""
