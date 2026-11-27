"""Configuration from the environment, no secrets in the source code.

Every secret can be given directly as NAME=value or as a file via NAME_FILE=/path,
which is how docker compose hands over the keys generated at first start.
"""

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ConfigError(RuntimeError):
    pass


def _get(name, default=None, required=False):
    value = os.environ.get(name)
    file_path = os.environ.get(name + "_FILE")
    if not value and file_path:
        try:
            value = Path(file_path).read_text(encoding="utf-8").strip()
        except OSError as err:
            raise ConfigError(f"{name}_FILE={file_path} cannot be read: {err}") from err
    if value in (None, ""):
        if required:
            raise ConfigError(f"Missing required setting {name} (or {name}_FILE).")
        return default
    return value


def _int(name, default):
    return int(_get(name, str(default)))


@dataclass(frozen=True)
class Settings:
    database_url: str
    database_password: str = None  # kept out of the URL so the URL itself holds no secret
    log_level: str = "INFO"
    host: str = "0.0.0.0"
    port: int = 8000

    # Kiosk/operator tokens come from the operator's identity provider:
    # Dibs holds only its PUBLIC key. Tickets are issued by Dibs itself.
    api_audience: str = "https://api.dibs.example"
    idp_issuer: str = "https://id.dibs.example"
    idp_public_key: str = None
    ticket_issuer: str = "https://api.dibs.example/tickets"
    ticket_private_key: str = None
    ticket_public_key: str = None
    ticket_ttl_hours: int = 168

    # Concurrency. "none" only exists to reproduce the race for the demo.
    spot_locking: str = "pessimistic"
    demo_race_delay_ms: int = 0

    cors_origins: tuple = ()
    contract_path: str = str(ROOT / "openapi" / "dibs-openapi-v1.0.yaml")

    @classmethod
    def from_env(cls):
        return cls(
            database_url=_get("DATABASE_URL", required=True),
            database_password=_get("DATABASE_PASSWORD"),
            log_level=_get("LOG_LEVEL", "INFO"),
            host=_get("HOST", "0.0.0.0"),
            port=_int("PORT", 8000),
            api_audience=_get("JWT_AUDIENCE", cls.api_audience),
            idp_issuer=_get("IDP_ISSUER", cls.idp_issuer),
            idp_public_key=_get("IDP_PUBLIC_KEY"),
            ticket_issuer=_get("TICKET_ISSUER", cls.ticket_issuer),
            ticket_private_key=_get("TICKET_PRIVATE_KEY"),
            ticket_public_key=_get("TICKET_PUBLIC_KEY"),
            ticket_ttl_hours=_int("TICKET_TTL_HOURS", 168),
            spot_locking=_get("SPOT_LOCKING", "pessimistic"),
            demo_race_delay_ms=_int("DEMO_RACE_DELAY_MS", 0),
            cors_origins=tuple(o.strip() for o in _get("CORS_ORIGINS", "").split(",") if o.strip()),
            contract_path=_get("CONTRACT_PATH", cls.contract_path),
        )

    def require(self, *names):
        missing = [n for n in names if not getattr(self, n)]
        if missing:
            raise ConfigError("Missing required settings: " + ", ".join(n.upper() for n in missing))
        if self.spot_locking not in ("pessimistic", "none"):
            raise ConfigError("SPOT_LOCKING must be 'pessimistic' or 'none'.")
        return self
