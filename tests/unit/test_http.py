"""The HTTP boundary through Flask's test client: status codes, the error model,
and the authentication attacks - each one must be refused."""

import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone

import jwt
import pytest

from dibs.integration.stripe import sign
from dibs.tools import idp
from dibs.tools.keys import keypair_pem

from conftest import AUDIENCE, GARAGE, IDP_ISSUER, OTHER_GARAGE, auth


def b64(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def create(client, token, key="key-http-01", body=None):
    headers = {**auth(token("entry-kiosk")), "Idempotency-Key": key}
    return client.post(f"/v1/garages/{GARAGE}/assignments", json=body or {}, headers=headers)


# --- happy path and the contract's headers ---------------------------------------------------------

def test_create_returns_201_with_ticket_location_and_request_id(client, token):
    res = create(client, token)
    body = res.get_json()
    assert res.status_code == 201
    assert res.headers["Location"] == f"/v1/assignments/{body['id']}"
    assert len(res.headers["X-Request-Id"]) >= 8
    assert body["ticket"].startswith("eyJ") and body["status"] == "ASSIGNED"


def test_retry_with_same_key_replays_with_header(client, token):
    first = create(client, token, "key-http-02")
    again = create(client, token, "key-http-02")
    assert again.status_code == 201 and again.headers["Idempotency-Replayed"] == "true"
    assert again.get_json() == first.get_json()


def test_the_access_log_marks_only_the_replay(client, token, caplog):
    caplog.set_level("INFO", logger="dibs.interface.access")
    create(client, token, "key-http-log")
    create(client, token, "key-http-log")
    lines = [r for r in caplog.records if r.name == "dibs.interface.access"]
    assert [getattr(r, "replayed", False) for r in lines] == [False, True]


def test_caller_request_id_is_echoed(client, token):
    res = client.get(f"/v1/garages/{GARAGE}/availability",
                     headers={**auth(token("entry-kiosk")), "X-Request-Id": "trace-abc-123"})
    assert res.status_code == 200 and res.headers["X-Request-Id"] == "trace-abc-123"


def test_ticket_holder_flow_over_http(client, token):
    ticket = create(client, token, "key-http-03").get_json()
    me = auth(ticket["ticket"])
    assert client.get(f"/v1/assignments/{ticket['id']}", headers=me).status_code == 200
    res = client.post(f"/v1/assignments/{ticket['id']}/reassign", json={},
                      headers={**me, "Idempotency-Key": "key-http-04"})
    assert res.status_code == 201 and res.get_json()["replaces"] == ticket["id"]


def test_pay_answers_202_at_once_and_a_second_tap_returns_the_same_payment(client, token):
    ticket = create(client, token, "key-http-05").get_json()
    me = auth(ticket["ticket"])
    pay = client.post(f"/v1/assignments/{ticket['id']}/payment", headers=me)
    assert pay.status_code == 202 and pay.get_json()["nextAction"] == "WAIT"
    assert pay.headers["Location"] == f"/v1/assignments/{ticket['id']}/payment"
    again = client.post(f"/v1/assignments/{ticket['id']}/payment", headers=me)
    assert again.get_json()["id"] == pay.get_json()["id"]
    assert client.get(f"/v1/assignments/{ticket['id']}/payment", headers=me).get_json()["status"] == "PENDING"


# --- the error model ---------------------------------------------------------------------------------

@pytest.mark.parametrize("headers,body,status,code", [
    ({}, {}, 422, "IDEMPOTENCY_KEY_REQUIRED"),
    ({"Idempotency-Key": "short"}, {}, 422, "IDEMPOTENCY_KEY_REQUIRED"),
    ({"Idempotency-Key": "key-http-10"}, {"needs": {"evCharger": "yes"}}, 422, "VALIDATION_FAILED"),
    ({"Idempotency-Key": "key-http-11"}, {"surprise": 1}, 422, "VALIDATION_FAILED"),
])
def test_bad_requests_get_coded_errors(client, token, headers, body, status, code):
    res = client.post(f"/v1/garages/{GARAGE}/assignments", json=body,
                      headers={**auth(token("entry-kiosk")), **headers})
    assert res.status_code == status and res.get_json()["error"] == code


def test_any_key_of_8_to_128_characters_is_accepted_as_v1_0_promised(client, token):
    # v1.0 limited only the key's length; rejecting other characters later would be breaking.
    assert create(client, token, key="b64/key+with=chars").status_code == 201


def test_malformed_json_is_400_not_a_crash(client, token):
    res = client.post(f"/v1/garages/{GARAGE}/assignments", data="{not json",
                      headers={**auth(token("entry-kiosk")), "Idempotency-Key": "key-http-12",
                               "Content-Type": "application/json"})
    assert res.status_code == 400 and res.get_json()["error"] == "MALFORMED_REQUEST"


def test_unknown_route_and_method_are_coded_json(client):
    assert client.get("/v1/nothing").get_json()["error"] == "NOT_FOUND"
    res = client.delete("/v1/assignments/asg_abcdefgh")
    assert res.status_code == 405 and res.get_json()["error"] == "METHOD_NOT_ALLOWED"


def test_malformed_id_is_not_found(client, token):
    res = client.get("/v1/assignments/../../etc/passwd", headers=auth(token("entry-kiosk")))
    assert res.status_code == 404


def test_unexpected_failure_never_leaks_a_stack_trace(client, token, services, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("secret internal detail")
    monkeypatch.setattr(services.garages, "availability", boom)
    res = client.get(f"/v1/garages/{GARAGE}/availability", headers=auth(token("entry-kiosk")))
    assert res.status_code == 500 and res.get_json()["error"] == "INTERNAL_ERROR"
    assert b"secret internal detail" not in res.data and b"Traceback" not in res.data


# --- authentication: 401 ------------------------------------------------------------------------------

def test_missing_token(client):
    res = client.get(f"/v1/garages/{GARAGE}/availability")
    assert res.status_code == 401 and res.get_json()["error"] == "UNAUTHENTICATED"


def test_attack_a_tampered_payload_is_rejected(client, token):
    header, payload, signature = token("entry-kiosk").split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=="))
    claims["scope"] += " assignments:read"  # self-granted operator powers
    forged = f"{header}.{b64(claims)}.{signature}"
    assert client.get(f"/v1/garages/{GARAGE}/availability", headers=auth(forged)).status_code == 401


def test_attack_b_alg_none_is_rejected(client):
    now = int(time.time())
    claims = {"iss": IDP_ISSUER, "aud": AUDIENCE, "sub": "operator:mallory", "garage": GARAGE,
              "scope": "availability:read assignments:read", "iat": now, "exp": now + 600}
    unsigned = f"{b64({'alg': 'none', 'typ': 'JWT'})}.{b64(claims)}."
    assert client.get(f"/v1/garages/{GARAGE}/availability", headers=auth(unsigned)).status_code == 401


def test_attack_b_hs256_with_the_public_key_is_rejected(client, keys):
    now = int(time.time())
    claims = {"iss": IDP_ISSUER, "aud": AUDIENCE, "sub": "operator:mallory", "garage": GARAGE,
              "scope": "availability:read assignments:read", "iat": now, "exp": now + 600}
    header = b64({"alg": "HS256", "typ": "JWT"})
    body = f"{header}.{b64(claims)}"
    sig = base64.urlsafe_b64encode(hmac.new(keys.idp_public, body.encode(), hashlib.sha256).digest())
    forged = f"{body}.{sig.rstrip(b'=').decode()}"
    assert client.get(f"/v1/garages/{GARAGE}/availability", headers=auth(forged)).status_code == 401


def test_attack_c_token_for_another_service_is_rejected(client, keys):
    now = datetime.now(timezone.utc)
    claims = {"iss": IDP_ISSUER, "aud": "https://api.library.example", "sub": "kiosk:lane-1",
              "garage": GARAGE, "scope": "assignments:create availability:read",
              "iat": int(now.timestamp()), "exp": int((now + timedelta(minutes=5)).timestamp())}
    confused_deputy = jwt.encode(claims, keys.idp_private, algorithm="RS256")
    assert client.get(f"/v1/garages/{GARAGE}/availability", headers=auth(confused_deputy)).status_code == 401


def test_expired_token_is_rejected(client, keys):
    past = datetime.now(timezone.utc) - timedelta(hours=2)
    stale = jwt.encode({"iss": IDP_ISSUER, "aud": AUDIENCE, "sub": "kiosk:lane-1", "garage": GARAGE,
                        "scope": "availability:read", "iat": int(past.timestamp()),
                        "exp": int((past + timedelta(minutes=15)).timestamp())},
                       keys.idp_private, algorithm="RS256")
    assert client.get(f"/v1/garages/{GARAGE}/availability", headers=auth(stale)).status_code == 401


def test_attacker_signing_with_own_key_is_rejected(client):
    attacker_private, _ = keypair_pem()
    forged = idp.issue(attacker_private, IDP_ISSUER, AUDIENCE, "operator", GARAGE, "mallory")
    assert client.get(f"/v1/garages/{GARAGE}/availability", headers=auth(forged)).status_code == 401


def test_a_tampered_ticket_is_rejected(client, token):
    mine = create(client, token, "key-http-27").get_json()
    header, payload, signature = mine["ticket"].split(".")
    middle = len(signature) // 2
    changed = "A" if signature[middle] != "A" else "B"
    forged = f"{header}.{payload}.{signature[:middle]}{changed}{signature[middle + 1:]}"
    assert client.get(f"/v1/assignments/{mine['id']}", headers=auth(forged)).status_code == 401
    assert client.get(f"/v1/assignments/{mine['id']}", headers=auth(mine["ticket"])).status_code == 200


# --- authorization: 403 / 404 ------------------------------------------------------------------------------

def test_missing_scope_is_403(client, token):
    res = client.post(f"/v1/garages/{GARAGE}/assignments", json={},
                      headers={**auth(token("operator")), "Idempotency-Key": "key-http-20"})
    assert res.status_code == 403 and res.get_json()["error"] == "FORBIDDEN"


def test_kiosk_of_another_garage_is_403(client, token):
    res = client.post(f"/v1/garages/{OTHER_GARAGE}/assignments", json={},
                      headers={**auth(token("entry-kiosk")), "Idempotency-Key": "key-http-21"})
    assert res.status_code == 403


def test_a_ticket_cannot_touch_another_visit(client, token):
    mine = create(client, token, "key-http-22").get_json()
    theirs = create(client, token, "key-http-23").get_json()
    me = auth(mine["ticket"])
    assert client.get(f"/v1/assignments/{theirs['id']}", headers=me).status_code == 404
    assert client.post(f"/v1/assignments/{theirs['id']}/payment", headers=me).status_code == 404
    assert client.get(f"/v1/assignments/{theirs['id']}/payment", headers=me).status_code == 404
    res = client.post(f"/v1/assignments/{theirs['id']}/reassign", json={},
                      headers={**me, "Idempotency-Key": "key-http-24"})
    assert res.status_code == 404


def test_a_ticket_cannot_act_as_a_kiosk(client, token):
    mine = create(client, token, "key-http-25").get_json()
    res = client.post(f"/v1/garages/{GARAGE}/assignments", json={},
                      headers={**auth(mine["ticket"]), "Idempotency-Key": "key-http-26"})
    assert res.status_code == 403


# --- check-in, the exit gate and the operator ----------------------------------------------------------------

def test_check_in_over_http(client, token):
    mine = create(client, token, "key-http-40").get_json()
    res = client.post(f"/v1/assignments/{mine['id']}/check-in", headers=auth(mine["ticket"]))
    assert res.status_code == 200 and res.get_json()["checkedInAt"]
    avail = client.get(f"/v1/garages/{GARAGE}/availability", headers=auth(token("entry-kiosk"))).get_json()
    assert avail["totals"]["parked"] == 1


def test_exit_needs_a_real_ticket_in_the_body(client, token):
    mine = create(client, token, "key-http-41").get_json()
    exit_kiosk = auth(token("exit-kiosk"))
    url = f"/v1/assignments/{mine['id']}/exit"
    forged = mine["ticket"][:-4] + ("AAAA" if not mine["ticket"].endswith("AAAA") else "BBBB")
    assert client.post(url, json={"ticket": forged}, headers=exit_kiosk).status_code == 401
    kiosk_token = token("entry-kiosk")  # a valid token, but not a Dibs ticket
    assert client.post(url, json={"ticket": kiosk_token}, headers=exit_kiosk).status_code == 401
    assert client.post(url, json={}, headers=exit_kiosk).status_code == 422
    res = client.post(url, json={"ticket": mine["ticket"]}, headers=exit_kiosk)
    assert res.status_code == 409 and res.get_json()["error"] == "NOT_PAID"


def test_only_the_exit_kiosk_opens_the_gate_and_only_operators_release(client, token):
    mine = create(client, token, "key-http-42").get_json()
    url = f"/v1/assignments/{mine['id']}"
    assert client.post(f"{url}/exit", json={"ticket": mine["ticket"]},
                       headers=auth(token("entry-kiosk"))).status_code == 403
    assert client.post(f"{url}/attendant-release", headers=auth(token("exit-kiosk"))).status_code == 403
    assert client.post(f"{url}/attendant-release", headers=auth(mine["ticket"])).status_code == 403
    res = client.post(f"{url}/attendant-release", headers=auth(token("operator")))
    assert res.status_code == 200 and res.get_json()["status"] == "RELEASED_UNPAID"


def test_operator_lists_are_validated(client, token):
    op = auth(token("operator"))
    assert client.get(f"/v1/garages/{GARAGE}/assignments?status=RELEASED_UNPAID", headers=op).status_code == 200
    for query in ("status=released;drop", "limit=0", "limit=999", "limit=abc"):
        res = client.get(f"/v1/garages/{GARAGE}/assignments?{query}", headers=op)
        assert res.status_code == 422 and res.get_json()["error"] == "VALIDATION_FAILED", query
    assert client.get(f"/v1/garages/{GARAGE}/spots", headers=op).status_code == 200
    assert client.get(f"/v1/garages/{GARAGE}/spots", headers=auth(token("entry-kiosk"))).status_code == 403
    assert client.post(f"/v1/garages/{GARAGE}/spots/not-a-spot/restore", headers=op).status_code == 404


# --- webhooks: authenticated by Stripe's signature, not by a token ------------------------------------------

def _event(payment_id):
    return json.dumps({"id": "evt_1", "type": "checkout.session.completed",
                       "data": {"object": {"id": "cs_test_1", "payment_status": "paid",
                                           "client_reference_id": payment_id}}}).encode()


def test_forged_or_replayed_webhook_is_rejected(client):
    body = _event("pay_whatever")
    for header in (None, sign(body, "whsec_wrong_secret", int(time.time())),
                   sign(body, "whsec_test_secret", int(time.time()) - 3600)):  # stale: a replay
        res = client.post("/v1/webhooks/stripe", data=body,
                          headers={"Stripe-Signature": header} if header else {})
        assert res.status_code == 400 and res.get_json()["error"] == "SIGNATURE_INVALID"


def test_signed_webhook_marks_the_ticket_paid_and_a_repeat_changes_nothing(client, token):
    mine = create(client, token, "key-http-30").get_json()
    me = auth(mine["ticket"])
    payment = client.post(f"/v1/assignments/{mine['id']}/payment", headers=me).get_json()
    body = _event(payment["id"])
    for _ in range(2):  # Stripe may deliver the same event twice
        res = client.post("/v1/webhooks/stripe", data=body,
                          headers={"Stripe-Signature": sign(body, "whsec_test_secret", int(time.time()))})
        assert res.status_code == 200
    assert client.get(f"/v1/assignments/{mine['id']}", headers=me).get_json()["status"] == "PAID"


def test_signed_webhook_for_an_unknown_payment_is_acknowledged(client):
    body = _event("pay_nosuch0001")
    res = client.post("/v1/webhooks/stripe", data=body,
                      headers={"Stripe-Signature": sign(body, "whsec_test_secret", int(time.time()))})
    assert res.status_code == 200  # nothing to do, and Stripe must not keep redelivering


# --- the test front end's origin ---------------------------------------------------------------------------

def test_cors_headers_only_for_the_allowed_front_end(client):
    ok = client.get("/health/live", headers={"Origin": "http://localhost:8080"})
    evil = client.get("/health/live", headers={"Origin": "https://evil.example"})
    assert ok.headers["Access-Control-Allow-Origin"] == "http://localhost:8080"
    assert "Access-Control-Allow-Origin" not in evil.headers


# --- stability: per-caller rate limits (3 per visit, 5 per kiosk in limited_client) ---------------------------

def test_a_visit_over_its_budget_gets_429_with_retry_after(limited_client, token):
    mine = create(limited_client, token, "key-rate-01").get_json()
    me = auth(mine["ticket"])
    url = f"/v1/assignments/{mine['id']}"
    remaining = [limited_client.get(url, headers=me).headers["X-RateLimit-Remaining"] for _ in range(3)]
    assert remaining == ["2", "1", "0"]
    res = limited_client.get(url, headers=me)
    assert res.status_code == 429 and res.get_json()["error"] == "RATE_LIMITED"
    assert int(res.headers["Retry-After"]) >= 1 and res.headers["X-RateLimit-Limit"] == "3"


def test_the_budget_comes_back_in_the_next_window(limited_client, token, clock):
    mine = create(limited_client, token, "key-rate-02").get_json()
    me = auth(mine["ticket"])
    for _ in range(3):
        limited_client.get(f"/v1/assignments/{mine['id']}", headers=me)
    assert limited_client.get(f"/v1/assignments/{mine['id']}", headers=me).status_code == 429
    clock.advance(minutes=1)
    assert limited_client.get(f"/v1/assignments/{mine['id']}", headers=me).status_code == 200


def test_reassigning_does_not_buy_a_fresh_budget(limited_client, token):
    first = create(limited_client, token, "key-rate-03").get_json()
    me = auth(first["ticket"])
    limited_client.get(f"/v1/assignments/{first['id']}", headers=me)
    limited_client.get(f"/v1/assignments/{first['id']}", headers=me)
    new = limited_client.post(f"/v1/assignments/{first['id']}/reassign", json={},
                              headers={**me, "Idempotency-Key": "key-rate-04"}).get_json()  # 3rd of 3
    res = limited_client.get(f"/v1/assignments/{new['id']}", headers=auth(new["ticket"]))
    assert res.status_code == 429, "the new ticket shares its visit's budget"


def test_each_kiosk_has_its_own_budget(limited_client, token):
    lane1, lane2 = auth(token("entry-kiosk", client="lane-1")), auth(token("entry-kiosk", client="lane-2"))
    url = f"/v1/garages/{GARAGE}/availability"
    assert [limited_client.get(url, headers=lane1).status_code for _ in range(6)] == [200] * 5 + [429]
    assert limited_client.get(url, headers=lane2).status_code == 200


def test_rejected_tokens_are_401_before_any_budget_is_spent(limited_client):
    res = limited_client.get(f"/v1/garages/{GARAGE}/availability", headers=auth("not.a.token"))
    assert res.status_code == 401 and "X-RateLimit-Limit" not in res.headers


# --- the contracts, served for the Swagger UI container ---------------------------------------------------


@pytest.mark.parametrize("version,expected", [("v1.1", "1.1.0"), ("v1.0", "1.0.0")])
def test_served_contract_points_try_it_out_at_this_server(client, version, expected):
    spec = client.get(f"/openapi/{version}.json", base_url="http://203.0.113.7:8000").get_json()
    assert spec["info"]["version"] == expected
    assert spec["servers"] == [{"url": "http://203.0.113.7:8000", "description": "This server"}]


def test_served_contract_paths_match_the_files_and_v1_1_only_grows(client):
    v10 = client.get("/openapi/v1.0.json").get_json()
    v11 = client.get("/openapi/v1.1.json").get_json()
    assert set(v10["paths"]) <= set(v11["paths"]), "v1.1 must keep every v1.0 path"
    assert "/v1/assignments/{assignmentId}/payment" in v11["paths"]


def test_unknown_contract_version_is_404_in_the_error_model(client):
    res = client.get("/openapi/v9.json")
    assert res.status_code == 404 and res.get_json()["error"] == "NOT_FOUND"
