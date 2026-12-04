"""The test front end (kiosk, driver phone, exit kiosk, operator dashboard) and the
stand-in identity provider that mints kiosk and operator tokens.

DEVELOPMENT ONLY. A real garage operator's identity provider authenticates each
kiosk before issuing it a token; this one hands tokens to anyone, so that the
demo pages and test scripts can play every role. It is the only process that
holds the identity provider's private key - the Dibs API holds just the public
key, so the API can verify these tokens but never mint them (Chapter 8).
"""

import json
import os
import re
import sys
from pathlib import Path

from flask import Flask, jsonify, request

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from dibs.tools import idp  # noqa: E402  (same image as the API)


def setting(name, default=None):
    value = os.environ.get(name)
    if value is None and os.environ.get(name + "_FILE"):
        value = Path(os.environ[name + "_FILE"]).read_text(encoding="utf-8").strip()
    return value or default


IDP_PRIVATE_KEY = setting("IDP_PRIVATE_KEY")
IDP_ISSUER = setting("IDP_ISSUER", "https://id.dibs.example")
AUDIENCE = setting("JWT_AUDIENCE", "https://api.dibs.example")
CONFIG = {
    "api": setting("API_PUBLIC_URL", "http://localhost:8000"),
    "provider": setting("MOCKSTRIPE_PUBLIC_URL", "http://localhost:8090"),
    "docs": setting("DOCS_PUBLIC_URL", "http://localhost:8081"),
    "garages": ["grg_12", "grg_race", "grg_ev"],
}
GARAGE = re.compile(r"^grg_[A-Za-z0-9]{1,32}$")
CLIENT = re.compile(r"^[A-Za-z0-9._-]{1,40}$")

app = Flask("demo", root_path=str(Path(__file__).resolve().parent), static_folder="static", static_url_path="")


@app.get("/")
def index():
    return app.send_static_file("index.html")


@app.get("/config.js")
def config_js():
    body = "window.DIBS_CONFIG = " + json.dumps(CONFIG) + ";"
    return body, 200, {"Content-Type": "application/javascript", "Cache-Control": "no-store"}


@app.route("/token", methods=["GET", "POST"])
def token():
    args = request.get_json(silent=True) or request.values
    role = args.get("role", "")
    garage = args.get("garage", "grg_12")
    client = args.get("client", role)
    if role not in idp.ROLES or not GARAGE.match(garage) or not CLIENT.match(client):
        return jsonify({"error": "VALIDATION_FAILED",
                        "message": f"role must be one of {sorted(idp.ROLES)}; garage like grg_12"}), 422
    ttl = 12 * 3600
    return jsonify({"token": idp.issue(IDP_PRIVATE_KEY, IDP_ISSUER, AUDIENCE, role, garage, client, ttl),
                    "role": role, "garage": garage, "expiresIn": ttl})


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    if not IDP_PRIVATE_KEY:
        sys.exit("IDP_PRIVATE_KEY (or IDP_PRIVATE_KEY_FILE) is required.")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), debug=False, threaded=True)
