"""HTTP handlers for /v1. Each one only translates:

    parse the request -> validate it against the contract -> call ONE service
    method with plain values -> turn the protocol-free Outcome into a status.

No business rule lives here. Swap Flask for gRPC and only this file changes.
"""

import json
import logging
import re

from flask import Blueprint, current_app, g, jsonify, request

from ..integration.stripe import paid_payment_id, verify_signature
from ..logs import current_correlation_id
from ..service.support import idempotent_request
from .auth import InvalidToken, authenticated, require_scope
from .contract import canonical, parse_json
from .errors import ApiError, status_for

log = logging.getLogger("dibs.interface")

bp = Blueprint("v1", __name__, url_prefix="/v1")

STATUS_FILTER = re.compile(r"^[A-Z_]{1,32}$")

# Who may call what. Ownership is checked in the service layer.
READ_GARAGE = ("availability:read", "ticket")
READ_ASSIGNMENT = ("ticket", "assignments:read", "assignments:create", "assignments:exit")


def _container():
    return current_app.config["DIBS"]


def _services():
    return _container().services


def _contract():
    return _container().contract


def error_response(code, message=None, headers=None, replayed=False):
    body = {"error": code, "requestId": current_correlation_id()}
    if message:
        body["message"] = message
    response = jsonify(body)
    response.status_code = status_for(code)
    for name, value in (headers or {}).items():
        response.headers[name] = value
    if replayed:
        response.headers["Idempotency-Replayed"] = "true"
    if response.status_code == 503 and "Retry-After" not in response.headers:
        response.headers["Retry-After"] = "1"
    return response


def respond(outcome, status=200, location=None):
    if not outcome.ok:
        return error_response(outcome.code, outcome.message, replayed=outcome.replayed)
    response = jsonify(outcome.value)
    response.status_code = status
    if outcome.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    if location:
        response.headers["Location"] = location
    return response


def _body(schema_name, optional):
    body = parse_json(request.get_data(), optional)
    _contract().check_body(schema_name, body)
    return body


def _idempotency(operation, resource, body):
    # v1.0 promised 8-128 characters and nothing more: adding a character rule
    # later would tighten what we accept - a breaking change.
    key = request.headers.get("Idempotency-Key", "")
    if not 8 <= len(key) <= 128:
        raise ApiError("IDEMPOTENCY_KEY_REQUIRED", "An Idempotency-Key header of 8-128 characters is required.")
    return idempotent_request(g.caller, key, operation, resource, canonical(body))


# --- Garages ----------------------------------------------------------------------------------


@bp.get("/garages/<garage_id>")
@authenticated
@require_scope(*READ_GARAGE)
def get_garage(garage_id):
    _contract().check_id("GarageId", garage_id)
    return respond(_services().garages.describe(g.caller, garage_id))


@bp.get("/garages/<garage_id>/availability")
@authenticated
@require_scope(*READ_GARAGE)
def get_availability(garage_id):
    _contract().check_id("GarageId", garage_id)
    return respond(_services().garages.availability(g.caller, garage_id))


@bp.post("/garages/<garage_id>/assignments")
@authenticated
@require_scope("assignments:create")
def create_assignment(garage_id):
    _contract().check_id("GarageId", garage_id)
    body = _body("CreateAssignmentRequest", optional=True)
    idem = _idempotency("createAssignment", garage_id, body)
    needs = body.get("needs", {})
    outcome = _services().assignments.create(
        g.caller, garage_id, needs.get("accessible", False), needs.get("evCharger", False), idem)
    location = f"/v1/assignments/{outcome.value['id']}" if outcome.ok else None
    return respond(outcome, 201, location)


# --- The operator dashboard --------------------------------------------------------------------


@bp.get("/garages/<garage_id>/assignments")
@authenticated
@require_scope("assignments:read")
def list_assignments(garage_id):
    _contract().check_id("GarageId", garage_id)
    status = request.args.get("status")
    if status is not None and not STATUS_FILTER.match(status):
        raise ApiError("VALIDATION_FAILED", "status must be an assignment status, e.g. RELEASED_UNPAID.")
    try:
        limit = int(request.args.get("limit", "50"))
    except ValueError:
        limit = 0
    if not 1 <= limit <= 200:
        raise ApiError("VALIDATION_FAILED", "limit must be an integer from 1 to 200.")
    return respond(_services().garages.list_assignments(g.caller, garage_id, status, limit))


@bp.get("/garages/<garage_id>/spots")
@authenticated
@require_scope("spots:manage")
def list_spots(garage_id):
    _contract().check_id("GarageId", garage_id)
    return respond(_services().garages.list_spots(g.caller, garage_id))


