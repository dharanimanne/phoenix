"""Core domain — the data the whole system reasons about.

`models` holds the entities and enums (Cart, User, CartItem, ContactInfo,
NotificationJob, and their statuses); `events` holds the messages published on the bus.
These have no dependencies on the infrastructure seams or the pipeline.
"""
