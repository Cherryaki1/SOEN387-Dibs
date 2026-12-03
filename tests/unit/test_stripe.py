"""The webhook signature scheme and event parsing (no network)."""

from dibs.integration.stripe import paid_payment_id, sign, verify_signature

SECRET = "whsec_unit_test"


def test_valid_signature():
    body = b'{"type":"checkout.session.completed"}'
    assert verify_signature(body, sign(body, SECRET, 1_000_000), SECRET, now=1_000_010)


def test_edited_body_fails():
    header = sign(b'{"amount":100}', SECRET, 1_000_000)
    assert not verify_signature(b'{"amount":1}', header, SECRET, now=1_000_000)


def test_replayed_old_message_fails():
    body = b"{}"
    assert not verify_signature(body, sign(body, SECRET, 1_000_000), SECRET, now=1_000_000 + 301)


def test_garbage_headers_fail():
    for header in ("", "t=abc,v1=00", "v1=00", "t=1000000", None):
        assert not verify_signature(b"{}", header, SECRET, now=1_000_000)


def test_only_paid_completed_sessions_count():
    paid = {"type": "checkout.session.completed",
            "data": {"object": {"payment_status": "paid", "client_reference_id": "pay_abc123"}}}
    unpaid = {"type": "checkout.session.completed",
              "data": {"object": {"payment_status": "unpaid", "client_reference_id": "pay_abc123"}}}
    other = {"type": "charge.refunded", "data": {"object": {}}}
    assert paid_payment_id(paid) == "pay_abc123"
    assert paid_payment_id(unpaid) is None and paid_payment_id(other) is None and paid_payment_id([]) is None