@bp.post("/garages/<garage_id>/spots/<spot_id>/restore")
@authenticated
@require_scope("spots:manage")
def restore_spot(garage_id, spot_id):
    _contract().check_id("GarageId", garage_id)
    _contract().check_id("SpotId", spot_id)
    return respond(_services().garages.restore_spot(g.caller, garage_id, spot_id))


# --- Assignments ------------------------------------------------------------------------------


@bp.get("/assignments/<assignment_id>")
@authenticated
@require_scope(*READ_ASSIGNMENT)
def get_assignment(assignment_id):
    _contract().check_id("AssignmentId", assignment_id)
    return respond(_services().assignments.get(g.caller, assignment_id))


@bp.post("/assignments/<assignment_id>/reassign")
@authenticated
@require_scope("ticket")
def reassign(assignment_id):
    _contract().check_id("AssignmentId", assignment_id)
    body = _body("ReassignRequest", optional=True)
    idem = _idempotency("reassignAssignment", assignment_id, body)
    if body.get("note"):
        log.info("driver note on reassign", extra={"assignment": assignment_id, "note": body["note"]})
    outcome = _services().assignments.reassign(g.caller, assignment_id, idem)
    location = f"/v1/assignments/{outcome.value['id']}" if outcome.ok else None
    return respond(outcome, 201, location)


@bp.post("/assignments/<assignment_id>/check-in")
@authenticated
@require_scope("ticket")
def check_in(assignment_id):
    _contract().check_id("AssignmentId", assignment_id)
    return respond(_services().assignments.check_in(g.caller, assignment_id))


@bp.post("/assignments/<assignment_id>/exit")
@authenticated
@require_scope("assignments:exit")
def exit_garage(assignment_id):
    _contract().check_id("AssignmentId", assignment_id)
    body = _body("ExitRequest", optional=False)
    try:  # the scanned ticket is a credential too: verified exactly like a Bearer token
        ticket = _container().verifier.caller(body["ticket"])
    except InvalidToken:
        raise ApiError("UNAUTHENTICATED", "The scanned ticket is not valid.") from None
    if ticket.kind != "ticket":
        raise ApiError("UNAUTHENTICATED", "The scanned code is not a Dibs ticket.")
    return respond(_services().assignments.exit(g.caller, assignment_id, ticket.assignment_id))


@bp.post("/assignments/<assignment_id>/attendant-release")
@authenticated
@require_scope("assignments:release")
def attendant_release(assignment_id):
    _contract().check_id("AssignmentId", assignment_id)
    return respond(_services().assignments.release_by_attendant(g.caller, assignment_id))


# --- Payments ---------------------------------------------------------------------------------


@bp.post("/assignments/<assignment_id>/payment")
@authenticated
@require_scope("ticket")
def start_payment(assignment_id):
    """Idempotent by meaning: one payment per ticket, so a repeated tap returns it.
    202: the checkout is being prepared off the request path (poll GET .../payment).
    200: nothing to charge (covered by credit), already paid."""
    _contract().check_id("AssignmentId", assignment_id)
    outcome = _services().payments.start(g.caller, assignment_id, current_correlation_id())
    if not outcome.ok:
        return respond(outcome)
    done = outcome.value["status"] == "SUCCEEDED"
    return respond(outcome, 200 if done else 202, f"/v1/assignments/{assignment_id}/payment")


@bp.get("/assignments/<assignment_id>/payment")
@authenticated
@require_scope(*READ_ASSIGNMENT)
def get_payment(assignment_id):
    _contract().check_id("AssignmentId", assignment_id)
    return respond(_services().payments.get(g.caller, assignment_id))


@bp.post("/webhooks/stripe")
def stripe_webhook():
    """Authenticated by the signature, not by a JWT: Stripe holds no Dibs token."""
    raw = request.get_data()
    secret = _container().settings.stripe_webhook_secret
    if not verify_signature(raw, request.headers.get("Stripe-Signature"), secret):
        log.warning("webhook rejected: bad signature")
        raise ApiError("SIGNATURE_INVALID", "The Stripe-Signature header is missing, stale or wrong.")
    try:
        event = json.loads(raw)
    except ValueError:
        raise ApiError("MALFORMED_REQUEST", "The body is not valid JSON.") from None
    payment_id = paid_payment_id(event)
    if payment_id:
        outcome = _services().payments.confirm(payment_id)
        if not outcome.ok and outcome.code != "NOT_FOUND":
            return error_response(outcome.code, outcome.message)  # non-2xx: Stripe will redeliver
        if not outcome.ok:
            log.warning("webhook for an unknown payment", extra={"payment": payment_id})
    return jsonify({"received": True})
