"""The published contracts, served for the Swagger UI container (and any other client).

    GET /openapi/v1.1.json       the current contract   (openapi/dibs-openapi.yaml)
    GET /openapi/v1.0.json       the frozen contract     (openapi/dibs-openapi-v1.0.yaml)

The contract files on disk stay the source of truth and are never changed. The
served copy only replaces `servers` with the address the API was reached at, so
Swagger's "Try it out" calls THIS deployment (localhost on a laptop, the public
address on a server) instead of the hard-coded development URL.
"""

import copy
from pathlib import Path

import yaml
from flask import Blueprint, current_app, jsonify, request

from .errors import ApiError

bp = Blueprint("docs", __name__)

VERSIONS = {"v1.1": "dibs-openapi.yaml", "v1.0": "dibs-openapi-v1.0.yaml"}

_cache = {}


def _spec(version):
    if version not in _cache:
        folder = Path(current_app.config["DIBS"].settings.contract_path).parent
        with open(folder / VERSIONS[version], encoding="utf-8") as f:
            _cache[version] = yaml.safe_load(f)
    return _cache[version]


@bp.get("/openapi/<version>.json")
def openapi(version):
    if version not in VERSIONS:
        raise ApiError("NOT_FOUND", f"No such contract version; try {', '.join(VERSIONS)}.")
    spec = copy.deepcopy(_spec(version))
    spec["servers"] = [{"url": request.host_url.rstrip("/"), "description": "This server"}]
    return jsonify(spec)
