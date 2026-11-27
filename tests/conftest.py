"""Shared fixtures. Unit tests need no database and no network: the service layer
runs on the in-memory double, the HTTP layer on Flask's test client."""

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pytest

from dibs.config import Settings
from dibs.data.memory import MemoryDatabase
from dibs.domain.model import Garage, Spot, Tariff
from dibs.interface.app import create_app
from dibs.interface.auth import JwtTicketIssuer, TokenVerifier
from dibs.interface.contract import Contract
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
def db():
    database = MemoryDatabase()
    seed_garage(database, GARAGE)
    seed_garage(database, OTHER_GARAGE)
    return database


@pytest.fixture
def services(db, keys, clock):
    tickets = JwtTicketIssuer(keys.ticket_private, TICKET_ISSUER, AUDIENCE, 168, clock)
    return build_services(db.unit_of_work, tickets, ServiceSettings(), clock)


@pytest.fixture
def verifier(keys):
    return TokenVerifier(AUDIENCE, IDP_ISSUER, keys.idp_public, TICKET_ISSUER, keys.ticket_public)


@pytest.fixture
def settings():
    return Settings(database_url="memory://", cors_origins=("http://localhost:8080",))


@pytest.fixture
def client(services, verifier, settings):
    container = Container(settings, services, verifier, Contract(ROOT / "openapi" / "dibs-openapi-v1.0.yaml"))
    return create_app(container).test_client()


@pytest.fixture
def token(keys):
    def make(role="entry-kiosk", garage=GARAGE, client="lane-1"):
        return idp.issue(keys.idp_private, IDP_ISSUER, AUDIENCE, role, garage, client)
    return make


def auth(tok):
    return {"Authorization": f"Bearer {tok}"}
