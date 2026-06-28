"""Core domain — the data the whole system reasons about.

`models` holds the entities and enums (Cart, CartItem, Identity, ContactHandles,
NotificationJob, and their statuses); `events` holds the messages published on the bus.
These have no dependencies on the infrastructure seams or the pipeline.
"""
