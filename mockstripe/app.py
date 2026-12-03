"""A Stripe-compatible mock payment provider, run as its own service.

It speaks the small part of Stripe's API that Dibs uses - Checkout Sessions,
Idempotency-Key replay, and signed `checkout.session.completed` webhooks - so
Dibs runs unchanged against this mock or against real Stripe in test mode.

It is deliberately NOT part of Dibs (it imports nothing from it): it plays the
foreign service we do not own. Its control panel (/_admin) lets the demo break
it on purpose:
  * mode "down"  - every API call answers 503 (Stripe is down)
  * mode "slow"  - every API call hangs past Dibs's timeout
  * drop webhooks - the driver pays but the confirmation never arrives
Test cards (as on Stripe): 4242 4242 4242 4242 succeeds, 4000 0000 0000 0002 is declined.
"""

import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from flask import Flask, jsonify, redirect, request

DECLINED_CARD = "4000000000000002"


def setting(name, default=None):
    value = os.environ.get(name)
    if value is None and os.environ.get(name + "_FILE"):
        value = Path(os.environ[name + "_FILE"]).read_text(encoding="utf-8").strip()
    return value or default


API_KEY = setting("STRIPE_SECRET_KEY")
WEBHOOK_SECRET = setting("STRIPE_WEBHOOK_SECRET")
WEBHOOK_URL = setting("WEBHOOK_URL", "http://api:8000/v1/webhooks/stripe")
PUBLIC_URL = setting("PUBLIC_URL", "http://localhost:8090").rstrip("/")

app = Flask("mockstripe")
lock = threading.Lock()
control = {"mode": "normal", "drop_webhooks": False}
sessions = {}  # id -> session object
replays = {}  # Idempotency-Key -> (request fingerprint, session id)

logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="%(message)s")
logging.getLogger("werkzeug").setLevel(logging.WARNING)
log = logging.getLogger("mockstripe")


def event(msg, **fields):
    log.info(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "service": "mockstripe",
                         "msg": msg, "requestId": request.headers.get("X-Request-Id") if request else None,
                         **fields}))


def stripe_error(status, message, kind="api_error"):
    response = jsonify({"error": {"type": kind, "message": message}})
    response.status_code = status
    return response


def api_gate():
    """Authentication and the failure switches, applied to every API call."""
    if request.headers.get("Authorization") != f"Bearer {API_KEY}":
        return stripe_error(401, "Invalid API Key provided.", "invalid_request_error")
    if control["mode"] == "down":
        event("refusing call: provider is DOWN", path=request.path)
        return stripe_error(503, "The payment provider is unavailable.")
    if control["mode"] == "slow":
        event("hanging call: provider is SLOW", path=request.path)
        time.sleep(30)
    return None


@app.post("/v1/checkout/sessions")
def create_session():
    refused = api_gate()
    if refused:
        return refused
    form = request.form
    try:
        amount = int(form["line_items[0][price_data][unit_amount]"])
        currency = form["line_items[0][price_data][currency]"]
        success_url, cancel_url = form["success_url"], form["cancel_url"]
    except (KeyError, ValueError):
        return stripe_error(400, "Missing or invalid parameters.", "invalid_request_error")
    if amount < 0:
        return stripe_error(400, "unit_amount must be >= 0.", "invalid_request_error")
    fingerprint = hashlib.sha256(json.dumps(sorted(form.items())).encode()).hexdigest()
    key = request.headers.get("Idempotency-Key")
    with lock:
        if key and key in replays:
            seen_fingerprint, session_id = replays[key]
            if seen_fingerprint != fingerprint:
                return stripe_error(400, "Keys for idempotent requests can only be used with the same "
                                         "parameters they were first used with.", "idempotency_error")
            event("idempotent replay", key=key, session=session_id)
            return jsonify(sessions[session_id])
        session_id = "cs_test_" + secrets.token_hex(12)
        sessions[session_id] = {
            "id": session_id,
            "object": "checkout.session",
            "url": f"{PUBLIC_URL}/checkout/{session_id}",
            "status": "open",
            "payment_status": "unpaid",
            "amount_total": amount,
            "currency": currency,
            "client_reference_id": form.get("client_reference_id"),
            "metadata": {"payment_id": form.get("metadata[payment_id]")},
            "description": form.get("line_items[0][price_data][product_data][name]", "Parking"),
            "success_url": success_url,
            "cancel_url": cancel_url,
            "created": int(time.time()),
            "expires_at": int(time.time()) + 24 * 3600,
        }
        if key:
            replays[key] = (fingerprint, session_id)
    event("checkout session created", session=session_id, amount=amount, key=key)
    return jsonify(sessions[session_id])


@app.get("/v1/checkout/sessions/<session_id>")
def get_session(session_id):
    refused = api_gate()
    if refused:
        return refused
    session = sessions.get(session_id)
    if session is None:
        return stripe_error(404, "No such checkout session.", "invalid_request_error")
    return jsonify(session)


