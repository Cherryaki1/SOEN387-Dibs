"""DTOs: snapshots shaped the way the contract promised.

Domain objects stay behind the boundary; plain dicts cross it. The contract's
spelling lives here, so the domain is free to use its own names and the
contract is free to evolve independently.
"""

from datetime import timezone


def timestamp(value):
    """RFC 3339, UTC, with a Z - the contract's Timestamp format."""
    if value is None:
        return None
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _without_none(d):
    return {k: v for k, v in d.items() if v is not None}


def needs_dto(needs):
    return {"accessible": needs.accessible, "evCharger": needs.ev_charger}


def spot_summary_dto(spot):
    return {
        "id": spot.id,
        "label": spot.label,
        "level": spot.level,
        "zone": spot.zone,
        "features": spot.features,
    }


def spot_dto(spot):
    """The operator's view of a spot: the summary plus its state."""
    d = spot_summary_dto(spot)
    d.update({"rank": spot.rank, "inService": spot.in_service, "held": spot.held_by is not None})
    if spot.held_by:
        d["heldBy"] = spot.held_by
    return d


def assignment_dto(assignment, spot):
    return _without_none({
        "id": assignment.id,
        "garageId": assignment.garage_id,
        "visitId": assignment.visit_id,
        "status": assignment.status,
        "enteredAt": timestamp(assignment.entered_at),
        "spot": spot_summary_dto(spot),
        "needs": needs_dto(assignment.needs),
        "creditCents": assignment.credit_cents,
        "reassignCount": assignment.reassign_count,
        "replaces": assignment.replaces,
        "replacedBy": assignment.replaced_by,
        "checkedInAt": timestamp(assignment.checked_in_at),
        "paidAt": timestamp(assignment.paid_at),
        "exitBy": timestamp(assignment.exit_by),
        "exitedAt": timestamp(assignment.exited_at),
        "endedAt": timestamp(assignment.ended_at),
    })


def payment_dto(payment):
    return _without_none({
        "id": payment.id,
        "assignmentId": payment.assignment_id,
        "status": payment.status,
        "amountCents": payment.amount_cents,
        "currency": payment.currency,
        "durationMinutes": payment.duration_minutes,
        "nextAction": payment.next_action,
        # Only an OPEN checkout's page is usable; an expired or failed one is not shown.
        "checkoutUrl": payment.checkout_url if payment.status == "OPEN" else None,
        "createdAt": timestamp(payment.created_at),
        "paidAt": timestamp(payment.paid_at),
    })


def counts_dto(counts):
    return {
        "free": counts.free,
        "held": counts.held,
        "parked": counts.parked,
        "outOfService": counts.out_of_service,
        "total": counts.total,
        "freeEvCharger": counts.free_ev_charger,
        "freeAccessible": counts.free_accessible,
    }


def availability_dto(garage_id, availability, as_of):
    levels = {}
    for (level, zone), counts in availability.by_zone.items():
        levels.setdefault(level, []).append({"zone": zone, **counts_dto(counts)})
    return {
        "garageId": garage_id,
        "asOf": timestamp(as_of),
        "totals": counts_dto(availability.totals),
        "levels": [{"level": level, "zones": zones} for level, zones in sorted(levels.items())],
    }


def garage_dto(garage, spots):
    zones_by_level = {}
    for spot in spots:
        zones = zones_by_level.setdefault(spot.level, [])
        if spot.zone not in zones:
            zones.append(spot.zone)
    return {
        "id": garage.id,
        "name": garage.name,
        "currency": garage.currency,
        "tariff": {
            "ratePer15MinCents": garage.tariff.rate_per_15min_cents,
            "dailyMaxCents": garage.tariff.daily_max_cents,
            "reassignCreditCents": garage.reassign_credit_cents,
        },
        "levels": [{"level": level, "zones": sorted(zones)} for level, zones in sorted(zones_by_level.items())],
    }
