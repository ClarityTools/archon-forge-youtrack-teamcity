"""archon_forge/inbound/webhook_signing.py: the Standard Webhooks v1 signature.

The reference here is written from the scheme as the Archon trigger guide states it
(packages/docs-web/src/content/docs/guides/workflow-triggers.md, "Sign a delivery from a
shell"): the key is the base64 decoding of the text after `whsec_`, the signed text is
`<id>.<timestamp>.<body>`, the MAC is HMAC-SHA256, the header value is `v1,<base64>`.
"""

import base64
import hashlib
import hmac
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "inbound"))
import webhook_signing as ws

# The vector the Standard Webhooks specification publishes (recalled, not fetched: no
# network when it was written). The reference below reproduces it, so the two agree.
SPEC_SECRET = (
    "whsec_"
    + base64.b64encode(
        bytes.fromhex("31f290f6bf06298aab4f08d43c3f082cf648a362da2da4b0")
    ).decode()
)
SPEC_ID = "msg_p5jXN8AQM9LWM0D4loKWxJek"
SPEC_TIMESTAMP = "1614265330"
SPEC_BODY = b'{"test": 2432232314}'
SPEC_SIGNATURE = "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


def reference(secret: str, msg_id: str, timestamp: str, body: bytes) -> str:
    key = base64.b64decode(secret[len("whsec_") :], validate=True)
    signed = msg_id.encode() + b"." + timestamp.encode() + b"." + body
    return (
        "v1,"
        + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    )


def test_known_answer_from_the_spec_vector():
    assert ws.sign(SPEC_SECRET, SPEC_ID, SPEC_TIMESTAMP, SPEC_BODY) == SPEC_SIGNATURE


def test_agrees_with_the_independent_reference_on_binary_keys_and_bodies():
    secret = "whsec_" + base64.b64encode(bytes(range(256))).decode()
    body = '{"name":"café ☃"}'.encode()
    assert ws.sign(secret, "id-1@success", "1700000000", body) == reference(
        secret, "id-1@success", "1700000000", body
    )


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")
def test_agrees_with_the_openssl_recipe_in_the_archon_guide():
    key_hex = base64.b64decode(SPEC_SECRET[6:]).hex()
    signed = f"{SPEC_ID}.{SPEC_TIMESTAMP}.".encode() + SPEC_BODY
    out = subprocess.run(
        [
            "openssl",
            "dgst",
            "-sha256",
            "-mac",
            "HMAC",
            "-macopt",
            f"hexkey:{key_hex}",
            "-binary",
        ],
        input=signed,
        capture_output=True,
        check=True,
    ).stdout
    assert "v1," + base64.b64encode(out).decode() == ws.sign(
        SPEC_SECRET, SPEC_ID, SPEC_TIMESTAMP, SPEC_BODY
    )


@pytest.mark.parametrize(
    "secret",
    [
        "",
        "whsec_",
        "not-prefixed",
        "whsec_!!!notbase64",
        SPEC_SECRET[:-1],
    ],
)
def test_a_secret_that_archon_would_refuse_is_refused_without_echoing_it(secret):
    # Archon's decodeSigningSecret (standard-webhooks/source-plugin.ts:17-23) needs the
    # prefix and canonical base64; so does the sender.
    with pytest.raises(ws.SigningError) as raised:
        ws.sign(secret, "id", "1", b"{}")
    body = secret.removeprefix("whsec_")
    assert body == "" or body not in str(raised.value)


def test_headers_carry_id_timestamp_and_signature():
    headers = ws.headers(SPEC_SECRET, SPEC_ID, SPEC_TIMESTAMP, SPEC_BODY)
    assert headers == {
        "Content-Type": "application/json",
        "webhook-id": SPEC_ID,
        "webhook-timestamp": SPEC_TIMESTAMP,
        "webhook-signature": SPEC_SIGNATURE,
    }
