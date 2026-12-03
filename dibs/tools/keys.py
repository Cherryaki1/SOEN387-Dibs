"""Generate the key pairs and secrets on first start.

    python -m dibs.tools.keys <secrets_dir> <idp_dir>

<idp_dir> receives ONLY the identity provider's private key, and is mounted
only into the demo identity provider: the Dibs API never holds it, so even a
compromised API cannot mint kiosk or operator tokens.
<secrets_dir> receives everything the services need. Existing files are kept.
"""

import os
import secrets
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


def keypair_pem():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                           serialization.PublicFormat.SubjectPublicKeyInfo)
    return private, public


def write_once(path, data, mode=0o644):
    if path.exists():
        return False
    path.write_bytes(data)
    os.chmod(path, mode)
    return True


def generate(secrets_dir, idp_dir):
    secrets_dir.mkdir(parents=True, exist_ok=True)
    idp_dir.mkdir(parents=True, exist_ok=True)
    created = []
    if not (idp_dir / "idp_private.pem").exists():
        private, public = keypair_pem()
        write_once(idp_dir / "idp_private.pem", private)
        (secrets_dir / "idp_public.pem").unlink(missing_ok=True)
        write_once(secrets_dir / "idp_public.pem", public)
        created.append("identity provider key pair")
    if not (secrets_dir / "ticket_private.pem").exists():
        private, public = keypair_pem()
        write_once(secrets_dir / "ticket_private.pem", private)
        (secrets_dir / "ticket_public.pem").unlink(missing_ok=True)
        write_once(secrets_dir / "ticket_public.pem", public)
        created.append("ticket key pair")
    if write_once(secrets_dir / "stripe_secret_key", ("sk_test_mock_" + secrets.token_hex(16)).encode()):
        created.append("mock Stripe API key")
    if write_once(secrets_dir / "stripe_webhook_secret", ("whsec_" + secrets.token_hex(24)).encode()):
        created.append("webhook signing secret")
    if write_once(secrets_dir / "db_password", secrets.token_urlsafe(24).encode()):
        created.append("database password")
    return created


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: python -m dibs.tools.keys <secrets_dir> <idp_dir>")
    made = generate(Path(sys.argv[1]), Path(sys.argv[2]))
    print("generated: " + ", ".join(made) if made else "keys already present")
