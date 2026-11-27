import json
import os
import re
import sys
from pathlib import Path

from flask import Flask, jsonify, request

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from dibs.tools import idp  # noqa: E402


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
