"""Stripe Checkout: the foreign service Dibs does not own (Chapter 9).

Written with the standard library only - urllib, as in Chapter 1's first client
- against Stripe's public REST API. The same code talks to real Stripe (test
mode: STRIPE_API_BASE=https://api.stripe.com) or to the Stripe-compatible mock
in mockstripe/, which lets the demo switch the provider off, slow it down, or
lose its webhooks on purpose.

Only the background worker calls create_checkout / get_checkout. The web
handler only ever verifies webhook signatures (verify_signature).
"""

import hashlib
import hmac
import json
import logging
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

from ..service.ports import CheckoutSession, CheckoutStatus, GatewayError, PaymentGateway

log = logging.getLogger("dibs.integration.stripe")

SIGNATURE_TOLERANCE_SECONDS = 300


class StripeGateway(PaymentGateway):
    def __init__(self, api_base, secret_key, timeout_seconds=5.0):
        self.api_base = api_base.rstrip("/")
        self.secret_key = secret_key
        self.timeout = timeout_seconds

    def _request(self, method, path, form=None, idempotency_key=None, correlation_id=None):
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        req = urllib.request.Request(self.api_base + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.secret_key}")
        if data is not None:
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
        if idempotency_key:
            # Stripe recognizes the repeat and returns the first response: a retry
            # after a lost reply never creates a second checkout.
            req.add_header("Idempotency-Key", idempotency_key)
        if correlation_id:
            req.add_header("X-Request-Id", correlation_id)
        started = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as res:
                body = json.load(res)
        except urllib.error.HTTPError as err:
            # 5xx and 429: Stripe's fault or busy -> retry. Other 4xx: our request is wrong -> do not.
            retryable = err.code >= 500 or err.code == 429
            raise GatewayError(f"payment provider answered {err.code}", retryable) from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as err:
            reason = getattr(err, "reason", err)
            raise GatewayError(f"payment provider unreachable: {reason}", True) from None
        except ValueError:
            raise GatewayError("payment provider sent a malformed response", True) from None
        finally:
            log.info("payment provider call", extra={"method": method, "path": path.split("?")[0],
                                                     "duration_ms": round((time.monotonic() - started) * 1000)})
        return body

    def create_checkout(self, *, idempotency_key, payment_id, amount_cents, currency,
                        description, success_url, cancel_url, correlation_id=None):
        form = [
            ("mode", "payment"),
            ("client_reference_id", payment_id),
            ("metadata[payment_id]", payment_id),
            ("line_items[0][quantity]", "1"),
            ("line_items[0][price_data][currency]", currency),
            ("line_items[0][price_data][unit_amount]", str(amount_cents)),
            ("line_items[0][price_data][product_data][name]", description),
            ("success_url", success_url),
            ("cancel_url", cancel_url),
        ]
        body = self._request("POST", "/v1/checkout/sessions", form, idempotency_key, correlation_id)
        if not body.get("id") or not body.get("url"):
            raise GatewayError("payment provider returned no checkout url", True)
        return CheckoutSession(body["id"], body["url"])

    def get_checkout(self, session_id, correlation_id=None):
        path = "/v1/checkout/sessions/" + urllib.parse.quote(session_id, safe="")
        body = self._request("GET", path, correlation_id=correlation_id)
        return CheckoutStatus(body["id"], body.get("payment_status") == "paid", body.get("status") == "expired")


# --- Webhooks ---------------------------------------------------------------------------


def sign(payload, secret, timestamp):
    """The Stripe-Signature header for `payload` (used by the mock and the tests)."""
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def verify_signature(payload, header, secret, now=None, tolerance=SIGNATURE_TOLERANCE_SECONDS):
    """Stripe's scheme: HMAC-SHA256 over "timestamp.body" with the webhook secret.

    Rejects a missing or malformed header, a wrong signature (a forged or edited
    message - Chapter 8's Attack A in another costume), and a timestamp older
    than `tolerance` (a replayed message). compare_digest avoids timing leaks.
    """
    if not header or not secret:
        return False
    timestamp, candidates = None, []
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            timestamp = value
        elif key == "v1":
            candidates.append(value)
    if not timestamp or not timestamp.isdigit() or not candidates:
        return False
    now = int(time.time()) if now is None else now
    if abs(now - int(timestamp)) > tolerance:
        return False
    expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, c) for c in candidates)


def paid_payment_id(event):
    """The Dibs payment id from a `checkout.session.completed` event that was paid, else None."""
    if not isinstance(event, dict) or event.get("type") != "checkout.session.completed":
        return None
    session = (event.get("data") or {}).get("object") or {}
    if session.get("payment_status") != "paid":
        return None
    return session.get("client_reference_id") or (session.get("metadata") or {}).get("payment_id")
