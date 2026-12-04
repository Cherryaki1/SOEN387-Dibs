"""Live checks of the failure paths, against the running stack and the mock provider.

    docker compose run --rm tools python tests/smoke/failures.py [scenario ...]

Scenarios (all by default):
  provider-down  the provider answers 503 -> the worker retries with backoff -> after
                 PAYMENT_GIVE_UP_SECONDS the driver is sent to the attendant -> the
                 attendant lets the car out -> the driver pays later -> EXITED
  lost-webhook   the driver pays but the confirmation never arrives -> the worker asks
                 the provider (after RECONCILE_AFTER_SECONDS) -> PAID
  declined       a declined card changes nothing in Dibs
  rate-limit     one visit sending too many requests gets 429 with Retry-After
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

API = os.environ.get("DIBS_API", "http://localhost:8000").rstrip("/")
IDP = os.environ.get("DIBS_IDP", "http://localhost:8080").rstrip("/")
PROVIDER = os.environ.get("DIBS_PROVIDER", "http://localhost:8090").rstrip("/")
GARAGE = "grg_12"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def call(method, url, token=None, body=None, form=None):
    data = json.dumps(body).encode() if body is not None else (form.encode() if form else None)
    request = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    if "/assignments" in url and method == "POST" and url.endswith("/assignments"):
        request.add_header("Idempotency-Key", "smoke-" + uuid.uuid4().hex)
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=40) as res:
            raw, status, headers = res.read(), res.status, res.headers
    except urllib.error.HTTPError as err:
        raw, status, headers = err.read(), err.code, err.headers
    try:
        return status, json.loads(raw) if raw else None, headers
    except ValueError:
        return status, None, headers


def token(role):
    query = urllib.parse.urlencode({"role": role, "garage": GARAGE, "client": "smoke"})
    return call("GET", f"{IDP}/token?{query}")[1]["token"]


def provider(mode="normal", drop=False):
    call("POST", f"{PROVIDER}/_control", body={"mode": mode, "dropWebhooks": drop})


def new_ticket():
    status, body, _ = call("POST", f"{API}/v1/garages/{GARAGE}/assignments", token("entry-kiosk"), {})
    assert status == 201, (status, body)
    return body


def polite_get(url, bearer):
    """GET, honoring 429 Retry-After as the contract asks of every client."""
    while True:
        status, body, headers = call("GET", url, bearer)
        if status != 429:
            return body
        time.sleep(int(headers.get("Retry-After", "2")))


def payment(ticket):
    return polite_get(f"{API}/v1/assignments/{ticket['id']}/payment", ticket["ticket"])


def status_of(ticket):
    return polite_get(f"{API}/v1/assignments/{ticket['id']}", ticket["ticket"])["status"]


def wait(description, probe, seconds):
    print(f"    waiting up to {seconds}s for {description}...", flush=True)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(2)
    raise AssertionError(f"timed out waiting for {description}")


def pay_at_provider(checkout_url, card="4242424242424242"):
    session = urllib.parse.urlparse(checkout_url).path.rsplit("/", 1)[-1]
    return call("POST", f"{PROVIDER}/checkout/{session}/pay", form=f"card={card}")


def provider_down():
    provider("down")
    try:
        ticket = new_ticket()
        status, body, _ = call("POST", f"{API}/v1/assignments/{ticket['id']}/payment", ticket["ticket"])
        assert status == 202, (status, body)
        print("    paid tapped: 202 at once, although the provider is down (it is off the critical path)")
        def gave_up():
            current = payment(ticket)
            return current if current["nextAction"] == "SEE_ATTENDANT" else None

        p = wait("the worker to give up", gave_up, 90)
        print(f"    payment {p['status']} -> nextAction {p['nextAction']} ('Please see the attendant')")
        released = call("POST", f"{API}/v1/assignments/{ticket['id']}/attendant-release", token("operator"))[1]
        assert released["status"] == "RELEASED_UNPAID" and released["gate"] == "OPEN", released
        print("    attendant released the car: RELEASED_UNPAID, gate OPEN")
    finally:
        provider("normal")
    again = call("POST", f"{API}/v1/assignments/{ticket['id']}/payment", ticket["ticket"])[1]
    assert again["id"] == p["id"], "paying later must reuse the same payment"
    url = wait("a fresh checkout", lambda: payment(ticket).get("checkoutUrl"), 20)
    pay_at_provider(url)
    wait("the late payment to close the visit", lambda: status_of(ticket) == "EXITED", 20)
    print("    the driver paid later with the same ticket: EXITED")


def lost_webhook():
    provider(drop=True)
    try:
        ticket = new_ticket()
        call("POST", f"{API}/v1/assignments/{ticket['id']}/payment", ticket["ticket"])
        url = wait("the checkout page", lambda: payment(ticket).get("checkoutUrl"), 20)
        pay_at_provider(url)
        print("    paid at the provider; its webhook was dropped on purpose")
        assert status_of(ticket) == "PAYING"
        wait("the worker to ask the provider directly", lambda: status_of(ticket) == "PAID", 90)
        print("    reconciled: PAID without any webhook")
    finally:
        provider()


def declined():
    ticket = new_ticket()
    call("POST", f"{API}/v1/assignments/{ticket['id']}/payment", ticket["ticket"])
    url = wait("the checkout page", lambda: payment(ticket).get("checkoutUrl"), 20)
    status, _, _ = pay_at_provider(url, "4000000000000002")
    time.sleep(2)
    assert status == 200 and status_of(ticket) == "PAYING", "a declined card must change nothing"
    print("    declined card: the provider asked for another card; Dibs still PAYING")


def rate_limit():
    ticket = new_ticket()
    # 130 > two windows' worth, so a minute boundary in the middle cannot hide the limit.
    statuses = [call("GET", f"{API}/v1/assignments/{ticket['id']}", ticket["ticket"]) for _ in range(130)]
    limited = [h for s, _, h in statuses if s == 429]
    assert limited, "no request was rate limited"
    print(f"    {130 - len(limited)} answered, {len(limited)} got 429 RATE_LIMITED "
          f"(Retry-After: {limited[0]['Retry-After']}s, X-RateLimit-Limit: {limited[0]['X-RateLimit-Limit']})")


SCENARIOS = {"provider-down": provider_down, "lost-webhook": lost_webhook, "declined": declined,
             "rate-limit": rate_limit}

if __name__ == "__main__":
    failed = 0
    for name in sys.argv[1:] or SCENARIOS:
        print(f"== {name}")
        try:
            SCENARIOS[name]()
            print("   PASS")
        except AssertionError as err:
            failed += 1
            print(f"   FAIL {err}")
    sys.exit(1 if failed else 0)
