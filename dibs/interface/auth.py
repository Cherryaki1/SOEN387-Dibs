"""Authentication and authorization at the door.

* Every request carries an RS256 JWT. verify() checks the signature, pins the
  algorithm, and checks iss, aud and exp - every check, on every request. That
  defeats three attacks: a tampered payload, alg=none or
  HS256-with-the-public-key, and a token minted for another service.
* Two issuers are trusted, each with its own public key: the garage operator's
  identity provider, for kiosk and operator tokens, and Dibs's own ticket
  issuer, for the driver's ticket.
* Scopes are checked here; OWNERSHIP is checked in the service layer where the
  resource is loaded.
"""

import logging
from datetime import datetime, timedelta, timezone
from functools import wraps

import jwt
from flask import current_app, g, request

from ..service.outcome import Caller
from ..service.ports import TicketIssuer
from .errors import ApiError

log = logging.getLogger("dibs.interface.auth")

ALGORITHMS = ["RS256"]  # chosen by the service, never read from the token's header
TICKET_SCOPE = "ticket"


class InvalidToken(Exception):
    pass


class TokenVerifier:
    def __init__(self, audience, idp_issuer, idp_public_key, ticket_issuer, ticket_public_key, leeway=5):
        self.audience = audience
        self.trusted = [(idp_issuer, idp_public_key), (ticket_issuer, ticket_public_key)]
        self.idp_issuer = idp_issuer
        self.ticket_issuer = ticket_issuer
        self.leeway = leeway

    def verify(self, token):
        """Return the verified claims, or raise InvalidToken."""
        for issuer, public_key in self.trusted:
            try:
                return jwt.decode(
                    token,
                    public_key,
                    algorithms=ALGORITHMS,
                    audience=self.audience,
                    issuer=issuer,
                    leeway=self.leeway,
                    options={"require": ["exp", "iat", "iss", "aud", "sub"]},
                )
            except (jwt.InvalidSignatureError, jwt.InvalidIssuerError):
                continue  # perhaps signed by the other trusted issuer
            except jwt.ExpiredSignatureError:
                raise InvalidToken("token expired") from None
            except jwt.InvalidAudienceError:
                raise InvalidToken("token is meant for another service") from None
            except jwt.PyJWTError as err:
                raise InvalidToken(type(err).__name__) from None
        raise InvalidToken("signature not valid for any trusted issuer")

    def caller(self, token):
        """Verify `token` and describe who it identifies."""
        claims = self.verify(token)
        sub, garage = claims.get("sub", ""), claims.get("garage")
        scopes = frozenset(str(claims.get("scope", "")).split())
        if not isinstance(garage, str) or not garage:
            raise InvalidToken("token has no garage")
        if claims["iss"] == self.ticket_issuer:
            if not sub.startswith("assignment:") or TICKET_SCOPE not in scopes:
                raise InvalidToken("malformed ticket")
            return Caller("ticket", sub, garage, scopes,
                          assignment_id=sub.split(":", 1)[1], visit_id=claims.get("visit"))
        kind = sub.split(":", 1)[0]
        if kind not in ("kiosk", "operator"):
            raise InvalidToken("unknown kind of caller")
        return Caller(kind, sub, garage, scopes)


class JwtTicketIssuer(TicketIssuer):
    """Mints the driver's ticket: a credential for one visit, signed with Dibs's private key."""

    def __init__(self, private_key, issuer, audience, ttl_hours, clock=None):
        self.private_key = private_key
        self.issuer = issuer
        self.audience = audience
        self.ttl = timedelta(hours=ttl_hours)
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def issue(self, assignment):
        now = self.clock()
        claims = {
            "iss": self.issuer,
            "aud": self.audience,
            "sub": f"assignment:{assignment.id}",
            "garage": assignment.garage_id,
            "visit": assignment.visit_id,
            "scope": TICKET_SCOPE,
            "iat": int(now.timestamp()),
            "exp": int((now + self.ttl).timestamp()),
        }
        return jwt.encode(claims, self.private_key, algorithm="RS256")


def bearer_token():
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def authenticated(fn):
    """Who are you? 401 if we cannot tell. Then: are you within your rate limit?"""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        container = current_app.config["DIBS"]
        token = bearer_token()
        if token is None:
            raise ApiError("UNAUTHENTICATED", "A Bearer token is required.")
        try:
            g.caller = container.verifier.caller(token)
        except InvalidToken as err:
            log.warning("token rejected", extra={"reason": str(err)})
            raise ApiError("UNAUTHENTICATED", "The ticket or token is missing, expired or invalid.") from None
        enforce_rate_limit(container, g.caller)
        return fn(*args, **kwargs)

    return wrapper


def enforce_rate_limit(container, caller):
    """Each kiosk, operator and visit gets a fixed number of requests per minute.
    A visit keeps one budget across its reassignments, so spamming "my spot is
    taken" cannot buy fresh quota with each new ticket."""
    settings = container.settings
    if caller.kind == "ticket":
        bucket, limit = f"visit:{caller.visit_id or caller.assignment_id}", settings.rate_limit_ticket_per_min
    elif caller.kind == "kiosk":
        bucket, limit = f"{caller.subject}@{caller.garage_id}", settings.rate_limit_kiosk_per_min
    else:
        bucket, limit = f"{caller.subject}@{caller.garage_id}", settings.rate_limit_operator_per_min
    decision = container.rate_limiter.hit(bucket, limit, container.clock())
    g.rate_limit = decision
    if not decision.allowed:
        log.warning("rate limited", extra={"bucket": bucket, "limit": limit})
        raise ApiError("RATE_LIMITED", "Too many requests; retry after the Retry-After delay.", headers={
            "Retry-After": str(decision.retry_after_seconds),
            "X-RateLimit-Limit": str(decision.limit),
            "X-RateLimit-Remaining": "0",
        })


def require_scope(*allowed):
    """What may you do? 403 if the token lacks every one of `allowed`."""

    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not g.caller.scopes & set(allowed):
                raise ApiError("FORBIDDEN", f"This token lacks the scope: {' or '.join(allowed)}.")
            return fn(*args, **kwargs)

        return wrapper

    return decorator
