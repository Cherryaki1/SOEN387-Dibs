"""Dibs's business rules, and nothing else.

Read the import list: only the standard library. No Flask, no SQL, no JSON, no
HTTP. The data source layer builds these objects, hands them in,
and saves them afterwards; the domain never learns that a database exists.

Two aggregates:

* Spot - the contended resource. Its invariant, "at most one assignment holds
  a spot", is guarded by Spot.hold(), the only door through which a spot can
  be taken. The service layer locks a spot's row before calling it.
* Assignment - one car holding one spot, with a lifecycle (a state machine).
  Payment is its own small aggregate; an assignment points at it by id.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .errors import (
    GarageFull,
    InvalidState,
    NoMatchingSpot,
    NotPaid,
    ReassignLimitReached,
    SpotUnavailable,
    TicketAlreadyUsed,
)

# --- Business constants: each rule stated once --------------------------------

MAX_REASSIGNS_PER_VISIT = 3
"""A visit may report "my spot is taken" at most this many times (stops spot-grabbing)."""

EXIT_WINDOW = timedelta(minutes=15)
"""After paying, the driver has this long to leave (shown as the assignment's exitBy)."""

EXIT_RETRY_WINDOW = timedelta(seconds=60)
"""A repeated exit within this window is the kiosk's own retry and gets the same answer.
After it, the ticket is spent: an old ticket cannot open the gate for another car."""

QUARTER_HOUR = timedelta(minutes=15)
QUARTERS_PER_DAY = 96


# --- Value objects ---------------------------------------------------------------


@dataclass(frozen=True)
class Needs:
    """What a driver needs from a spot. Defined entirely by its values."""

    accessible: bool = False
    ev_charger: bool = False


@dataclass(frozen=True)
class Tariff:
    """The one pricing rule: each started 15 minutes costs `rate_per_15min_cents`,
    capped at `daily_max_cents` per started 24 hours, minus the visit's credit."""

    rate_per_15min_cents: int
    daily_max_cents: int

    def fee_cents(self, entered_at, until, credit_cents=0):
        quarters = started_quarters(entered_at, until)
        days, rest = divmod(quarters, QUARTERS_PER_DAY)
        gross = days * self.daily_max_cents + min(rest * self.rate_per_15min_cents, self.daily_max_cents)
        return max(0, gross - credit_cents)


def started_quarters(entered_at, until):
    """Number of started quarter-hours, at least one."""
    whole, rest = divmod(max(until - entered_at, timedelta(0)), QUARTER_HOUR)
    return max(1, whole + (1 if rest else 0))


def minutes_between(start, end):
    return max(0, int((end - start).total_seconds() // 60))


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

    def restore(self):
        """An operator checked the spot: assign it again. Idempotent."""
        self.in_service = True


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

ASSIGNED = "ASSIGNED"  # ticket printed, spot held
PAYING = "PAYING"  # the driver started paying
PAID = "PAID"  # the payment provider confirmed
EXITED = "EXITED"  # the car left (and paid); terminal
REASSIGNED = "REASSIGNED"  # the spot was taken; a new assignment replaced this one; terminal
RELEASED_UNPAID = "RELEASED_UNPAID"  # an attendant let the car out unpaid; payment still owed

HOLDING_STATUSES = frozenset({ASSIGNED, PAYING, PAID})
"""The statuses in which an assignment holds its spot."""


@dataclass
class Assignment:
    """One car holding one spot, from the entry gate to the exit gate.

        ASSIGNED --start_payment--> PAYING --payment_succeeded--> PAID --exit--> EXITED
           |                          |
           |--reassign--> REASSIGNED  '--release_by_attendant--> RELEASED_UNPAID
           '--release_by_attendant--> RELEASED_UNPAID --payment_succeeded--> EXITED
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
    payment_id: str = None
    checked_in_at: datetime = None
    paid_at: datetime = None
    exited_at: datetime = None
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

    @property
    def exit_by(self):
        return self.paid_at + EXIT_WINDOW if self.paid_at and self.status == PAID else None

    # -- check-in --------------------------------------------------------------------

    def check_in(self, now):
        """The driver confirms they parked. Idempotent. Returns True if state changed."""
        if self.checked_in_at is not None:
            return False
        if self.status != ASSIGNED:
            raise InvalidState(f"A {self.status} ticket cannot check in.")
        self.checked_in_at = now
        return True

    # -- "my spot is taken" ---------------------------------------------------------

    def ensure_can_reassign(self):
        if self.status != ASSIGNED:
            raise InvalidState(f"A {self.status} ticket cannot be reassigned.")
        if self.checked_in_at is not None:
            raise InvalidState("You checked in at this spot, so it cannot be reassigned.")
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

    # -- paying --------------------------------------------------------------------

    def start_payment(self, payment_id, tariff, currency, now):
        """Freeze the fee and create this ticket's one Payment."""
        if self.payment_id is not None:
            raise InvalidState("This ticket already has a payment.")
        if self.status == ASSIGNED:
            self.status = PAYING
        elif self.status != RELEASED_UNPAID:  # released unpaid: may still pay, stays released
            raise InvalidState(f"A {self.status} ticket cannot start paying.")
        self.payment_id = payment_id
        payment = Payment(
            id=payment_id,
            assignment_id=self.id,
            amount_cents=tariff.fee_cents(self.entered_at, now, self.credit_cents),
            currency=currency,
            duration_minutes=minutes_between(self.entered_at, now),
            status=PAYMENT_PENDING,
            created_at=now,
            updated_at=now,
        )
        if payment.amount_cents == 0:  # fully covered by credit: nothing to charge
            payment.succeed(now)
            self.payment_succeeded(now)
        return payment

    def payment_succeeded(self, now):
        """The provider confirmed the payment. Idempotent. Returns True if state changed."""
        if self.status == PAYING:
            self.status = PAID
            self.paid_at = now
            return True
        if self.status == RELEASED_UNPAID:  # paid after the attendant let the car out
            self.status = EXITED
            self.paid_at = now
            return True
        if self.status in (PAID, EXITED):
            return False
        raise InvalidState(f"A {self.status} ticket cannot be marked paid.")

    # -- leaving -------------------------------------------------------------------

    def exit(self, spot, now):
        """The exit kiosk scanned the ticket. Returns True if the car leaves now,
        False if this is the kiosk retrying a successful exit (same answer)."""
        if self.status == PAID:
            self.status = EXITED
            self.exited_at = now
            self.ended_at = now
            spot.release(self.id)
            return True
        if self.status == EXITED:
            if self.exited_at is not None and now - self.exited_at <= EXIT_RETRY_WINDOW:
                return False
            raise TicketAlreadyUsed()
        if self.status in (ASSIGNED, PAYING):
            raise NotPaid()
        raise InvalidState(f"A {self.status} ticket cannot exit.")

    def release_by_attendant(self, spot, now):
        """The human step when payment is impossible: let the car out unpaid.
        Idempotent. Returns True if state changed."""
        if self.status in (ASSIGNED, PAYING):
            self.status = RELEASED_UNPAID
            self.exited_at = now
            self.ended_at = now
            spot.release(self.id)
            return True
        if self.status == PAID:
            return self.exit(spot, now)
        if self.status in (RELEASED_UNPAID, EXITED):
            return False
        raise InvalidState(f"A {self.status} ticket cannot be released.")


# --- Payment aggregate -------------------------------------------------------------

PAYMENT_PENDING = "PENDING"  # the worker has not opened a checkout yet
PAYMENT_OPEN = "OPEN"  # a checkout page is ready
PAYMENT_SUCCEEDED = "SUCCEEDED"
PAYMENT_PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"  # gave up reaching the provider
PAYMENT_EXPIRED = "EXPIRED"  # the checkout page expired unpaid

NEXT_ACTION = {
    PAYMENT_PENDING: "WAIT",
    PAYMENT_OPEN: "OPEN_CHECKOUT",
    PAYMENT_SUCCEEDED: "NONE",
    PAYMENT_PROVIDER_UNAVAILABLE: "SEE_ATTENDANT",
    PAYMENT_EXPIRED: "PAY_AGAIN",
}


@dataclass
class Payment:
    id: str
    assignment_id: str
    amount_cents: int
    currency: str
    duration_minutes: int
    status: str
    created_at: datetime
    updated_at: datetime
    checkout_attempt: int = 1
    checkout_session_id: str = None
    checkout_url: str = None
    paid_at: datetime = None
    last_checked_at: datetime = None
    version: int = 0

    @property
    def next_action(self):
        return NEXT_ACTION[self.status]

    @property
    def provider_idempotency_key(self):
        """Sent to the provider so a repeated request never creates a second checkout.
        A new checkout attempt (after expiry or giving up) gets a new key."""
        return f"{self.id}-{self.checkout_attempt}"

    def checkout_opened(self, session_id, url, now):
        if self.status != PAYMENT_PENDING:
            return False  # a stale result: already paid, or we gave up meanwhile
        self.status = PAYMENT_OPEN
        self.checkout_session_id = session_id
        self.checkout_url = url
        self.updated_at = now
        return True

    def succeed(self, now):
        """Money was taken. Accepted from any state, even after giving up:
        a late confirmation must still count. Idempotent."""
        if self.status == PAYMENT_SUCCEEDED:
            return False
        self.status = PAYMENT_SUCCEEDED
        self.paid_at = now
        self.updated_at = now
        return True

    def provider_unavailable(self, now):
        if self.status != PAYMENT_PENDING:
            return False
        self.status = PAYMENT_PROVIDER_UNAVAILABLE
        self.updated_at = now
        return True

    def checkout_expired(self, now):
        if self.status != PAYMENT_OPEN:
            return False
        self.status = PAYMENT_EXPIRED
        self.updated_at = now
        return True

    def retry(self, now):
        """The driver taps Pay again after a failure: prepare a fresh checkout."""
        if self.status not in (PAYMENT_PROVIDER_UNAVAILABLE, PAYMENT_EXPIRED):
            return False
        self.status = PAYMENT_PENDING
        self.checkout_attempt += 1
        self.checkout_session_id = None
        self.checkout_url = None
        self.updated_at = now
        return True


# --- Availability --------------------------------------------------------------------


@dataclass
class Counts:
    free: int = 0
    held: int = 0
    parked: int = 0  # held, and the driver checked in
    out_of_service: int = 0
    total: int = 0
    free_ev_charger: int = 0
    free_accessible: int = 0

    def add(self, spot, parked):
        self.total += 1
        if not spot.in_service:
            self.out_of_service += 1
        if spot.held_by is not None:
            self.held += 1
            if parked:
                self.parked += 1
        if spot.is_free:
            self.free += 1
            self.free_ev_charger += spot.ev_charger
            self.free_accessible += spot.accessible


@dataclass
class Availability:
    totals: Counts = field(default_factory=Counts)
    by_zone: dict = field(default_factory=dict)  # (level, zone) -> Counts


def count_availability(spots, checked_in_assignment_ids=()):
    """Free / held / parked / out-of-service counts, per level and zone."""
    result = Availability()
    for spot in sorted(spots, key=lambda s: (s.level, s.zone)):
        parked = spot.held_by in checked_in_assignment_ids
        result.totals.add(spot, parked)
        result.by_zone.setdefault((spot.level, spot.zone), Counts()).add(spot, parked)
    return result
