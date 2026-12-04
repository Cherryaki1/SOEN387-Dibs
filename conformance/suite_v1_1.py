"""The v1.1 conformance suite: the operations v1.1 added, judged against the v1.1
contract. Run it after suite_v1_0.py: together they say "no old promise broken,
every new promise kept".

It drives the whole payment path through the real worker and the mock payment
provider, so the full stack must be up (docker compose up).
"""

import os
import time
import urllib.error
import urllib.parse
import urllib.request

from common import CheckFailed, Suite, expect

HERE = os.path.dirname(os.path.abspath(__file__))
suite = Suite("Dibs v1.1 conformance", os.path.join(HERE, "..", "openapi", "dibs-openapi.yaml"))
G = suite.garage
state = {}

A = "/v1/assignments/{assignmentId}"


def create(needs=None):
    response = suite.call("POST", f"/v1/garages/{G}/assignments", suite.token("entry-kiosk"),
                          {"needs": needs or {}}, {"Idempotency-Key": suite.key()})
    expect(response[0] == 201, f"could not create an assignment: {response} (reset the garage?)")
    return suite.conforms("/v1/garages/{garageId}/assignments", "post", response)


def wait_for(description, probe, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(0.5)
    raise CheckFailed(f"timed out waiting for {description}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


@suite.check("check-in (200) sets checkedInAt and is idempotent")
def _():
    state["a"] = a = create()
    first = suite.conforms(A + "/check-in", "post", suite.call("POST", f"/v1/assignments/{a['id']}/check-in", a["ticket"]))
    again = suite.conforms(A + "/check-in", "post", suite.call("POST", f"/v1/assignments/{a['id']}/check-in", a["ticket"]))
    expect(first["checkedInAt"] == again["checkedInAt"], "a second check-in changed checkedInAt")


@suite.check("availability reports parked spots (new optional field)")
def _():
    body = suite.conforms("/v1/garages/{garageId}/availability", "get",
                          suite.call("GET", f"/v1/garages/{G}/availability", suite.token("entry-kiosk")))
    expect(body["totals"]["parked"] >= 1, "the checked-in spot is not counted as parked")


@suite.check("reassign after check-in is 409 INVALID_STATE")
def _():
    a = state["a"]
    response = suite.call("POST", f"/v1/assignments/{a['id']}/reassign", a["ticket"], {},
                          {"Idempotency-Key": suite.key()})
    body = suite.conforms(A + "/reassign", "post", response)
    expect(response[0] == 409 and body["error"] == "INVALID_STATE", f"got {response}")


@suite.check("exit before paying is 409 NOT_PAID (the gate stays closed)")
def _():
    a = state["a"]
    response = suite.call("POST", f"/v1/assignments/{a['id']}/exit", suite.token("exit-kiosk"), {"ticket": a["ticket"]})
    body = suite.conforms(A + "/exit", "post", response)
    expect(response[0] == 409 and body["error"] == "NOT_PAID", f"got {response}")


@suite.check("start payment is 202 with a Payment; tapping again returns the same payment")
def _():
    a = state["a"]
    first = suite.call("POST", f"/v1/assignments/{a['id']}/payment", a["ticket"])
    again = suite.call("POST", f"/v1/assignments/{a['id']}/payment", a["ticket"])
    expect(first[0] == 202, f"expected 202, got {first}")
    state["payment"] = suite.conforms(A + "/payment", "post", first)
    expect(suite.conforms(A + "/payment", "post", again)["id"] == state["payment"]["id"], "a second payment was made")


@suite.check("the worker opens a checkout page (nextAction OPEN_CHECKOUT)")
def _():
    a = state["a"]

    def opened():
        body = suite.conforms(A + "/payment", "get", suite.call("GET", f"/v1/assignments/{a['id']}/payment", a["ticket"]))
        return body if body["nextAction"] == "OPEN_CHECKOUT" else None

    state["checkout"] = wait_for("the checkout page", opened)["checkoutUrl"]


@suite.check("a forged webhook is 400 SIGNATURE_INVALID")
def _():
    event = {"type": "checkout.session.completed",
             "data": {"object": {"payment_status": "paid", "client_reference_id": state["payment"]["id"]}}}
    response = suite.call("POST", "/v1/webhooks/stripe", body=event,
                          headers={"Stripe-Signature": f"t={int(time.time())},v1={'0' * 64}"})
    body = suite.conforms("/v1/webhooks/stripe", "post", response)
    expect(response[0] == 400 and body["error"] == "SIGNATURE_INVALID", f"got {response}")
    status = suite.call("GET", f"/v1/assignments/{state['a']['id']}", state["a"]["ticket"])[1]["status"]
    expect(status == "PAYING", f"the forged webhook changed the assignment to {status}")


@suite.check("paying at the provider marks the ticket PAID, with an exit deadline")
def _():
    session_id = urllib.parse.urlparse(state["checkout"]).path.rsplit("/", 1)[-1]
    request = urllib.request.Request(f"{suite.args.provider.rstrip('/')}/checkout/{session_id}/pay",
                                     data=b"card=4242424242424242", method="POST")
    try:
        urllib.request.build_opener(_NoRedirect).open(request, timeout=10)
    except urllib.error.HTTPError as err:
        expect(err.code in (302, 303), f"the provider answered {err.code}")
    a = state["a"]

    def paid():
        body = suite.conforms(A, "get", suite.call("GET", f"/v1/assignments/{a['id']}", a["ticket"]))
        return body if body["status"] == "PAID" else None

    expect("exitBy" in wait_for("the payment confirmation", paid), "a PAID assignment has no exitBy")


@suite.check("a scanned ticket that was tampered with is 401")
def _():
    a = state["a"]
    forged = a["ticket"][:-6] + ("AAAAAA" if not a["ticket"].endswith("AAAAAA") else "BBBBBB")
    response = suite.call("POST", f"/v1/assignments/{a['id']}/exit", suite.token("exit-kiosk"), {"ticket": forged})
    suite.conforms(A + "/exit", "post", response)
    expect(response[0] == 401, f"expected 401, got {response}")


@suite.check("exit (200) opens the gate; the kiosk's retry gets the same answer")
def _():
    a = state["a"]
    first = suite.call("POST", f"/v1/assignments/{a['id']}/exit", suite.token("exit-kiosk"), {"ticket": a["ticket"]})
    retry = suite.call("POST", f"/v1/assignments/{a['id']}/exit", suite.token("exit-kiosk"), {"ticket": a["ticket"]})
    body = suite.conforms(A + "/exit", "post", first)
    expect(body["gate"] == "OPEN" and body["status"] == "EXITED", f"got {first}")
    expect(suite.conforms(A + "/exit", "post", retry)["exitedAt"] == body["exitedAt"], "the retry changed exitedAt")


@suite.check("operators list assignments by status (AssignmentList)")
def _():
    response = suite.call("GET", f"/v1/garages/{G}/assignments?status=EXITED&limit=50", suite.token("operator"))
    body = suite.conforms("/v1/garages/{garageId}/assignments", "get", response)
    expect(state["a"]["id"] in [x["id"] for x in body["assignments"]], "the exited assignment is not listed")


@suite.check("kiosks may not use operator operations (403)")
def _():
    response = suite.call("GET", f"/v1/garages/{G}/spots", suite.token("entry-kiosk"))
    suite.conforms("/v1/garages/{garageId}/spots", "get", response)
    expect(response[0] == 403, f"expected 403, got {response}")


@suite.check("a spot reported taken is out of service until an operator restores it")
def _():
    b = create()
    moved = suite.call("POST", f"/v1/assignments/{b['id']}/reassign", b["ticket"], {}, {"Idempotency-Key": suite.key()})
    state["b2"] = suite.conforms(A + "/reassign", "post", moved)
    spots = suite.conforms("/v1/garages/{garageId}/spots", "get",
                           suite.call("GET", f"/v1/garages/{G}/spots", suite.token("operator")))
    flagged = next(s for s in spots["spots"] if s["id"] == b["spot"]["id"])
    expect(flagged["inService"] is False, "the reported spot is still in service")
    restored = suite.call("POST", f"/v1/garages/{G}/spots/{flagged['id']}/restore", suite.token("operator"))
    expect(suite.conforms("/v1/garages/{garageId}/spots/{spotId}/restore", "post", restored)["inService"],
           "restore did not put the spot back in service")


@suite.check("the attendant's release (200) marks the ticket RELEASED_UNPAID and lists it as unpaid")
def _():
    b2 = state["b2"]
    response = suite.call("POST", f"/v1/assignments/{b2['id']}/attendant-release", suite.token("operator"))
    body = suite.conforms(A + "/attendant-release", "post", response)
    expect(body["status"] == "RELEASED_UNPAID" and body["gate"] == "OPEN", f"got {response}")
    unpaid = suite.conforms("/v1/garages/{garageId}/assignments", "get",
                            suite.call("GET", f"/v1/garages/{G}/assignments?status=RELEASED_UNPAID",
                                       suite.token("operator")))
    expect(b2["id"] in [x["id"] for x in unpaid["assignments"]], "the released ticket is not in the unpaid list")


if __name__ == "__main__":
    suite.report()