# --- the hosted checkout page the driver's phone opens -------------------------------------------

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Checkout (test mode)</title>
<style>body{{font-family:system-ui,sans-serif;background:#f6f7fb;margin:0;padding:24px;color:#1a1f36}}
.card{{max-width:420px;margin:0 auto;background:#fff;border-radius:12px;padding:24px;box-shadow:0 2px 12px #0001}}
.amount{{font-size:2rem;font-weight:700}} .badge{{background:#ffe8a3;padding:2px 8px;border-radius:6px;font-size:.8rem}}
button{{width:100%;padding:12px;margin-top:10px;border:0;border-radius:8px;font-size:1rem;cursor:pointer}}
.pay{{background:#635bff;color:#fff}} .decline{{background:#eee}} .msg{{padding:10px;border-radius:8px;margin-top:12px}}
.err{{background:#fde2e1;color:#8a1c14}} .ok{{background:#dff6e5;color:#14532d}}</style></head>
<body><div class="card"><span class="badge">TEST MODE - mock provider</span><p>{description}</p>
<div class="amount">${amount}</div>{message}{form}</div></body></html>"""

FORM = """<form method="post" action="/checkout/{sid}/pay">
<button class="pay" name="card" value="4242424242424242">Pay with test card 4242 4242 4242 4242</button>
<button class="decline" name="card" value="4000000000000002">Pay with card 4000 0000 0000 0002 (declined)</button>
</form><p><a href="{cancel}">Cancel</a></p>"""


def render(session, message=""):
    paid = session["payment_status"] == "paid"
    form = "" if paid else FORM.format(sid=session["id"], cancel=html.escape(session["cancel_url"]))
    if paid and not message:
        message = '<div class="msg ok">Paid. You can return to Dibs.</div>'
    return PAGE.format(description=html.escape(session["description"]),
                       amount=f"{session['amount_total'] / 100:.2f}", message=message, form=form)


@app.get("/checkout/<session_id>")
def checkout_page(session_id):
    session = sessions.get(session_id)
    if session is None:
        return "No such checkout session.", 404
    return render(session)


@app.post("/checkout/<session_id>/pay")
def pay(session_id):
    session = sessions.get(session_id)
    if session is None:
        return "No such checkout session.", 404
    card = request.form.get("card", "").replace(" ", "")
    if card == DECLINED_CARD:
        # Card declined: the provider asks for another card. Nothing is sent to Dibs.
        event("card declined", session=session_id)
        return render(session, '<div class="msg err">Your card was declined. Try another card.</div>')
    with lock:
        first_time = session["payment_status"] != "paid"
        session.update(status="complete", payment_status="paid")
    if first_time:
        event("payment succeeded", session=session_id, payment=session["client_reference_id"])
        if control["drop_webhooks"]:
            event("webhook DROPPED on purpose (confirmation lost)", session=session_id)
        else:
            threading.Thread(target=deliver_webhook, args=(dict(session),), daemon=True).start()
    return redirect(session["success_url"], code=303)


def deliver_webhook(session):
    payload = json.dumps({
        "id": "evt_" + secrets.token_hex(12),
        "object": "event",
        "type": "checkout.session.completed",
        "created": int(time.time()),
        "data": {"object": session},
    }).encode()
    for attempt in range(1, 6):  # like Stripe: retry with backoff until a 2xx
        timestamp = int(time.time())
        digest = hmac.new(WEBHOOK_SECRET.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
        req = urllib.request.Request(WEBHOOK_URL, data=payload, method="POST", headers={
            "Content-Type": "application/json", "Stripe-Signature": f"t={timestamp},v1={digest}"})
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                log.info(json.dumps({"service": "mockstripe", "msg": "webhook delivered",
                                     "status": res.status, "attempt": attempt}))
                return
        except (urllib.error.URLError, OSError) as err:
            log.info(json.dumps({"service": "mockstripe", "msg": "webhook delivery failed",
                                 "attempt": attempt, "error": str(err)}))
        time.sleep(2 ** attempt)


# --- the control panel used in the demo ------------------------------------------------------------

ADMIN = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Mock provider control</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{{font-family:system-ui,sans-serif;max-width:640px;margin:24px auto;padding:0 16px}}
button{{padding:8px 14px;margin:4px;border-radius:6px;border:1px solid #999;cursor:pointer}}
.on{{background:#1a1f36;color:#fff}}</style></head><body>
<h1>Mock payment provider</h1><p>Break the foreign service on purpose, then watch Dibs cope.</p>
<form method="post">
<p>Mode: {modes}</p>
<p>Webhooks: <button name="drop_webhooks" value="0" class="{deliver}">deliver</button>
<button name="drop_webhooks" value="1" class="{drop}">drop (confirmation lost)</button></p></form>
<p>{count} checkout session(s) so far.</p></body></html>"""


@app.route("/_admin", methods=["GET", "POST"])
def admin():
    if request.method == "POST":
        apply_control(request.form.get("mode"), request.form.get("drop_webhooks"))
        return redirect("/_admin", code=303)
    modes = " ".join(f'<button name="mode" value="{m}" class="{"on" if control["mode"] == m else ""}">{m}</button>'
                     for m in ("normal", "down", "slow"))
    return ADMIN.format(modes=modes, deliver="" if control["drop_webhooks"] else "on",
                        drop="on" if control["drop_webhooks"] else "", count=len(sessions))


@app.post("/_control")
def control_api():
    body = request.get_json(silent=True) or {}
    drop = body.get("dropWebhooks")
    apply_control(body.get("mode"), None if drop is None else ("1" if drop else "0"))
    return jsonify({"mode": control["mode"], "dropWebhooks": control["drop_webhooks"]})


def apply_control(mode, drop_webhooks):
    if mode in ("normal", "down", "slow"):
        control["mode"] = mode
    if drop_webhooks in ("0", "1"):
        control["drop_webhooks"] = drop_webhooks == "1"
    log.info(json.dumps({"service": "mockstripe", "msg": "control changed", **control}))


@app.get("/health")
def health():
    return jsonify({"status": "ok", **control})


if __name__ == "__main__":
    if not API_KEY or not WEBHOOK_SECRET:
        sys.exit("STRIPE_SECRET_KEY and STRIPE_WEBHOOK_SECRET (or their _FILE variants) are required.")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8090")), debug=False, threaded=True)
