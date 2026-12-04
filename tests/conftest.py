"""Shared fixtures. Unit tests need no database and no network: the service layer
runs on the in-memory double, the HTTP layer on Flask's test client."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dibs.config import Settings
from dibs.data.memory import MemoryDatabase
from dibs.data.rate_limits import MemoryRateLimiter, NoRateLimiter
from dibs.domain.model import Garage, Spot, Tariff
from dibs.interface.app import create_app
from dibs.interface.auth import JwtTicketIssuer, TokenVerifier
from dibs.interface.contract import Contract
from dibs.service.ports import CheckoutSession, CheckoutStatus, GatewayError, PaymentGateway
from dibs.service.support import ServiceSettings
from dibs.tools import idp
from dibs.tools.keys import keypair_pem
from dibs.wiring import Container, build_services

ROOT = Path(__file__).resolve().parent.parent
AUDIENCE = "https://api.dibs.example"
IDP_ISSUER = "https://id.dibs.example"
TICKET_ISSUER = "https://api.dibs.example/tickets"
GARAGE = "grg_t"
OTHER_GARAGE = "grg_other"


class FakeClock:
    def __init__(self):
        self.now = datetime.now(timezone.utc).replace(microsecond=0)

    def __call__(self):
        return self.now

    def advance(self, **delta):
        self.now += timedelta(**delta)


class FakeGateway(PaymentGateway):
    """A payment provider we control: up, down, or rejecting."""

    def __init__(self):
        self.mode = "ok"
        self.calls = []
        self.sessions = {}  # idempotency key -> session, like Stripe's replay
        self.paid = set()

    def create_checkout(self, *, idempotency_key, payment_id, amount_cents, currency,
                        description, success_url, cancel_url, correlation_id=None):
        self.calls.append(idempotency_key)
        if self.mode == "down":
            raise GatewayError("payment provider unreachable", True)
        if self.mode == "reject":
            raise GatewayError("payment provider answered 400", False)
        if idempotency_key not in self.sessions:
            sid = f"cs_test_{len(self.sessions) + 1}"
            self.sessions[idempotency_key] = CheckoutSession(sid, f"https://checkout.example/{sid}")
        return self.sessions[idempotency_key]

    def get_checkout(self, session_id, correlation_id=None):
        if self.mode == "down":
            raise GatewayError("payment provider unreachable", True)
        return CheckoutStatus(session_id, session_id in self.paid, False)


@dataclass
class Keys:
    idp_private: bytes
    idp_public: bytes
    ticket_private: bytes
    ticket_public: bytes


@pytest.fixture(scope="session")
def keys():
    idp_private, idp_public = keypair_pem()
    ticket_private, ticket_public = keypair_pem()
    return Keys(idp_private, idp_public, ticket_private, ticket_public)


@pytest.fixture
def clock():
    return FakeClock()


def seed_garage(db, garage_id):
    db.state.garages[garage_id] = Garage(garage_id, "Test Garage", "cad", Tariff(100, 2500), 200)
    layout = [("R-01", 1, False, False), ("R-02", 2, False, False), ("R-03", 3, False, False),
              ("E-01", 4, False, True), ("A-01", 5, True, False)]
    for label, rank, accessible, ev in layout:
        spot_id = f"spt_{garage_id[4:]}{label.replace('-', '')}"
        db.state.spots[spot_id] = Spot(spot_id, garage_id, label, 1 + rank // 4, label[0], rank, accessible, ev)


@pytest.fixture
def db(clock):
    database = MemoryDatabase(clock)
    seed_garage(database, GARAGE)
    seed_garage(database, OTHER_GARAGE)
    return database


@pytest.fixture
def gateway():
    return FakeGateway()


@pytest.fixture
def svc_settings():
    return ServiceSettings(payment_give_up_seconds=60, reconcile_after_seconds=120)


@pytest.fixture
def services(db, keys, clock, gateway, svc_settings):
    tickets = JwtTicketIssuer(keys.ticket_private, TICKET_ISSUER, AUDIENCE, 168, clock)
    return build_services(db.unit_of_work, tickets, gateway, svc_settings, clock)


@pytest.fixture
def verifier(keys):
    return TokenVerifier(AUDIENCE, IDP_ISSUER, keys.idp_public, TICKET_ISSUER, keys.ticket_public)


@pytest.fixture
def settings():
    return Settings(database_url="memory://", stripe_webhook_secret="whsec_test_secret",
                    cors_origins=("http://localhost:8080",))


def make_client(services, verifier, settings, clock, rate_limiter):
    container = Container(settings, services, verifier, Contract(ROOT / "openapi" / "dibs-openapi.yaml"),
                          rate_limiter, clock=clock)
    return create_app(container).test_client()


@pytest.fixture
def client(services, verifier, settings, clock):
    return make_client(services, verifier, settings, clock, NoRateLimiter())


@pytest.fixture
def limited_client(services, verifier, clock):
    """Tiny budgets, counted in memory: 3 requests per minute per visit, 5 per kiosk."""
    tight = Settings(database_url="memory://", stripe_webhook_secret="whsec_test_secret",
                     rate_limit_ticket_per_min=3, rate_limit_kiosk_per_min=5, rate_limit_operator_per_min=5)
    return make_client(services, verifier, tight, clock, MemoryRateLimiter())


@pytest.fixture
def token(keys):
    def make(role="entry-kiosk", garage=GARAGE, client="lane-1"):
        return idp.issue(keys.idp_private, IDP_ISSUER, AUDIENCE, role, garage, client)
    return make


def auth(tok):
    return {"Authorization": f"Bearer {tok}"}
