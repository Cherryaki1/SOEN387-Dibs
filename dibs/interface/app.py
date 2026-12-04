"""The Flask application: request ids, structured access logs, CORS for the test
front end, health checks, and the rule that a caller never sees a stack trace."""

import logging
import re
import time
import uuid

from flask import Flask, g, jsonify, request
from werkzeug.exceptions import HTTPException

from .. import logs
from ..service.ports import StorageUnavailable
from . import docs, routes
from .contract import MAX_BODY_BYTES
from .errors import ApiError

log = logging.getLogger("dibs.interface.access")

REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
HTTP_CODES = {400: "MALFORMED_REQUEST", 404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED", 413: "PAYLOAD_TOO_LARGE"}
CORS_HEADERS = {
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Authorization, Content-Type, Idempotency-Key, X-Request-Id",
    "Access-Control-Expose-Headers": "X-Request-Id, Idempotency-Replayed, Location, Retry-After, "
                                     "X-RateLimit-Limit, X-RateLimit-Remaining",
    "Access-Control-Max-Age": "600",
}


def _add_rate_limit_headers(response):
    """Tell a rate-limited caller how much of its budget is left (set by enforce_rate_limit)."""
    decision = g.get("rate_limit")
    if decision is not None and "X-RateLimit-Limit" not in response.headers:
        response.headers["X-RateLimit-Limit"] = str(decision.limit)
        response.headers["X-RateLimit-Remaining"] = str(decision.remaining)


def _add_cors_headers(response, allowed_origins):
    """Only for the test front end, which is served from another origin. Tokens travel
    in the Authorization header, never in cookies, so there is no CSRF exposure."""
    origin = request.headers.get("Origin")
    if origin and (origin in allowed_origins or "*" in allowed_origins):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers.update(CORS_HEADERS)


def _access_fields(response):
    """What the one access-log line says about a request."""
    caller = g.get("caller")
    fields = {
        "method": request.method,
        "path": request.path,
        "status": response.status_code,
        "duration_ms": round((time.monotonic() - g.get("started", time.monotonic())) * 1000, 1),
        "caller": caller.subject if caller else None,
    }
    if response.headers.get("Idempotency-Replayed") == "true":
        fields["replayed"] = True  # the stored outcome was sent back; nothing was done again
    return fields


def create_app(container):
    app = Flask("dibs")
    app.config["DIBS"] = container
    app.config["MAX_CONTENT_LENGTH"] = MAX_BODY_BYTES
    app.json.sort_keys = False
    app.register_blueprint(routes.bp)
    app.register_blueprint(docs.bp)

    @app.before_request
    def start_request():
        incoming = request.headers.get("X-Request-Id", "")
        g.request_id = incoming if REQUEST_ID.match(incoming) else uuid.uuid4().hex
        g.log_token = logs.set_correlation_id(g.request_id)
        g.started = time.monotonic()

    @app.after_request
    def finish_request(response):
        response.headers["X-Request-Id"] = g.get("request_id", "")
        _add_rate_limit_headers(response)
        _add_cors_headers(response, container.settings.cors_origins)
        # TEMPORARY: compose's health check calls /health/ready every 5 s and
        # buries the real traffic. Delete these two lines after the milestone to log them again.
        if request.path.startswith("/health/") and response.status_code == 200:
            return response
        # A CORS preflight is the browser asking whether the test front end may send the
        # real request. It has no caller and changes nothing, so only the real request is logged.
        if request.method == "OPTIONS" and response.status_code == 200:
            return response
        log.info("request", extra=_access_fields(response))
        return response

    @app.teardown_request
    def end_request(_exc):
        token = g.pop("log_token", None)
        if token is not None:
            logs.reset_correlation_id(token)

    # -- errors: always a coded JSON body, never a stack trace ---------------------------------

    @app.errorhandler(ApiError)
    def api_error(err):
        return routes.error_response(err.code, err.message, err.headers)

    @app.errorhandler(StorageUnavailable)
    def storage_down(err):
        log.error("database unavailable", extra={"error": str(err)})
        return routes.error_response("SERVICE_UNAVAILABLE", "A dependency is unavailable; retry later.",
                                     {"Retry-After": "5"})

    @app.errorhandler(HTTPException)
    def http_error(err):
        code = HTTP_CODES.get(err.code, "INTERNAL_ERROR" if err.code >= 500 else "MALFORMED_REQUEST")
        headers = {}
        if err.code == 405 and getattr(err, "valid_methods", None):
            headers["Allow"] = ", ".join(err.valid_methods)
        return routes.error_response(code, err.description if err.code < 500 else None, headers)

    @app.errorhandler(Exception)
    def unexpected(err):
        log.exception("unhandled error")  # the stack trace goes to the log, with the request id
        return routes.error_response("INTERNAL_ERROR", "The service failed. Retry with the same Idempotency-Key.")

    # -- health ----------------------------------------------------------------------------------

    @app.get("/health/live")
    def live():
        return jsonify({"status": "ok"})

    @app.get("/health/ready")
    def ready():
        problems = container.readiness_problems()
        if problems:
            response = jsonify({"status": "not ready", "problems": problems})
            response.status_code = 503
            return response
        return jsonify({"status": "ready", "contract": container.contract.version})

    return app
