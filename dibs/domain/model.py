"""Dibs's business rules, and nothing else.

Read the import list: only the standard library. No Flask, no SQL, no JSON, no
HTTP. The data source layer builds these objects, hands them in,
and saves them afterwards; the domain never learns that a database exists.

Two aggregates:

* Spot - the contended resource. Its invariant, "at most one assignment holds
  a spot", is guarded by Spot.hold(), the only door through which a spot can
  be taken. The service layer locks a spot's row before calling it.
* Assignment - one car holding one spot, with a lifecycle.
"""

from dataclasses import dataclass, field
from datetime import datetime

from .errors import (
    GarageFull,
    InvalidState,
    NoMatchingSpot,
    ReassignLimitReached,
    SpotUnavailable,
)

# --- Business constants: each rule stated once --------------------------------

MAX_REASSIGNS_PER_VISIT = 3
"""A visit may report "my spot is taken" at most this many times (stops spot-grabbing)."""


# --- Value objects ---------------------------------------------------------------


@dataclass(frozen=True)
class Needs:
    """What a driver needs from a spot. Defined entirely by its values."""

    accessible: bool = False
    ev_charger: bool = False


@dataclass(frozen=True)
class Tariff:
    """The garage's prices, published by getGarage: each started 15 minutes costs
    `rate_per_15min_cents`, capped at `daily_max_cents` per day."""

    rate_per_15min_cents: int
    daily_max_cents: int


# --- Garage ----------------------------------------------------------------------


@dataclass
class Garage:
    id: str
    name: str
    currency: str
    tariff: Tariff
    reassign_credit_cents: int


# --- Spot aggregate --------------------------------------------------------------

EV_CHARGER = "ev_charger"
ACCESSIBLE = "accessible"


@dataclass
class Spot:
    """One numbered parking space. `id` never changes; `label` may."""

    id: str
    garage_id: str
    label: str
    level: int
    zone: str
    rank: int  # lower is better: closer to the entrance
    accessible: bool = False
    ev_charger: bool = False
    in_service: bool = True
    held_by: str = None  # id of the assignment holding this spot, if any

    @property
    def features(self):
        found = []
        if self.ev_charger:
            found.append(EV_CHARGER)
        if self.accessible:
            found.append(ACCESSIBLE)
        return found

    @property
    def is_free(self):
        return self.in_service and self.held_by is None

    def serves(self, needs):
        """Every special spot is reserved for the drivers who need it: accessible
        spots only for accessible needs, chargers only for EVs - and a driver who
        needs one gets one. So the features must match the needs exactly."""
        return self.accessible == needs.accessible and self.ev_charger == needs.ev_charger

    def hold(self, assignment_id):
        """THE invariant, guarded at its only door: a spot is held by at most one
        assignment. Called with the spot's row locked, so the check stays true
        until the transaction commits."""
        if not self.is_free:
            raise SpotUnavailable()
        self.held_by = assignment_id

    def release(self, assignment_id):
        """Idempotent: releasing a spot you no longer hold changes nothing."""
        if self.held_by == assignment_id:
            self.held_by = None

    def take_out_of_service(self, assignment_id):
        """A driver reported the spot taken: release it and stop assigning it."""
        self.release(assignment_id)
        self.in_service = False


def candidates_for(spots, needs, exclude=()):
    """Free spots that serve these needs, best-ranked first."""
    matching = [s for s in spots if s.is_free and s.serves(needs) and s.id not in exclude]
    return sorted(matching, key=lambda s: (s.rank, s.id))


def no_spot_error(spots, exclude=()):
    """Why no candidate exists: nothing free at all, or nothing free that matches."""
    if any(s.is_free and s.id not in exclude for s in spots):
        return NoMatchingSpot()
    return GarageFull()


# --- Assignment aggregate ---------------------------------------------------------

