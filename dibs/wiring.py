"""The composition root: the one place that knows every layer and connects them.

Swapping PostgreSQL for the in-memory double, or real Stripe for the mock, is
an edit here (or an environment variable), never in the service or domain.
"""

import logging
from dataclasses import dataclass

from .data.db import engine_for
from .data.migrate import current_version, latest_available
from .data.rate_limits import SqlRateLimiter
from .data.sql import SqlUnitOfWork
from .integration.stripe import StripeGateway
from .interface.auth import JwtTicketIssuer, TokenVerifier
from .interface.contract import Contract
from .service.assignments import AssignmentService
from .service.garages import GarageService
from .service.payments import PaymentService
from .service.support import ServiceSettings, utc_now

log = logging.getLogger("dibs.wiring")


@dataclass
class Services:
    assignments: AssignmentService
    payments: PaymentService
    garages: GarageService


class Container:
    """Everything the interface layer needs, built once at startup."""

    def __init__(self, settings, services, verifier, contract, rate_limiter,
                 readiness_problems=lambda: [], clock=utc_now):
        self.settings = settings
        self.services = services
        self.verifier = verifier
        self.contract = contract
        self.rate_limiter = rate_limiter
        self.readiness_problems = readiness_problems
        self.clock = clock


def service_settings(settings):
    return ServiceSettings(
        spot_locking=settings.spot_locking,
        race_delay_seconds=settings.demo_race_delay_ms / 1000.0,
        payment_give_up_seconds=settings.payment_give_up_seconds,
        reconcile_after_seconds=settings.reconcile_after_seconds,
        success_url=settings.payment_success_url,
        cancel_url=settings.payment_cancel_url,
    )


def build_services(uow_factory, tickets, gateway, svc_settings, clock=utc_now):
    return Services(
        assignments=AssignmentService(uow_factory, tickets, svc_settings, clock),
        payments=PaymentService(uow_factory, gateway, svc_settings, clock),
        garages=GarageService(uow_factory, svc_settings, clock),
    )


def gateway_for(settings):
    return StripeGateway(settings.stripe_api_base, settings.stripe_secret_key, settings.stripe_timeout_seconds)


def build_api(settings):
    settings.require("idp_public_key", "ticket_private_key", "ticket_public_key", "stripe_webhook_secret")
    engine = engine_for(settings)

    def uow_factory():
        return SqlUnitOfWork(engine)

    tickets = JwtTicketIssuer(settings.ticket_private_key, settings.ticket_issuer,
                              settings.api_audience, settings.ticket_ttl_hours)
    verifier = TokenVerifier(settings.api_audience, settings.idp_issuer, settings.idp_public_key,
                             settings.ticket_issuer, settings.ticket_public_key)
    # The API never calls the provider itself (only the worker does), but the
    # payment service is built with a gateway so both processes share one wiring.
    services = build_services(uow_factory, tickets, gateway_for(settings), service_settings(settings))

    def readiness_problems():
        try:
            version, expected = current_version(engine), latest_available()
        except Exception as err:  # readiness must answer, never crash
            log.warning("readiness check failed", extra={"error": str(err)})
            return ["database unreachable"]
        return [] if version >= expected else [f"schema at version {version}, expected {expected}"]

    if settings.spot_locking != "pessimistic":
        log.warning("SPOT LOCKING DISABLED - demonstration mode, the race is NOT prevented")
    return Container(settings, services, verifier, Contract(settings.contract_path),
                     SqlRateLimiter(engine), readiness_problems)
