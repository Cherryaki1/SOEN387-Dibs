"""The contract enforces the requests.

The authored OpenAPI document is the source of truth. Rather than restating its
rules in Python, the interface layer validates every request body and path
parameter against the document's own JSON Schemas - so the strictness promised
in the contract is exactly the strictness enforced. Change the contract and the
enforcement follows.
"""

import json

import yaml
from jsonschema import Draft202012Validator

from .errors import ApiError

MAX_BODY_BYTES = 16 * 1024


class Contract:
    def __init__(self, path):
        with open(path, encoding="utf-8") as f:
            self.spec = yaml.safe_load(f)
        self.version = self.spec["info"]["version"]
        self._validators = {}

    def validator(self, schema_name):
        if schema_name not in self._validators:
            # Carry the components along so that $ref: "#/components/..." resolves.
            schema = {"$ref": f"#/components/schemas/{schema_name}", "components": self.spec["components"]}
            self._validators[schema_name] = Draft202012Validator(schema)
        return self._validators[schema_name]

    def check_body(self, schema_name, body):
        errors = sorted(self.validator(schema_name).iter_errors(body), key=lambda e: list(e.path))
        if errors:
            first = errors[0]
            where = "/".join(str(p) for p in first.path) or "body"
            raise ApiError("VALIDATION_FAILED", f"{where}: {first.message}")

    def check_id(self, schema_name, value):
        """A malformed id names nothing: answer as for an unknown id."""
        if not self.validator(schema_name).is_valid(value):
            raise ApiError("NOT_FOUND", "No such resource.")


def parse_json(raw, optional):
    """The request body as a dict. Empty is allowed when the body is optional."""
    if len(raw) > MAX_BODY_BYTES:
        raise ApiError("PAYLOAD_TOO_LARGE", "The body is larger than 16 KiB.")
    if not raw.strip():
        if optional:
            return {}
        raise ApiError("VALIDATION_FAILED", "A JSON body is required.")
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise ApiError("MALFORMED_REQUEST", "The body is not valid JSON.") from None
    if not isinstance(body, dict):
        raise ApiError("VALIDATION_FAILED", "The body must be a JSON object.")
    return body


def canonical(body):
    """One spelling per body, so that a retry's whitespace does not change its fingerprint."""
    return json.dumps(body, sort_keys=True, separators=(",", ":"))
