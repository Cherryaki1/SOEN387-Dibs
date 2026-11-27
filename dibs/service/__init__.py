"""The service layer: one method per use case; idempotency, transactions and
orchestration live here. It depends on the domain and on the
interfaces in ports.py - never on Flask or SQL."""
