"""The Standard Webhooks v1 signature, as Archon's bundled source verifies it.

Archon's reader is packages/adapters/src/sources/standard-webhooks/source-plugin.ts in the
Archon 0.15.0 checkout: the secret is `whsec_` plus base64 key bytes (:17-23), the signed
text is `<webhook-id>.<webhook-timestamp>.<body>` (:38-40), the header value is
`v1,<base64 HMAC-SHA256>` (:41-45). Standard library only. Nothing here prints a secret.
"""

import base64
import binascii
import hashlib
import hmac

PREFIX = "whsec_"


class SigningError(ValueError):
    """The secret or an input cannot be used. The message never holds the secret."""


def decode_secret(secret: str) -> bytes:
    """The key bytes of a `whsec_` secret; refuses what Archon's decoder refuses."""
    encoded = secret[len(PREFIX) :] if secret.startswith(PREFIX) else ""
    try:
        key = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        key = b""
    # Archon re-encodes and compares, so only canonical base64 is accepted.
    if not key or base64.b64encode(key).decode() != encoded:
        raise SigningError(
            "the signing secret must be whsec_ followed by canonical base64"
        )
    return key


def sign(secret: str, msg_id: str, timestamp: str, body: bytes) -> str:
    """The `webhook-signature` header value for one delivery."""
    if not msg_id or not timestamp.isdigit():
        raise SigningError("a delivery needs an id and a numeric timestamp")
    signed = msg_id.encode() + b"." + timestamp.encode() + b"." + body
    digest = hmac.new(decode_secret(secret), signed, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def headers(secret: str, msg_id: str, timestamp: str, body: bytes) -> dict[str, str]:
    """The request headers of one signed delivery."""
    return {
        "Content-Type": "application/json",
        "webhook-id": msg_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": sign(secret, msg_id, timestamp, body),
    }