# The statuses the v1.0 contract lists. PAYING, PAID and EXITED belong to paying
# and leaving, which come after the milestone; nothing sets them yet.
ASSIGNED = "ASSIGNED"  # ticket printed, spot held
PAYING = "PAYING"
PAID = "PAID"
EXITED = "EXITED"
REASSIGNED = "REASSIGNED"  # the spot was taken; a new assignment replaced this one; terminal

HOLDING_STATUSES = frozenset({ASSIGNED, PAYING, PAID})
"""The statuses in which an assignment holds its spot."""


@dataclass
class Assignment:
    """One car holding one spot, from the entry gate on.

        ASSIGNED --reassign--> REASSIGNED
    """

    id: str
    garage_id: str
    spot_id: str
    visit_id: str
    needs: Needs
    status: str
    entered_at: datetime
    credit_cents: int = 0
    reassign_count: int = 0
    replaces: str = None
    replaced_by: str = None
    ended_at: datetime = None
    version: int = 0  # optimistic concurrency; maintained by the data layer

    @classmethod
    def start(cls, assignment_id, garage_id, spot, needs, now):
        """A car enters: hold `spot` for it."""
        if not spot.serves(needs):
            raise NoMatchingSpot()
        spot.hold(assignment_id)
        return cls(
            id=assignment_id,
            garage_id=garage_id,
            spot_id=spot.id,
            visit_id=assignment_id,
            needs=needs,
            status=ASSIGNED,
            entered_at=now,
        )

    @property
    def holds_spot(self):
        return self.status in HOLDING_STATUSES

    # -- "my spot is taken" ---------------------------------------------------------

    def ensure_can_reassign(self):
        if self.status != ASSIGNED:
            raise InvalidState(f"A {self.status} ticket cannot be reassigned.")
        if self.reassign_count >= MAX_REASSIGNS_PER_VISIT:
            raise ReassignLimitReached()

    def reassign(self, new_assignment_id, old_spot, new_spot, credit_cents, now):
        """End this assignment, take the old spot out of service, and hold `new_spot`
        for the same visit. Returns the new Assignment. Checks everything before
        changing anything, so a failure leaves every object untouched."""
        self.ensure_can_reassign()
        if old_spot.id != self.spot_id:
            raise ValueError("old_spot is not this assignment's spot")
        if not new_spot.serves(self.needs):
            raise NoMatchingSpot()
        new_spot.hold(new_assignment_id)  # may raise SpotUnavailable; nothing changed yet
        old_spot.take_out_of_service(self.id)
        self.status = REASSIGNED
        self.replaced_by = new_assignment_id
        self.ended_at = now
        return Assignment(
            id=new_assignment_id,
            garage_id=self.garage_id,
            spot_id=new_spot.id,
            visit_id=self.visit_id,
            needs=self.needs,
            status=ASSIGNED,
            entered_at=self.entered_at,  # the visit's clock does not restart
            credit_cents=self.credit_cents + credit_cents,  # compensation for the inconvenience
            reassign_count=self.reassign_count + 1,
            replaces=self.id,
        )


# --- Availability --------------------------------------------------------------------


@dataclass
class Counts:
    free: int = 0
    held: int = 0
    out_of_service: int = 0
    total: int = 0
    free_ev_charger: int = 0
    free_accessible: int = 0

    def add(self, spot):
        self.total += 1
        if not spot.in_service:
            self.out_of_service += 1
        if spot.held_by is not None:
            self.held += 1
        if spot.is_free:
            self.free += 1
            self.free_ev_charger += spot.ev_charger
            self.free_accessible += spot.accessible


@dataclass
class Availability:
    totals: Counts = field(default_factory=Counts)
    by_zone: dict = field(default_factory=dict)  # (level, zone) -> Counts


def count_availability(spots):
    """Free / held / out-of-service counts, per level and zone."""
    result = Availability()
    for spot in sorted(spots, key=lambda s: (s.level, s.zone)):
        result.totals.add(spot)
        result.by_zone.setdefault((spot.level, spot.zone), Counts()).add(spot)
    return result
