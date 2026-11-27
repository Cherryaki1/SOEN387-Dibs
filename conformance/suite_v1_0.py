import os

from common import Suite, expect

HERE = os.path.dirname(os.path.abspath(__file__))
suite = Suite("Dibs v1.0 conformance", os.path.join(HERE, "..", "openapi", "dibs-openapi-v1.0.yaml"))
G = suite.garage
state = {}


@suite.check("GET /v1/garages/{id} matches the Garage schema")
def _():
    suite.conforms("/v1/garages/{garageId}", "get", suite.call("GET", f"/v1/garages/{G}", suite.token("entry-kiosk")))


@suite.check("GET /v1/garages/{id}/availability matches the Availability schema")
def _():
    path = f"/v1/garages/{G}/availability"
    suite.conforms("/v1/garages/{garageId}/availability", "get", suite.call("GET", path, suite.token("entry-kiosk")))


@suite.check("POST assignments (201) matches AssignmentWithTicket and holds a spot")
def _():
    state["key"] = suite.key()
    response = suite.call("POST", f"/v1/garages/{G}/assignments", suite.token("entry-kiosk"),
                          {"needs": {"accessible": False, "evCharger": False}}, {"Idempotency-Key": state["key"]})
    expect(response[0] == 201, f"expected 201, got {response} (if GARAGE_FULL, reset the garage)")
    state["first"] = suite.conforms("/v1/garages/{garageId}/assignments", "post", response)
    expect(state["first"]["status"] == "ASSIGNED", "a new assignment must be ASSIGNED")


@suite.check("a retry with the same key and body replays the same assignment")
def _():
    response = suite.call("POST", f"/v1/garages/{G}/assignments", suite.token("entry-kiosk"),
                          {"needs": {"accessible": False, "evCharger": False}}, {"Idempotency-Key": state["key"]})
    body = suite.conforms("/v1/garages/{garageId}/assignments", "post", response)
    expect(body["id"] == state["first"]["id"], "the retry created a second assignment")


@suite.check("the same key with a different body is 422 with the Error schema")
def _():
    response = suite.call("POST", f"/v1/garages/{G}/assignments", suite.token("entry-kiosk"),
                          {"needs": {"evCharger": True}}, {"Idempotency-Key": state["key"]})
    body = suite.conforms("/v1/garages/{garageId}/assignments", "post", response)
    expect(response[0] == 422 and body["error"] == "IDEMPOTENCY_KEY_REUSE", f"got {response}")


@suite.check("a missing Idempotency-Key is 422 IDEMPOTENCY_KEY_REQUIRED")
def _():
    response = suite.call("POST", f"/v1/garages/{G}/assignments", suite.token("entry-kiosk"), {})
    body = suite.conforms("/v1/garages/{garageId}/assignments", "post", response)
    expect(response[0] == 422 and body["error"] == "IDEMPOTENCY_KEY_REQUIRED", f"got {response}")


@suite.check("a request with no token is 401 with the Error schema")
def _():
    response = suite.call("GET", f"/v1/garages/{G}/availability")
    body = suite.conforms("/v1/garages/{garageId}/availability", "get", response)
    expect(response[0] == 401 and body["error"] == "UNAUTHENTICATED", f"got {response}")


@suite.check("a kiosk of another garage is 403 FORBIDDEN")
def _():
    response = suite.call("POST", f"/v1/garages/{G}/assignments", suite.token("entry-kiosk", "grg_12"), {},
                          {"Idempotency-Key": suite.key()})
    body = suite.conforms("/v1/garages/{garageId}/assignments", "post", response)
    expect(response[0] == 403 and body["error"] == "FORBIDDEN", f"got {response}")


@suite.check("the ticket holder reads its assignment (Assignment schema)")
def _():
    path = f"/v1/assignments/{state['first']['id']}"
    body = suite.conforms("/v1/assignments/{assignmentId}", "get", suite.call("GET", path, state["first"]["ticket"]))
    expect("ticket" not in body, "GET must never return the ticket")


@suite.check("a ticket cannot read another assignment (404)")
def _():
    other = suite.call("POST", f"/v1/garages/{G}/assignments", suite.token("entry-kiosk"), {},
                       {"Idempotency-Key": suite.key()})
    expect(other[0] == 201, f"could not create a second assignment: {other}")
    state["second"] = other[1]
    response = suite.call("GET", f"/v1/assignments/{other[1]['id']}", state["first"]["ticket"])
    suite.conforms("/v1/assignments/{assignmentId}", "get", response)
    expect(response[0] == 404, f"expected 404, got {response}")


@suite.check("an unknown assignment is 404 with the Error schema")
def _():
    response = suite.call("GET", "/v1/assignments/asg_doesnotexist", suite.token("entry-kiosk"))
    suite.conforms("/v1/assignments/{assignmentId}", "get", response)
    expect(response[0] == 404, f"expected 404, got {response}")


@suite.check("reassign (201) gives a new spot and ticket; the old one is REASSIGNED")
def _():
    first = state["first"]
    response = suite.call("POST", f"/v1/assignments/{first['id']}/reassign", first["ticket"], {},
                          {"Idempotency-Key": suite.key()})
    new = suite.conforms("/v1/assignments/{assignmentId}/reassign", "post", response)
    expect(response[0] == 201 and new["spot"]["id"] != first["spot"]["id"], f"got {response}")
    old = suite.call("GET", f"/v1/assignments/{first['id']}", first["ticket"])
    expect(suite.conforms("/v1/assignments/{assignmentId}", "get", old)["status"] == "REASSIGNED",
           "the old assignment should be REASSIGNED")


if __name__ == "__main__":
    suite.report()
