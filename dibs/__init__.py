"""Dibs: assigns and reserves an exact parking spot for every car entering a gated garage.

Layers, each in its own package, dependencies pointing inward:

    interface/   HTTP in, status codes out. Authentication, validation.
    service/     One method per use case. Idempotency, transactions, orchestration.
    domain/      The business rules. Imports nothing but the standard library.
    data/        PostgreSQL behind repository interfaces.
"""
