"""Minting kiosk and operator tokens, as the garage operator's identity provider would.

Dibs itself never runs this: it only holds the provider's PUBLIC key. The demo
front end and the tests use it to stand in for the real provider.
"""

from datetime import datetime, timedelta, timezone

import jwt

ROLES = {
    "entry-kiosk": ("kiosk", "assignments:create availability:read"),
    "exit-kiosk": ("kiosk", "assignments:exit availability:read"),
    "operator": ("operator", "availability:read assignments:read assignments:release spots:manage"),
}


def issue(private_key, issuer, audience, role, garage, client, ttl_seconds=12 * 3600, now=None):
    kind, scope = ROLES[role]
    now = now or datetime.now(timezone.utc)
    claims = {
        "iss": issuer,
        "aud": audience,
        "sub": f"{kind}:{client}",
        "garage": garage,
        "scope": scope,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl_seconds)).timestamp()),
    }
    return jwt.encode(claims, private_key, algorithm="RS256")
